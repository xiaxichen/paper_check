"""Windows OCR protocol, local execution and evidence tests using synthetic data."""

from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from docx import Document
import numpy as np
import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "papercheck"))

from server import ocr, ocr_figures, ocr_process, ocr_rapid as rapid
from server.docxparse import DocxParseEngine
from server.pdfparse import PDFParseEngine
from server.store import Store


@pytest.fixture(autouse=True)
def windows(monkeypatch):
    monkeypatch.setattr(ocr, "WINDOWS", True)


def _response(text="读数 83", **kw):
    return json.dumps({"revision": rapid.REVISION, "lines": [
        {"text": text, "confidence": .98761, "bbox": [.2, .4, 1.1, .6], **kw}
    ]}, ensure_ascii=False).encode()


def test_bundled_interpreter_minimal_environment_and_region(monkeypatch, tmp_path):
    exe = tmp_path / "随包 解释器" / "python.exe"
    exe.parent.mkdir()
    exe.touch()
    monkeypatch.setattr(sys, "executable", str(exe.with_name("pythonw.exe")))
    for key in ("PAPERCHECK_OCR_HELPER", "HTTPS_PROXY", "PAPERCHECK_API_KEY", "PYTHONPATH"):
        monkeypatch.setenv(key, "sensitive")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    roots = []

    def run(cmd, **options):
        assert cmd == [str(exe.resolve()), "-IB", "-m", "server.ocr_rapid"]
        assert options["input"] == b"synthetic" and options["timeout"] == 45
        assert options["stderr"] == subprocess.DEVNULL
        env = options["env"]
        assert "sensitive" not in str(env) and "PYTHONPATH" not in env
        assert env["SystemDrive"] == "C:" and env["PATH"].endswith(r";C:\Windows\System32")
        assert env["ORT_DISABLE_TELEMETRY"] == "1" and env["OPENCV_OPENCL_RUNTIME"] == "disabled"
        home = options["cwd"]
        assert all(env[key] == home for key in ("HOME", "USERPROFILE", "TEMP", "TMP", "APPDATA", "LOCALAPPDATA"))
        scratch = Path(home)
        assert scratch.is_dir() and not list(scratch.iterdir())
        roots.append(scratch)
        (scratch / "ephemeral").write_text("temporary")
        return SimpleNamespace(stdout=_response())

    monkeypatch.setattr(subprocess, "run", run)
    revision, lines = ocr._recognize(b"synthetic", pymupdf.Rect(25, 60, 125, 160))
    assert revision == rapid.REVISION
    assert lines[0].text == "读数 83" and lines[0].confidence == .988
    assert lines[0].bbox == pymupdf.Rect(45, 100, 125, 120)
    assert len(roots) == 1 and not roots[0].exists()


def test_process_reused_only_within_draft_and_closed_on_error(monkeypatch):
    # Exercise real binary pipes, independently of any installed OCR models.
    child = """
import json, os, sys
assert sys.flags.isolated and sys.dont_write_bytecode
assert sys.argv[1:] == ["--stream"]
assert "PAPERCHECK_API_KEY" not in os.environ
count = 0
while header := sys.stdin.buffer.read(4):
    png = sys.stdin.buffer.read(int.from_bytes(header))
    assert png == bytes([0, 10, 13, 26, 255])
    count += 1
    body = json.dumps({"revision":1, "lines":[{"text":str(count), "bbox":[0,0,1,1], "confidence":1}]}).encode()
    sys.stdout.buffer.write(len(body).to_bytes(4) + body)
    sys.stdout.buffer.flush()
"""
    monkeypatch.setenv("PAPERCHECK_API_KEY", "sensitive")
    monkeypatch.setattr(ocr_process, "command", lambda: [sys.executable, "-IB", "-c", child])
    def read():
        _, words = ocr._recognize(bytes([0, 10, 13, 26, 255]), pymupdf.Rect(0, 0, 40, 40))
        return words[0].text
    with ocr.document_session():
        session = ocr._document.get()[1]
        assert not session
        assert read() == "1"
        with pytest.raises(RuntimeError):
            with ocr.document_session():
                nested = ocr._document.get()[1]
                assert read() == "1"
                raise RuntimeError
        assert nested["worker"].child.poll() == 0 and not Path(nested["home"]).exists()
        assert read() == "2" and Path(session["home"]).exists()
    assert session["worker"].child.poll() == 0 and not Path(session["home"]).exists()


