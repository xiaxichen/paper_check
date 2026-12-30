"""End-to-end acceptance checks. Only generated Office documents and a loopback fixture."""
from io import BytesIO
import json
from pathlib import Path
import sys

import pytest
from docx import Document
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from material_cases import workbook, word
from test_material_review import intake
from server import adapters
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.store import Store
from server.review_scope import scope, disposition
from server.exporter import export_to_docx, export_to_xlsx
from server.results import query_results

MAIN = "合成报告.docx"
REF = "合成佐证.xlsx"


def sample(changed=False):
    doc = Document()
    doc.add_heading("两表逐格核验", 1)
    rows = []
    for n in range(1,17):
        if n == 8:
            rows.append([])
            continue
        row = [f"案例{n:02d}", f"记录{n}号", f"访视{n}日", f"{100+n}", f"{200+n}", f"明细{n}", "复核"]
        if n == 13:
            row[-1] += "文" * (905 - len(" | ".join(row)))
        rows.append(row)
    for part in (rows[:7], rows[8:]):
        table = doc.add_table(rows=len(part), cols=7)
        for tr, values in zip(table.rows, part):
            for td, text in zip(tr.cells, values):
                td.text = text
    buf = BytesIO()
    doc.save(buf)
    if changed:
        rows[12][4] = "299"
    return {MAIN:buf.getvalue(), REF:workbook(rows, "数据")}


def answer(body, *, keep=True):
    """Explicit retention is part of a complete model answer. Omission tests opt out."""
    texts = {u["id"]:u["text"] for u in body["units"]}
    decisions = ({"keepIds": [r["id"] for r in body["priorFindings"]]}
                 if keep and body.get("finalSynthesis") and body.get("priorFindings") else {})
    return {"batch": body["batch"], "findings": [], **decisions,
            **({"checkedPages": body["imagePages"], "unreadablePages": []} if "imagePages" in body else {}),
            "receipts": [
        {"id":row["id"], "verdict":"clear", "evidence":[{"id":k,"quote":texts[k]} for k in row["refs"]]}
        for row in body["targets"]]}


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setenv("PAPERCHECK_BASE_URL", "http://127.0.0.1:51099/v1")
    monkeypatch.setenv("PAPERCHECK_MODEL", "offline-test")
    monkeypatch.delenv("PAPERCHECK_API_KEY", raising=False)
    class Mock:
        requests = []
        respond = staticmethod(answer)
    mock = Mock()
    def complete(gateway, model, payload):
        adapters.LocalToolPermissionBroker.check_inference(payload)
        body = json.loads(payload["messages"][1]["content"])
        mock.requests.append(body)
        value = mock.respond(body)
        return {"content":value if isinstance(value,str) else json.dumps(value,ensure_ascii=False)}
    monkeypatch.setattr(adapters.LocalModelGateway, "complete", complete)
    return mock


def prepare(tmp_path, entries, *, hidden=False):
    service, (task,) = intake(tmp_path, entries, [{"main":MAIN,"references":[k for k in entries if k != MAIN],
        "modelCallLimit":"all"}], config="server-env")
    args = {"projectId":"pilot", "taskId":task["taskId"], "includeHidden": hidden}
    check = scope(service, args)
    with pytest.raises(ApiError):
        Orchestrator(service.store).start_review("pilot", task["taskId"])
    with pytest.raises(ApiError):
        scope(service, dict(args, fingerprint="obsolete"), authorize=True)
    scope(service, dict(args, fingerprint=check["fingerprint"]), authorize=True)
    return service, task, check


def start(service, task):
    return Orchestrator(service.store).start_review("pilot", task["taskId"])


def command(task, action, ids=()):
    return {**{k:task[k] for k in ("projectId","taskId","resultId","documentVersion")}, "action":action,"ids":list(ids)}


@pytest.mark.parametrize("changed",[False, True])
def test_all_rows_and_model_clear_even_with_different_values(tmp_path, model, changed):
    service, task, check = prepare(tmp_path, sample(changed))
    result = start(service, task)
    assert model.requests, result.get("coverage",{}).get("modelReview")
    full = result["coverage"]["fullReview"]
    assert [x["rows"] for x in check["files"]] == [16,15]
    assert full["status"] == "complete", (full["gaps"], [i["reason"] for i in full["items"] if i["status"]!="confirmed"])
    assert result["status"] == "completed"
    assert [full["groups"][k]["confirmed"] for k in ("main","material","relation")] == [16,15,15]
    rows = [u for req in model.requests if req["targets"][0]["kind"] in ("main", "material")
            for u in req["units"]]
    assert len(rows) == 31 and len(next(u for u in rows if u["id"] == "M1R12")["text"]) == 905
    pair = next(i for i in full["items"] if i["id"] == "R1_12")
    assert "A13:G13" in pair["location"] and pair["verdict"] == "本次未见差异"
    relation = next(req for req in model.requests if req["targets"][0]["kind"] == "relation")
    assert {u["id"] for u in relation["context"]} >= {"U13"}
    assert result["findings"] == []
    assert result["coverage"]["modelReview"]["candidateReview"]["returned"] == 0


