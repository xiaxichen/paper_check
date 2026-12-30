"""Expert referrals live alongside, but never in, an issued list.

A single task owns a sealed set of locally anchored excerpts. Only per-item
decisions and an optimistic revision can change after issue. Model responses
and user-supplied file paths are never accepted by these endpoints.
"""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re
from typing import Any

from .local_files import check_id
from .models import ApiError, ErrorCode
from .results import load_result, saved_list_ready
from .store import RESULTS_DIR, atomic_write_json, read_json

IDS = ("projectId", "taskId", "documentVersion", "resultId")
FIELDS = {"list": set(IDS), "decide": {*IDS, "revision", "candidateId", "decision"},
          "download": {*IDS, "revision", "format", "filter"}}
DECISIONS = {"pending": "待核实", "accepted": "已采纳", "ignored": "已忽略", "falsePositive": "误判"}
_ID = re.compile(r"candidate-[1-9]\d*-[1-9]\d*")
_STALE = "本轮待核记录已更新，请重新打开核对。"
_UNAVAILABLE = "本轮待核意见暂时无法核对，请重开原任务。正式清单仍可单独查看。"


def _require(value, message=_UNAVAILABLE):
    if not value:
        raise ApiError(ErrorCode.REQUEST_CONFLICT, message, 409)


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def filename(task_id):
    return ".review-" + check_id(task_id, "taskId") + ".json"


def _path(store, project, tid):
    parent = store.project_root(project) / RESULTS_DIR
    path = parent / filename(tid)
    _require(path.resolve() == path and path.is_relative_to(store.root) and not path.is_symlink())
    if path.exists():
        _require(path.is_file() and path.lstat().st_nlink == 1)
    return path


def _anchor(pipeline, row, *, full=False):
    """Attach exactly the same location IDs as formal evidence, or withhold the row."""
    from .ai.semantic import validate_referral
    from .locator import validate_anchors
    if not validate_referral(row, full=full):
        return False
    for source in (row["source"], *row["related"]):
        # Repeat the quote check against this local index on journal replay.
        # A PDF paragraph can span several lines, whereas a cell is exact.
        uid, excerpt = source["unitId"], source["excerpt"]
        loc = pipeline.query.index.get_unit(uid)
        text = getattr(pipeline.prose.get(uid), "text", "")
        if not loc or (excerpt not in loc.excerpt and
                       (source["locator"] in ("table_cell", "material") or excerpt not in text)):
            return False
        pipeline._attach_location(source)
        if not source.get("locationId") or not source.get("excerpt") or not source.get("positionText"):
            return False
    return not validate_anchors([row], pipeline.query)[0]["problems"]


def _exclude(stats, rows, code, pending_refs):
    from .ai.semantic_triage import EXCLUSIONS, exclusion_detail
    if not rows:
        return
    stats["rejected"] += len(rows)
    stats["exclusions"].append({"code":code, "reason":EXCLUSIONS[code], "count":len(rows)})
    if "details" in stats:
        for row in rows:
            row = row if isinstance(row, dict) else {}
            key = row.get("id")
            match = (re.fullmatch(r"candidate-([1-9][0-9]{0,18})-([1-9][0-9]{0,18})", key)
                     if isinstance(key, str) else None)
            batch, index = map(int, match.groups()) if match else (0, 0)
            refs = pending_refs.get(key, []) if match else []
            stats["details"].append(exclusion_detail(batch, index, row.get("category"), code, refs))


def _bound_receipt(store, task):
    """Only a verified AI-only journal can prove which positions a repair reused."""
    from .ai.chapters import fingerprint
    from .review_scope import _grant

    project = check_id(task["projectId"], "projectId")
    version = check_id(task["documentVersion"], "documentVersion")
    path = store.cache_dir(project) / version / "full-receipts.json"
    _require(path.resolve() == path and path.is_relative_to(store.root)
             and path.is_file() and path.lstat().st_nlink == 1)
    record = read_json(path)
    _require(task.get("reviewMode") == "ai-only" and task.get("fullReview") is True
             and record["owner"] == task["taskId"]
             and record["grant"] == task["scopeGrant"] == _grant(task, task["includeHidden"])
             and record["digest"] == fingerprint(record["state"]))
    return record


def _prior_rows(journal):
    return {row["id"]: row for reply in journal["replies"]
            for row in reply["candidateReview"].get("pending", [])}


