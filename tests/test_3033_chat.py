"""Synthetic round, real index, actual chat service. No API keys or model network."""
from __future__ import annotations

from collections import deque
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from threading import Event, RLock
import sys
import time

import pytest

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent / "papercheck"), str(HERE)]
from material_cases import word, workbook
from server import adapters
from server.chat_evidence import Evidence
from server.docxparse import DocxParseEngine
from server.locator import build_locator_from_docx, build_locator_from_pdf, save_locator_index
from server.material_batches import _digest, _reference_name
from server.models import ApiError
from server.results import finalize_results
from server.review_chat import ChatService, IDS
from server.review_scope import bind_limited
from server.snapshot import SnapshotService
from server.store import Store, atomic_write_json, read_json

PROFILE = "session-" + "7" * 32


def install_profile():
    profile = adapters._Profile("https://api.deepseek.com/v1/chat/completions", "deepseek-flash", "",
                                True, verified=True, thinking=False)
    adapters._activate_profile(PROFILE, profile)
    return profile


def synthetic(root, pid="alpha", name="revision", *, pdf=False, sheet=True, legacy=False, used=1,
              old_raw=False, attachment="佐证.xlsx", manuscript=None):
    """Persist an issued AI decision over real synthetic Office/PDF snapshots."""
    store = Store(root / "data")
    service = SnapshotService(store)
    if not store.resolve_project_dir(pid):
        service.create_project(pid)
    source = root / ("合成稿.pdf" if pdf else "合成稿.docx")
    if manuscript is not None:
        source.write_bytes(manuscript)
    elif pdf:
        import pymupdf
        with pymupdf.open() as book:
            for line in ("正文表目录：", "缩略语与下一页的内容"):
                page = book.new_page()
                page.insert_text((42, 65), line, fontname="china-s", fontsize=14)
            source.write_bytes(book.tobytes())
    else:
        source.write_bytes(word("合成稿", ["正文表目录：", "缩略语", "合成标识为 " + pid + "-" + name],
                                [["指标", "例数"], ["总计", "21"]]))
    task, _ = service.create_review(pid, name, str(source), PROFILE)
    tid, version, rid = task["taskId"], task["documentVersion"], "result-" + name
    if sheet:
        book = sheet if isinstance(sheet,bytes) else workbook([["组别", "人数"], ["全组", 19]])
        path = store.snapshots_dir(pid) / ("files-" + name)
        path.mkdir()
        files = [{"path": source.name, "size": task["sizeBytes"], "sha256": task["sourceSha256"]},
                 {"path": attachment, "size": len(book), "sha256": sha256(book).hexdigest()}]
        (path / _reference_name(files[1])).write_bytes(book)
        (path / "unselected.xlsx").write_bytes(workbook([["绝密样本"]]))
        task.update(materials={"main": source.name, "groupId": path.name, "files": files,
                               "fingerprint": _digest(files)})
    bind_limited(task)
    if legacy:
        for key in ("reviewMode", "modelBinding", "thinkingMode", "fullReview", "scopeGrant", "modelIdentity"):
            task.pop(key, None)
        task["modelConfigId"] = "rules-only"
    if pdf:
        from server.pdfparse import PDFParseEngine
        index = build_locator_from_pdf(PDFParseEngine(store).parse_document(task["snapshotPath"], pid, version, tid))
    elif old_raw:
        index = build_locator_from_docx(DocxParseEngine(store).parse_document(
            task["snapshotPath"], pid, version, tid, full_review=False))
    else:
        index = build_locator_from_docx(DocxParseEngine(store).parse_document(
            task["snapshotPath"], pid, version, tid, full_review=True))
    save_locator_index(store, pid, index)
    task.update(status="completed", coverage={"modelReview": {"calls": used, "status": "completed"}})
    store.replace_task(pid, task)
    findings = []
    for n, phrase in enumerate(("正文表目录", "缩略语"), 1):
        unit = next(u for u in index.units if phrase in u.excerpt)
        source = {"positionText": f"第 {n} 页" if pdf else f"第 {n + 1} 段", "excerpt": unit.excerpt,
                  "locationId": unit.locationId, "locator": unit.kind}
        findings.append({"reason": "本处以冒号结尾，请核实句子是否完整。" if n == 1 else "请核实本页标题。",
            "direction": "semantic", "directions": ["semantic"], "category": "疑似残句",
            "severity": "Warning", "minTier": "standard", "source": source, "related": []})
    finalize_results(store, pid, version, tid, rid, findings)
    task = store.verify_task_ownership(pid, tid)
    service.record_doc_history(task)
    return store, {**{k: task[k] for k in IDS[:-1]}, "findingId": "01"}


