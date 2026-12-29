"""Independent acceptance of opt-in PDF review rounds with generated source pages.

Stub the provider transport and inject controlled OCR observations or rendering
errors where required. Exercise the real parser, gateway validation, review workers,
receipt journal, locator and saved-result reads in a temporary project.
"""

import base64
import json
from pathlib import Path
import re
import sys

import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, ocr, pdfvision
from server.ai.pdf_review import _pack, _validate_values, _visual_expected, page_evidence
from server.ai.vision_records import _join_continuations
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


PROJECT = "independent"
MODEL = "session-synthetic"
SECRET = "offline-fixture-credential"


def _table(page):
    return {
        "kind": "table",
        "label": f"Table {page}. Population",
        "columns": ["Group", "Count"],
        "rows": [["Control group", str(10 + page)], ["Test group", str(30 + page)]],
    }


def _create_pdf(path, count, enrolled):
    with pymupdf.open() as pdf:
        for n in range(1, count + 1):
            page = pdf.new_page(width=420, height=500)
            page.insert_text(
                (50, 65), f"Control group enrolled {enrolled if n == 1 else 10 + n} patients at week 8."
            )
            table = _table(n)
            page.insert_text((50, 120), table["label"])
            for x in (50, 190, 330):
                page.draw_line((x, 130), (x, 220))
            for y in (130, 160, 190, 220):
                page.draw_line((50, y), (330, y))
            for i, row in enumerate([table["columns"], *table["rows"]]):
                for j, value in enumerate(row):
                    page.insert_text((55 + 140 * j, 149 + 30 * i), value)
        pdf.save(path)


@pytest.fixture
def review(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "1")
    profile = adapters._Profile(
        "https://api.deepseek.com/v1/chat/completions",
        "deepseek-flash",
        SECRET,
        remote=True,
        verified=True,
    )
    monkeypatch.setattr(adapters, "_profiles", {MODEL: profile})
    store = Store(tmp_path / "store")
    service = SnapshotService(store)
    service.create_project(PROJECT)
    orchestrator = Orchestrator(store)

    def run(
        *,
        count=1,
        enrolled=11,
        respond=None,
        pause_at=None,
        limit=24,
        scan=False,
        while_paused=None,
        create_pdf=_create_pdf,
        legacy=False,
    ):
        source = tmp_path / "generated.pdf"
        create_pdf(source, count, enrolled)
        if scan:
            with pymupdf.open(source) as original, pymupdf.open() as raster:
                for page in original:
                    png = page.get_pixmap(dpi=120).tobytes("png")
                    target = raster.new_page(width=page.rect.width, height=page.rect.height)
                    target.insert_image(target.rect, stream=png)
                source = tmp_path / "scan.pdf"
                raster.save(source)
            monkeypatch.setattr(
                ocr,
                "read_page",
                lambda *a, **kw: ocr.Reading(
                    status="unavailable", detail="本例模拟本机 OCR 暂不可用", attempts=1
                ),
            )
        options = {} if legacy else {"pdf_vision": True, "model_call_limit": limit}
        task, created = service.create_review(PROJECT, "once", str(source), MODEL, **options)
        assert created
        service.record_doc_history(task)
        calls, pictures = [], []

        def reply(selected, request, timeout, *, pdf_vision=False):
            system, user = request["messages"]
            content = user["content"]
            units = json.loads(content[0]["text"] if pdf_vision else content)["units"]
            expected = re.search(r"checkedPages 应为 (\[.*?\])", system["content"])
            if pdf_vision and not expected:
                phase = "read"
                pages = [int(u["id"][1:]) for u in units]
                result = {
                    "pages": [{"id": f"U{n}", "status": "ok", "blocks": [_table(n)]} for n in pages]
                }
            else:
                phase = "audit"
                pages = json.loads(expected[1]) if expected else []
                result = {"findings": [], "checkedPages": pages}
            calls.append((phase, tuple(pages)))
            if pdf_vision:
                pictures.append((pages, [part["image_url"]["url"] for part in content[1:]]))
            if len(calls) == pause_at:
                orchestrator.request_interrupt(PROJECT, task["taskId"])
            if respond:
                respond(phase, units, result)
            return {"content": json.dumps(result, ensure_ascii=False)}

        monkeypatch.setattr(adapters.LocalModelGateway, "_post", staticmethod(reply))
        done = orchestrator.start_review(PROJECT, task["taskId"])
        if pause_at:
            assert done["status"] == "interrupted" and not done.get("resultId")
            assert len(calls) == pause_at
            if while_paused:
                while_paused(store.cache_dir(PROJECT) / done["documentVersion"])
            done = Orchestrator(store).resume_review(PROJECT, task["taskId"])
        assert done["coverage"]["modelReview"]["calls"] == len(calls) <= limit
        originals = {}
        for pages, images in pictures:
            assert len(pages) <= len(images) <= 3
            for number, image in zip(pages, images):
                if number not in originals:
                    originals[number] = pdfvision.render_png(source, number)
                assert base64.b64decode(image.split(",", 1)[1]) == originals[number]
        return store, done, calls

    return run


