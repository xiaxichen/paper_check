"""Real on-device Vision checks. Set PAPERCHECK_REQUIRE_OCR=1 in macOS release QA."""

from io import BytesIO
import os
from pathlib import Path
import sys
from zipfile import ZipFile

from docx import Document
from docx.shared import Inches
from openpyxl import load_workbook
import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "papercheck"))

from server import ocr
from server.browser import evidence, preview_path
from server.exporter import export_to_docx, export_to_xlsx
from server.locator import LocatorQuery, load_locator_index, validate_anchors
from server.orchestrator import Orchestrator
from server.pdfparse import PDFParseEngine
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store
from read_3033_config_fixture import claim, review_model


@pytest.fixture(scope="module", autouse=True)
def vision():
    with pymupdf.open() as sample:
        p = sample.new_page(width=240, height=125)
        p.insert_text((30, 75), "Sample 246", fontsize=24)
        png = p.get_pixmap(dpi=150).tobytes("png")
        try:
            _, words = ocr._recognize(png, p.rect)
        except ocr.OCRUnavailable as exc:
            if os.getenv("PAPERCHECK_REQUIRE_OCR") == "1":
                raise
            pytest.skip(f"当前环境无法使用本机 Vision，{exc}")
    assert any("246" in word.text for word in words)


def _review(base, path, answers=None):
    before = path.read_bytes(), path.stat().st_mtime_ns
    store = Store(base / "isolated")
    snapshots = SnapshotService(store)
    snapshots.create_project("local")
    calls = []
    with review_model(answers, calls) as model:
        record, _ = snapshots.create_review("local", "q", str(path), model)
        service = ResultService(store)
        task = Orchestrator(store, service).start_review("local", record["taskId"])
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert task["coverage"]["modelReview"]["calls"] == len(calls) >= 2
    idx = load_locator_index(store, "local", task["documentVersion"])
    assert not any(a["problems"] for a in validate_anchors(task["findings"], LocatorQuery(idx)))
    return store, service, task


def _lighting_answers(packet):
    """Known A-fixture positions. A separate B-fixture receives explicit clear receipts."""
    if packet["targets"][0]["kind"] != "main":
        return
    units = packet["units"]
    for row in units:
        if row.get("cellQuotes",{}).get("3") == "84":
            yield claim(row["id"], {"id":row["id"],"quote":"84","column":3},category="合计")
    for text, category, reason in (
            ("18/24", "合格率", "请核对原文中的合格率。"),
            ("25%", "降幅", "请核对灯具降幅。"),
            ("逐月下降", "趋势", "请回查 3 月至 4 月的图示变化。")):
        source = next((u for u in units if text in u["text"].replace(" ","")), None)
        if source:
            yield claim(source["id"], {"id":source["id"],"quote":source["text"]},
                        category=category, reason=reason)
    caption = next((u for u in units if "用水量" in u["text"]), None)
    axis = next((u for u in units if u.get("page") == 3 and "kWh" in u["text"]), None)
    if caption and axis:
        yield claim(caption["id"], {"id":caption["id"],"quote":caption["text"]},
                    category="图题冲突", reason="图题标为用水量，纵轴标为 kWh。",
                    related=[{"id":axis["id"],"quote":axis["text"]}])


def _diagnostic_answer(packet):
    if packet["targets"][0]["kind"] != "main":
        return
    caption = next((u for u in packet["units"] if "群体预测值" in u["text"]), None)
    axis = next((u for u in packet["units"] if "IPRED" in u["text"]), None)
    if caption and axis:
        yield claim(caption["id"], {"id":caption["id"],"quote":caption["text"]},
                    category="图题冲突", reason="题注写 PRED，横轴标为 IPRED。",
                    related=[{"id":axis["id"],"quote":"IPRED"}])