class FakeModel:
    def __init__(self, *replies):
        self.calls = []
        self.replies = deque(replies)

    def post(self, profile, request, timeout, *, stream, **kwargs):
        assert not profile.key
        self.calls.append(request)
        adapters._FULL_REQUEST.get()[2]()
        response = self.replies.popleft()
        if callable(response):
            return response(*stream)
        if isinstance(response, Exception):
            raise response
        for i in range(0, len(response), 3):
            stream[0](response[i:i+3])
        return {"content": response, "usage": {"prompt_tokens": 10, "completion_tokens": 6, "total_tokens": 16}}


@pytest.fixture(autouse=True)
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(adapters, "_profiles", {})
    install_profile()
    fake = FakeModel()
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", staticmethod(fake.post))
    return fake


def history(chat, ids, model=PROFILE):
    return chat.handle("list", {**ids, "modelConfigId": model})


def ask(chat, ids, request, question="为什么报残句？", *, retry="", confirm=False):
    plan = history(chat, ids)["plan"]
    assert plan["ready"], plan
    return {**ids, "question": "" if retry else question, "modelConfigId": PROFILE,
            "grant": plan["grant"], "requestId": request, "retryOf": retry, "confirmed": confirm}


def complete(chat, body):
    result = chat.handle("send", body)["turn"]
    deadline = time.monotonic() + 5
    while result["status"] == "running":
        assert time.monotonic() < deadline
        result = chat.handle("events", {**{k:body[k] for k in IDS}, "requestId": body["requestId"],
                                        "after": result["sequence"]})["turn"]
    return result


def test_real_dialogue_and_evidence(tmp_path, local):
    store, ids = synthetic(tmp_path)
    chat = ChatService(store, RLock())
    originals = {p: p.read_bytes() for p in store.root.rglob("*") if p.is_file()}
    assert not history(chat, ids)["turns"] and not local.calls
    original = chat.handle("source", {**ids, "requestId": "", "citationId": 1})
    assert original["source"]["found"], original
    assert original["source"]["excerpt"] == "正文表目录：" and not local.calls
    # Both numerical inputs must already have been read in this turn.
    local.replies.extend(["所引文字是一处标题 [1]。", '@tool {"op":"read","file":1,"position":"入组统计!B2"}',
                          '@tool {"op":"search","file":0,"query":"21"}',
                          '@tool {"op":"calculate","operation":"subtract","numbers":[21,19]}',
                          "附件记录 19 例 [2]，两处差 2 例。"])
    current = adapters._resolve(PROFILE)
    adapters._activate_profile(PROFILE, replace(current, thinking=True))
    first = ask(chat, ids, "ask-one")
    result = complete(chat, first)
    assert result["status"] == "completed", result
    assert result["calls"] == 1 and result["citations"][0]["citationId"] == 1
    assert complete(chat, first) == result and len(local.calls) == 1
    chat = ChatService(Store(store.root), RLock())
    second = complete(chat, ask(chat, ids, "ask-two", "再对照附件，差几人？"))
    assert second["status"] == "completed" and second["calls"] == 4, second
    assert second["usage"]["total_tokens"] == 64
    assert second["calculations"][0]["result"]=="2"
    assert [r["citationId"] for r in second["citations"]]==[2,3]
    assert "已计算相减" in second["actions"][-1]["text"]
    assert all(c["thinking"]["type"] == "disabled" and c["stream"] for c in local.calls)
    packet = json.loads(local.calls[1]["messages"][1]["content"])
    assert packet["history"][0]["answer"] == result["answer"]
    assert "绝密样本" not in str(local.calls) and "unselected" not in str(local.calls)
    assert "snapshotPath" not in str(local.calls) and str(tmp_path) not in str(local.calls)
    target = chat.handle("source", {**ids, "requestId": "ask-two", "citationId": 2})["source"]
    assert (target["fileName"], target["position"], target["excerpt"]) == ("佐证.xlsx", "入组统计!B2", "19")
    assert any(c["focused"] for r in target["context"] for c in r["cells"])
    assert len(local.calls) == 5
    assert all(p.read_bytes() == val for p, val in originals.items())
    assert history(chat, ids)["plan"]["chatCalls"] == 5
    assert not history(chat, dict(ids, findingId="02"))["turns"]


