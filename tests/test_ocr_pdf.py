"""Offline layout, confidence and restricted-coverage tests with synthetic pages."""

from pathlib import Path
import base64
import json
import subprocess
import sys
from types import SimpleNamespace
from zipfile import ZipFile

import pymupdf
import pytest
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "papercheck"))

from server import adapters, model_settings, ocr
from read_3033_config_fixture import paragraph_opinion, review_model
from server.browser import evidence, preview_path
from server.exporter import export_to_docx, export_to_xlsx
from server.locator import LocatorQuery, build_locator_from_pdf
from server.models import ApiError
from server.ocr_layout import recheck_separators
from server.orchestrator import Orchestrator
from server.pdfparse import Bbox, PDFParseEngine, TextLine
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def review(tmp_path, pdf, quote=None):
    store = Store(tmp_path / "review")
    snapshots = SnapshotService(store)
    snapshots.create_project("demo")
    with review_model(paragraph_opinion(quote)) as model:
        task, _ = snapshots.create_review("demo", "case", str(pdf), model)
        results = ResultService(store)
        done = Orchestrator(store, results).start_review("demo", task["taskId"])
    return store, results, done


def _observation(text, x, y, w, score=.5):
    return ocr.Observation(text, pymupdf.Rect(x, y, x+w, y+12), score)


def _raster(path, *, overlay=None):
    with pymupdf.open() as draft, pymupdf.open() as scan:
        p = draft.new_page(width=350, height=380)
        p.insert_text((40, 100), "Sample with a visible text layer.", fontsize=12)
        p.insert_text((40, 150), "Independent observation.", fontsize=12)
        dest = scan.new_page(width=p.rect.width, height=p.rect.height)
        dest.insert_image(dest.rect, stream=p.get_pixmap(dpi=150).tobytes("png"))
        if overlay:
            dest.insert_text((40, 100), overlay, fontsize=12, render_mode=3)
        scan.save(path)
    return path


def test_geometry_handles_existing_layer_and_identical_values(tmp_path, monkeypatch):
    overlay = "Sample with a visible text layer."
    path = _raster(tmp_path / "mixed.pdf", overlay=overlay)
    original = (path.read_bytes(), path.stat().st_mtime_ns)
    ordered_by_column = [
        _observation("Independent observation.", 40, 138, 143),
        _observation(overlay, 40, 88, 162),
        _observation("表7 分组", 40, 176, 80),
        *[_observation(t, 40, 202+22*n, 35) for n, t in enumerate(["队列", "甲", "乙", "合计"])],
        *[_observation(t, 167, 202+22*n, 27) for n, t in enumerate(["条数", "37", "37", "74"])],
        *[_observation(t, 260, 202+22*n, 27) for n, t in enumerate(["人数", "20", "13", "33"])],
        _observation("weak guess", 40, 317, 62, .10),
    ]
    monkeypatch.setattr(ocr, "_recognize", lambda *a: (3, ordered_by_column))
    engine = PDFParseEngine(Store(tmp_path / "state"))
    result = engine.parse_document(path, "demo", "v1", "task1")
    page, = result.pages
    assert page.status == "ok" and page.ocr["mode"] == "mixed"
    assert page.ocr["droppedDuplicates"] == 1 and not page.lineNumbersReliable
    assert next(l for l in page.textLines if l.text == overlay).source == "text"
    assert all(not l.lineNumberReliable and l.bodyLineNo is None for l in page.textLines)
    table, = page.tables
    assert table.source == "ocr"
    assert table.tableNo == 1 and table.tableLabel == "7" and table.caption == "表7 分组"
    assert table.data == [["队列", "条数", "人数"], ["甲", "37", "20"],
                          ["乙", "37", "13"], ["合计", "74", "33"]]
    assert table.cellBboxes[2][1]["x0"] == 167 and table.cellBboxes[2][1]["y0"] == 246
    assert "weak guess" not in [l.text for l in page.textLines]
    assert engine.load_index("demo", "v1").to_dict() == result.to_dict()
    monkeypatch.setattr(ocr, "_recognize", lambda *a: pytest.fail("duplicate recognition"))
    cached = engine.parse_document(path, "demo", "v1", "task1")
    assert cached.to_dict() == result.to_dict()
    assert original == (path.read_bytes(), path.stat().st_mtime_ns)


