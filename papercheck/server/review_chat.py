"""Separate, version-bound discussions of saved findings.

A chat never edits tasks, issued lists, indexes or expert decisions. The
per-task process lease is held over generation, never the review/trash locks.
"""
from __future__ import annotations

from contextlib import ExitStack
from copy import deepcopy
import hashlib
import json
import re
import threading
import time

from . import diagnostic_log as diag, comparison_budget
from .local_files import check_id, file_lock, local_path
from .models import ApiError, ErrorCode
from .store import RESULTS_DIR, TASKS_FILE, atomic_write_json, read_json, utc_now_iso

ROUND = ("projectId", "taskId", "documentVersion", "resultId")
IDS = (*ROUND, "findingId")
FIELDS = {
    "list": {*IDS, "modelConfigId"},
    "send": {*IDS, "modelConfigId", "grant", "requestId", "question", "retryOf", "confirmed"},
    "events": {*IDS, "requestId", "after"},
    "stop": {*IDS, "requestId"},
    "source": {*IDS, "requestId", "citationId"},
}
_STALE = "这条意见或材料已变化，请回到原项目重新打开查证对话。"
_RUNNING = "本轮正在查证或进行主稿互查，请先停止回答或等任务完成。"
_INTERRUPTED = "上次查证意外中断，已保留收到的内容。可以重试这个问题。"
_ACTIVE = {}
_GATE = threading.RLock()


def _require(ok, message=_STALE, status=409):
    if not ok:
        raise ApiError({400: ErrorCode.INVALID_REQUEST, 404: ErrorCode.NOT_FOUND}.get(
            status, ErrorCode.REQUEST_CONFLICT), message, status)


def _key(store, pid, tid):
    return store.root, pid, tid


def _paths(root, task):
    stem = ".chat-" + check_id(task["taskId"], "taskId")
    paths = []
    for suffix in (".json", ".lock"):
        path = local_path(root / RESULTS_DIR / (stem + suffix))
        _require(path.resolve() == path and not path.is_symlink() and
                 (not path.exists() or path.is_file() and path.lstat().st_nlink == 1))
        paths.append(path)
    return paths


def purge_paths(root, selected):
    """Participate in the existing recycle-bin transaction and its rollback."""
    paths = []
    for task in selected:
        record, lease = _paths(root, task)
        if record.exists():
            _read(record, task)
            paths.append(record)
        if lease.exists():
            paths.append(lease)
    return paths


def used_for_task(store,task):
    """All actual chat sends for this review. The caller holds its budget lease."""
    root = store.resolve_project_dir(task["projectId"])
    _require(root)
    path, _ = _paths(root,task)
    if not path.exists():
        return 0
    return sum(t["calls"] for t in _turns(_read(path,task)))


def _leased(lease):
    if lease.exists():
        try:
            with file_lock(lease):
                pass
        except BlockingIOError:
            return True
    return False


def busy_for(store, pid, tasks):
    from .store import PROJECTS_DIR
    with _GATE:
        return any(_key(store, pid, t["taskId"]) in _ACTIVE or
                   _leased(_paths(store.root / PROJECTS_DIR / check_id(pid, "projectId"), t)[1])
                   for t in tasks)


def _read(path, task):
    if not path.exists():
        return {"schema": 1, **{k: task[k] for k in ROUND}, "threads": {}}
    try:
        data = read_json(path)
        _require(data["schema"] == 1 and all(data[k] == task[k] for k in ROUND)
                 and isinstance(data["threads"], dict))
        seen = set()
        for thread in data["threads"].values():
            _require(isinstance(thread["stamp"],str) and isinstance(thread["turns"],list))
            for turn in thread["turns"]:
                _require(turn["owner"]==thread["stamp"] and turn["requestId"] not in seen and
                         turn["status"] in ("running","failed","stopped","completed") and
                         type(turn["calls"]) is int and turn["calls"]>=0 and
                         isinstance(turn["question"],str) and isinstance(turn["answer"],str) and
                         isinstance(turn["citations"],list) and isinstance(turn["actions"],list))
                seen.add(turn["requestId"])
        return data
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise ApiError(ErrorCode.IO_ERROR, "对话记录暂时无法核对，请检查本机存储。", 409) from None


