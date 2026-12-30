"""Two-pass PDF coverage and triage using generated pages and an in-memory provider."""

from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters
from server.ai.pdf_review import _receipt_diagnostic
from server.ai.full_review import FullReview
from server.ai.vision_records import PREFIX
from server.review_diagnostics import diagnostic
from test_pdf_independent import SECRET, _reference, review


PRIVATE = "synthetic-provider-text-should-never-be-saved"
FENCE = chr(96) * 3


@pytest.fixture
def inspect_review(review, monkeypatch):
    """Inspect the private receipt before the orchestrator moves its pending rows."""
    original = FullReview.run
    metadata = []

    def capture(self, *args, **kwargs):
        response, meta = original(self, *args, **kwargs)
        metadata.append(deepcopy(meta))
        return response, meta

    monkeypatch.setattr(FullReview, "run", capture)

    def run(**options):
        store, task, calls = review(**options)
        meta, = metadata
        assert task["coverage"]["modelReview"]["calls"] == meta["calls"] == len(calls)
        for secret in (PRIVATE, SECRET):
            assert secret not in repr(task) + repr(meta)
            assert all(secret not in path.read_text() for path in store.root.rglob("*.json"))
        return task, meta, calls

    return run


def _pending(units, visual_count=11):
    visual = f"Control group ｜ {visual_count}"
    return {
        "category": "报告遗漏", "verdict": "uncertain",
        "source": _reference(units, visual, visual),
        "related": [_reference(units, "enrolled", "Control group enrolled 11 patients")],
        "reason": "请核对入组标准和退出情况是否另有说明。",
        "private": PRIVATE,
    }


@pytest.mark.parametrize("pause_at", [None, 1, 2])
def test_valid_referral_and_safety_exclusion_preserve_image_coverage(inspect_review, pause_at):
    def respond(phase, units, response):
        if phase == "audit":
            response["findings"] = [
                _pending(units),
                {**_pending(units), "reason": f"请打开 https://invalid.test/{PRIVATE}"},
                {"category": "词语误用", "source": _reference(units, "enrolled", "enrolled"),
                 "related": [], "reason": "请核对受试者入组的措辞。"},
            ]

    task, meta, calls = inspect_review(respond=respond, pause_at=pause_at)
    assert calls == [("read", (1,)), ("audit", (1,)), ("synthesis", ())]
    assert meta["status"] == "partial" and "diagnostic" not in meta
    assert meta["reviewedUnits"] == meta["submittedUnits"]-1
    visual = task["coverage"]["pdfVision"]
    assert visual["reviewedPages"] == [1] and not visual["unreviewedPages"]
    summary = meta["candidateReview"]
    assert (summary["returned"], summary["admitted"], summary["rejected"]) == (3, 1, 1)
    assert summary["exclusions"][0]["code"] == "safety"
    pending, = summary["pending"]
    assert pending["checkCode"] == "uncertain" and pending["id"] == "candidate-1-1"
    assert pending["source"]["unitId"].startswith(PREFIX)
    assert pending["source"]["extractedBy"] == "vision"
    assert pending["source"]["page"] == 1 and pending["source"]["excerpt"] == "Control group ｜ 11"
    assert pending["related"][0]["excerpt"] == "Control group enrolled 11 patients"
    assert all(row["reason"] != pending["reason"] for row in task["findings"])


@pytest.mark.parametrize("mode", ["unclear", "disputed"])
def test_unreadable_or_disputed_visual_citation_stays_out_of_both_lists(inspect_review, mode):
    def respond(phase, units, response):
        if phase == "read" and mode == "disputed":
            response["pages"][0]["blocks"][0]["rows"][0][1] = "19"
        if phase == "audit":
            response["unreadablePages"] = [1]
            response["missing"] = {"1": "转录的读数待原页核实。" if mode == "disputed" else "原图无法辨认。"}
            response["findings"] = [_pending(units, 19 if mode == "disputed" else 11)]

    task, meta, _ = inspect_review(respond=respond)
    assert meta["status"] == "partial" and meta["diagnostic"] == diagnostic("image")
    assert meta["submittedUnits"] > meta["reviewedUnits"] > 0
    assert task["coverage"]["pdfVision"]["unreviewedPages"] == [1]
    summary = meta["candidateReview"]
    assert summary["returned"] == summary["rechecks"] == 1
    assert not summary["pending"] and not summary["admitted"]