def test_two_columns_keep_paragraph_order_and_no_precise_lines(tmp_path, monkeypatch):
    path = _raster(tmp_path / "columns.pdf")
    cols = [
        _observation(f"左侧记录{n}。", 28, y, 113) for n, y in enumerate((75, 98, 121))
    ] + [
        _observation(f"右侧数据{n}。", 198, y, 115) for n, y in enumerate((75, 98, 121))
    ]
    monkeypatch.setattr(ocr, "_recognize", lambda *a: (3, list(reversed(cols))))
    result = PDFParseEngine(Store(tmp_path / "state")).parse_document(path, "demo", "v", "r")
    page, = result.pages
    assert not page.tables
    assert [l.text for l in page.textLines] == [l.text for l in cols]
    query = LocatorQuery(build_locator_from_pdf(result))
    proof = query.locate("loc-pdf-line-1-5")
    assert proof.excerpt == "右侧数据1。" and proof.detail["bbox"]["x0"] == 198
    assert proof.isFallback and not proof.detail["lineNo"] and "行" not in proof.displayText


def test_non_scanned_body_numbers_ignore_running_heads(tmp_path, monkeypatch):
    path = tmp_path / "body.pdf"
    with pymupdf.open() as pdf:
        p = pdf.new_page()
        for y, text in [(32, "Report"), (800, "Page 1"), (104, "First sentence."),
                        (132, "Second sentence."), (164, "Third sentence.")]:
            p.insert_text((60, y), text, fontsize=12)
        pdf.save(path)
    monkeypatch.setattr(ocr, "_recognize", lambda *a: pytest.fail("unexpected OCR"))
    result = PDFParseEngine(Store(tmp_path / "state")).parse_document(path, "demo", "v", "r")
    page, = result.pages
    assert page.lineNumbersReliable
    assert [line.bodyLineNo for line in page.textLines] == [None, 1, 2, 3, None]
    assert not page.ocr and result.coverage["ocrPageCount"] == 0


def test_local_helper_accepts_only_png_and_normalizes_boxes(monkeypatch, tmp_path):
    helper = tmp_path / "helper"
    monkeypatch.setattr(ocr, "_helper", lambda: helper)
    monkeypatch.setenv("UNRELATED_SETTING", "private")
    monkeypatch.setenv("CFFIXED_USER_HOME", str(tmp_path / "personal"))
    monkeypatch.setenv("PAPERCHECK_API_KEY","never-pass-credentials-to-ocr")
    folders=[]

    def recognize(cmd, **options):
        assert cmd == [str(helper)]
        assert options["input"] == b"page bytes"
        assert options["stderr"] == subprocess.DEVNULL
        assert 0 < options["timeout"] <= 60
        env=options["env"]
        assert set(env)=={"PATH","HOME","CFFIXED_USER_HOME","TMPDIR"}
        assert env["PATH"]=="/usr/bin:/bin"
        assert options["cwd"]==env["HOME"]==env["CFFIXED_USER_HOME"]
        assert env["TMPDIR"]==env["HOME"]+"/"
        private = Path(env["HOME"])
        assert private.name.startswith("papercheck-vision-")
        assert private.is_dir() and private.stat().st_mode & 0o777 == 0o700
        assert not list(private.iterdir())
        (private/"diagnostic").write_text("ephemeral")
        folders.append(private)
        return SimpleNamespace(returncode=0, stdout=(
            b'{"revision":3,"lines":[{"text":"Word","confidence":0.5,"bbox":[0.2,0.4,1.1,0.6]}]}'
        ))
    monkeypatch.setattr(subprocess, "run", recognize)
    revision, lines = ocr._recognize(b"page bytes", pymupdf.Rect(25, 60, 125, 160))
    assert revision == 3 and lines[0].bbox == pymupdf.Rect(45, 100, 125, 120)
    ocr._recognize(b"page bytes", pymupdf.Rect(25,60,125,160))
    assert len(set(folders)) == 2 and all(not f.exists() for f in folders)


def test_helper_failure_also_cleans_private_home(monkeypatch,tmp_path):
    monkeypatch.setattr(ocr,"_helper",lambda:tmp_path/"executable")
    opened=[]
    def fail(*args,**kw):
        opened.append(Path(kw["cwd"]))
        raise subprocess.TimeoutExpired(args[0],45)
    monkeypatch.setattr(subprocess,"run",fail)
    with pytest.raises(ocr.OCRUnavailable,match="超时"):
        ocr._recognize(b"page bytes",pymupdf.Rect(0,0,10,10))
    assert len(opened)==1 and not opened[0].exists()