def _rebind_material(row, anchors):
    """Material locator IDs include the document version. Resolve by the exact sealed cell key."""
    bound = deepcopy(row)
    for source in [bound["source"], *bound["related"]]:
        if source.get("locator") != "material":
            continue
        uid = source["unitId"]
        _require(uid in anchors and source.get("locationId", uid) == uid)
        source["unitId"] = anchors[uid]
        if "locationId" in source:
            source["locationId"] = anchors[uid]
    return bound


def _inherited_decisions(store, task, rows):
    """Snapshot expert decisions only for identical referrals in a verified repair prefix."""
    if not task.get("repairOf") or task.get("reviewMode") != "ai-only":
        return {}, {}
    pid = task["projectId"]
    tid = check_id(task["repairOf"], "taskId")
    owner = store.verify_task_ownership(pid, tid)
    _require(owner and owner["status"] == "partial" and tid != task["taskId"]
             and task.get("retryOf") == {"taskId": tid, "documentVersion": owner["documentVersion"]}
             and owner["documentVersion"] != task["documentVersion"])
    parent, _, _, previous = _open(store, {k: owner[k] for k in IDS})
    if not previous["decisions"]:
        return {}, {}
    _require(all(task.get(k) == parent.get(k) for k in (
        "projectId", "sourceSha256", "format", "materials", "modelBinding", "thinkingMode",
        "termRevision", "pdfVision", "includeHidden")))
    prior, child = _bound_receipt(store, parent), _bound_receipt(store, task)
    before, after = prior["state"], child["state"]
    _require(prior["input"] == child["input"] and after["reused"] == len(before["history"])
             and after["history"][:after["reused"]] == before["history"]
             and set(before["anchors"]) == set(after["anchors"]))
    mapping = {old: after["anchors"][key] for key, old in before["anchors"].items()}
    old_by_id = {r["id"]: r for r in previous["items"]}
    first, second = _prior_rows(before), _prior_rows(after)
    inherited = {}
    for row in rows:
        key = row["id"]
        if key not in previous["decisions"] or key not in first or key not in second:
            continue
        # The raw model question and its fully rendered physical citations must
        # both be identical. Matching a candidate ID or a filename is insufficient.
        if (_rebind_material(first[key], mapping) == second[key]
                and _rebind_material(old_by_id[key], mapping) == row):
            inherited[key] = previous["decisions"][key]
    source = {**{k: parent[k] for k in IDS}, "revision": previous["revision"],
              "candidateIds": list(inherited)}
    return inherited, source if inherited else {}


def capture(store, task, pipeline, meta):
    """Remove referral details before coverage is journaled or exposed to history."""
    stats = meta.get("candidateReview")
    if not isinstance(stats, dict):
        return
    full = task.get("fullReview") is True
    pending_refs = stats.pop("pendingRefs", {})
    if full:
        stats.setdefault("details", [])
    candidates = stats.pop("pending", [])
    stats["pending"] = 0
    if not candidates:
        return
    rows, unanchored = [], []
    seen = set()
    try:
        for row in candidates:
            try:
                if row.get("id") not in seen and _anchor(pipeline, row, full=full):
                    rows.append(row)
                    seen.add(row["id"])
                    continue
            except (AttributeError, ValueError, TypeError, IndexError, KeyError):
                pass
            unanchored.append(row)
        _exclude(stats, unanchored, "anchor", pending_refs)
        if rows:
            path = _path(store, task["projectId"], task["taskId"])
            path.parent.mkdir(mode=0o700, exist_ok=True)
            value = {key: task[key] for key in IDS[:3]}
            try:
                decisions, origin = _inherited_decisions(store, task, rows)
            except (ApiError, OSError, AttributeError, TypeError, KeyError, ValueError, RecursionError):
                # Retain the new referrals even if the separate decision record is unavailable.
                decisions, origin = {}, {}
                stats["inheritanceNote"] = "原轮人工决定未能核实，当前待核项请重新确认。"
            value.update(items=rows, revision=0, decisions=decisions)
            if decisions:
                value["inheritedFrom"] = origin
                stats["inheritedDecisions"] = len(decisions)
            fingerprint = _digest(rows)
            atomic_write_json(path, value)
            task["triageDigest"] = fingerprint
            stats["pending"] = len(rows)
    except (ApiError, OSError, RuntimeError, ValueError):
        # A full disk or invalid storage path must never promote unchecked rows
        # or insert a raw model response into the formal list.
        _exclude(stats, rows, "storage", pending_refs)
    if "details" in stats:
        stats["details"].sort(key=lambda item: (item["batch"], item["index"]))


