"""Authorized PDF attachment scans, durable locators and fail-closed replay."""
from pathlib import Path
import sys
from types import SimpleNamespace

import pymupdf
import pytest

sys.path[:0] = [str(Path(__file__).parents[1] / "papercheck"), str(Path(__file__).parent)]
from material_cases import word
from test_full_review import MAIN, answer, command, model, prepare, start
from test_material_review import citation, intake
from server import docxparse, ocr, material_ocr, review_scope, source_coverage
from server.ai.chapters import ReviewPaused
from server.chat_evidence import Evidence, Unavailable
from server.locator import load_locator_index
from server.material_read import read_material
from server.results import query_results
from server.store import Store

SIDE = "附件/检查结果.pdf"
TEXT = "Review result 108"
ANNOT = "PRIVATE_ANNOT_3035"


def files(*, mixed=False):
    with pymupdf.open() as image, pymupdf.open() as doc:
        drawing = image.new_page(width=360, height=250)
        drawing.insert_text((15, 75), TEXT)
        data = drawing.get_pixmap().tobytes("png")
        native = doc.new_page(width=360, height=250)
        native.insert_text((10, 55), "Report body")
        scan = doc.new_page(width=360, height=250)
        scan.insert_image(scan.rect, stream=data)
        scan.add_freetext_annot((10, 140, 240, 165), ANNOT)
        if mixed:
            other = doc.new_page(width=360, height=250)
            other.insert_image(other.rect, stream=data)
            other.insert_text((13, 144), "Different text in layer")
            doc.new_page(width=360, height=250)
        return {MAIN: word("报告", ["结果见附件。"]), SIDE: doc.tobytes(deflate=True)}


@pytest.fixture
def vision(monkeypatch):
    for module in (docxparse, material_ocr, source_coverage, review_scope):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="darwin"))
    calls = []
    state = SimpleNamespace(calls=calls)
    def read(page, *args, **kwargs):
        assert list(page.annots()) == []
        assert not page.get_text("text").strip()
        calls.append(page.number + 1)
        return state.value
    state.value = ocr.Reading(lines=[ocr.Observation(TEXT, pymupdf.Rect(10, 60, 150, 75), .93)])
    monkeypatch.setattr(ocr, "read_page", read)
    return state


def comment(packet):
    result = answer(packet)
    if packet["targets"][0]["kind"] != "material":
        return result
    for row in packet["units"]:
        if row.get("source") != "ocr":
            continue
        rid = row["id"]
        result["findings"].append(dict(targetId=rid, category="复核数值", severity="Warning",
            minTier="strict", reason="请核对扫描文字与原页。", related=[],
            source={"id": rid, "quote": row["text"]}))
        next(r for r in result["receipts"] if r["id"] == rid)["verdict"] = "issue"
    return result


def test_authorized_scan_history_and_verified_page(tmp_path, model, vision):
    service, draft, view = prepare(tmp_path, files())
    assert view["materialOcr"] and view["files"][1]["ocrPages"] == [2]
    assert not vision.calls and not model.requests and not view["gaps"]
    assert any("本机识别" in item["reason"] for item in view["warnings"])
    assert ANNOT not in str(view)
    model.respond = comment
    task = start(service, draft)
    assert task["status"] == "completed" and vision.calls == [2]
    assert ANNOT not in str(model.requests)
    packet, = [r for p in model.requests if p["targets"][0]["kind"] == "material"
               for r in p["units"] if r.get("source") == "ocr"]
    assert packet["position"] == "第 2 页 OCR 文字块 1" and not packet["lineNumberReliable"]
    assert packet["page"] == 2 and packet["confidence"] == .93
    assert packet["text"] == TEXT and "image" not in packet
    meta = task["coverage"]["materials"]["files"][0]["ocr"]
    assert (meta["pages"], meta["failedPages"], meta["blocks"]) == ([2], [], 1)
    row, = task["findings"]
    source = row["source"]
    assert source["source"] == "ocr" and not source["lineNumberReliable"]
    assert source["pageNo"] == 2 and source["confidence"] == .93
    store = Store(service.store.root)
    task = store.verify_task_ownership("pilot", task["taskId"])
    unit = load_locator_index(store, "pilot", task["documentVersion"]).get_unit(source["locationId"])
    assert (unit.pageNo, unit.confidence, unit.source) == (2, .93, "ocr")
    opened = query_results(store, "pilot", task["taskId"], task["resultId"], "strict")
    context, = opened["contexts"][row["id"]]
    assert context["found"] and context["focus"] == TEXT
    ev = Evidence(store, task)
    visible = ev.view(original=source)
    assert visible["image"].startswith("iVBOR") and visible["excerpt"] == TEXT
    for changed in (dict(task, scopeGrant="changed"), dict(task, materialOcr=False),
                    dict(task, wordTablesVersion=1)):
        assert [r.text for r in Evidence(store, changed)._material(1)] == ["Report body"]
    cache = store.cache_dir("pilot") / task["documentVersion"] / ("reference-ocr-" + meta["digest"] + ".json")
    assert ANNOT not in cache.read_text(encoding="utf8")
    cache.chmod(0o600)
    cache.write_bytes(cache.read_bytes().replace(b"108", b"118"))
    with pytest.raises(Unavailable):
        ev.guard()
    with pytest.raises(Unavailable):
        Evidence(store, task).view(original=source)
    assert [r.text for r in Evidence(store, task)._material(1)] == ["Report body"]
    assert vision.calls == [2]