class ChatService:
    def __init__(self, store, activity_lock):
        self.store = store
        self.activity_lock = activity_lock

    def busy(self):
        with _GATE:
            return any(root == self.store.root for root, _, _ in _ACTIVE)

    def handle(self, action, body):
        _require(action in FIELDS and isinstance(body, dict) and set(body) == FIELDS[action],
                 "请核对查证操作和意见位置。", 400)
        return self._request(action, body)

    def _open(self, identity):
        from .results import load_result, saved_list_ready
        from .triage import evidence_row
        pid, tid, fid = identity["projectId"], identity["taskId"], identity["findingId"]
        root = self.store.resolve_project_dir(pid)
        _require(root and (root / TASKS_FILE).resolve() == root / TASKS_FILE and
                 (root / TASKS_FILE).is_file() and (root / TASKS_FILE).lstat().st_nlink == 1,
                 _STALE, 404)
        task = self.store.verify_task_ownership(pid, tid)
        _require(task and task.get("status") in ("completed", "partial") and
                 all(task.get(k) == identity[k] for k in ROUND), _STALE, 404)
        record, lease = _paths(root, task)
        result = load_result(self.store, pid, task["resultId"])
        _require(saved_list_ready(result, task) and result.get("materials") == task.get("materials"))
        # A newer result cannot be treated as a legacy opt-in just because
        # the task's authorization metadata has become incomplete.
        if "ai-only" in (result.get("reviewMode"), task.get("reviewMode")):
            _require(all(result.get(k)==task.get(k) for k in
                         ("reviewMode","modelConfigId","modelCallLimit","thinkingMode","includeHidden","fullReview")))
        candidates = [r for r in result["findings"] if r["id"] == fid]
        if not candidates and fid.startswith("candidate-"):
            row = evidence_row(self.store, {k:identity[k] for k in ROUND}, fid)
            candidates = [row] if row else []
        _require(len(candidates) == 1, _STALE, 404)
        finding = candidates[0]
        _require(all(all(ref.get(k, identity[k]) == identity[k] for k in ROUND)
                     for ref in [finding["source"], *(finding.get("related") or [])]))
        return task, finding, record, lease

    def _request(self, action, body):
        ids = {k: check_id(body[k], k) for k in IDS}
        request = body.get("requestId", "")
        if action not in ("list", "source") or request != "":
            check_id(request, "requestId")
        if action in ("list", "send"):
            _require(isinstance(body["modelConfigId"], str) and
                     (not body["modelConfigId"] or _PROFILE.fullmatch(body["modelConfigId"])),
                     "请选择已验证的模型配置。", 400)
        if action == "events":
            _require(type(body["after"]) is int and 0 <= body["after"] < 2**53, status=400)
        key = _key(self.store, ids["projectId"], ids["taskId"])
        if action in ("events", "stop"):
            # Do not hold the history/recycle-bin gates while long-polling.
            with _GATE:
                job = _ACTIVE.get(key)
                if job and job.ids == ids and job.turn["requestId"] == request:
                    return job.poll(action, body)
        with self.activity_lock, self.store.registry_change(), _GATE:
            task, finding, path, lease = self._open(ids)
            job = _ACTIVE.get(key)
            data = deepcopy(job.data) if job else _recover(path, lease, task)
            fid = ids["findingId"]
            stamp = _stamp([ids, task.get("sourceSha256"), task.get("materials"), finding])
            thread = data["threads"].setdefault(fid, {"stamp": stamp, "turns": []})
            _require(thread.get("stamp") == stamp)
            turns = thread["turns"]
            turn = next((t for t in turns if t["requestId"] == request), None)
            if action in ("events", "stop"):
                _require(turn, _STALE, 404)
                _require(action != "stop" or turn["status"] != "running",
                         "请在发起查证的窗口停止这次回答。")
                return {**ids, "turn": _public(turn), "events": [_terminal(turn)]}
            if action == "list":
                plan, _ = _plan(self.store, task, data, body["modelConfigId"], stamp)
                return {**ids, "turns": [_public(t) for t in turns], "plan": plan}
            if action == "send":
                return self._start(ids, task, finding, path, lease, data, turns, turn, stamp, body, key)
            # Resolve only the authenticated original's ordinal or a source
            # actually cited by this answer. Heavy I/O is outside shared locks.
            citation = body["citationId"]
            _require(type(citation) is int and citation >= 1, status=400)
            if request:
                _require(turn, _STALE, 404)
                source = next((s for s in turn["citations"] if s["citationId"] == citation), None)
                _require(source and "digest" in source, "该引用没有对应的本轮位置。", 404)
                original = None
            else:
                refs = [finding["source"], *(finding.get("related") or [])]
                _require(citation <= len(refs), _STALE, 404)
                source, original = None, refs[citation - 1]
        from .chat_evidence import Evidence, Unavailable
        try:
            detail = Evidence(self.store, task).view(source=source, original=original)
        except Unavailable as exc:
            detail = {"found": False, "reason": str(exc),
                      "excerpt": (source or original).get("excerpt", "")}
        with self.activity_lock:
            owner = self.store.verify_task_ownership(ids["projectId"], ids["taskId"])
            _require(owner and all(owner.get(k) == ids[k] for k in ROUND), _STALE, 404)
        return {**ids, "requestId": request, "citationId": citation, "source": detail}

    def _start(self, ids, task, finding, path, lease, data, turns, existing, stamp, body, key):
        question, retry = body["question"], body["retryOf"]
        _require(isinstance(question, str) and isinstance(retry, str) and type(body["confirmed"]) is bool and
                 isinstance(body["grant"], str), "请核对问题和查证范围。", 400)
        if retry:
            check_id(retry, "retryOf")
            prior = next((t for t in turns if t["requestId"] == retry), None)
            _require(prior and prior["status"] in ("failed", "stopped") and question == "",
                     "请选择一条失败或已停止的问题重试。", 400)
            question = prior["question"]
            previous = turns[:prior.get("contextCount",turns.index(prior))]
        else:
            question = question.strip()
            previous = turns[:]
        _require(0 < len(question) <= 6000 and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", question),
                 "请输入 1 至 6000 个字符的问题，去掉不可见控制字符后重试。", 400)
        signature = _stamp([ids, body["grant"], body["modelConfigId"], question, retry, body["confirmed"]])
        if existing:
            _require(existing.get("signature") == signature, "请勿重复使用另一条提问的请求编号。")
            return {**ids, "turn": _public(existing)}
        _require(not any(t["requestId"] == body["requestId"] for t in _turns(data)))
        _require(key not in _ACTIVE and all(t["status"]!="running" for t in _turns(data)), _RUNNING)
        plan, model = _plan(self.store, task, data, body["modelConfigId"], stamp)
        _require(plan["ready"] and model, plan.get("reason") or _STALE)
        _require(plan["grant"] == body["grant"], "模型、材料范围、请求用量或对话已更新，请重新核对后发送。")
        _require(not plan["confirm"] or body["confirmed"], "请确认本次查证使用的模型和材料后发送。")
        now = utc_now_iso()
        turn = {"owner":stamp, "requestId": body["requestId"], "retryOf": retry, "question": question, "answer": "",
                "model": plan["model"], "host": plan["host"], "thinkingMode": plan["thinkingMode"],
                "status": "running", "calls": 0, "actions": [], "citations": [], "usage": {},
                "startedAt": now, "sequence": 1, "signature": signature, "contextCount":len(previous),
                "usageReports":0}
        turns.append(turn)
        job = _Generation(self.store, ids, path, data, turn, key)
        try:
            job.lock.enter_context(file_lock(lease))
        except BlockingIOError:
            raise ApiError(ErrorCode.REQUEST_CONFLICT, _RUNNING, 409) from None
        try:
            # A comparison can finish after preview, or between the initial
            # read and taking the shared per-member budget lease.
            if type(task.get("modelCallLimit")) is int:
                _require(comparison_budget.used_for_task(self.store, task)==plan["comparisonCalls"],
                         "本轮互查用量已更新，请重新核对剩余次数后发送。")
            atomic_write_json(path, data)
            _ACTIVE[key] = job
            worker = threading.Thread(target=diag.bind(job.run), name="review-chat", daemon=True,
                                      args=(task, finding, previous, model, plan["maxCalls"]))
            worker.start()
        except Exception:
            _ACTIVE.pop(key, None)
            job.lock.close()
            raise
        return {**ids, "turn": _public(turn)}