def test_deadline_covers_blocked_stdin_and_reaps_process(monkeypatch):
    cmd = [sys.executable, "-IB", "-c", "import time; time.sleep(20)"]
    monkeypatch.setattr(ocr_process, "command", lambda: cmd)
    monkeypatch.setattr(ocr_process, "TIMEOUT", .15)
    with ocr.document_session():
        with pytest.raises(ocr.OCRUnavailable, match="超时"):
            ocr._recognize(b"x" * (4 * 1024 * 1024), pymupdf.Rect(0, 0, 40, 40))
        session = ocr._document.get()[1]
    assert session["worker"].child.poll() is not None and not Path(session["home"]).exists()


def test_worker_failure_is_scoped_to_image_but_missing_model_is_scoped_to_draft(monkeypatch):
    # A broken image may kill a worker. Later pages still get a fresh try,
    # whereas a proven bad installation must not be relaunched on every page.
    codes = iter([1, rapid.INIT_FAILED])
    launches = []

    def command():
        code = next(codes)
        launches.append(code)
        return [sys.executable, "-IB", "-c", f"import sys; sys.exit({code})"]

    monkeypatch.setattr(ocr_process, "command", command)
    with ocr.document_session():
        for index in range(3):
            with pytest.raises(ocr.OCRUnavailable) as problem:
                ocr._recognize(b"png", pymupdf.Rect(0, 0, 40, 40))
            if index:
                assert "校验失败" in str(problem.value)
    assert launches == [1, rapid.INIT_FAILED]


def test_stream_initializes_once_and_rejects_invalid_frames(monkeypatch):
    calls = []

    def load():
        calls.append("init")
        return object()

    monkeypatch.setattr(rapid, "_load_model", load)
    monkeypatch.setattr(rapid, "recognize", lambda model, data: {"input": data.decode()})
    framed = b"".join(len(data).to_bytes(4) + data for data in (b"one", b"two"))
    out = BytesIO()
    rapid._serve(BytesIO(framed), out, True)
    out.seek(0)
    assert calls == ["init"]
    assert [json.loads(out.read(int.from_bytes(out.read(4))))["input"] for _ in range(2)] == ["one", "two"]
    assert not out.read()
    for invalid in (b"\0", (rapid.MAX_PNG + 1).to_bytes(4), b"\0\0\0\x10a"):
        with pytest.raises(ValueError):
            rapid._serve(BytesIO(invalid), BytesIO(), True)
    assert calls == ["init"]


@pytest.mark.parametrize("payload", [
    b"internal: private-folder", b"\xff", b'{"revision":true,"lines":[]}',
    b'{"revision":1,"lines":{}}', b'{"revision":999,"lines":[]}',
    b'{"revision":1,"lines":[{}]}', _response(check={"reads": 12}),
])
def test_failed_protocol_never_echoes_payload(monkeypatch, payload):
    monkeypatch.setattr(ocr_process, "single", lambda *_: payload)
    with pytest.raises(ocr.OCRUnavailable, match="格式异常") as problem:
        ocr._recognize(b"x", pymupdf.Rect(0, 0, 10, 10))
    assert "private-folder" not in str(problem.value)