@pytest.mark.parametrize("text", [
    "Clinical safety set 46 participants",
    "Clinical satety set 46 participants",
    "Clinical saftey set 74 participants",
    "Unexpected typoo safty 61 participants",
    "Preliminary safety cohort 83 adults",
    "Local satety revievv 97 records",
    "Fine print affects 54.36% of cases",
    "PPK PRED IPRED 125/100 AUC",
])
def test_english_vision_raw_letters_without_spell_correction(text):
    # The signed-app acceptance test sends the PNG directly to the helper.
    with pymupdf.open() as document:
        page = document.new_page(width=650, height=125)
        page.insert_text((28, 74), text, fontsize=31)
        png = page.get_pixmap(matrix=pymupdf.Matrix(2, 2)).tobytes()
        _, lines = ocr._recognize(png, page.rect)
    observed, = lines
    assert observed.text == text and not observed.uncertain
    assert observed.bbox.contains(pymupdf.Point(120, 61))
    if observed.raw_text:
        assert observed.raw_text != text
        assert len(observed.raw_text) == len(text)
        for original, checked in zip(observed.raw_text, text):
            assert original == checked or (original.isalpha() and checked.isalpha())


def test_mixed_chinese_english_keeps_first_pass_and_numbers():
    with pymupdf.open() as document:
        page = document.new_page(width=650, height=180)
        page.insert_text((28, 65), "累计抽检 37 份记录。", fontsize=24, fontname="china-s")
        page.insert_text((28, 134), "Transfer profile 112 records", fontsize=26)
        _, lines = ocr._recognize(page.get_pixmap(dpi=170).tobytes(), page.rect)
    assert any("37" in l.text and "抽检" in l.text for l in lines)
    assert any("112" in l.text for l in lines)
    assert all(not l.raw_text and not l.uncertain for l in lines)


def _proof(store, service, task, finding):
    params = {k: [task[k]] for k in ("resultId", "projectId", "documentVersion")}
    params["findingId"] = [finding["id"]]
    return evidence(store, service, task["taskId"], params)


def _scan(source, path, dpi, pages, gray=False, quality=0):
    with pymupdf.open(source) as src, pymupdf.open() as dst:
        for p in src:
            if p.number + 1 in pages:
                scan = dst.new_page(width=p.rect.width, height=p.rect.height)
                pix = p.get_pixmap(dpi=dpi, colorspace=pymupdf.csGRAY if gray else pymupdf.csRGB)
                data = pix.tobytes("jpg", jpg_quality=quality) if quality else pix.tobytes("png")
                scan.insert_image(scan.rect, stream=data)
                assert not scan.get_text()
            else:
                dst.insert_pdf(src, from_page=p.number, to_page=p.number)
        dst.save(path)
    return path