def test_pdf_real_page(tmp_path, local):
    store, ids = synthetic(tmp_path, pdf=True, sheet=False)
    chat = ChatService(store, RLock())
    local.replies.extend(['@tool {"op":"read","file":0,"page":2}', "第二页 [2]。"])
    turn = complete(chat, ask(chat, ids, "pdf", "再看下一页"))
    assert turn["status"] == "completed", turn
    view = chat.handle("source", {**ids, "requestId": "pdf", "citationId": 2})["source"]
    assert "缩略语" in view["excerpt"] and view["image"].startswith("iVBOR")


def test_projects_versions_and_authentication(tmp_path, local):
    store, ids = synthetic(tmp_path)
    _, beta = synthetic(tmp_path, pid="beta")
    _, other = synthetic(tmp_path, name="revision-b")
    chat = ChatService(store, RLock())
    local.replies.extend(["第一轮 [1]。", "第二轮 [1]。"])
    sent = ask(chat, ids, "request", "甲项目问题")
    assert complete(chat, sent)["status"] == "completed"
    for foreign in (beta, other, dict(ids, findingId="02")):
        assert not history(chat, foreign)["turns"]
        with pytest.raises(ApiError):
            chat.handle("source", {**foreign, "requestId": "request", "citationId": 1})
    for k in ("projectId", "documentVersion", "resultId", "taskId", "findingId"):
        with pytest.raises(ApiError):
            history(chat, {**ids, k: "other"})
    for variant in (dict(sent, question="不同问题"), dict(sent, projectId="beta"),
                    dict(sent, modelConfigId="server-env"), dict(sent, folder="/private"),
                    dict(sent, requestId="../x"), dict(sent, grant="previous", requestId="other")):
        with pytest.raises(ApiError):
            chat.handle("send", variant)
    assert len(local.calls) == 1
    assert complete(chat, ask(chat, beta, "repeat", "乙项目问题"))["status"] == "completed"
    packet = json.loads(local.calls[1]["messages"][1]["content"])
    assert packet["history"] == [] and "甲项目问题" not in str(packet)
    assert history(chat, ids)["turns"][0]["answer"] == "第一轮 [1]。"


def test_stop_duplicate_concurrent_and_retry(tmp_path, local):
    from concurrent.futures import ThreadPoolExecutor
    from server.review_chat import busy_for
    store, ids = synthetic(tmp_path)
    chat = ChatService(store, RLock())
    part = Event()
    def slow(delta, stopped):
        delta("已收到一段 [1]")
        part.set()
        deadline = time.monotonic() + 4
        while not stopped() and time.monotonic() < deadline:
            time.sleep(.01)
        assert stopped()
        delta("已停止后迟到的片段")
        raise adapters.ModelRequestError("已停止生成。")
    local.replies.extend([slow,"已恢复 [1]。"])
    body = ask(chat, ids, "slow")
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: chat.handle("send", body), range(4)))
    assert all(r["turn"]["requestId"] == "slow" for r in results)
    assert part.wait(2) and chat.busy() and busy_for(store, "alpha", [ids])
    frame = chat.handle("events", {**ids, "requestId":"slow", "after":0})
    assert {"start", "action", "sent", "delta", "citation"} <= {e["type"] for e in frame["events"]}
    assert frame["turn"]["answer"] == "已收到一段 [1]"
    with pytest.raises(ApiError):
        chat.handle("stop", {**ids, "findingId":"02","requestId":"slow"})
    with pytest.raises(ApiError):
        chat.handle("send", ask(chat, ids, "different"))
    end = chat.handle("stop", {**ids, "requestId":"slow"})["turn"]
    assert end["status"] == "stopped" and end["calls"] == 1 and end["answer"] == "已收到一段 [1]"
    assert not chat.busy() and not busy_for(store, "alpha", [ids])
    retry = ask(chat, ids, "retry", retry="slow")
    assert complete(chat, retry)["answer"] == "已恢复 [1]。"
    assert complete(chat, retry)["calls"] == 1 and len(local.calls) == 2
    assert json.loads(local.calls[0]["messages"][-1]["content"]) == json.loads(local.calls[1]["messages"][-1]["content"])
    assert [t["status"] for t in history(chat, ids)["turns"]] == ["stopped","completed"]


