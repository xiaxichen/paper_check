"""Exercise the production gateway through serialized HTTP with a memory-only transport."""
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import sys

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "papercheck")]
from material_cases import word, workbook
from test_full_review import MAIN, REF, answer, command, model
from test_material_review import intake
from test_pdf_independent import _create_pdf, _table
from server import adapters
from server.orchestrator import Orchestrator
from server.review_scope import disposition, scope
from server.snapshot import SnapshotService
from server.store import Store


class _Response(BytesIO):
    status = 200


@pytest.mark.parametrize("choice", [None, True, False])
@pytest.mark.parametrize("document", ["dense-pdf", "word-and-xlsx"])
def test_default_reasoning_effort_is_not_overridden_at_any_stage(tmp_path, monkeypatch, choice, document):
    selected = "session-synthetic"
    profile = adapters._Profile(
        "https://api.deepseek.com/v1/chat/completions", "deepseek-flash", "offline-placeholder",
        remote=True, verified=True, thinking=choice)
    monkeypatch.setattr(adapters, "_profiles", {selected: profile})
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "1")
    posts, steps = [], []
    repairing = False
    fail_once = True

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "api.deepseek.com"

        def request(self, method, path, *, body, headers):
            assert method == "POST" and path == "/v1/chat/completions"
            self.data = json.loads(body)
            posts.append(self.data)

        def getresponse(self):
            nonlocal fail_once
            content = self.data["messages"][1]["content"]
            payload = json.loads(content[0]["text"] if isinstance(content, list) else content)
            finish = "stop"
            if "targets" not in payload:
                assert isinstance(content, list) and len(content) == 2
                steps.append("transcribe")
                table = _table(1)
                table["rows"].extend([[f"Line {i}", str(330+i)] for i in range(46)])
                result = {"pages": [{"id": "U1", "status": "ok", "pageRole": "table", "blocks": [table]}]}
            else:
                step = payload["targets"][0]["kind"]
                steps.append("repair" if repairing else step)
                result = answer(payload)
                if step == "main" and not repairing:
                    if fail_once:
                        fail_once = False
                        finish = "length"
                    result["receipts"] = [r for r in result["receipts"] if r["id"] != "U2"]
                    for row in result["receipts"]:
                        if row["id"] == "U1":
                            row["verdict"] = "issue"
                            result["findings"].append({
                                "targetId": "U1", "severity": "Warning", "minTier": "strict",
                                "category": "术语核实", "source": {"id": "U1", "page": 99, "quote": "错页"},
                                "reason": "请核对本处术语及对应图页。",
                            })
                if repairing:
                    assert [t["id"] for t in payload["targets"]] == ["U2"]
            return _Response(json.dumps({
                "choices": [{"finish_reason": finish, "message": {"content": json.dumps(result)}}],
                "usage": {"prompt_tokens": 50, "completion_tokens": 70, "total_tokens": 120},
            }).encode())

        def close(self):
            pass

    monkeypatch.setattr(adapters.http.client, "HTTPSConnection", Connection)
    monkeypatch.setattr(adapters.http.client, "HTTPConnection", Connection)
    if document == "dense-pdf":
        service = SnapshotService(Store(tmp_path/"store"))
        service.create_project("pilot")
        source = tmp_path/"sample.pdf"
        _create_pdf(source, 1, 9)
        task, _ = service.create_review("pilot", "begin", str(source), selected,
                                        model_call_limit="all", pdf_vision=True)
        service.record_doc_history(task)
    else:
        entries = {MAIN: word("短稿", ["原始结果。", "原始表。"]),
                   REF: workbook([["甲", "乙"], ["数量", "4"]], "原表")}
        service, (task,) = intake(tmp_path, entries, [{"main": MAIN, "references": [REF], "modelCallLimit": "all"}],
                                  config=selected)

    args = {"projectId": "pilot", "taskId": task["taskId"]}
    scope(service, dict(args, fingerprint=scope(service, args)["fingerprint"]), authorize=True)
    original = Orchestrator(service.store).start_review("pilot", task["taskId"])
    assert original["status"] == "partial" and {"main", "synthesis", "recheck"} <= set(steps)
    assert original["coverage"]["modelReview"]["calls"] == len(posts)
    assert original["coverage"]["modelReview"]["usage"]["total_tokens"] == 120 * len(posts)
    if document == "dense-pdf":
        assert steps.count("transcribe") == 1
        assert sum(isinstance(post["messages"][1]["content"], list) for post in posts) >= 4
    else:
        assert {"material", "relation"} <= set(steps)

    # A profile edit is for future rounds. Repair still uses this task's frozen mode.
    repairing = True
    adapters._profiles[selected] = replace(profile, thinking=choice is False)
    child = disposition(service, command(original, "repair", ["U2"]))
    result = Orchestrator(service.store).start_review("pilot", child["taskId"])
    assert result["status"] == "completed" and steps[-1] == "repair" and steps.count("repair") == 1
    assert result["coverage"]["modelReview"]["calls"] == 1
    expected = "disabled" if choice is False else "enabled"
    assert all(p["thinking"] == {"type": expected} for p in posts)
    assert all("reasoning_effort" not in p and "effort" not in p for p in posts)
    if expected == "enabled":
        assert all(p["max_tokens"] >= 24576 for p in posts)