@pytest.mark.parametrize("text,expected",[
    ("Code x115 and arm R2 at 8.04 mg",True),
    ("Code x1I5.", True),
    ("编号：A1B01",True),
    ("label OI01, interpreted separately",True),
    ("Identifier: UM93",False),
    ("PPK PRED IPRED 125/100 AUC",False),
    ("Record AX-102, visit 13 completed",False),
    ("Batch ref M4 set b0b2 12.50 mL",False),
    ("Clinical safety set 46 participants",False),
    ("ID 10542",False),
    ("Code 10mg",False),
])
def test_ambiguous_identifier_in_context_keeps_original(text,expected):
    line=ocr.Observation(text,pymupdf.Rect(0,0,130,10),1.0)
    assert line.ambiguous_code is expected
    assert line.text==text


def test_document_ocr_scope_is_lazy_local_and_cleaned_on_error(monkeypatch,tmp_path):
    monkeypatch.setattr(ocr,"_helper",lambda:tmp_path/"helper")
    observed=[]
    def read(*args,**opts):
        path=Path(opts["cwd"])
        observed.append(path)
        assert path.is_dir() and path.stat().st_mode & 0o777==0o700
        assert str(path)==opts["env"]["CFFIXED_USER_HOME"]
        return SimpleNamespace(returncode=0,stdout=b'{"revision":3,"lines":[]}')
    monkeypatch.setattr(subprocess,"run",read)
    area=pymupdf.Rect(0,0,100,100)
    with ocr.document_session():
        assert not observed
        ocr._recognize(b"part1",area)
        with pytest.raises(RuntimeError):
            with ocr.document_session():
                ocr._recognize(b"another document",area)
                raise RuntimeError("stop")
        assert observed[0].exists() and not observed[1].exists()
        ocr._recognize(b"part2",area)
    assert observed[0]==observed[2] and observed[0]!=observed[1]
    assert not any(p.exists() for p in observed)


def test_numeric_separator_correction_needs_source_glyph_and_two_rereads(monkeypatch):
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for n, text in enumerate(("Amount", "7.452", "8,325", "2,790")):
            page.insert_text((50, 100 + n*38), text, fontsize=20)
        observed = [TextLine(n, text, Bbox.from_tuple(line["bbox"]), source="ocr")
                    for n, (line, text) in enumerate(zip(page.get_text("dict")["blocks"],
                                                        ("Amount", "7.452", "8.325", "2,790")))]
        # The two independent OCR attempts agree on commas everywhere,
        # although the original first value has a real decimal point.
        words = [ocr.Observation(l.text.replace(".", ","), l.bbox.rect(), 1.) for l in observed]
        monkeypatch.setattr(ocr, "read_image", lambda *a, **k: ocr.Reading(words))
        meta = recheck_separators(page, [[l] for l in observed], page.rect)
        assert meta["changed"] == 1 and len(meta["passes"]) == 2
        assert observed[2].rawText == "8.325"
        assert [l.text for l in observed] == ["Amount", "7.452", "8,325", "2,790"]
        observed[2].text = "8.325"
        replies = iter([ocr.Reading(words), ocr.Reading([])])
        monkeypatch.setattr(ocr, "read_image", lambda *a, **k: next(replies))
        assert recheck_separators(page, [[l] for l in observed], page.rect)["changed"] == 0
        assert observed[2].text == "8.325"


def test_upscaled_thumbnail_does_not_count_as_a_readable_page(tmp_path, monkeypatch):
    path = tmp_path / "thumbnail.pdf"
    with pymupdf.open() as source, pymupdf.open() as out:
        p = source.new_page()
        p.insert_text((55, 90), "Crowded tiny letters with few source pixels", fontsize=13)
        s = out.new_page()
        s.insert_image(s.rect, stream=p.get_pixmap(dpi=22).tobytes("png"))
        out.save(path)
    monkeypatch.setattr(ocr, "_recognize", lambda *a: (3, [_observation("Guess", 55, 78, 50, 1.)]))
    idx = PDFParseEngine(Store(tmp_path / "state")).parse_document(path, "demo", "v", "r")
    assert not idx.pages[0].textLines and idx.coverage["readablePageCount"] == 0
    assert idx.pages[0].ocr["retried"] == 2