def test_archive_review_project_restore_and_selective_purge(tmp_path, local):
    from server.activity import ReviewActivity
    from server.material_batches import MaterialBatches, ReportQueue
    from server.trash import TrashService
    from server.orchestrator import Orchestrator
    store, ids = synthetic(tmp_path)
    _, keep = synthetic(tmp_path, name="retained")
    _, beta = synthetic(tmp_path, pid="beta")
    service = SnapshotService(store)
    activity = ReviewActivity(store)
    batches = MaterialBatches(service)
    queue = ReportQueue(service, activity, Orchestrator(store), RLock())
    trash = TrashService(service, batches, activity, queue)
    chat = ChatService(store, activity.lock)
    local.replies.extend(["原讨论 [1]。", "另一稿 [1]。", "恢复后继续 [1]。"])
    complete(chat, ask(chat, ids, "initial"))
    complete(chat, ask(chat, keep, "keep"))
    move = dict(projectId="alpha", kind="review",
                reviews=[{k:ids[k] for k in ("taskId", "documentVersion")}])
    def hide(body):
        row = trash.apply("move", body)["items"][0]
        with pytest.raises(ApiError):
            history(chat, ids)
        with pytest.raises(ApiError):
            chat.handle("source", {**ids, "requestId":"initial", "citationId":1})
        assert history(chat, beta)["turns"] == []
        return {"projectId":"" if body["kind"] == "project" else "alpha","ids":[row["id"]]}
    try:
        hidden = hide(move)
        assert len(history(chat, keep)["turns"]) == 1
        trash.apply("restore", hidden)
        assert history(chat, ids)["turns"][0]["answer"] == "原讨论 [1]。"
        hidden = hide({"kind":"project","projectId":"alpha","createdAt":store.load_registry()["alpha"]["createdAt"]})
        trash.apply("restore", hidden)
        assert complete(chat, ask(chat, ids, "continued"))["status"] == "completed"
        packet = json.loads(local.calls[-1]["messages"][-1]["content"])
        assert packet["history"][0]["answer"] == "原讨论 [1]。"
        hidden = hide(move)
        trash.apply("purge", dict(hidden, confirm=True))
        with pytest.raises(ApiError):
            history(chat, ids)
        assert len(history(chat, keep)["turns"]) == 1
        assert not list(store.results_dir("alpha").glob(".chat-" + ids["taskId"] + ".*"))
    finally:
        batches.close()


def test_failure_recovery_and_budget(tmp_path, local):
    store, ids = synthetic(tmp_path, used=22)
    chat = ChatService(store, RLock())
    def disconnected(delta, stopped):
        delta("这是部分内容")
        raise adapters.ModelRequestError("模型服务返回 HTTP 429。PRIVATE_RESPONSE")
    local.replies.extend([disconnected, "收到重试"])
    incomplete = complete(chat, ask(chat, ids, "failed"))
    assert incomplete["status"] == "failed" and incomplete["answer"] == "这是部分内容"
    assert "429" in incomplete["reason"] and "PRIVATE_RESPONSE" not in str(incomplete)
    assert history(chat, ids)["plan"]["remaining"] == 1
    repeated = complete(chat, ask(chat, ids, "retry", retry="failed"))
    assert repeated["status"] == "completed"
    exhausted = complete(chat, ask(chat, ids, "none", "额度用完时保留此问"))
    assert exhausted["status"] == "failed" and exhausted["calls"] == 0 and "上限" in exhausted["reason"]
    assert len(local.calls) == 2 and history(chat, ids)["plan"]["remaining"] == 0
    path = store.results_dir("alpha") / (".chat-" + ids["taskId"] + ".json")
    saved = read_json(path)
    saved["threads"]["01"]["turns"][-1].update(status="running",answer="应用中断前已收到")
    atomic_write_json(path,saved)
    reset = ChatService(Store(store.root),RLock())
    tail = history(reset, ids)["turns"][-1]
    assert tail["status"] == "failed" and "中断" in tail["reason"] and tail["answer"] == "应用中断前已收到"
    assert len(local.calls) == 2