@pytest.mark.parametrize("status", [401, 402, 403])
def test_first_read_access_error_retains_cause_and_distinguishes_unsent_pages(inspect_review, status):
    def reject(*_):
        raise adapters.ModelRequestError(f"模型服务返回 HTTP {status}。{PRIVATE}")

    task, meta, calls = inspect_review(count=3, respond=reject)
    assert calls == [("read", (1,))]
    assert task["status"] == meta["status"] == "failed" and meta["allRequestsFailed"]
    assert meta["diagnostic"] == diagnostic(f"http_{status}")
    assert f"HTTP {status}" in meta["reason"]
    assert meta["submittedUnits"] == meta["reviewedUnits"] == 0
    visual = task["coverage"]["pdfVision"]
    assert visual["unreviewedPages"] == [1, 2, 3] and visual["failedPages"] == [1]
    assert [d["status"] for d in visual["details"]] == ["failed", "skipped", "skipped"]
    assert all("HTTP" not in d["reason"] for d in visual["details"][1:])


@pytest.mark.parametrize("code, attempts", [
    ("http_429", 3), ("http_503", 3), ("timeout", 3),
    ("truncated", 1), ("sensitive", 1),
])
def test_read_failure_preserves_retry_policy_and_the_successful_text_pass(
        inspect_review, code, attempts):
    def reject_read(phase, units, response):
        if phase == "read":
            if code == "timeout":
                raise TimeoutError(PRIVATE)
            raise adapters.ModelRequestError(diagnostic(code)["title"] + PRIVATE)

    task, meta, calls = inspect_review(respond=reject_read)
    assert calls == [("read", (1,))] * attempts + [("text", ()), ("synthesis", ())]
    assert meta["status"] == "partial" and not meta.get("allRequestsFailed")
    assert meta["diagnostic"] == diagnostic(code)
    assert meta["reviewedUnits"] == meta["submittedUnits"] > 0
    visual = task["coverage"]["pdfVision"]
    assert visual["coveredTextBatches"] == 0 and visual["unreviewedPages"] == [1]
    assert visual["details"][0]["reason"] == diagnostic(code)["title"]


@pytest.mark.parametrize("pages", [1, 4])
def test_failed_audit_preserves_transcription_and_prior_batch_candidates(inspect_review, pages):
    def reject_last(phase, units, response):
        if phase == "audit":
            if pages in response["checkedPages"]:
                raise adapters.ModelRequestError("HTTP 402 " + PRIVATE)
            response["findings"] = [_pending(units)]

    task, meta, calls = inspect_review(count=pages, respond=reject_last)
    assert len(calls) == pages + (pages + 2) // 3
    assert task["status"] == ("failed" if pages == 1 else "partial")
    assert bool(task.get("resultId")) == (pages > 1)
    assert meta["status"] == ("failed" if pages == 1 else "partial")
    assert meta["diagnostic"] == diagnostic("http_402") and bool(meta.get("allRequestsFailed")) == (pages == 1)
    assert meta["submittedUnits"] > meta["reviewedUnits"]
    assert len(meta["candidateReview"]["pending"]) == int(pages > 1)
    visual = task["coverage"]["pdfVision"]
    assert visual["coveredTextBatches"] == int(pages > 1)
    assert visual["transcribedPages"] == list(range(1, pages + 1))
    assert visual["unreviewedPages"] == visual["unreviewedTextPages"] == list(calls[-1][1])
    assert "HTTP 402" in visual["details"][-1]["reason"]


@pytest.mark.parametrize("raw, code", [
    (None, None), (" \n", "empty_text"), (PRIVATE, "invalid_json"),
    ('{"pages":[]}', "image"), (PRIVATE + '{"pages":[]}', "invalid_json"),
    (FENCE + "json\n" + FENCE + "json\n{}\n" + FENCE + "\n" + FENCE, "invalid_json"),
])
def test_read_stage_requires_a_single_json_document_and_explicit_page_ids(
        inspect_review, monkeypatch, raw, code):
    original = adapters.LocalModelGateway.complete_pdf

    def wrapped(self, *args, **kwargs):
        answer = original(self, *args, **kwargs)
        if raw is not None and "pages" in json.loads(answer["content"]):
            return {"content": raw}
        return {"content": "\ufeff" + FENCE + "JSON\n" + answer["content"] + "\n" + FENCE}

    monkeypatch.setattr(adapters.LocalModelGateway, "complete_pdf", wrapped)
    task, meta, calls = inspect_review()
    if code:
        assert len(calls) == 5 and meta["diagnostic"] == diagnostic(code)
        assert meta["status"] == "partial" and task["coverage"]["pdfVision"]["failedPages"] == [1]
    else:
        assert len(calls) == 3 and meta["status"] == "completed" and "diagnostic" not in meta


def test_cached_error_text_is_rebuilt_from_a_known_code_only():
    receipt = {"status": "failed", "reason": PRIVATE, "diagnostic": {
        "code": "http_402", "title": PRIVATE, "advice": SECRET,
    }}
    assert _receipt_diagnostic(receipt) == diagnostic("http_402")
    assert _receipt_diagnostic({**receipt, "status": "skipped"}) == diagnostic("skipped")
    del receipt["diagnostic"]
    assert _receipt_diagnostic(receipt) == diagnostic("unknown")