@pytest.mark.parametrize("letter", ["A", "B"])
@pytest.mark.parametrize("dpi,pages,gray,quality", [
    (0, [], False, 0), (150, [1, 2, 3], False, 0), (200, [1, 2, 3], False, 0),
    (150, [2], False, 0), (200, [2], False, 0), (150, [1, 2, 3], True, 0),
    (180, [1, 2, 3], False, 81), (200, [1, 2, 3], True, 90),
])
def test_actual_table_and_plot_pixels(tmp_path, letter, dpi, pages, gray, quality):
    source = ROOT / "tests/fixtures/lighting" / f"园区照明跟踪报告-{letter}.pdf"
    if not source.exists():
        pytest.skip("可选 QA02 合成照明稿未分发")
    path = _scan(source, tmp_path / "page-study.pdf", dpi, pages, gray, quality)
    store, service, task = _review(tmp_path, path, _lighting_answers if letter == "A" else None)
    # The text-only fixture saw the axes and table, not the graph pixels.
    assert task["status"] == "partial", task.get("restrictedNote")
    chart_gaps = [g for g in task["coverage"]["fullReview"]["gaps"] if "原图线条" in g["reason"]]
    assert len(chart_gaps) == 1 and chart_gaps[0]["location"] == "第 3 页 · 图 1"
    idx = PDFParseEngine(store).load_index("local", task["documentVersion"])
    assert idx.coverage["ocrPages"] == pages
    assert idx.coverage["lineNumberFallbackPages"] == pages
    assert [p.pageNo for p in idx.pages] == [1, 2, 3]
    page = idx.pages[1]
    t1, t2 = page.tables
    assert t1.tableLabel == "1" and t2.tableLabel == "2"
    assert [r[-1] for r in t1.data[1:4]] == ["32", "26", "23"]
    assert t1.data[-1] == ["合计", "108", "84" if letter == "A" else "81"]
    assert t2.data[-1] == ["合计", "10,800", "9,000"]
    sample, = [line for line in page.textLines if "18/24" in line.text.replace(" ", "")]
    assert sample.source == ("ocr" if pages else "text")
    assert bool(sample.bodyLineNo) == (not pages)
    axis, = [l for l in idx.pages[2].textLines if l.axis == "y"]
    assert axis.zone == "figure" and axis.source == "ocr" and "kWh" in axis.text
    assert axis.bbox.y1 < idx.pages[2].figures[0]["visual"]["plotBbox"]["y0"]
    if letter == "B":
        assert task["findings"] == []
        return
    by_category = {f["category"]: f for f in task["findings"]}
    assert all(f["ruleId"] == "MODEL-REVIEW" for f in task["findings"])
    assert len(task["findings"]) == 5
    assert set(by_category) == {"合计","合格率","降幅","图题冲突","趋势"}
    assert "3 月至 4 月" in by_category["趋势"]["reason"]
    table = _proof(store, service, task, by_category["合计"])["source"]
    assert table["excerpt"] == "84" and table["detail"]["pageNo"] == 2
    assert table["detail"]["bbox"] == t1.cellBboxes[4][2]
    sample_row = by_category["合格率"]
    if pages:
        assert "lineNo" not in sample_row["source"] and "line" not in sample_row["source"]
    cap = by_category["图题冲突"]
    assert cap["severity"] == "Error" and "纵轴" in cap["reason"] and "kWh" in cap["reason"]
    proof = _proof(store, service, task, cap)
    assert "用水量" in proof["source"]["excerpt"]
    related = proof["related"][0]
    assert related["detail"]["axis"] == "y" and related["detail"]["pageNo"] == 3
    assert related["detail"]["bbox"] == axis.bbox.to_dict()
    assert related["locationId"] != proof["source"]["locationId"]
    assert preview_path(store, proof, related["locationId"]).is_file()


def _diagnostic(text):
    with pymupdf.open() as doc:
        p = doc.new_page(width=418, height=243)
        p.draw_polyline([(42, 20), (42, 193), (396, 193)], width=1.6)
        for x, y in [(66, 166), (110, 116), (153, 140), (212, 113), (267, 87), (343, 62)]:
            p.draw_circle((x, y), 3.1, fill=(.06, .14, .24))
        p.insert_text((7, 19), "DV", fontsize=14)
        p.insert_text((180, 224), text, fontsize=19, fontname="hebo")
        return p.get_pixmap(dpi=165).tobytes("png")


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
@pytest.mark.parametrize("axis_name,expected", [("IPRED", True), ("PRED", False)])
def test_diagnostic_title_vs_independent_axis_and_preview(tmp_path, fmt, axis_name, expected):
    path = tmp_path / ("model." + fmt)
    image = _diagnostic(axis_name)
    heading = "群体药代动力学诊断报告"
    caption = "图 4 群体预测值 PRED 与观测值"
    statement = "诊断结果详见图 4。"
    if fmt == "docx":
        doc = Document()
        doc.add_heading(heading, level=1)
        doc.add_picture(BytesIO(image), width=Inches(5.6))
        doc.add_paragraph(caption)
        doc.add_paragraph(statement)
        doc.save(path)
    else:
        with pymupdf.open() as doc:
            p = doc.new_page()
            p.insert_text((54, 72), heading, fontname="china-s", fontsize=14)
            p.insert_image((65, 97, 483, 340), stream=image)
            p.insert_text((126, 371), caption, fontname="china-s", fontsize=12)
            p.insert_text((54, 424), statement, fontname="china-s", fontsize=12)
            doc.save(path)
    store, service, task = _review(tmp_path, path, _diagnostic_answer if expected else None)
    hits = [f for f in task["findings"] if f["category"] == "图题冲突"]
    assert len(hits) == int(expected)
    if expected:
        hit, = hits
        assert hit["severity"] == "Error" and hit["ruleId"] == "MODEL-REVIEW"
        proof = _proof(store, service, task, hit)
        assert "PRED" in proof["source"]["excerpt"]
        axis = proof["related"][0]
        assert axis["detail"]["axis"] == "x" and axis["excerpt"] == "IPRED"
        assert axis["locationId"] != proof["source"]["locationId"]
        assert "横轴" in axis["displayText"]
        assert preview_path(store, proof, axis["locationId"]).read_bytes().startswith(b"\x89PNG")
        args = store, "local", task["taskId"], task["resultId"], "relaxed"
        export_to_docx(*args, tmp_path / "review.docx")
        export_to_xlsx(*args, tmp_path / "review.xlsx")
        with ZipFile(tmp_path / "review.docx") as word:
            text = word.read("word/document.xml").decode()
            assert "IPRED" in text and "横轴" in text
        workbook = load_workbook(tmp_path / "review.xlsx", read_only=True)
        text = str(list(workbook.active.values))
        workbook.close()
        assert "IPRED" in text and "横轴" in text