def test_legacy_explicit_consent_and_current_model_change(tmp_path, local):
    store, legacy = synthetic(tmp_path, name="legacy", legacy=True)
    _, current = synthetic(tmp_path)
    chat = ChatService(store, RLock())
    assert history(chat, legacy, "")["plan"]["ready"] is False
    assert history(chat, legacy)["plan"]["confirm"] is True
    assert history(chat, current)["plan"]["confirm"] is False
    local.replies.extend(["已收到 [1]。"])
    with pytest.raises(ApiError):
        chat.handle("send", ask(chat, legacy, "declined"))
    assert not local.calls
    assert complete(chat, ask(chat, legacy, "consent", confirm=True))["status"] == "completed"
    stale = ask(chat, current, "pending")
    active = adapters._resolve(PROFILE)
    adapters._activate_profile(PROFILE,replace(active,model="changed"))
    with pytest.raises(ApiError):
        chat.handle("send", stale)
    assert not history(chat, current)["plan"]["ready"] and len(local.calls) == 1
    assert history(chat, legacy)["turns"][0]["answer"] == "已收到 [1]。"


def test_exact_citation_missing_material_and_wrong_anchor(tmp_path, local):
    store, ids = synthetic(tmp_path)
    task = store.verify_task_ownership("alpha",ids["taskId"])
    evidence = Evidence(store,task)
    rows, label = evidence.tool({"op":"search", "query":"缩略语", "file":0})
    assert rows["sources"][0]["excerpt"] == "缩略语" and "已检索" in label
    assert "gap" in evidence.tool({"op":"read", "file":2})[0]
    assert "gap" in evidence.tool({"op":"read", "path":"../", "file":1})[0]
    assert "gap" in evidence.tool({"op":"calculate","operation":"divide","numbers":[1,0]})[0]
    assert "gap" in evidence.tool({"op":"other","command":"nothing"})[0]
    actual = evidence.tool({"op":"near","citationId":1})[0]["sources"]
    assert any("正文表目录" in row["excerpt"] for row in actual)
    meta = task["materials"]
    (store.snapshots_dir("alpha") / meta["groupId"] / _reference_name(meta["files"][1])).unlink()
    local.replies.extend(['@tool {"op":"read","file":1}',"现有资料缺少附件 [999]。"])
    chat = ChatService(store,RLock())
    result = complete(chat, ask(chat, ids, "no-sheet"))
    assert "快照缺失" in result["actions"][-1]["text"]
    assert "快照缺失" in str(json.loads(local.calls[-1]["messages"][-1]["content"]))
    assert result["citations"][0]["reason"]
    with pytest.raises(ApiError):
        chat.handle("source", {**ids, "requestId":"no-sheet", "citationId":999})
    cache = store.cache_dir("alpha") / ids["documentVersion"] / "locator-index.json"
    raw = read_json(cache)
    raw["taskId"] = "other"
    atomic_write_json(cache,raw)
    assert not chat.handle("source",{**ids,"requestId":"","citationId":1})["source"]["found"]
    failed = complete(chat,ask(chat,ids,"corrupt"))
    assert failed["status"] == "failed" and not failed["calls"] and len(local.calls) == 2