def test_missing_corrupt_and_relocated_assets_fail_closed(monkeypatch, tmp_path):
    root = (tmp_path / "离线 模型").resolve()
    asset = root / "models" / "weights.onnx"
    asset.parent.mkdir(parents=True)
    monkeypatch.setattr(rapid, "ASSETS", {"models/weights.onnx": hashlib.sha256(b"locked").hexdigest()})
    with pytest.raises(ValueError, match="missing"):
        rapid._check_assets(root)
    asset.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="integrity"):
        rapid._check_assets(root)
    asset.write_bytes(b"locked")
    rapid._check_assets(root)
    if os.name != "nt":
        other = asset.rename(root / "outside")
        asset.symlink_to(other)
        with pytest.raises(ValueError):
            rapid._check_assets(root)
    for event in ("socket.getaddrinfo", "socket.connect", "subprocess.Popen", "os.system"):
        with pytest.raises(PermissionError):
            rapid._offline(event, ())
    with pytest.raises(PermissionError):
        rapid._no_download()


def test_transformed_quadrilaterals_scores_and_invalid_boxes():
    quad = [(21.2, 63), (111, 51), (95, 44.5), (20, 40)]
    result = SimpleNamespace(
        txts=("  表2  ", "NaN", "bad score", "outside", "degenerate", "bad box"),
        scores=(.962, float("nan"), 1.2, .8, .7, .9),
        boxes=(quad, quad, quad, [(200, 0)] * 4, [(20, 20)] * 4, [(1, float("nan"))] * 4),
    )
    (block,) = rapid._blocks(result, 100, 100)
    assert block.record(100, 100) == {"text": "表2", "confidence": .962, "bbox": [.2, .4, 1, .63]}
    with pytest.raises(ValueError):
        rapid.recognize(None, b"https://example.invalid/image")
    bomb = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + (9000).to_bytes(4) * 2 + b"\0" * 9
    with pytest.raises(ValueError):
        rapid.recognize(None, bomb)


class _Votes:
    def __init__(self, *items):
        self.items = iter(items)

    def recognize_txt(self, crops):
        assert len(crops) == 1 and crops[0].size
        text, score = next(self.items)
        return SimpleNamespace(txts=(text,), scores=(score,))


@pytest.mark.parametrize("number", ["83", "833", "83 3"])
def test_overlap_requires_two_corroborating_crops_and_preserves_true_repeats(number):
    blocks = [rapid.Block("Preliminary safety cohort 83", .9999, (37, 72, 852, 183)),
              rapid.Block("3 adults", .9965, (801, 89, 1016, 167))]
    wanted = f"Preliminary safety cohort {number} adults"
    votes = _Votes((wanted, .9998), (wanted, .9971))
    (result,) = rapid._verify(votes, np.zeros((250, 1300, 3)), blocks)
    assert result.text == wanted and result.box == (37, 72, 1016, 183) and not result.uncertain
    assert result.score == .9971
    assert [b["text"] for b in result.check["parts"]] == [b.text for b in blocks]


@pytest.mark.parametrize("second", [("Cohort 833 adults", 1), ("Cohort 83 adults", .4)])
def test_disputed_overlap_isolated_from_usable_body(second):
    blocks = [rapid.Block("Cohort 83", .99, (10, 10, 112, 32)),
              rapid.Block("3 adults", .99, (100, 10, 175, 31))]
    words = rapid._verify(_Votes(("Cohort 83 adults", 1), second), np.zeros((60, 190, 3)), blocks)
    assert len(words) == 2 and all(word.uncertain for word in words)
    assert not rapid._supported("Cohort 83", "3 adults", "Cohort 84 adults")


def test_table_cells_and_ambiguous_numerals_keep_their_own_coordinates():
    blocks = [rapid.Block("37", .99, (10, 10, 32, 30)),
              rapid.Block("37", .99, (38, 10, 60, 30)),
              rapid.Block("III", .77, (10, 48, 32, 68))]
    result = rapid._verify(_Votes(("111", 1), ("111", 1)), np.zeros((72, 72, 3)), blocks)
    assert [(v.text, v.box[0], v.uncertain) for v in result] == [
        ("37", 10, False), ("37", 38, False), ("III", 10, True)]