def differing_cells(body):
    result = answer(body)
    target = next((r for r in result["receipts"] if r["id"] == "R1_12"), None)
    if target:
        target["verdict"] = "issue"
        result["findings"] = [{
            "targetId": target["id"], "category": "前后矛盾", "severity": "Error", "minTier": "strict",
            "source": {"id": "U13", "column": 5, "quote": "213"},
            "related": [{"id": "M1R12", "column": 5, "quote": "299"}],
            "reason": "同一案例、访视及统计列在主稿和工作表中分别记为 213 和 299。",
        }]
    return result


def test_repair_disposition_and_exports(tmp_path, model):
    service, task, _ = prepare(tmp_path, sample(True))
    def drop(body):
        rows = answer(body)
        rows["receipts"] = [r for r in rows["receipts"] if r["id"] != "R1_12"]
        return rows
    model.respond = drop
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    assert result["status"] == "partial"
    assert full["groups"]["relation"]["confirmed"] == 14
    assert full["groups"]["material"]["confirmed"] == 15
    assert full["groups"]["relation"]["returned"] == 15
    retries = [req for req in model.requests if "validationFeedback" in req]
    assert len(retries) == 2 and all([t["id"] for t in req["targets"]] == ["R1_12"] for req in retries)
    for export, ext in [(export_to_docx, "docx"), (export_to_xlsx, "xlsx")]:
        out = tmp_path/f"report.{ext}"
        export(service.store, "pilot", task["taskId"], result["resultId"], "strict", str(out))
        if ext=="xlsx":
            book = load_workbook(out)
            text = str([list(sheet.values) for sheet in book])
            book.close()
        else:
            doc = Document(out)
            text = str([c.text for t in doc.tables for r in t.rows for c in r.cells]+[p.text for p in doc.paragraphs])
        assert "A13:G13" in text and "缺少该编号" in text
    model.respond = differing_cells
    model.requests.clear()
    new = disposition(service, command(result, "repair", ["R1_12"]))
    repaired = start(service, new)
    assert repaired["status"] == "completed", repaired.get("restrictedNote")
    assert len(model.requests)==1 and [t["id"] for t in model.requests[0]["targets"]]==["R1_12"]
    finding, = repaired["findings"]
    assert finding["ruleId"] == "MODEL-MATERIAL" and finding["source"]["col"] == 4
    assert finding["related"][0]["materialPosition"].endswith("!E13")
    assert finding["severity"] == "Error" and finding["minTier"] == "strict"
    assert query_results(service.store, "pilot", repaired["taskId"], repaired["resultId"], "standard")["findings"] == []
    assert query_results(service.store, "pilot", repaired["taskId"], repaired["resultId"], "strict")["findings"] == [finding]
    assert len(model.requests) == 1
    assert service.store.verify_task_ownership("pilot", task["taskId"])["status"] == "partial"
    disposition(service, command(result, "manual", ["R1_12"]))
    view = query_results(service.store, "pilot", task["taskId"], result["resultId"], "strict")
    manual = [r for r in view["header"]["checkedScope"]["fullReview"]["items"] if r["status"]=="manual"]
    assert manual[0]["id"] == "R1_12" and manual[0]["manualAt"]


@pytest.mark.parametrize("fault", ["empty","500","invalid","truncated","401","duplicate","unknown","wrong_batch","evidence"])
def test_bad_receipts_do_not_complete(tmp_path, model, fault):
    service, task, _ = prepare(tmp_path, {MAIN:word("样稿",["观察共计二十四项。"])})
    def bad(body):
        data = answer(body)
        if fault == "empty":
            return {"findings":[]}
        if fault in ("500","401"):
            raise adapters.ModelRequestError("模型服务返回 HTTP " + fault + "。")
        if fault == "invalid":
            return "{bad"
        if fault == "truncated":
            raise adapters.ModelRequestError("模型回复达到长度上限，内容被截断。")
        if fault == "duplicate":
            data["receipts"].append(data["receipts"][0])
        if fault == "unknown":
            data["receipts"][0]["id"]="not_a_target"
        if fault == "wrong_batch":
            data["batch"]="other"
        if fault == "evidence":
            data["receipts"][0]["evidence"][0]["quote"] = "错引"
        return data
    model.respond = bad
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    partial = fault in {"duplicate", "evidence"}
    assert result["status"] == ("partial" if partial else "failed") and full["status"] == "partial"
    assert bool(result.get("resultId")) is partial
    assert full["groups"]["main"]["confirmed"] < 2
    assert any(i["status"]=="pending" and i["reason"] for i in full["items"])
    if fault in ("500","401"):
        assert len(model.requests) == (3 if fault=="500" else 1)
    if fault == "truncated":
        assert len(model.requests[1]["targets"]) == 1
    model.respond = answer
    if partial:
        follow = disposition(service, command(result, "repair"))
    else:
        follow, created = service.retry_review("pilot", result["taskId"], "retry-1", task["modelConfigId"])
        assert created and follow["sourceSha256"] == result["sourceSha256"]
    fixed = start(service, follow)
    assert fixed["coverage"]["fullReview"]["status"] == "complete"