_PROFILE = re.compile(r"session-[a-f0-9]{32}")


def _stamp(values):
    return hashlib.sha256(json.dumps(values, ensure_ascii=True, sort_keys=True,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _turns(data):
    return (t for thread in data["threads"].values() for t in thread["turns"])


def _recover(path, lease, task):
    data = _read(path, task)
    if not any(t["status"]=="running" for t in _turns(data)):
        return data
    # Another process may have committed the final answer after our first
    # read. Re-read while holding the process lease before marking a crash.
    try:
        with file_lock(lease):
            data = _read(path, task)
            interrupted = [t for t in _turns(data) if t["status"]=="running"]
            if interrupted:
                for turn in interrupted:
                    turn.update(status="failed", reason=_INTERRUPTED, endedAt=utc_now_iso(), sequence=turn["sequence"]+1)
                atomic_write_json(path,data)
    except BlockingIOError:
        pass
    return data


def _public(turn):
    val = deepcopy({key: value for key, value in turn.items() if key not in ("owner","signature","contextCount")})
    for src in val["citations"]:
        src.pop("digest", None)
    return val


def _terminal(turn):
    kind = {"completed": "end", "failed": "error", "stopped": "stopped"}.get(turn["status"], "pending")
    return {"type": kind, "sequence": turn["sequence"]}


def _plan(store, task, data, selected, stamp):
    """Read only already activated profiles. No credential access or inference."""
    from .adapters import model_task_fields
    from .chat_agent import MAX_CALLS
    from .chat_evidence import manifest, legacy_word_ready, legacy_pdf_ready, WORD_SCOPE_NOTE, PDF_SCOPE_NOTE
    from .review_scope import require_permission
    chat = sum(t["calls"] for t in _turns(data))
    here = sum(t["calls"] for t in _turns(data) if t["owner"] == stamp)
    review = (task.get("coverage", {}).get("modelReview") or {}).get("calls", 0)
    _require(type(review) is int and review >= 0, "本轮用量记录异常，请重新核对。")
    limit = task.get("modelCallLimit", "all")
    cross = comparison_budget.used_for_task(store,task)
    remaining = max(0, limit - review - cross - chat) if type(limit) is int else None
    legacy = task.get("reviewMode") != "ai-only"
    plan = {"ready": False, "confirm": legacy, "legacy": legacy, "reviewCalls": review, "chatCalls": chat,
            "opinionCalls":here, "comparisonCalls":cross, "repair":bool(task.get("repairOf")),
            "remaining": remaining, "maxCalls": MAX_CALLS if remaining is None else min(MAX_CALLS, remaining),
            "includeHidden": bool(task.get("fullReview") and task.get("includeHidden")), "files": []}
    try:
        files = manifest(task)
        plan["files"] = [entry["name"] for entry in files]
        plan["includeHidden"] &= any(f["path"].lower().endswith(".xlsx") for f in files)
    except (ApiError, ValueError, KeyError, AttributeError, TypeError):
        return {**plan, "reason": "本轮材料清单暂时无法核对，请先回看已存记录。"}, None
    if legacy and not legacy_word_ready(store,task):
        return {**plan,"readOnly":True,"confirm":False,"maxCalls":0,"reason":WORD_SCOPE_NOTE},None
    if legacy and not legacy_pdf_ready(store,task,files):
        return {**plan,"readOnly":True,"confirm":False,"maxCalls":0,"reason":PDF_SCOPE_NOTE},None
    original = task.get("modelConfigId", "")
    # New reviews remain pinned to the approved destination and exact thinking
    # mode. An activated equivalent profile can replace an expired session ID.
    choices = [selected] if legacy else [original, selected]
    for config in dict.fromkeys(choices):
        if not isinstance(config, str) or not _PROFILE.fullmatch(config):
            continue
        try:
            model = model_task_fields(config, require_verified=True, inherit=None if legacy else task)
            model["modelConfigId"] = config
            if not legacy:
                require_permission({**task, "modelConfigId": config})
        except (ValueError, ApiError, KeyError):
            continue
        plan.update(ready=True, confirm=legacy or config != original, **model["modelIdentity"],
                    thinkingMode=model["thinkingMode"])
        plan["grant"] = _stamp([stamp, model, plan, task.get("scopeGrant"), sum(1 for _ in _turns(data))])
        return plan, model
    note = ("请先在模型设置中选用已验证的模型。发送时请确认旧轮材料范围。" if legacy else
            "请在模型设置中重新选用原轮模型，并核对本轮材料授权。")
    return {**plan, "reason": note}, None


class _Stopped(Exception):
    pass


class _Generation:
    """Persist starts, actual sends, tools and terminal states immediately.

    The event tail is ephemeral. A full, versioned turn snapshot is always
    returned so a disconnected client can catch up without replaying a send.
    """

    def __init__(self, store, ids, path, data, turn, key):
        self.store, self.ids, self.path, self.data, self.turn, self.key = store, ids, path, data, turn, key
        self.lock = ExitStack()
        self.cancel = threading.Event()
        self.condition = threading.Condition(_GATE)
        self.events = [{"type": "start", "sequence": 1}]
        self.last_flush = 0.0

    def stopped(self):
        return self.cancel.is_set()

    def check(self):
        if self.stopped():
            raise _Stopped

    def check_scope(self, task, model):
        """Recheck task ownership and the active profile before each model call."""
        from .adapters import model_task_fields
        from .chat_evidence import Unavailable
        from .review_scope import require_permission
        self.check()
        try:
            current = self.store.verify_task_ownership(self.ids["projectId"],self.ids["taskId"])
            keys = (*ROUND, "reviewMode", "status", "sourceSha256", "materials", "includeHidden",
                    "format", "fullReview", "snapshotPath", "sizeBytes",
                    "scopeGrant", "modelBinding", "modelConfigId", "thinkingMode", "modelCallLimit")
            if not current or any(current.get(k) != task.get(k) for k in keys):
                raise Unavailable(_STALE)
            if current.get("reviewMode")=="ai-only":
                require_permission({**current, "modelConfigId":model["modelConfigId"]})
            model_task_fields(model["modelConfigId"], require_verified=True, inherit=model)
        except (ValueError, ApiError, OSError, TypeError, KeyError):
            raise Unavailable("查证材料或模型授权已变化。请重新核对本轮材料和模型后重试。") from None
        self.check()

    def _write(self):
        _require(self.path.resolve() == self.path and self.path.is_file() and self.path.lstat().st_nlink == 1)
        atomic_write_json(self.path, self.data)
        self.last_flush = time.monotonic()

    def _event(self, kind, **meta):
        self.turn["sequence"] += 1
        self.events.append({"type": kind, "sequence": self.turn["sequence"], **meta})
        if len(self.events) > 256:
            del self.events[:128]
        self.condition.notify_all()
        if kind != "delta" or time.monotonic() - self.last_flush > 0.2:
            self._write()

    def poll(self, action, body):
        after = body.get("after", 0)
        if action == "stop":
            self.cancel.set()
            self.condition.notify_all()
        if after >= self.turn["sequence"] or action == "stop":
            self.condition.wait_for(lambda: self.turn["status"] != "running" or
                                    action != "stop" and self.turn["sequence"] > after, timeout=0.8)
        return {**self.ids, "turn": _public(self.turn),
                "events": [e for e in self.events if e["sequence"] > after]}

    def sent(self):
        # The socket has accepted a body. A concurrent Stop still counts it.
        with _GATE:
            self.turn["calls"] += 1
            self._event("sent", count=self.turn["calls"])
            self.check()

    def usage(self, usage):
        if isinstance(usage, dict):
            with _GATE:
                totals = self.turn["usage"]
                if usage:
                    self.turn["usageReports"] += 1
                for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                    value = usage.get(key)
                    if type(value) is int and 0 <= value < 2**53:
                        totals[key] = totals.get(key, 0) + value

    def action(self, text):
        with _GATE:
            self.check()
            self.turn["actions"].append({"at": utc_now_iso(), "text": text})
            self._event("action", text=text)

    def calculation(self, result, sources):
        """Store verified inputs and a reproducible formula before the next call."""
        from .chat_agent import citations
        with _GATE:
            self.check()
            calculations=self.turn.setdefault("calculations",[])
            calculations.append(deepcopy(result))
            self.turn["citations"]=citations(self.turn["answer"],sources,calculations)
            self._event("calculation",count=len(calculations))

    def delta(self, fragment, sources):
        from .chat_agent import citations
        from .chat_evidence import Unavailable
        with _GATE:
            self.check()
            if len(self.turn["answer"]) + len(fragment) > 60000:
                raise Unavailable("回答超出本次可显示长度，已保存收到的内容。请缩小问题范围后重试。")
            self.turn["answer"] += fragment
            self._event("delta", text=fragment)
            if "]" in fragment:
                refs = citations(self.turn["answer"], sources, self.turn.get("calculations",()))
                if refs != self.turn["citations"]:
                    self.turn["citations"] = refs
                    self._event("citation", ids=[s["citationId"] for s in refs])

    def run(self, task, finding, previous, model, budget):
        from . import chat_agent
        from .adapters import ModelRequestError
        from .chat_evidence import Unavailable
        from .review_diagnostics import diagnostic
        status, reason = "failed", "本次查证未完成。请检查本轮材料和模型设置后重试。"
        try:
            with diag.context(taskRef=diag.ref(self.ids["taskId"])):
                chat_agent.run(self, self.store, task, finding, previous, model, budget)
            status, reason = "completed", ""
        except _Stopped:
            pass
        except Unavailable as exc:
            reason = str(exc)
        except ModelRequestError as exc:
            info = diagnostic(str(exc))
            reason = info["title"] + info["advice"].replace("本批未取得有效的 AI 复核结果。", "")
            if "思考" in str(exc):
                reason = "原轮思考参数未获模型服务接受，请核对模型和思考设置后重试。"
        except (TimeoutError, ConnectionError):
            reason = "模型连接超时或中断。已保留收到的内容，请恢复连接后重试。"
        except Exception:
            # Never place exception text, secrets or a provider reply in history.
            pass
        finally:
            with _GATE:
                if self.stopped():
                    status, reason = "stopped", "已停止生成，已收到的内容保留在本条对话。"
                self.turn.update(status=status, reason=reason, endedAt=utc_now_iso())
                try:
                    self._event(_terminal(self.turn)["type"])
                except (OSError, ApiError):
                    self.turn.update(status="failed", reason="对话保存失败，请检查本机存储后重新打开。")
                finally:
                    self.lock.close()
                    _ACTIVE.pop(self.key, None)
                    self.condition.notify_all()