def test_uncertain_english_region_isolated_and_original_read_preserved(tmp_path, monkeypatch):
    path = _raster(tmp_path / "disagreement.pdf")
    words = [
        ocr.Observation("Study cohort 31", pymupdf.Rect(40, 88, 165, 101), 1.,
                        raw_text="Study conort 31"),
        ocr.Observation("Count 75", pymupdf.Rect(40, 138, 171, 150), .5, uncertain=True),
    ]
    monkeypatch.setattr(ocr, "_recognize", lambda *a: (3, words))
    index = PDFParseEngine(Store(tmp_path / "review")).parse_document(path, "demo", "v", "r")
    page, = index.pages
    assert page.status == "restricted" and index.coverage["readablePageCount"] == 1
    line, = page.textLines
    assert line.rawText == "Study conort 31" and line.text == "Study cohort 31"
    assert page.ocr["regions"][0]["verifiedEnglishChanges"] == 1
    area, = page.restrictedAreas
    assert area.bbox.rect() == words[1].bbox and area.retried == 2
    assert "分歧" in area.detail and area.reason == "ocr_uncertain_text"


def test_ambiguous_alphanumeric_code_is_quoted_without_guessing(tmp_path, monkeypatch):
    path = _raster(tmp_path / "code.pdf")
    word = _observation("Batch rOs7 23.7 mL", 40, 88, 138)
    monkeypatch.setattr(ocr, "_recognize", lambda *a: (3, [word]))
    index = PDFParseEngine(Store(tmp_path / "review")).parse_document(path, "demo", "v", "r")
    page, = index.pages
    assert page.textLines[0].text == word.text and page.status == "restricted"
    assert "短码" in page.restrictedAreas[0].detail
    assert not _observation("IPRED 101 PRED 98", 40, 88, 138).ambiguous_code


def test_unavailable_engine_keeps_native_content_and_hides_paths(tmp_path, monkeypatch):
    path = _raster(tmp_path / "layer.pdf", overlay="Sample with a visible text layer.")
    missing = tmp_path / "private-folder" / "missing-helper"
    monkeypatch.setenv("PAPERCHECK_OCR_HELPER", str(missing))
    store, _, done = review(tmp_path, path)
    assert done["status"] == "partial"
    assert "private-folder" not in done["restrictedNote"]
    assert "OCR" in done["restrictedNote"]
    result = PDFParseEngine(store).load_index("demo", done["documentVersion"])
    assert result.coverage["readablePageCount"] == 1
    assert result.pages[0].restrictedAreas[0].reason == "ocr_unavailable"


def _defocused():
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 74, 96), 0)
    pix.clear_with(238)
    for n in range(8):
        pix.set_rect(pymupdf.IRect(5, 6+n*10, 56, 9+n*10), (224, 224, 224))
    return pix.tobytes("png")


@pytest.mark.parametrize("typo", [True, False])
def test_page_17_retry_and_export_even_when_zero_rows(tmp_path, typo):
    path = tmp_path / "thirty.pdf"
    with pymupdf.open() as pdf:
        for n in range(1, 31):
            page = pdf.new_page(width=225, height=255)
            if n == 17:
                page.insert_image(page.rect, stream=_defocused())
            elif n == 22:
                page.insert_text((32, 95), "样品已验收。。" if typo else "样品已验收。", fontname="china-s")
            else:
                page.insert_text((32, 105), f"Case {n}.")
        pdf.save(path)
    store, _, done = review(tmp_path, path, "样品已验收。。" if typo else None)
    assert done["status"] == "partial"
    assert "第 17 页" in done["restrictedNote"] and "模糊" in done["restrictedNote"]
    area, = done["coverage"]["restrictedPages"]
    assert area["pageNo"] == 17 and area["reasons"][0]["retried"] == 2
    assert done["coverage"]["ocrDetails"][0]["attempts"] == 3
    assert [f["source"]["pageNo"] for f in done["findings"]] == ([22] if typo else [])
    args = store, "demo", done["taskId"], done["resultId"], "strict"
    export_to_docx(*args, tmp_path / "report.docx")
    export_to_xlsx(*args, tmp_path / "report.xlsx")
    with ZipFile(tmp_path / "report.docx") as word:
        text = word.read("word/document.xml").decode()
        assert "第 17 页" in text and "模糊" in text
    workbook = load_workbook(tmp_path / "report.xlsx", read_only=True)
    text = str(list(workbook.active.values))
    workbook.close()
    assert "第 17 页" in text and "模糊" in text