def test_resume_no_duplicate_requests(tmp_path, model):
    service, task, _ = prepare(tmp_path, sample())
    worker = Orchestrator(service.store)
    def interrupt(body):
        worker.request_interrupt("pilot",task["taskId"])
        return answer(body)
    model.respond = interrupt
    paused = worker.start_review("pilot",task["taskId"])
    assert paused["status"] == "interrupted"
    model.respond = answer
    reopened = Orchestrator(Store(tmp_path / "store")).resume_review("pilot", task["taskId"])
    assert reopened["status"] == "completed"
    assert [req["targets"][0]["kind"] for req in model.requests] == ["main", "material", "relation", "synthesis"]
    ids = [t["id"] for req in model.requests for t in req["targets"]]
    assert len(set(ids)) == len(ids)


def test_long_no_common_terms(tmp_path, model, monkeypatch):
    monkeypatch.setenv("PAPERCHECK_CONTEXT_TOKENS","20000")
    item = "梨" * 19400 + "桃"
    service, task, _ = prepare(tmp_path, {MAIN:word("主稿",["结论有待核对。"]),
        REF:workbook([["外部对象","特性"],["明细",item],["独立","橙"]])})
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    assert full["groups"]["material"]["confirmed"]==3,full.get("gaps")
    assert full["groups"]["relation"]["confirmed"] == 3
    parts = [u for req in model.requests for u in req["units"] if u.get("origin")=="M1R2"]
    assert len(parts)>1 and item in "".join(p["text"] for p in parts)
    assert all(i["status"] == "confirmed" for i in full["items"])
    assert result["status"] == "completed" and result["findings"] == []
    assert any("外部对象" in c["text"] for req in model.requests if any(u in parts for u in req["units"])
               for c in req["context"])


def test_cross_chapter_review_and_more_than_24_batches(tmp_path, model, monkeypatch):
    monkeypatch.setenv("PAPERCHECK_CONTEXT_TOKENS","22000")
    lines = ["方法定义 FAS 分析集基于100例。"] + ["叙述段落" * 310]*30 + [
        "应答率结果 45/90，分母为 PPS。", "结论以 PPS 分析集为准，排除失访十例。"]
    service, task, _ = prepare(tmp_path,{MAIN:word("跨章节",lines)})
    def focus(body):
        reply = answer(body)
        reply["assessment"] = {"discipline": "统计报告", "methods": ["分母追踪"],
                               "focus": [r["id"] for r in body["units"] if r["id"] in ("U2", "U33", "U34")]}
        return reply
    model.respond = focus
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    assert len(model.requests)>24
    assert full["groups"]["main"]["confirmed"]==34
    assert full["status"]=="complete", full["gaps"]
    final = model.requests[-1]
    assert final["targets"][0]["kind"]=="synthesis"
    assert any(all(s in str(r["units"] + r["context"]) for s in ("FAS", "45/90", "排除失访"))
               for r in model.requests if r["targets"][0]["kind"] == "synthesis")
    assert result["coverage"]["discipline"]["label"] == "统计报告"
    assert result["coverage"]["reviewSkills"]["skills"][0]["name"] == "分母追踪"
    assert not [f for f in result["findings"] if f["category"]=="前后矛盾"]


def test_unknown_capacity_single_source_and_resumption(tmp_path, model):
    original = "春风又绿江南岸。" * 184
    service, task, _ = prepare(tmp_path, {MAIN:word("照录", [original])})
    def limit(body):
        if any(len(u["text"])>400 for u in body["units"]):
            raise adapters.ModelRequestError("模型服务返回 HTTP 413。")
        return answer(body)
    model.respond = limit
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    assert full["status"]=="complete"
    long_item = next(r for r in full["items"] if r["id"]=="U2")
    assert long_item["parts"] == long_item["confirmedParts"] > 1
    verified = {r["id"] for r in long_item["receipts"]}
    chunks = {row["id"]:row for req in model.requests for row in req["units"] if row["id"] in verified}
    assert "".join(r["text"] for r in sorted(chunks.values(),key=lambda r:r["offset"])) == original