def _evidence(store, task, number, preview=False):
    query = {key: [task[key]] for key in ("taskId", "resultId", "documentVersion")}
    query["page"] = [str(number)]
    if preview:
        query["preview"] = ["page"]
    return page_evidence(store, ResultService(store), PROJECT, query)


def _reference(units, text, quote, value=None):
    found = next(u for u in units if text in u["text"])
    ref = {"id": found["id"], "quote": quote}
    if value is not None:
        ref["value"] = str(value)
    return ref


def _vision_findings(task):
    return [f for f in task.get("findings", []) if f.get("ruleId") == "MODEL-PDF-VISION"]


def test_preexisting_flash_configuration_without_new_round_consent_sends_text_only(review):
    store, task, calls = review(legacy=True)
    assert calls == [("audit", ())]
    assert "pdfVision" not in task and "pdfVision" not in task["coverage"]
    assert task["coverage"]["permissions"]["inferenceFields"] == ["units", "context"]
    assert not (store.cache_dir(PROJECT) / task["documentVersion"] / "pdf-vision").exists()
    with pytest.raises(ApiError):
        _evidence(store, task, 1)


@pytest.mark.parametrize("enrolled,explicit", [(11, False), (11, True), (12, False), (12, True)])
def test_real_count_difference_survives_but_equal_counts_do_not(review, enrolled, explicit):
    def reply(phase, units, result):
        if phase == "audit":
            result["findings"].append(
                {
                    "category": "前后矛盾",
                    "source": _reference(
                        units, "Control group ｜ 11", "Control group ｜ 11", 11 if explicit else None
                    ),
                    "related": [
                        _reference(
                            units,
                            "enrolled",
                            f"Control group enrolled {enrolled} patients",
                            enrolled if explicit else None,
                        )
                    ],
                    "reason": "同一对照组，表中与正文的患者数量不同，请核对。",
                }
            )

    store, task, calls = review(enrolled=enrolled, respond=reply)
    assert calls == [("read", (1,)), ("audit", (1,))]
    assert _evidence(store, task, 1)["blocks"] == [_table(1)]
    issues = _vision_findings(task)
    assert len(issues) == int(enrolled != 11)
    if issues:
        source = issues[0]["source"]
        assert source["pageNo"] == 1 and source["extractedBy"] == "vision"
        assert source["excerpt"] == "Control group ｜ 11" and "line" not in source
        assert issues[0]["related"][0]["excerpt"] == f"Control group enrolled {enrolled} patients"


@pytest.mark.parametrize("other", ["native_row", "independent_prose"])
def test_misread_number_is_not_evidence_of_a_manuscript_conflict(review, other):
    def reply(phase, units, result):
        if phase == "read":
            result["pages"][0]["blocks"][0]["rows"][0][1] = "19"
        else:
            related = (
                [
                    _reference(units, "Control group  11", "11", 11),
                    _reference(units, "Control group  11", "Control group"),
                ]
                if other == "native_row"
                else [_reference(units, "enrolled", "Control group enrolled 11 patients", 11)]
            )
            result["findings"].append(
                {
                    "category": "前后矛盾",
                    "source": _reference(units, "Control group ｜ 19", "Control group ｜ 19", 19),
                    "related": related,
                    "reason": "同一对照组，两处患者数量不同，请核对。",
                }
            )

    store, task, _ = review(respond=reply)
    assert _evidence(store, task, 1)["blocks"][0]["rows"][0][1] == "19"
    assert not _vision_findings(task)
    assert task["coverage"]["pdfVision"]["status"] != "completed"