def test_hidden_or_foreign_data_is_not_in_a_tool_response(tmp_path, local):
    from io import BytesIO
    from openpyxl import Workbook
    book=Workbook()
    sheet=book.active
    sheet.title="已选表"
    sheet.append(["标识","明细"])
    sheet.append(["显示行","本轮公开内容"])
    sheet.append(["隐藏行","绝密隐藏内容"])
    sheet.row_dimensions[3].hidden=True
    private=book.create_sheet("其他数据")
    private.sheet_state="hidden"
    private.append(["绝密隐藏工作表"])
    data=BytesIO()
    book.save(data)
    book.close()
    store,ids=synthetic(tmp_path,sheet=data.getvalue())
    chat=ChatService(store,RLock())
    local.replies.extend(['@tool {"op":"read","file":1}','@tool {"op":"read","file":2}',
                         '@tool {"op":"read","file":1,"path":"../其他文件.xlsx"}',"见本轮工作表 [3]。"])
    done=complete(chat,ask(chat,ids,"restricted"))
    assert done["status"]=="completed" and done["calls"]==4
    packet=json.loads(local.calls[-1]["messages"][-1]["content"])
    assert "本轮公开内容" in str(packet)
    assert "绝密隐藏" not in str(local.calls) and "绝密样本" not in str(local.calls)
    assert "gap" in packet["tools"][1]["result"] and "gap" in packet["tools"][2]["result"]
    assert not any("snapshotPath" in str(call) or str(tmp_path) in str(call) for call in local.calls)
    source=chat.handle("source",{**ids,"requestId":"restricted","citationId":3})["source"]
    assert "本轮公开内容" in str(source) and "绝密隐藏" not in str(source)


@pytest.mark.parametrize("damage",["index","task","profile","source"])
def test_recheck_authorization_between_actual_requests(tmp_path, local, damage):
    store,ids=synthetic(tmp_path)
    task=store.verify_task_ownership("alpha",ids["taskId"])
    chat=ChatService(store,RLock())
    def change(delta,stopped):
        if damage=="index":
            index=store.cache_dir("alpha") / ids["documentVersion"] / "locator-index.json"
            atomic_write_json(index,read_json(index))
        if damage=="task":
            with store.edit_tasks("alpha") as tasks:
                tasks[0]["scopeGrant"]="another"
        if damage=="profile":
            adapters._forget_profile(PROFILE)
        if damage=="source":
            original=Path(task["snapshotPath"])
            # Replace the private test copy, never the input document.
            replacement=tmp_path/"different.docx"
            replacement.write_bytes(word("另一稿",["不同项目的段落"]))
            replacement.replace(original)
        content='@tool {"op":"search","file":0,"query":"下一页"}'
        delta(content)
        return {"content":content}
    local.replies.extend([change,"违反范围的后续发送"])
    turn=complete(chat,ask(chat,ids,"changed"))
    assert turn["status"]=="failed" and "变化" in turn["reason"], turn
    assert len(local.calls)==turn["calls"]==1


def test_corrupt_anchor_does_not_supply_another_record(tmp_path,local):
    store,ids=synthetic(tmp_path)
    chat=ChatService(store,RLock())
    index=store.cache_dir("alpha")/ids["documentVersion"]/"locator-index.json"
    saved=read_json(index)
    unit=next(r for r in saved["units"] if r.get("paragraphNo")==2)
    unit["excerpt"]="另一个项目的内容"
    atomic_write_json(index,saved)
    source=chat.handle("source",{**ids,"requestId":"","citationId":1})["source"]
    assert not source["found"] and "另一个项目" not in str(source)
    outcome=complete(chat,ask(chat,ids,"tampered"))
    assert outcome["status"]=="failed" and not outcome["calls"] and not local.calls
    with store.edit_tasks("alpha") as tasks:
        tasks[0].pop("reviewMode")
    with pytest.raises(ApiError):
        history(chat,ids)


def test_usage_on_truncation_and_retry_context(tmp_path,local):
    store,ids=synthetic(tmp_path,used=19)
    chat=ChatService(store,RLock())
    old_summary=store.tasks_path("alpha").read_bytes()
    def truncated(delta,stopped):
        delta("答复未完")
        raise adapters.ModelRequestError("truncated",usage={"prompt_tokens":11,"completion_tokens":4,
                                                           "total_tokens":15,"private":"ignored"})
    local.replies.extend([truncated,"后续独立回答",truncated,"重试后的回答"])
    first=complete(chat,ask(chat,ids,"one","第一个问题"))
    assert first["status"]=="failed" and first["answer"]=="答复未完"
    assert first["usage"]=={"prompt_tokens":11,"completion_tokens":4,"total_tokens":15}
    assert first["usageReports"]==1 and "private" not in str(first)
    complete(chat,ask(chat,ids,"two","随后询问的内容"))
    complete(chat,ask(chat,ids,"retry-a",retry="one"))
    final=complete(chat,ask(chat,ids,"retry-b",retry="retry-a"))
    assert final["status"]=="completed"
    for i in (2,3):
        packet=json.loads(local.calls[i]["messages"][-1]["content"])
        assert packet["question"]=="第一个问题" and not packet["history"]
    assert store.tasks_path("alpha").read_bytes()==old_summary
    plan=history(chat,ids)["plan"]
    assert plan["reviewCalls"]==19 and plan["chatCalls"]==4 and plan["remaining"]==1
    other=dict(ids,findingId="02")
    assert history(chat,other)["plan"]["remaining"]==1
    local.replies.append('@tool {"op":"read","file":0}')
    last=complete(chat,ask(chat,other,"last"))
    assert last["status"]=="failed" and "上限" in last["reason"] and last["calls"]==1
    assert len(local.calls)==5 and history(chat,ids)["plan"]["remaining"]==0
    assert store.tasks_path("alpha").read_bytes()==old_summary