def test_candidate_recheck_bound_to_source_and_history(tmp_path, model):
    service, task, _ = prepare(tmp_path, {MAIN:word("稿件",["本研究采采用统一流程。","术语表。"])})
    def fault(body):
        data = answer(body)
        first = body["targets"][0]["kind"]
        if first == "main":
            next(r for r in data["receipts"] if r["id"] == "U2")["verdict"] = "issue"
            data["findings"] = [dict(category="错字", severity="Warning", minTier="standard",
                                     source=dict(id="U2", quote="从未出现的摘录"),
                                      related=[],reason="请核对。")]
        elif first == "recheck":
            assert len(body["units"])==1 and body["units"][0]["id"] == "U2"
            assert "从未出现的摘录" in str(body["candidateQuestions"])
            data["findings"] = [dict(category="错字", severity="Error", minTier="strict",
                                     source=dict(id="U2", quote="采采"),
                                      related=[],reason="该词连续重复。")]
            data["receipts"][0]["verdict"] = "issue"
        return data
    model.respond = fault
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    assert full["groups"]["recheck"]["confirmed"]==1
    assert [c["status"] for c in full["candidates"]]==["recheck","accepted"]
    assert full["candidates"][-1]["locations"] == ["第 2 段"]
    assert any("采采" in f["source"]["excerpt"] for f in result["findings"])


def test_bounded_legacy_client_uses_the_same_receipts(tmp_path, model):
    service, (task,) = intake(tmp_path,sample(),[dict(main=MAIN,references=[REF],modelCallLimit=24)],
                             config="server-env")
    with pytest.raises(ApiError):
        scope(service, dict(projectId="pilot",taskId=task["taskId"]))
    result = Orchestrator(Store(tmp_path/"store")).start_review("pilot",task["taskId"])
    assert result["coverage"]["fullReview"]["status"] == "complete"
    assert 1 < len(model.requests) <= 24 and all(req["targets"] for req in model.requests)
    assert result["status"] == "completed" and result["findings"] == []
    assert result["coverage"]["materials"]["modelExcerpts"] == 15


def test_private_demo_model_and_real_loopback_repair(tmp_path, monkeypatch):
    from dataclasses import replace
    from http.server import HTTPServer
    from threading import Thread
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
    from coverage_demo import Fixture
    with HTTPServer(("127.0.0.1",0),Fixture) as peer:
        peer.left=3
        Thread(target=peer.serve_forever,kwargs={"poll_interval":.02},daemon=True).start()
        try:
            profile = replace(adapters._profile(f"http://127.0.0.1:{peer.server_port}/v1",
                                                 "coverage-repair",""),verified=True)
            model = "session-"+"e"*32
            monkeypatch.setattr(adapters, "_profiles", {model:profile})
            service, (task,) = intake(tmp_path,sample(True),[dict(main=MAIN,references=[REF],modelCallLimit="all")],
                                     config=model)
            args = dict(projectId="pilot",taskId=task["taskId"])
            scope(service,dict(args,fingerprint=scope(service,args)["fingerprint"]),authorize=True)
            result = start(service,task)
            assert peer.left == 0
            assert result["coverage"]["fullReview"]["groups"]["relation"]["confirmed"] == 14
            repaired = start(service, disposition(service,command(result,"repair")))
            assert repaired["status"]=="completed" and repaired["coverage"]["fullReview"]["calls"] == 1
            issue, = repaired["findings"]
            assert issue["severity"] == "Error" and issue["minTier"] == "standard"
            assert issue["source"]["excerpt"] == "213" and issue["related"][0]["excerpt"] == "299"
            restored, (clean,) = intake(tmp_path/"fresh", sample(False), [
                dict(main=MAIN, references=[REF], modelCallLimit="all")], config=model)
            args = dict(projectId="pilot", taskId=clean["taskId"])
            scope(restored, dict(args, fingerprint=scope(restored, args)["fingerprint"]), authorize=True)
            corrected = start(restored, clean)
            assert corrected["status"] == "completed" and corrected["findings"] == []
        finally:
            peer.shutdown()


def test_no_manuscript_request_cutoff(tmp_path, model, monkeypatch):
    # A narrow reply channel fits one receipt per call, including beyond call 240.
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS","150")
    service, task, _ = prepare(tmp_path, {MAIN: word("分批", [f"观察记录甲{i}。" for i in range(241)])})
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    assert full["calls"] == len(model.requests) > 240
    assert full["groups"]["main"]["confirmed"] == 242
    assert full["status"] == "complete"