@pytest.mark.parametrize("missing", ["row", "number"])
def test_omitted_native_table_values_make_the_transcript_incomplete(review, missing):
    def reply(phase, units, result):
        if phase == "read":
            rows = result["pages"][0]["blocks"][0]["rows"]
            if missing == "row":
                rows.pop()
            else:
                rows[0][1] = ""

    store, task, _ = review(respond=reply)
    visual = task["coverage"]["pdfVision"]
    assert visual["reviewedPages"] == [] and visual["unreviewedPages"] == [1]
    assert visual["status"] == "partial" and task["status"] == "partial"
    rows = _evidence(store, task, 1)["blocks"][0]["rows"]
    assert rows == (
        [["Control group", "11"]] if missing == "row" else [["Control group", ""], ["Test group", "31"]]
    )


def test_wrong_table_number_never_marks_the_source_table_as_fully_checked(review):
    def reply(phase, units, result):
        if phase == "read":
            result["pages"][0]["blocks"][0]["label"] = "Table 99. Population"

    store, task, _ = review(respond=reply)
    visual = task["coverage"]["pdfVision"]
    assert visual["reviewedPages"] == [] and visual["unreviewedPages"] == [1]
    assert visual["status"] != "completed" and task["status"] != "completed"


def test_history_rejects_swapped_cached_page_images_or_restores_the_original(review):
    store, task, _ = review(count=2)
    adapters._forget_profile(MODEL)
    assert _evidence(store, task, 1)["blocks"] == [_table(1)]
    first = _evidence(store, task, 1, preview=True)
    second = _evidence(store, task, 2, preview=True)
    original = first.read_bytes()
    assert original != second.read_bytes()
    first.write_bytes(second.read_bytes())
    try:
        preview = _evidence(store, task, 1, preview=True)
    except ApiError as exc:
        assert exc.http_status in (404, 409)
    else:
        assert preview.read_bytes() == original


@pytest.mark.parametrize("pause_at", [1, 4, 5])
def test_resume_reuses_both_passes_and_publishes_only_one_result(review, pause_at):
    store, task, calls = review(count=3, pause_at=pause_at)
    assert calls == [("read", (1,)), ("read", (2,)), ("read", (3,)), ("audit", (1, 2)), ("audit", (3,))]
    assert task["coverage"]["pdfVision"]["reviewedPages"] == [1, 2, 3]
    assert _evidence(store, task, 3)["blocks"] == [_table(3)]
    assert len(list(store.results_dir(PROJECT).glob("*.json"))) == 1
    assert sum(e["eventType"] == "results_finalized" for e in task["events"]) == 1


def test_resume_during_transient_failure_repairs_only_that_call(review):
    first = True

    def reply(phase, units, result):
        nonlocal first
        if first:
            first = False
            raise TimeoutError(SECRET)

    store, task, calls = review(count=3, pause_at=1, respond=reply)
    assert calls.count(("read", (1,))) == 2
    assert len(calls) == 6 and len(set(calls)) == 5
    assert task["coverage"]["pdfVision"]["reviewedPages"] == [1, 2, 3]
    assert all(SECRET not in p.read_text() for p in store.root.rglob("*.json"))


def test_long_continuation_can_fit_exactly_at_the_call_ceiling():
    plan = {
        i: {"regions": [{"kind": "table", "label": "1", "continuesFrom": i - 1}]} for i in range(1, 25)
    }
    plan[1]["regions"][0].pop("continuesFrom")
    assert _pack(plan, 24, 12) == [(i, i + 1) for i in range(1, 25, 2)]


def test_call_limit_is_shared_and_pages_without_both_receipts_stay_visible(review):
    def reverse(phase, units, result):
        if phase == "read":
            result["pages"].reverse()

    store, task, calls = review(count=25, limit=24, respond=reverse)
    assert task["status"] == "partial" and len(calls) == 24
    visual = task["coverage"]["pdfVision"]
    read = {n for phase, pages in calls if phase == "read" for n in pages}
    audited = {n for phase, pages in calls if phase == "audit" for n in pages}
    assert read and audited and read & audited
    assert visual["reviewedPages"] == sorted(read & audited)
    assert visual["unreviewedPages"] == sorted(set(range(1, 26)) - (read & audited))
    assert visual["transcribedPages"] == sorted(read)
    assert visual["estimatedCalls"] > visual["limit"] == visual["calls"] == 24
    for n in (1, 2):
        assert _evidence(store, task, n)["blocks"] == [_table(n)]


def test_damaged_worker_receipt_on_resume_does_not_reset_the_spent_budget(review):
    def truncate(folder):
        (folder / "agent-receipts" / "vision-00001.json").write_text("{incomplete")

    _, task, calls = review(count=25, limit=24, pause_at=16, while_paused=truncate)
    visual = task["coverage"]["pdfVision"]
    assert len(calls) <= 24 and visual["calls"] == len(calls)
    assert visual["status"] != "completed" and visual["unreviewedPages"]