@pytest.mark.parametrize("recover_after", [1, 2, None])
@pytest.mark.parametrize("stage", ["main", "synthesis"])
def test_raw_arrivals_never_count_as_valid_returns_in_coverage_or_exports(
        tmp_path, model, monkeypatch, recover_after, stage):
    from server.exporter import _build_docx, _build_xlsx
    from server.results import query_results
    from test_full_review import prepare, start

    attempts = 0
    def respond(packet):
        nonlocal attempts
        if packet["targets"][0]["kind"] == stage and (
                stage == "synthesis" or packet["targets"][0]["id"] == "U2"):
            attempts += 1
            if recover_after is None or attempts <= recover_after:
                return "INVALID_RAW"
        return answer(packet)

    model.respond = respond
    # Keep the first target valid to exercise both exports even when every
    # attempt on the second target fails.
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS", "150")
    service, draft, _ = prepare(tmp_path, {MAIN: word("单段", ["原文。"] if stage == "main" else [])})
    task = start(service, draft)
    assert task["status"] == ("partial" if recover_after is None else "completed")
    full = task["coverage"]["fullReview"]
    expected = int(recover_after is not None)
    row, = [r for r in full["items"] if r["id"] == ("U2" if stage == "main" else "S1")]
    valid_others = int(stage == "main")
    assert row["attempts"] == attempts == (recover_after + 1 if expected else 3)
    assert row["currentSent"] == row["currentReceived"] == attempts
    assert row["currentReturned"] == expected and row["confirmedParts"] == expected
    assert row["receipts"][0]["received"] and row["receipts"][0]["parsed"] == bool(expected)
    total = valid_others + 1
    valid = valid_others + expected
    assert full["groups"][stage] == dict(total=total, read=total, sent=total, returned=valid, confirmed=valid)
    view = query_results(service.store, "pilot", task["taskId"], task["resultId"], "strict")
    assert view["reviewSummary"]["returnedBatches"] == 1 + valid
    assert view["reviewSummary"]["failedBatches"] == attempts - expected
    assert "INVALID_RAW" not in str(view) + str(model.requests)
    label = "综合复核" if stage == "synthesis" else "主稿"
    sheet = next(r for r in _build_xlsx(view)["审查覆盖"].values if r[0] == label)
    table = next(r for r in _build_docx(view).tables[2].rows if r.cells[0].text == label)
    assert sheet[4:6] == (str(valid),) * 2 == tuple(c.text for c in table.cells[4:6])


def test_recovered_malformed_response_does_not_displace_manual_reasons(tmp_path, model):
    from test_full_review import prepare, start
    from server.results import query_results
    def respond(packet):
        if len(model.requests) == 1:
            return "INVALID_RAW"
        data = answer(packet)
        for ref in data["receipts"]:
            if ref["id"] == "U2":
                ref.update(verdict="uncertain",reason="待核实统计时点。")
        return data
    model.respond = respond
    service, draft, _ = prepare(tmp_path, {MAIN: word("单段", ["原文。"])})
    task = start(service,draft)
    review = task["coverage"]["modelReview"]
    assert task["status"]=="partial" and "diagnostic" not in review
    assert "转人工核实 1 项" in task["restrictedNote"] and "未读" not in task["restrictedNote"]
    result = query_results(service.store, "pilot", task["taskId"], task["resultId"], "strict")
    assert result["reviewSummary"]["failedBatches"]==1


def test_recovered_page_does_not_hide_an_unrelated_unanswered_target():
    from server.ai.full_review import outstanding_request
    def group(key, state):
        return dict(status=state,receipts=[dict(id=key,status=state)])
    history = [dict(ids=["U2"],code="invalid_json"),dict(ids=["C1_8"],code="page_receipt"),
               dict(ids=["C1_8"],code="ok")]
    full = dict(items=[group("U2","pending"),group("C1_8","confirmed"),group("U20","manual")])
    assert outstanding_request(history,full)["code"]=="invalid_json"
    full["items"][0] = group("U2","confirmed")
    assert outstanding_request(history,full) is None
    assert len(history)==3