@pytest.mark.parametrize("failure", ["unavailable", "uncertain", "confidence", "empty", "storage"])
def test_unreadable_or_unsaved_is_a_gap(tmp_path, model, vision, failure, monkeypatch):
    if failure == "unavailable":
        vision.value = ocr.Reading(status="unavailable", detail="PRIVATE_TOOL_DIAGNOSTIC")
    elif failure == "uncertain":
        vision.value.uncertain = list(vision.value.lines)
    elif failure == "confidence":
        vision.value.lines[0].confidence = .29
    elif failure == "empty":
        vision.value = ocr.Reading(lines=[])
    else:
        def fail(*args, **kwargs):
            raise OSError("PRIVATE_TOOL_DIAGNOSTIC")
        monkeypatch.setattr(material_ocr, "publish_file", fail)
    service, draft, view = prepare(tmp_path, files())
    task = start(service, draft)
    assert task["status"] == "partial"
    assert task["coverage"]["fullReview"]["gaps"] and vision.calls == [2]
    assert "PRIVATE_TOOL_DIAGNOSTIC" not in str(task)
    assert TEXT not in str(model.requests)
    assert task["coverage"]["materials"]["files"][0]["rows"] == 1
    if failure != "storage":
        assert task["coverage"]["materials"]["files"][0]["ocr"]["failedPages"] == [2]


def test_partial_and_mixed_scans_retain_gaps(tmp_path, model, vision):
    suspicious = ocr.Observation("PRIVATE_LOW", pymupdf.Rect(10, 125, 160, 141), .38)
    vision.value.lines.append(suspicious)
    service, draft, view = prepare(tmp_path, files(mixed=True))
    assert view["files"][1]["ocrPages"] == [2]
    assert any(g["location"] == "第 3 页" for g in view["gaps"])
    task = start(service, draft)
    assert task["status"] == "partial" and vision.calls == [2]
    meta = task["coverage"]["materials"]["files"][0]["ocr"]
    assert meta["partialPages"] == [2] and meta["blocks"] == 1
    assert all(k in str(model.requests) for k in ("Different text in layer", TEXT))
    assert "PRIVATE_LOW" not in str(model.requests)
    assert all(f"第 {p} 页" in str(task["coverage"]["fullReview"]["gaps"]) for p in [2, 3, 4])


def test_suggestions_limited_and_earlier_versions_never_start_ocr(tmp_path, model, vision):
    sample = files()
    src = tmp_path / "ref"
    src.write_bytes(sample[SIDE])
    for kw in ({}, {"preview": True}, {"legacy": True}, {"word_tables_version": 1}):
        doc = read_material(src, SIDE, **kw)
        assert len(doc["rows"]) == 1 and doc["limited"]
    service, (draft,) = intake(tmp_path, sample,
        [{"main": MAIN, "references": [SIDE], "modelCallLimit": 24}])
    assert "materialOcr" not in draft
    task = start(service, draft)
    assert task["coverage"]["fullReview"]["gaps"] and not vision.calls
    assert TEXT not in str(model.requests)
    for candidate in (dict(task, materialOcr=True), dict(task, materialOcr=True, modelCallLimit="all"),
                      dict(task, wordTablesVersion=1, materialOcr=True, modelCallLimit="all")):
        assert material_ocr.review_ocr(service.store, candidate, SIDE, lambda: None) is None
    assert not vision.calls