def test_weak_decimal_requires_consensus_on_distinct_pixel_crops(monkeypatch):
    seen = []

    def reread(model, crop):
        seen.append(crop.shape)
        return next(model)

    monkeypatch.setattr(rapid, "_reread", reread)
    for other, uncertain in [("54.36%", False), ("54.86%", True)]:
        block = rapid.Block("54.36%", .45, (0, 0, 80, 24))
        model = iter([("54.36%", .99), (other, .97)])
        (result,) = rapid._verify(model, np.zeros((24, 80, 3)), [block])
        assert result.uncertain is uncertain and result.text == "54.36%"
        assert seen[-1] != seen[-2]


def test_raster_failure_keeps_native_axis_and_reports_partial_coverage(monkeypatch):
    monkeypatch.setattr(ocr_figures, "plot_frames", lambda *_: [pymupdf.Rect(10, 10, 90, 70)])
    monkeypatch.setattr(ocr, "read_image", lambda *_: ocr.Reading(
        status="unavailable", detail="本机 OCR 组件缺失", attempts=1))
    axis = ocr.Observation("PRED", pymupdf.Rect(35, 82, 65, 91), 1, source="text")
    visual = ocr_figures._visual(None, pymupdf.Rect(0, 0, 100, 100), "图 1 预测值",
                                 [axis], retained=[], raster=True)
    assert visual["status"] == "restricted" and "OCR" in visual["detail"]
    assert visual["ocr"]["status"] == "unavailable"
    assert [l["text"] for l in visual["axisLabels"]] == ["PRED"]


def test_detached_caption_requires_visible_matching_gap():
    label = rapid.Block("图", .999, (5, 10, 25, 30))
    title = rapid.Block("诊断图", .999, (55, 12, 123, 29))
    image = np.full((60, 130, 3), 255, dtype=np.uint8)
    assert rapid._caption(None, image, label, title) is None
    image[15:25, 30:32] = 0
    assert rapid._caption(_Votes(("2", .99), ("图1 诊断图", 1)), image, label, title) is None
    result = rapid._caption(_Votes(("1", .99), ("图1 诊断图", 1)), image, label, title)
    assert result.text == "图1 诊断图" and result.check["kind"] == "caption"


def _raster(tmp_path):
    path = tmp_path / "纯图 表格.pdf"
    with pymupdf.open() as original, pymupdf.open() as scan:
        p = original.new_page(width=400, height=480)
        p.insert_text((40, 90), "Table 2. Measurements", fontsize=13)
        for y in (100, 130, 260):
            p.draw_line((40, y), (350, y), width=.55)
        for y, row in [(122, ("Group", "N", "Mean")), (152, ("Group A",)),
                       (177, ("Male", "111", "54.36")), (202, ("Female", "37", "47.1")),
                       (227, ("Other", "37", "42.2")), (252, ("End", "12", ""))]:
            for x, value in zip((44, 190, 281), row):
                p.insert_text((x, y), value, fontsize=12)
        dest = scan.new_page(width=p.rect.width, height=p.rect.height)
        dest.insert_image(dest.rect, stream=p.get_pixmap(dpi=150).tobytes("png"))
        scan.save(path)
    return path