def test_wholly_unreadable_scan_has_no_zero_result(tmp_path):
    path = tmp_path / "empty.pdf"
    with pymupdf.open() as pdf:
        p = pdf.new_page(width=245, height=320)
        p.insert_image(p.rect, stream=_defocused())
        pdf.save(path)
    with pytest.raises(ApiError):
        review(tmp_path, path)
    task, = SnapshotService(Store(tmp_path / "review")).load_tasks("demo")
    assert task["status"] == "failed" and not task.get("resultId")


def test_blurred_chart_is_only_a_coverage_gap(tmp_path):
    path = tmp_path / "limited-chart.pdf"
    with pymupdf.open() as pdf:
        p = pdf.new_page()
        p.insert_image((70, 85, 460, 305), stream=_defocused())
        p.insert_text((145, 336), "图 5 月度指标变化", fontname="china-s")
        p.insert_text((45, 400), "记录详见图 5。样本已采集。。", fontname="china-s")
        pdf.save(path)
    store, results, task = review(tmp_path, path, "样本已采集。。")
    assert task["status"] == "partial"
    assert "图 5" in task["restrictedNote"] and "模糊" in task["restrictedNote"]
    row, = task["findings"]
    assert row["ruleId"] == "MODEL-REVIEW" and row["source"]["excerpt"] == "样本已采集。。"
    args = {k: [task[k]] for k in ("resultId", "projectId", "documentVersion")}
    proof = evidence(store, results, task["taskId"], {**args, "findingId": [row["id"]]})
    assert preview_path(store, proof, proof["source"]["locationId"]).is_file()


@pytest.mark.parametrize("case", ["single", "second", "faint-second", "no-axes", "no-markers"])
def test_greyscale_chart_keeps_all_traces_and_only_the_model_assesses_them(case, tmp_path, monkeypatch):
    with pymupdf.open() as draft:
        p = draft.new_page(width=430, height=204)
        if case != "no-axes":
            p.draw_polyline([(25, 12), (25, 180), (403, 180)], width=1.4)
        points = [(52+76*n, y) for n, y in enumerate((38, 65, 99, 67, 143))]
        p.draw_polyline(points, color=(.2,)*3, width=2.3)
        if case != "no-markers":
            for point in points:
                p.draw_circle(point, 4, fill=(1.,)*3, color=(.2,)*3, width=2.5)
        if case in ("second", "faint-second"):
            shade = .12 if case == "second" else .7
            p.draw_line((52, 136), (356, 48), color=(shade,)*3, width=2.3)
        image = p.get_pixmap(dpi=150, colorspace=pymupdf.csGRAY).tobytes("png")
    monkeypatch.setattr(adapters, "_profiles", {})
    monkeypatch.setattr(model_settings, "check_profile", lambda _: "sent")
    model = model_settings.SavedModels(Store(tmp_path/"profiles")).configure(
        {"endpoint":"https://api.deepseek.com", "model":"deepseek-flash", "apiKey":"synthetic-fixture"})["modelConfigId"]
    task = adapters.model_task_fields(model, pdf_vision=True)
    calls = []
    def fixed(_, request, timeout, *, pdf_vision):
        assert pdf_vision
        parts = request["messages"][1]["content"]
        calls.append(base64.b64decode(parts[1]["image_url"]["url"].split(",")[1]))
        return {"content":json.dumps({"checkedPages":[1], "findings":[],
                                      "unreadablePages":[] if case == "single" else [1]})}
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", staticmethod(fixed))
    payload = {"messages":[{"role":"system","content":"按原始图像判断可读性。"},
                           {"role":"user","content":json.dumps({"units":[{"id":"U1","text":"灰度图"}]})}]}
    answer = adapters.LocalModelGateway(task).complete_pdf(model,payload,[image])
    assert calls == [image]
    result = json.loads(answer["content"])
    assert result["findings"] == [] and result["unreadablePages"] == ([] if case=="single" else [1])