def test_active_chat_isolated_from_parallel_project_and_recycle(tmp_path,local):
    from server.activity import ReviewActivity
    from server.material_batches import MaterialBatches, ReportQueue
    from server.trash import TrashService
    from server.orchestrator import Orchestrator
    store,ids=synthetic(tmp_path)
    _,beta=synthetic(tmp_path,pid="beta")
    service=SnapshotService(store)
    activity=ReviewActivity(store)
    batches=MaterialBatches(service)
    queue=ReportQueue(service,activity,Orchestrator(store),RLock())
    trash=TrashService(service,batches,activity,queue)
    chat=ChatService(store,activity.lock)
    ready=Event()
    def held(delta,stopped):
        delta("甲项目片段")
        ready.set()
        deadline=time.monotonic()+5
        while time.monotonic()<deadline and not stopped():
            time.sleep(.01)
        assert stopped()
        raise adapters.ModelRequestError("已停止生成。")
    local.replies.extend([held,"乙项目回答"])
    body=ask(chat,ids,"same-request","甲项目的疑问")
    chat.handle("send",body)
    try:
        assert ready.wait(2)
        with pytest.raises(ApiError,match="查证"):
            trash.apply("move",dict(projectId="alpha",kind="review",
                reviews=[{k:ids[k] for k in ("taskId","documentVersion")}]))
        peer=complete(chat,ask(chat,beta,"same-request","乙项目的疑问"))
        assert peer["answer"]=="乙项目回答" and "甲项目" not in str(local.calls[-1])
        assert chat.busy()
    finally:
        snapshot=chat.handle("stop",{**ids,"requestId":"same-request"})["turn"]
        batches.close()
    assert snapshot["status"]=="stopped" and snapshot["answer"]=="甲项目片段"
    assert len(local.calls)==2 and not chat.busy()
    assert history(chat,ids)["plan"]["chatCalls"]==history(chat,beta)["plan"]["chatCalls"]==1


def test_candidate_discussion_survives_decision_and_does_not_reclassify(tmp_path, local, monkeypatch):
    import test_triage_workflow as workflow
    from server import triage
    client=workflow.Client(tmp_path)
    try:
        with monkeypatch.context() as isolated:
            isolated.setattr(adapters.LocalModelGateway,"complete",workflow.gateway)
            task=workflow.start(client,"trial",PROFILE)
        identity=workflow.identity(task)
        before=triage.handle(client.store,"list",identity)
        candidate,=before["items"]
        ids={**identity,"findingId":candidate["id"]}
        chat=ChatService(client.store,RLock())
        local.replies.extend(["证据需要进一步核对 [1]。","继续讨论 [1]。"])
        saved=client.store.results_dir(ids["projectId"])/(task["resultId"]+".json")
        issued=saved.read_bytes()
        first=complete(chat,ask(chat,ids,"candidate","请继续核实这项待核意见"))
        assert first["status"]=="completed" and saved.read_bytes()==issued
        assert triage.handle(client.store,"list",identity)==before
        viewer=chat.handle("source",{**ids,"requestId":"candidate","citationId":1})["source"]
        assert viewer["found"] and workflow.METHOD in viewer["excerpt"]
        assert history(chat,{**identity,"findingId":"01"})["turns"]==[]
        updated=triage.handle(client.store,"decide",{**identity,"candidateId":candidate["id"],
                                                       "decision":"accepted","revision":before["revision"]})
        restored=ChatService(Store(client.store.root), RLock())
        assert history(restored,ids)["turns"]==[first]
        assert complete(restored,ask(restored,ids,"again"))["status"]=="completed"
        assert "accepted" not in str(local.calls[-1])
        assert triage.handle(client.store,"list",identity)==updated and saved.read_bytes()==issued
    finally:
        client.close()