def test_embedded_two_panel_figure_avoids_assigning_single_axis(tmp_path):
    path = tmp_path / "dual.docx"
    with pymupdf.open() as charts:
        p = charts.new_page(width=845, height=248)
        for x0, name in [(0, "IPRED"), (425, "PRED")]:
            p.insert_image((x0, 0, x0+418, 243), stream=_diagnostic(name))
        image = p.get_pixmap(dpi=155).tobytes("png")
    doc = Document()
    doc.add_picture(BytesIO(image), width=Inches(6))
    doc.add_paragraph("图 9 诊断图 PRED 与观测值")
    doc.add_paragraph("详见图 9。")
    doc.save(path)
    _, _, task = _review(tmp_path, path)
    assert not [r for r in task["findings"] if r["category"] == "图题冲突"]
    assert "多面板" in task["restrictedNote"]


def test_real_scan_with_incomplete_hidden_text_layer(tmp_path):
    path = tmp_path / "hidden.pdf"
    native_text = "Sample 273."
    with pymupdf.open() as draft, pymupdf.open() as scan:
        orig = draft.new_page()
        orig.insert_text((48, 87), native_text, fontsize=18)
        orig.insert_text((48, 160), "剂量记录 19 mg。", fontsize=16, fontname="china-s")
        dest = scan.new_page()
        dest.insert_image(dest.rect, stream=orig.get_pixmap(dpi=180).tobytes("png"))
        dest.insert_text((48, 87), native_text, fontsize=18, render_mode=3)
        scan.save(path)
    store, _, task = _review(tmp_path, path)
    page, = PDFParseEngine(store).load_index("local", task["documentVersion"]).pages
    assert page.ocr["mode"] == "mixed" and page.ocr["droppedDuplicates"] == 1
    assert [(l.source, "273" in l.text) for l in page.textLines] == [("text", True), ("ocr", False)]
    assert "19" in page.textLines[-1].text


def test_real_low_resolution_image_reports_failed_coverage(tmp_path):
    source = ROOT / "tests/fixtures/lighting/园区照明跟踪报告-A.pdf"
    if not source.exists():
        pytest.skip("可选 QA02 合成照明稿未分发")
    path = tmp_path / "thumbnail.pdf"
    with pymupdf.open(source) as draft, pymupdf.open() as scan:
        pix = draft[1].get_pixmap(dpi=150)
        pix.shrink(3)
        dest = scan.new_page()
        dest.insert_image(dest.rect, stream=pix.tobytes("png"))
        scan.save(path)
    index = PDFParseEngine(Store(tmp_path / "private")).parse_document(path, "local", "v", "r")
    page, = index.pages
    assert page.status == "restricted" and page.ocr["retried"] == 2
    assert not page.textLines and not index.coverage["readablePageCount"]