@pytest.mark.parametrize("code,other", [("14-2", "14-1"), ("1a", "1b"), ("S1A", "S1B"), ("A.1", "A.2")])
def test_full_printed_table_number_distinguishes_sibling_tables(code, other):
    entry = {"kinds": ["table"], "regions": [{"kind": "table", "label": code.upper()}]}
    block = _table(1)
    record = {"status": "ok", "blocks": [block]}
    block["label"] = f"Table {code}. Population"
    assert _visual_expected(entry, record)
    block["label"] = f"Table {other}. Population"
    assert not _visual_expected(entry, record)


@pytest.mark.parametrize("number", ["11", "11.2"])
def test_english_full_stop_preserves_numeric_evidence(number):
    ref = {"quote": f"Control group mean was {number}.", "value": number}
    related = {"quote": "Control group ｜ 12", "value": "12"}
    _validate_values([ref, related])
    with pytest.raises(ValueError):
        _validate_values([{**ref, "value": "1"}, related])


@pytest.mark.parametrize("week,expected", [(1, True), (8, False)])
def test_continuation_checks_printed_timepoint_before_inheriting_row(week, expected):
    first = {
        "kind": "table",
        "columns": ["Group", "Week 1"],
        "rows": [["Control", "10"]],
        "label": "Table 1",
    }
    second = {"kind": "table", "columns": ["Group", f"Week {week}"], "rows": [["", "20"]], "label": ""}
    records = {1: {"blocks": [first]}, 2: {"blocks": [second]}}
    plan = {2: {"regions": [{"kind": "table", "continuesFrom": 1, "label": "1"}]}}
    _join_continuations(records, plan)
    assert (second.get("continuedRow") == "Control") is expected
    assert second["rows"] == [["", "20"]]


@pytest.mark.parametrize("state", ["ok", "empty", "unclear"])
def test_image_only_draft_needs_readable_evidence_to_publish_a_result(review, state):
    def reply(phase, units, result):
        if phase == "read" and state != "ok":
            result["pages"][0].update(status=state, blocks=[])

    store, task, calls = review(scan=True, respond=reply)
    assert task["coverage"]["readablePageCount"] == 0
    visual = task["coverage"]["pdfVision"]
    if state == "ok":
        assert calls == [("read", (1,)), ("audit", (1,))]
        assert visual["reviewedPages"] == [1] and visual["coveredTextBatches"] == 1
        assert _evidence(store, task, 1)["blocks"] == [_table(1)]
    else:
        assert task["status"] == "failed" and not task.get("resultId")
        assert not list(store.results_dir(PROJECT).glob("*.json"))
        assert visual["reviewedPages"] == [] and visual["transcribedPages"] == []


def test_incomplete_cache_at_aggregation_cannot_make_a_false_clean_result(review):
    def truncate(folder):
        (folder / "pdf-vision" / "page-0001.json").write_text("{incomplete")

    store, task, calls = review(pause_at=2, while_paused=truncate)
    assert calls == [("read", (1,)), ("audit", (1,))]
    visual = task["coverage"]["pdfVision"]
    if task["status"] == "completed":
        assert _evidence(store, task, 1)["blocks"] == [_table(1)]
        assert visual["status"] == "completed"
    else:
        assert task["status"] in ("partial", "failed")
        assert visual["status"] != "completed" and visual["reason"]


def test_two_page_batch_preserves_verified_finding_on_the_readable_page(review):
    def reply(phase, units, result):
        if phase == "audit":
            result["unreadablePages"] = [2]
            result["findings"] = [
                {
                    "category": "前后矛盾",
                    "source": _reference(units, "Control group ｜ 11", "Control group ｜ 11", 11),
                    "related": [_reference(units, "enrolled", "Control group enrolled 12 patients", 12)],
                    "reason": "同一对照组，表中与正文的患者数量不同，请核对。",
                }
            ]

    _, task, _ = review(count=2, enrolled=12, respond=reply)
    visual = task["coverage"]["pdfVision"]
    assert visual["reviewedPages"] == [1] and visual["unreviewedPages"] == [2]
    assert task["status"] == "partial"
    assert [f["source"]["pageNo"] for f in _vision_findings(task)] == [1]