def test_recovery_reads_the_final_cross_process_commit_under_lease(tmp_path,local,monkeypatch):
    from server import review_chat
    store,ids=synthetic(tmp_path)
    chat=ChatService(store,RLock())
    local.replies.extend(["另一进程已完成 [1]。"])
    final=complete(chat,ask(chat,ids,"published"))
    read=review_chat._read
    first=True
    def racing_read(path, task):
        nonlocal first
        data=read(path,task)
        if first:
            first=False
            data["threads"]["01"]["turns"][0].update(status="running",answer="旧的部分")
        return data
    monkeypatch.setattr(review_chat,"_read",racing_read)
    assert history(chat,ids)["turns"]==[final]
    assert history(chat,ids)["turns"]==[final] and len(local.calls)==1


def test_sidecar_cannot_mix_a_turn_from_another_opinion(tmp_path,local):
    store,ids=synthetic(tmp_path)
    chat=ChatService(store,RLock())
    other={**ids,"findingId":"02"}
    local.replies.extend(["甲意见。","乙意见。"])
    complete(chat,ask(chat,ids,"first"))
    complete(chat,ask(chat,other,"second"))
    path=store.results_dir("alpha")/(".chat-"+ids["taskId"]+".json")
    saved=read_json(path)
    a,b=saved["threads"]["01"],saved["threads"]["02"]
    a["turns"],b["turns"]=b["turns"],a["turns"]
    atomic_write_json(path,saved)
    for owner in (ids,other):
        with pytest.raises(ApiError):
            history(chat,owner)
    assert len(local.calls)==2


def test_fresh_interpreter_rebinds_same_service_and_inherits_original_mode(tmp_path, local):
    import os
    import subprocess
    store,ids=synthetic(tmp_path)
    chat=ChatService(store,RLock())
    local.replies.append("上次回答 [1]。")
    complete(chat,ask(chat,ids,"before"))
    source = r"""
import sys, json
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from test_3033_chat import *
store=Store(sys.argv[2])
ids=json.loads(sys.argv[3])
chat=ChatService(store,RLock())
offline=history(chat,ids,model="")
assert not offline["plan"]["ready"] and offline["turns"][0]["answer"]=="上次回答 [1]。"
renewed="session-"+"8"*32
profile=install_profile()
adapters._forget_profile(PROFILE)
adapters._activate_profile(renewed,replace(profile,thinking=True))
plan=history(chat,ids,model=renewed)["plan"]
assert plan["ready"] and plan["confirm"] and plan["thinkingMode"]=="disabled"
fake=FakeModel("继续核对 [1]。")
adapters.LocalModelGateway._post=staticmethod(fake.post)
body={**ids,"question":"继续上一问","modelConfigId":renewed,"grant":plan["grant"],
      "requestId":"after","retryOf":"","confirmed":False}
try:
    chat.handle("send",body)
except ApiError as error:
    assert error.http_status==409 and not fake.calls
else:
    raise AssertionError("reconnected model needs consent")
assert complete(chat,{**body,"confirmed":True})["status"]=="completed"
assert len(fake.calls)==1 and fake.calls[0]["thinking"]["type"]=="disabled"
context=json.loads(fake.calls[0]["messages"][1]["content"])
assert context["history"][0]["answer"]=="上次回答 [1]。"
"""
    subprocess.run([sys.executable,"-IB","-c",source,str(HERE),str(store.root),json.dumps(ids)],
                   cwd=tmp_path,env={"HOME":str(tmp_path),"PATH":os.defpath,"LANG":"en_US.UTF-8"},
                   capture_output=False,check=True,timeout=15)
    reopened=history(chat,ids)
    assert [r["requestId"] for r in reopened["turns"]]==["before","after"]
    assert reopened["plan"]["chatCalls"]==reopened["plan"]["opinionCalls"]==2
    assert history(chat,dict(ids,findingId="02"))["plan"]["opinionCalls"]==0