def test_repair_reuses_frozen_scan(tmp_path, model, vision):
    service, draft, view = prepare(tmp_path, files())
    def incomplete(packet):
        result = answer(packet)
        result["receipts"] = [r for r in result["receipts"] if r["id"] != "R1_2"]
        return result
    model.respond = incomplete
    original = start(service, draft)
    assert original["status"] == "partial" and vision.calls == [2]
    model.respond = answer
    new = review_scope.disposition(service, command(original, "repair", ["R1_2"]))
    task = start(service, new)
    assert task["status"] == "completed" and vision.calls == [2]
    assert task["coverage"]["materials"]["files"][0]["ocr"]["pages"] == [2]
    assert Evidence(service.store, task)._material(1)[1].text == TEXT and vision.calls == [2]


def test_pause_honored_before_recognition(tmp_path, model, vision):
    service, draft, _ = prepare(tmp_path, files())
    task = service.store.verify_task_ownership("pilot", draft["taskId"])
    def pause():
        raise ReviewPaused()
    from server.material_batches import reference_sources
    (file, _), = reference_sources(service.store, task)
    permit = material_ocr.review_ocr(service.store, task, SIDE, pause)
    with pytest.raises(ReviewPaused):
        read_material(file, SIDE, pdf_ocr=permit)
    assert not vision.calls and not model.requests


def test_reference_scan_does_not_show_the_same_page_of_the_main_pdf(tmp_path, model, vision):
    name = "正文/报告.pdf"
    with pymupdf.open() as main:
        for page in (1, 2):
            main.new_page().insert_text((80, 150), f"Native report {page}")
        raw = main.tobytes()
    service, (draft,) = intake(tmp_path, {name: raw, SIDE: files()[SIDE]},
        [{"main": name, "references": [SIDE], "modelCallLimit": "all"}])
    args = {"projectId": "pilot", "taskId": draft["taskId"], "includeHidden": False}
    receipt = review_scope.scope(service, args)
    review_scope.scope(service, dict(args, fingerprint=receipt["fingerprint"]), authorize=True)
    model.respond = comment
    task = start(service, draft)
    row, = task["findings"]
    source = citation(service.store, task, row)["source"]
    assert source["detail"]["pageNo"] == 2 and "previewDpi" not in source
    assert source["detail"]["materialPath"] == SIDE
    assert Evidence(service.store, task).view(original=row["source"])["image"].startswith("iVBOR")
    assert vision.calls == [2]


def test_eligibility_bound_to_selected_file_and_platform(tmp_path, model, vision, monkeypatch):
    service, draft, _ = prepare(tmp_path, files())
    task = service.store.verify_task_ownership("pilot", draft["taskId"])
    from server.material_batches import reference_sources
    (selected, _), = reference_sources(service.store, task)
    permit = material_ocr.review_ocr(service.store, task, SIDE, lambda: None)
    assert permit and material_ocr.review_ocr(service.store, task, "其他.pdf", lambda: None) is None
    assert not read_material(selected, "其他.pdf", pdf_ocr=permit)["rows"]
    alternate = tmp_path / "different.pdf"
    alternate.write_bytes(files(mixed=True)[SIDE])
    assert not read_material(alternate, SIDE, pdf_ocr=permit)["rows"]
    for module in (material_ocr, source_coverage, review_scope):
        monkeypatch.setattr(module, "sys", SimpleNamespace(platform="win32"))
    assert not material_ocr.review_ocr(service.store, task, SIDE, lambda: None)
    simulated = dict(task)
    simulated.pop("materialOcr")
    review_scope.prepare_readers(simulated)
    assert "materialOcr" not in simulated
    assert not vision.calls and not model.requests