def _open(store, identity):
    pid, tid, version, rid = (check_id(identity.get(k), k) for k in IDS)
    task = store.verify_task_ownership(pid, tid)
    if not task or any(task.get(k) != identity[k] for k in IDS) or task.get("status") not in ("partial","completed"):
        raise ApiError(ErrorCode.NOT_FOUND, "请从原项目打开对应的审查记录。", 404)
    result = load_result(store, pid, rid)
    _require(saved_list_ready(result, task))
    stats = result["coverage"].get("modelReview", {}).get("candidateReview", {})
    path = _path(store, pid, tid)
    if not stats.get("pending"):
        return task, stats, path, {"items": [], "decisions": {}, "revision": 0}
    try:
        val = read_json(path)
        _require(all(val[k] == identity[k] for k in IDS[:3]) and val.get("resultId",rid) == rid)
        rows = val["items"]
        _require(isinstance(rows, list) and len(rows) == stats["pending"]
                 and _digest(rows) == task.get("triageDigest"))
        keys = {row["id"] for row in rows}
        _require(len(keys) == len(rows) and isinstance(val["decisions"],dict)
                 and type(val["revision"]) is int and val["revision"] >= 0
                 and all(k in keys and v in DECISIONS for k,v in val["decisions"].items()))
    except (KeyError, AttributeError, TypeError, ValueError, OSError, RecursionError):
        raise ApiError(ErrorCode.IO_ERROR, _UNAVAILABLE, 409) from None
    return task, stats, path, val


def _list(identity, stats, state):
    return {**identity, "revision": state["revision"], "exclusions":stats.get("exclusions", []),
            "items":[{**row, "decision":state["decisions"].get(row["id"],"pending")}
                     for row in state["items"]]}


def handle(store, action: str, body: dict[str,Any]):
    if action not in FIELDS or not isinstance(body,dict) or set(body) != FIELDS[action]:
        raise ApiError(ErrorCode.INVALID_REQUEST, "请核对待核意见和操作。")
    identity = {k:body[k] for k in IDS}
    from .context_view import project_contexts
    if action == "list":
        task, stats, _, state = _open(store,identity)
        view = _list(identity, stats, state)
        view["contexts"] = project_contexts(store, task, view["items"])
        return view
    # Use the same interprocess lock as the recycle bin, including whole-project
    # purges. No rendering or net requests are made under the lock.
    with store.registry_change():
        task, stats, path, state = _open(store,identity)
        _require(type(body["revision"]) is int and body["revision"] == state["revision"], _STALE)
        if action == "decide":
            cid, decision = body["candidateId"],body["decision"]
            if (not isinstance(decision,str) or decision not in DECISIONS or not isinstance(cid,str)
                    or not any(item["id"]==cid for item in state["items"])):
                raise ApiError(ErrorCode.INVALID_REQUEST, "请选择本轮待核意见及有效的判断。")
            if state["decisions"].get(cid,"pending") != decision:
                if decision == "pending":
                    state["decisions"].pop(cid, None)
                else:
                    state["decisions"][cid] = decision
                state["revision"] += 1
                state["resultId"] = identity["resultId"]
                atomic_write_json(path, state)
            view = _list(identity, stats, state)
        else:
            fmt, group = body["format"], body["filter"]
            if fmt not in ("xlsx","docx") or not isinstance(group,str) or group not in ("all",*DECISIONS):
                raise ApiError(ErrorCode.INVALID_REQUEST, "请选择核验范围与文件格式。")
            rows = [row for row in _list(identity,stats,state)["items"]
                    if group == "all" or row["decision"] == group]
            if not rows:
                raise ApiError(ErrorCode.INVALID_REQUEST, "当前筛选下没有可导出的待核意见。")
    if action == "decide":
        view["contexts"] = project_contexts(store, task, view["items"])
        return view
    from .triage_export import render
    return render(fmt, task, rows, group, state["revision"],
                  contexts=project_contexts(store, task, rows)), len(rows)


def evidence_row(store, identity, candidate_id):
    if not isinstance(candidate_id,str) or not _ID.fullmatch(candidate_id):
        return None
    _, _, _, state = _open(store,identity)
    return next((item for item in state["items"] if item["id"]==candidate_id),None)