def test_missing_second_pass_page_acknowledgement_is_repaired_once(review):
    once = True

    def reply(phase, units, result):
        nonlocal once
        if phase == "audit" and once:
            once = False
            result.pop("checkedPages")

    _, task, calls = review(count=2, respond=reply)
    assert calls == [("read", (1,)), ("read", (2,)), ("audit", (1, 2)), ("audit", (1, 2))]
    assert task["coverage"]["pdfVision"]["reviewedPages"] == [1, 2]


def test_authentication_failure_stops_before_other_pages_or_audits(review):
    def reject(phase, units, result):
        raise adapters.ModelRequestError("模型服务返回 HTTP 401。")

    store, task, calls = review(count=3, respond=reject)
    assert calls == [("read", (1,))]
    assert task["status"] == "failed" and not task.get("resultId")
    assert task["coverage"]["pdfVision"]["reviewedPages"] == []
    assert not list(store.results_dir(PROJECT).glob("*.json"))


def test_local_page_render_error_does_not_count_as_model_traffic_or_drop_other_pages(
    review, monkeypatch
):
    original = pdfvision.render_png

    def render(snapshot, page, bbox=None):
        if page == 1:
            raise ValueError("本例模拟页图渲染失败")
        return original(snapshot, page, bbox)

    monkeypatch.setattr(pdfvision, "render_png", render)
    _, task, calls = review(count=3)
    visual = task["coverage"]["pdfVision"]
    assert visual["calls"] == sum(bool(pages) for _, pages in calls)
    assert visual["reviewedPages"] == [2, 3] and visual["unreviewedPages"] == [1]
    assert task["status"] == "partial" and "模型输出格式无效" not in visual["reason"]


def test_timepoint_cannot_supply_a_missing_patient_count_discrepancy():
    refs = [{"quote": "Control group ｜ 11"}, {"quote": "Control group enrolled 11 patients at week 8."}]
    with pytest.raises(ValueError):
        _validate_values(refs, "前后矛盾", "同一对照组的患者数量不同，请核对。")


def test_a_fragment_after_a_thousands_separator_is_not_the_printed_value():
    with pytest.raises(ValueError):
        _validate_values(
            [
                {"quote": "Control group ｜ 1,200", "value": "200"},
                {"quote": "Control group enrolled 11 patients", "value": "11"},
            ]
        )


@pytest.mark.parametrize("layout", ["column", "paired", "missing"])
def test_flow_tracks_duplicate_counts_on_separate_branches(review, monkeypatch, layout):
    caption = "Figure 2 Patient disposition"
    labels = [("N=24", 160, 80), ("N=12", 55, 140), ("N=12", 277, 140)]

    def create_pdf(path, count, enrolled):
        with pymupdf.open() as pdf, pymupdf.open() as art:
            diagram = art.new_page(width=400, height=240)
            for label, x, y in labels:
                diagram.insert_text((x, y), label)
            for x in (70, 292):
                diagram.draw_line((175, 90), (x, 120))
            page = pdf.new_page()
            page.insert_text((60, 98), caption)
            page.insert_image((60, 110, 460, 350), stream=diagram.get_pixmap().tobytes())
            pdf.save(path)

    observations = [
        ocr.Observation(label, pymupdf.Rect(x + 60, y + 100, x + 90, y + 110), 0.9)
        for label, x, y in labels
    ]
    monkeypatch.setattr(ocr, "read_image", lambda *a, **kw: ocr.Reading(observations, attempts=1))
    monkeypatch.setattr(ocr, "read_page", lambda *a, **kw: ocr.Reading(status="unavailable", attempts=1))
    rows = [["Randomised", "24"], ["Treatment", "12"], ["Placebo", "12"]]
    if layout == "paired":
        rows = [["Randomised", "N=24"], ["Treatment N=12", "Placebo N=12"]]
    if layout == "missing":
        rows.pop()
    block = {"kind": "figure", "label": caption, "columns": ["Group", "N"], "rows": rows}

    def reply(phase, units, result):
        if phase == "read":
            result["pages"][0]["blocks"] = [block]

    store, task, calls = review(create_pdf=create_pdf, respond=reply)
    assert calls == [("read", (1,)), ("audit", (1,))]
    assert _evidence(store, task, 1)["blocks"] == [block]
    visual = task["coverage"]["pdfVision"]
    if layout == "missing":
        assert visual["unreviewedPages"] == [1] and visual["status"] == "partial"
    else:
        assert visual["reviewedPages"] == [1] and visual["status"] == "completed"
        assert visual["details"][0]["verifiedFlowLabels"] == 3