def test_pure_scan_table_keeps_group_rows_uncertain_cell_and_blank_tail(tmp_path, monkeypatch):
    path = _raster(tmp_path)
    observations = [ocr.Observation("Table 2. Measurements", pymupdf.Rect(40, 75, 210, 92), .98)]
    for y, row in [(122, ("Group", "N", "Mean")), (152, ("Group A",)),
                   (177, ("Male", "III", "54.36")), (202, ("Female", "37", "47.1")),
                   (227, ("Other", "37", "42.2")), (252, ("End", "12"))]:
        for x, value in zip((44, 190, 281), row):
            check = {"kind": "number", "reads": [["III", .8], ["111", .6]]} if value == "III" else {}
            observations.append(ocr.Observation(value, pymupdf.Rect(x, y-12, x+45, y+2), .9,
                                                uncertain=bool(check), check=check))
    monkeypatch.setattr(ocr, "_recognize", lambda *_: (rapid.REVISION, observations))
    engine = PDFParseEngine(Store(tmp_path / "private"))
    index = engine.parse_document(path, "probe", "v", "task")
    (page,) = index.pages
    (table,) = page.tables
    assert table.tableLabel == "2" and table.source == "ocr" and (table.rows, table.cols) == (6, 3)
    assert table.data[1] == ["Group A", "", ""]
    assert table.data[2] == ["Male", "", "54.36"] and table.cellBboxes[2][1] is None
    assert table.data[-1] == ["End", "12", ""] and table.cellBboxes[-1][-1] is None
    assert [row[1] for row in table.data[3:5]] == ["37", "37"]
    assert page.ocr["engine"] == "RapidOCR" and page.ocr["regions"][0]["localRereads"] == 2
    assert page.status == "restricted" and page.restrictedAreas[0].retried == 2
    assert page.ocrChecks[0]["text"] == "III" and "III" not in json.dumps(index.coverage)
    assert page.ocrChecks[0]["bbox"] == page.restrictedAreas[0].bbox.to_dict()
    assert engine.load_index("probe", "v").to_dict() == index.to_dict()


def test_service_failure_marks_coverage_and_recovers_without_old_cache(tmp_path, monkeypatch):
    path = _raster(tmp_path)
    engine = PDFParseEngine(Store(tmp_path / "private"))

    def unavailable(*args):
        raise OSError("private path or payload")

    monkeypatch.setattr(ocr_process, "DraftWorker", unavailable)
    index = engine.parse_document(path, "probe", "v", "missing")
    region = index.pages[0].ocr["regions"][0]
    assert region["status"] == "unavailable" and region["attempts"] == 1
    assert "private path" not in json.dumps(index.to_dict())
    assert index.pages[0].restrictedAreas[0].reason == "ocr_unavailable"
    word = ocr.Observation("编号 A1B01，实测 12.50 mg，PRED 98", pymupdf.Rect(20, 88, 265, 102), .99)
    monkeypatch.setattr(ocr, "_recognize", lambda *_: (1, [word]))
    fixed = engine.parse_document(path, "probe", "v", "fixed")
    assert fixed.taskId == "fixed" and fixed.pages[0].textLines[0].text == word.text
    assert "短码" in fixed.pages[0].restrictedAreas[0].detail


@pytest.mark.parametrize("kind", ["pdf", "docx"])
def test_new_parses_separate_engines_and_preserve_legacy_reads(tmp_path, monkeypatch, kind):
    path = tmp_path / f"合成 测试.{kind}"
    store = Store(tmp_path / "scratch")
    if kind == "docx":
        doc = Document()
        doc.add_paragraph("Sample 83.")
        doc.save(path)
        engine = DocxParseEngine(store)
    else:
        with pymupdf.open() as doc:
            doc.new_page().insert_text((50, 105), "Sample 83.")
            doc.save(path)
        engine = PDFParseEngine(store)
    monkeypatch.setattr(ocr, "WINDOWS", False)
    old = engine.parse_document(path, "local", "v1", "old")
    monkeypatch.setattr(ocr, "WINDOWS", True)
    assert engine.load_index("local", "v1").to_dict() == old.to_dict()
    current = engine.parse_document(path, "local", "v1", "new")
    assert current.ocrFingerprint == rapid.FINGERPRINT and current.taskId == "new"
    assert engine.parse_document(path, "local", "v1", "again").to_dict() == current.to_dict()
    assert not ocr.cache_matches({"ocrFingerprint": rapid.FINGERPRINT,
                                  "pages": [{"ocr": {"regions": [{"status": "unavailable"}]}}]})
    assert not ocr.cache_matches({"ocrFingerprint": rapid.FINGERPRINT,
                                  "figures": [{"visual": {"ocr": {"status": "unavailable"}}}]})
