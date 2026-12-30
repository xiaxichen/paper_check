"""Full application checks with synthetic data and intercepted model responses only."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "papercheck")]
from material_cases import word, workbook
from test_full_review import MAIN, REF, answer, model, prepare, start, command
from server import adapters, triage
from server.ai.full_review import _capacity
from server.ai.guidance import REFERENCES
from server.ai.review_tools import calculate
from server.ai.units import TextUnit
from server.orchestrator import Orchestrator
from server.results import query_results
from server.review_scope import disposition
from server.snapshot import SnapshotService
from server.store import Store, read_json


def issue(data, key, source, reason, *, refs=(), severity="Error", tier="strict", **extra):
    next(row for row in data["receipts"] if row["id"] == key)["verdict"] = "issue"
    data["findings"].append({"targetId": key, "severity": severity, "minTier": tier,
                             "category": "记录核查", "source": source,
                             "related": list(refs), "reason": reason, **extra})


def ref(key, text, **extra):
    return {"id": key, "quote": text, **extra}


def test_keeps_independent_issues_and_applies_only_explicit_model_merges_and_withdrawals(tmp_path, model):
    lines = ["总体纳入 118 人。", "方法段纳入 108 人。", "乙组纳入 118 人。",
             "另一组的定义。", "附录中纳入 108 人。"]

    def assess(body):
        result = answer(body)
        if body["targets"][0]["kind"] == "main":
            for i in range(2, 6):
                key = f"U{i}"
                issue(result, key, ref(key, lines[i-2]), "请核查纳入人群。", tier="standard")
            issue(result, "U4", ref("U4", lines[2]), "请核查纳入人群。", severity="Warning", tier="relaxed")
        else:
            assert len(body["priorFindings"]) == 5
            result["keepIds"] = ["semantic-1-3", "semantic-1-5"]
            result["withdrawals"] = [{"id": "semantic-1-4", "reason": "该处说明已在前文确认。"}]
            issue(result, "S1", ref("U6", lines[-1]), "摘要、方法与附录所用人群需核实。",
                  mergeIds=["semantic-1-1", "semantic-1-2"], category="数据完整性")
        return result

    model.respond = assess
    service, task, _ = prepare(tmp_path, {MAIN: word("研究对象", lines)})
    result = start(service, task)
    assert result["status"] == "completed"
    findings = result["findings"]
    assert len(findings) == 3 and not any(f["source"]["excerpt"] == lines[3] for f in findings)
    independent = [f for f in findings if f["source"]["excerpt"] == lines[2]]
    assert {(f["severity"], f["minTier"]) for f in independent} == {("Error", "standard"), ("Warning", "relaxed")}
    combined, = [f for f in findings if f["mergedCount"] > 1]
    assert combined["minTier"] == "strict" and combined["severity"] == "Error"
    assert combined["originalIds"] == ["semantic-2-1", "semantic-1-1", "semantic-1-2"]
    citations = [combined["source"], *combined["related"]]
    assert {r["excerpt"] for r in citations} == {lines[0], lines[1], lines[-1]}
    assert len({r["locationId"] for r in citations}) == 3
    for tier, expected in (("strict", 3), ("standard", 2), ("relaxed", 1), ("strict", 3)):
        saved = query_results(Store(service.store.root), "pilot", task["taskId"], result["resultId"], tier)
        assert len(saved["findings"]) == expected
    assert len(model.requests) == 2


@pytest.mark.parametrize("response", ["correct", "manual", "withdraw"])
def test_bad_coordinate_is_corrected_or_retained_as_a_separate_question(tmp_path, model, response):
    text = "本轮总数为 118。"

    def review(body):
        result = answer(body)
        step = body["targets"][0]["kind"]
        key = body["targets"][0]["id"]
        if step == "main":
            issue(result, "U2", ref("U2", text, page=200), "总数的统计口径需要核实。")
        if step == "recheck":
            assert body["candidateQuestions"][key]["source"]["page"] == 200
            assert "页码" in body["validationFeedback"][key]
            if response != "withdraw":
                issue(result, key, ref("U2", text, page=1 if response == "correct" else 99),
                      "总数的统计口径需要核实。")
        return result

    model.respond = review
    service, task, _ = prepare(tmp_path, {MAIN: word("统计口径", [text])})
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    item, = [row for row in full["items"] if row["group"] == "recheck"]
    assert item["originalQuestion"]["reason"] == "总数的统计口径需要核实。"
    assert len(model.requests) == 3
    if response == "manual":
        assert result["status"] == "partial" and not result["findings"] and item["status"] == "manual"
        identity = {k: result[k] for k in triage.IDS}
        pending, = triage.handle(service.store, "list", identity)["items"]
        assert pending["source"]["excerpt"] == text and pending["source"]["locationId"]
        assert pending["reason"] == item["originalQuestion"]["reason"]
        assert pending["severity"] == "Error" and pending["minTier"] == "strict"
        assert item["confirmedParts"] == 0
        summary = result["coverage"]["modelReview"]["candidateReview"]
        assert summary["returned"] == 2 and summary["pending"] == 1
        assert summary["returned"] == sum(summary[k] for k in ("admitted", "pending", "rejected", "rechecks"))
    else:
        assert result["status"] == "completed" and item["status"] == "confirmed"
        assert len(result["findings"]) == int(response == "correct")
        if response == "correct":
            assert result["findings"][0]["source"]["paragraphNo"] == 2


def test_professional_issue_without_a_promise_preserves_the_model_grade_and_reference(tmp_path, model):
    lines = ["正文表目录：", "缩略语", "IPRED 和 PRED 在报告中用于个体和群体预测。", "拟采用的模型包括"]

    def response(body):
        out = answer(body)
        if body["targets"][0]["kind"] == "synthesis":
            out["assessment"] = {"discipline": "群体药代动力学", "methods": ["方法说明核查", "专业术语核查"],
                                 "focus": ["U4", "U5"], "reason": "核对模型用途及已提供的方法说明。"}
            issue(out, "S1", ref("U4", lines[2]), "按本次研究范围，需要补充模型验证方法说明。",
                  category="专业缺项", referenceIds=["FDA-POP-2022"])
            issue(out, "S1", ref("U5", lines[3]), "所述模型列表在当前报告中未见后续内容。",
                  category="疑似残句", severity="Warning", tier="standard")
        return out

    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: word("未按模板命名", lines)})
    reviewed = start(service, task)
    assert reviewed["status"] == "completed" and len(reviewed["findings"]) == 2
    first, second = reviewed["findings"]
    assert first["severity"] == "Error" and first["minTier"] == "strict"
    assert first["references"][0]["title"] == REFERENCES["FDA-POP-2022"]["title"]
    assert second["source"]["excerpt"] == lines[3]
    assert reviewed["coverage"]["discipline"]["label"] == "群体药代动力学"


def test_model_can_request_a_read_then_compute_exact_values_and_explain_the_result(tmp_path, model):
    lines = ["结果报告为 90%。", "完成访视共 7 人。", "可供评价共 8 人。"]

    def review(body):
        result = answer(body)
        if body["targets"][0]["kind"] != "main":
            return result
        if not body.get("lookupResults"):
            result["lookups"] = [{"targetId": "U2", "query": "完成访视"},
                                 {"targetId": "U2", "ids": ["U4"]}]
        elif not body.get("calculationResults"):
            assert [t["id"] for t in body["targets"]] == ["U2"]
            assert {"U3", "U4"} <= {r["id"] for r in body["context"]}
            result["calculations"] = [{"targetId": "U2", "id": "ratio", "operation": "percent",
                "operands": [ref("U3", lines[1], value="7"), ref("U4", lines[2], value="8")]}]
        else:
            operation, = body["calculationResults"]
            assert operation["status"] == "completed" and operation["value"] == "87.5"
            issue(result, "U2", ref("U2", "90%"), "完成比例按 7 人除以 8 人为 87.5%，与报告的 90% 有差异。",
                  calculationIds=["ratio"])
        return result

    model.respond = review
    service, task, _ = prepare(tmp_path, {MAIN: word("复算", lines)})
    reviewed = start(service, task)
    assert reviewed["status"] == "completed"
    finding, = reviewed["findings"]
    assert [r["excerpt"] for r in finding["related"]] == lines[1:]
    assert all(r.get("locationId") for r in finding["related"])
    assert finding["calculations"][0]["value"] == "87.5"
    assert "7 ÷ 8 × 100 = 87.5%" in finding["checkedScope"][0]
    groups = reviewed["coverage"]["fullReview"]["groups"]
    assert groups["main"] == dict(total=4, read=4, sent=4, returned=4, confirmed=4)
    assert [len(b["targets"]) for b in model.requests] == [4, 1, 1, 1]


@pytest.mark.parametrize("operation,values,expected", [
    ("percent", ("7",), "分母"), ("percent", ("7", "0"), "分母"),
    ("divide", ("7", "300"), "原始数值"), ("shell", ("7", "0"), "运算"),
    ("multiply", ("7", "1e9999999"), "原始数值"),
])
def test_unverified_values_return_a_bounded_tool_error(operation, values, expected):
    unit = TextUnit("u", 1, 1, 1, "paragraph", "数值为 7 和 0。")
    request = {"id": "test", "operation": operation, "operands": [ref("U1", n) for n in values]}
    reply = calculate(request, {"U1": (unit, unit.text)})
    assert reply["status"] == "unavailable" and expected in reply["reason"] and "value" not in reply


def test_no_synthesis_never_means_complete_and_only_that_target_is_repaired(tmp_path, model):
    def no_synthesis(body):
        result = answer(body)
        if body["targets"][0]["kind"] == "synthesis":
            result["receipts"] = []
        return result
    model.respond = no_synthesis
    service, task, _ = prepare(tmp_path, {MAIN: word("全文", ["前文。", "后文。"])})
    initial = start(service, task)
    assert initial["status"] == "partial"
    assert initial["coverage"]["fullReview"]["groups"]["main"]["confirmed"] == 3
    assert initial["coverage"]["fullReview"]["groups"]["synthesis"]["confirmed"] == 0
    model.respond = answer
    model.requests.clear()
    fixed = start(service, disposition(service, command(initial, "repair", ["S1"])))
    assert fixed["status"] == "completed" and len(model.requests) == 1
    assert [t["id"] for t in model.requests[0]["targets"]] == ["S1"]


def test_confirmed_thinking_receives_extra_space_with_explicit_overrides(monkeypatch):
    cap = {"thinkingSupported": True, "thinkingMode": "enabled"}
    assert _capacity(cap) == (131072, 32768)
    assert _capacity(dict(cap, thinkingMode="disabled")) == _capacity({}) == (65536, 8192)
    monkeypatch.setenv("PAPERCHECK_CONTEXT_TOKENS", "110000")
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS", "24576")
    assert _capacity({**cap, "outputTokens": 1000}) == (110000, 24576)


def test_truncation_halves_the_group_and_exhausts_three_attempts_without_whole_file_replay(
        tmp_path, model, monkeypatch):
    profile = adapters._Profile("https://api.deepseek.com/v1/chat/completions", "deepseek-flash",
                                "fake", remote=True, verified=True)
    monkeypatch.setattr(adapters, "_profiles", {"session-example": profile})
    service = SnapshotService(Store(tmp_path / "test"))
    service.create_project("pilot")
    path = tmp_path / "test.docx"
    path.write_bytes(word("长报告", [f"合成段落 {n}。" for n in range(100)]))
    task, _ = service.create_review("pilot", "once", str(path), "session-example", model_call_limit=24)
    service.record_doc_history(task)
    def truncated(body):
        raise adapters.ModelRequestError("模型回复达到长度上限，内容被截断。", usage={
            "completion_tokens": 32768, "total_tokens": 38001, "secret": 5})
    model.respond = truncated
    result = start(service, task)
    assert result["status"] == "failed"
    assert [len(r["targets"]) for r in model.requests] == [18, 9, 4]
    assert result["coverage"]["modelReview"]["usage"] == {
        "completion_tokens": 98304, "total_tokens": 114003}
    assert result["coverage"]["fullReview"]["calls"] == 3


def test_pause_preserves_retry_counts_and_numeric_budget(tmp_path, model):
    service, task, _ = prepare(tmp_path, {MAIN: word("样稿", ["甲。", "乙。"])})
    first = Orchestrator(service.store)

    def interrupted(body):
        if len(model.requests) == 2:
            first.request_interrupt("pilot", task["taskId"])
        raise adapters.ModelRequestError("HTTP 500")
    model.respond = interrupted
    assert first.start_review("pilot", task["taskId"])["status"] == "interrupted"
    result = Orchestrator(service.store).resume_review("pilot", task["taskId"])
    assert result["status"] == "failed" and len(model.requests) == 3
    state = read_json(service.store.cache_dir("pilot")/task["documentVersion"]/"full-receipts.json")["state"]
    assert [h["attempt"] for h in state["history"]] == [1, 2, 3]


@pytest.mark.parametrize("with_issues", [False, True])
def test_both_exports_reproduce_the_entire_selected_model_tier(tmp_path, model, with_issues):
    from docx import Document
    from openpyxl import load_workbook
    from server.exporter import export_to_docx, export_to_xlsx, SEVERITY_LABELS

    lines = ["正文表目录：", "缩略语", "分析所需的对象包括", "附录列出两组数据。"]
    def response(body):
        reply = answer(body)
        if with_issues and body["targets"][0]["kind"] == "main":
            issue(reply, "U4", ref("U4", lines[2]), "请明确所述对象。", refs=[ref("U5", lines[3])],
                  category="语境说明", severity="Error", tier="strict")
            issue(reply, "U4", ref("U4", lines[2]), "请核对上下文是否已说明具体范围。",
                  category="语境说明", severity="Warning", tier="standard")
        return reply
    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: word("合成报告", lines)})
    reviewed = start(service, task)
    assert reviewed["status"] == "completed"
    pid, tid, rid = (reviewed[key] for key in ("projectId", "taskId", "resultId"))
    calls = len(model.requests)
    for tier, count in (("relaxed", 0), ("standard", 1), ("strict", 2)):
        active = query_results(service.store, pid, tid, rid, tier)["findings"]
        assert len(active) == (count if with_issues else 0)
        book, report = tmp_path/f"{tier}.xlsx", tmp_path/f"{tier}.docx"
        export_to_xlsx(service.store, pid, tid, rid, tier, str(book))
        export_to_docx(service.store, pid, tid, rid, tier, str(report))
        xlsx = load_workbook(book)
        sheet = [tuple(str(v or "") for v in row) for row in list(xlsx.active.values)[9:]]
        xlsx.close()
        table = [tuple(c.text for c in r.cells) for r in Document(report).tables[1].rows[1:]]
        assert table == sheet and len(table) == len(active)
        for actual, saved in zip(table, active):
            assert actual[:3] == (saved["id"], SEVERITY_LABELS[saved["severity"]], saved["category"])
            assert actual[4] == saved["source"]["excerpt"] and actual[6] == saved["reason"]
            for anchor in saved["related"]:
                assert anchor["excerpt"] in actual[5]
    assert len(model.requests) == calls


def test_unavailable_lookup_never_opens_or_echoes_an_external_path(tmp_path, model):
    external = tmp_path / "private.xlsx"
    external.write_bytes(workbook([["unsent-private-fixture"]]))
    def response(body):
        result = answer(body)
        if body["targets"][0]["kind"] == "main":
            if "lookupResults" not in body:
                result["lookups"] = [{"targetId": "U2", "ids": ["M2R3"]},
                                     {"targetId": "U2", "ids": [str(external)]}]
            else:
                assert all(r["status"] == "unavailable" and not r["ids"] for r in body["lookupResults"])
                result["receipts"][0].update(verdict="uncertain", reason="本轮材料缺少原始数量。")
        return result
    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: word("合成稿", ["见附件。"])})
    reviewed = start(service, task)
    assert reviewed["status"] == "partial" and not reviewed["findings"]
    assert "unsent-private-fixture" not in str(model.requests)
    assert str(external) not in str(model.requests) + str(reviewed)
    assert "本轮材料缺少" in str(reviewed["coverage"]["fullReview"]["items"])


def test_original_grade_missing_requests_a_model_judgment_without_guessing(tmp_path, model):
    def review(body):
        result = answer(body)
        phase = body["targets"][0]["kind"]
        if phase == "main":
            issue(result, "U2", ref("U2", "程序变量 WGT"), "请核实记录时点。")
            del result["findings"][0]["severity"]
            del result["findings"][0]["minTier"]
        if phase == "recheck":
            key = body["targets"][0]["id"]
            assert "级别" in body["validationFeedback"][key]
            assert "severity" not in body["candidateQuestions"][key]
            issue(result, key, ref("U2", "程序变量 WGT"), "该处变量定义与原时点不同。", tier="strict")
        return result
    model.respond = review
    service, task, _ = prepare(tmp_path, {MAIN: word("变量", ["程序变量 WGT 的含义变更。"])})
    result = start(service, task)
    finding, = result["findings"]
    assert finding["severity"] == "Error" and finding["minTier"] == "strict"
    assert finding["reason"] == "该处变量定义与原时点不同。"
    assert finding["localId"].startswith("semantic-")
    assert result["coverage"]["fullReview"]["groups"]["recheck"]["confirmed"] == 1
