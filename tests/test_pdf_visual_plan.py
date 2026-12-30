"""Offline regression checks for image selection, local evidence and rendering."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from pathlib import Path
import random
import os
import sys

import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = Path(os.environ.get("PAPERCHECK_PUBLIC_FIXTURES", ROOT))
sys.path.insert(0, str(ROOT / "papercheck"))

from server import ocr
from server.locator import build_locator_from_pdf
from server.orchestrator import Orchestrator
from server.pdf_png import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE, validate_pdf_png
from server.pdfparse import PDFParseEngine
from server.pdfvision import plan_pages, render_png
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def _box(x0, y0, x1, y1):
    return dict(x0=x0, y0=y0, x1=x1, y1=y1)


def _page(n, **kwargs):
    return dict(pageNo=n, width=600, height=800, **kwargs)


def test_plan_includes_only_needed_pages_and_pure_geometry():
    logo = {"bbox": _box(150, 20, 430, 120)}
    footer = {"bbox": _box(55, 738, 560, 770), "data": [["", ""], ["ref", "Page 1/3"]]}
    pages = [
        _page(
            i,
            imageRegions=[logo],
            tables=[footer],
            textLines=[
                dict(text="Figure 4 shows our results.", bbox=_box(80, 200, 430, 218)),
                dict(text="表2中给出了结果。", bbox=_box(80, 225, 380, 238)),
            ],
        )
        for i in range(1, 4)
    ]
    pages += [
        _page(
            4,
            textLines=[dict(text="Table 12 Clinical groups", bbox=_box(50, 100, 340, 114))],
            imageRegions=[{"bbox": _box(50, 116, 540, 280)}, {"bbox": _box(50, 280, 540, 450)}],
            tables=[{"bbox": _box(56, 188, 500, 260)}, {"bbox": _box(66, 310, 535, 370)}],
        ),
        _page(5, ocr={"mode": "scan", "status": "ok"}),
        _page(6, imageRegions=[{"bbox": _box(83, 180, 520, 405)}]),
        _page(7, status="restricted", restrictedAreas=[{"reason": "no_text_no_table"}]),
        _page(8, imageRegions=[{"bbox": _box(80, 180, 120, 220)}]),
        _page(9, multiColumn=True),
        _page(10, status="restricted", restrictedAreas=[{"reason": "ocr_uncertain_text"}]),
        _page(11, tables=[{"tableLabel": "secret caption", "bbox": _box(60, 115, 470, 355)}]),
    ]
    index = {"pages": pages[::-1], "snapshotPath": "/should/never/appear"}
    before = deepcopy(index)
    candidates = plan_pages(index)
    assert index == before
    assert [c["page"] for c in candidates] == [4, 5, 6, 9, 10, 11]
    assert candidates[0]["regions"] == [dict(kind="table", label="12", bbox=_box(50, 116, 540, 450))]
    assert candidates[1]["kinds"] == ["scan"]
    assert candidates[2]["kinds"] == ["figure"]
    assert candidates[3]["kinds"] == ["layout"]
    assert "restricted" in candidates[4]["kinds"]
    assert candidates[5]["regions"][0]["label"] == ""
    assert not any(s in json.dumps(candidates) for s in ("/should", "Clinical", "secret", "Page 1/3"))


def test_continuations_preserve_each_page_and_stop_at_a_new_caption():
    first = _page(5, tables=[dict(tableLabel="A.1", bbox=_box(60, 395, 550, 700))])
    second = _page(
        6, tables=[dict(bbox=_box(59, 62, 551, 230)), dict(tableLabel="2", bbox=_box(60, 510, 555, 710))]
    )
    third = _page(7, tables=[dict(tableLabel="3", bbox=_box(60, 70, 550, 320))])
    plan = plan_pages({"pages": [first, second, third]})
    assert plan[1]["regions"] == [
        dict(kind="table", bbox=_box(59, 62, 551, 230), label="A.1", continuesFrom=5),
        dict(kind="table", bbox=_box(60, 510, 555, 710), label="2"),
    ]
    assert "continuesFrom" not in plan[2]["regions"][0]
    # Gaps and horizontally unrelated columns cannot inherit a number.
    second["pageNo"] = 8
    assert plan_pages({"pages": [first, second]})[1]["regions"][0]["label"] == ""
    second["pageNo"] = 6
    second["tables"][0]["bbox"]["x0"] = 300
    assert plan_pages({"pages": [first, second]})[1]["regions"][0]["label"] == ""


@pytest.mark.parametrize(
    "caption,kind",
    [
        ("Figure 2 Patient disposition", "flow"),
        ("Figure 2 Forest plot", "forest"),
        ("Figure 2 Results", "chart"),
    ],
)
def test_non_axis_observations_keep_coordinates_and_locations(tmp_path, monkeypatch, caption, kind):
    path = tmp_path / "diagram.pdf"
    with pymupdf.open() as pdf, pymupdf.open() as original:
        diagram = original.new_page(width=400, height=240)
        diagram.insert_text((160, 80), "N=25")
        diagram.insert_text((55, 140), "N=12")
        diagram.insert_text((277, 140), "N=12")
        p = pdf.new_page()
        p.insert_text((60, 98), caption)
        p.insert_image((60, 110, 460, 350), stream=diagram.get_pixmap().tobytes())
        pdf.save(path)
    observations = [
        ocr.Observation(t, pymupdf.Rect(x, y, x + 30, y + 10), 0.8)
        for t, x, y in (("N=25", 220, 180), ("N=12", 115, 240), ("N=12", 337, 240))
    ]
    monkeypatch.setattr(ocr, "read_image", lambda *a, **k: ocr.Reading(observations, attempts=1))
    parser = PDFParseEngine(Store(tmp_path / "scratch"))
    index = parser.parse_document(path, "isolated", "v", "review")
    (page,) = index.pages
    (fig,) = page.figures
    v = fig["visual"]
    assert v["figureType"] == kind
    assert v["axisStatus"] == ("not_applicable" if kind == "flow" else "unverified")
    assert not v["axisLabels"] and v["status"] == "restricted"
    assert [line["text"] for line in v["textLines"]] == ["N=25", "N=12", "N=12"]
    assert v["textLines"][1]["bbox"] != v["textLines"][2]["bbox"]
    lines = [l for l in page.textLines if l.zone == "figure"]
    assert all(l.figureLabel == "2" and l.source == "ocr" and not l.bodyLineNo for l in lines)
    assert len(lines) == 3 and not page.tables
    lookup = build_locator_from_pdf(index)
    for l in v["textLines"]:
        location = lookup.get_unit(l["locationId"])
        assert (location.excerpt, location.bbox) == (l["text"], l["bbox"])
    assert parser.load_index("isolated", "v").to_dict() == index.to_dict()
    monkeypatch.setattr(ocr, "read_image", lambda *a, **k: pytest.fail("unexpected OCR on cache hit"))
    assert parser.parse_document(path, "isolated", "v", "review").to_dict() == index.to_dict()


def test_rotated_display_crop_concurrent_render_and_bad_crop_rejection(tmp_path):
    pdf = tmp_path / "rotated.pdf"
    with pymupdf.open() as doc:
        p = doc.new_page(width=160, height=320)
        p.draw_rect((10, 30, 60, 100), color=None, fill=(1, 0, 0))
        p.set_rotation(90)
        doc.save(pdf)
    before = pdf.read_bytes(), pdf.stat().st_mtime_ns
    crop = _box(225, 15, 280, 55)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda b: render_png(pdf, 1, b), [None, crop] * 4))
    assert len(set(results)) == 2
    for png in results[:2]:
        validate_pdf_png(png)
    page, detail = (pymupdf.Pixmap(buf) for buf in results[:2])
    assert (page.width, page.height) == (889, 445)
    assert detail.width in (168, 169) and detail.height in (123, 124)
    assert detail.pixel(45, 50) == (255, 0, 0)
    for number, box in [
        (0, None),
        (True, crop),
        (2, crop),
        (1, {}),
        (1, _box(-20, -30, -10, 0)),
        (1, _box(20, 20, 15, 40)),
        (1, _box(0, 0, float("nan"), 40)),
    ]:
        with pytest.raises(ValueError):
            render_png(pdf, number, box)
    assert before == (pdf.read_bytes(), pdf.stat().st_mtime_ns)


def test_large_pages_and_uncompressible_pixels_stay_within_gateway_limits(tmp_path):
    path = tmp_path / "bounds.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=6500, height=240)
        doc.new_page(width=2800, height=2800)
        p = doc.new_page(width=540, height=540)
        rgb = random.Random(321).randbytes(1500 * 1500 * 3)
        image = pymupdf.Pixmap(pymupdf.csRGB, 1500, 1500, rgb, False)
        p.insert_image(p.rect, pixmap=image)
        doc.save(path)
    for n in range(1, 4):
        png = render_png(path, n)
        validate_pdf_png(png)
        pix = pymupdf.Pixmap(png)
        assert len(png) <= MAX_IMAGE_BYTES
        assert max(pix.width, pix.height) <= MAX_IMAGE_SIDE
        assert pix.width * pix.height <= MAX_IMAGE_PIXELS
        if n == 3:
            assert 800 < pix.width < 1500


@pytest.mark.parametrize(
    "filename,number,key,count",
    [
        ("CHN-Be-2013-10-16.pdf", 3, "BE2", 11),
        ("CHN-DDI-2025.pdf", 2, "DDI2", 56),
    ],
)
def test_public_column_tables_against_independent_transcription(tmp_path, filename, number, key, count):
    source = PUBLIC / "output/pdf/解析调研样本" / filename
    ref = PUBLIC / "验收记录/PDF解析调研-20261227/单元格核对.json"
    if not source.exists() or not ref.exists():
        pytest.skip("公开样本与独立转录记录未随代码分发")
    engine = PDFParseEngine(Store(tmp_path / "scratch"))
    with pymupdf.open(source) as doc:
        page = engine.parse_single_page(doc, number, tmp_path, "v")
    assert page.multiColumn
    (table,) = [t for t in page.tables if t.tableLabel == "2"]
    assert table.bbox.x0 > page.width / 2
    expected = [r for r in json.loads(ref.read_text()) if r["table"] == key]
    assert len(expected) == count
    for v in expected:
        r, c = v["r"], v["c"]
        assert table.data[r][c] == v["expected"]
        assert table.cellBboxes[r][c]["x0"] > page.width / 2
    if key == "DDI2":
        assert len(page.tables) == 3 and {t.tableLabel for t in page.tables} == {"1", "2", "3"}
        assert all(t.bbox.x1 < page.width / 2 or t.bbox.x0 > page.width / 2 for t in page.tables)
        assert (
            next(l for l in page.textLines if "日期" in l.text or "2024 年11 月30" in l.text).zone
            == "body"
        )
    else:
        assert table.data[-1][-1] == "" and table.cellBboxes[-1][-1] is None
    (candidate,) = plan_pages({"pages": [page.to_dict()]})
    assert {"layout", "table"} <= set(candidate["kinds"])
    assert any(b["label"] == "2" and b["kind"] == "table" for b in candidate["regions"])


def test_flow_with_one_hidden_label_still_reads_the_other_branches(tmp_path, monkeypatch):
    path = tmp_path / "overlay.pdf"
    with pymupdf.open() as pdf, pymupdf.open() as original:
        diagram = original.new_page(width=400, height=240)
        diagram.insert_text((100, 70), "N=40")
        diagram.insert_text((100, 120), "N=25")
        page = pdf.new_page()
        page.insert_text((60, 98), "Figure 5 Patient disposition")
        page.insert_image((60, 110, 460, 350), stream=diagram.get_pixmap().tobytes())
        page.insert_text((160, 180), "N=40", render_mode=3)
        pdf.save(path)
    readings = [
        ocr.Observation("N=40", pymupdf.Rect(160, 169, 185, 180), 0.7),
        ocr.Observation("N=25", pymupdf.Rect(160, 219, 185, 230), 0.8),
    ]
    monkeypatch.setattr(ocr, "read_image", lambda *a, **k: ocr.Reading(readings, attempts=1))
    engine = PDFParseEngine(Store(tmp_path / "scratch"))
    (record,) = engine.parse_document(path, "demo", "v", "t").pages
    lines = record.figures[0]["visual"]["textLines"]
    assert [(l["text"], l["source"]) for l in lines] == [("N=40", "text"), ("N=25", "ocr")]


def test_public_ema_plan_without_local_ocr_service(tmp_path, monkeypatch):
    source = PUBLIC / "output/pdf/解析调研样本/EMA-Isturisa-EPAR.pdf"
    if not source.exists():
        pytest.skip("公开 EMA 样本未随代码分发")
    engine = PDFParseEngine(Store(tmp_path / "scratch"))

    # Exercise the actual vector, caption and image geometry even on Linux.
    def unavailable(*args, **kwargs):
        return ocr.Reading(status="unavailable", detail="本机 OCR 测试", attempts=1)

    monkeypatch.setattr(ocr, "read_image", unavailable)
    monkeypatch.setattr(ocr, "read_page", unavailable)
    monkeypatch.setattr(engine, "_render_page_image", lambda *args: "")
    with pymupdf.open(source) as doc:
        pages = {
            n: engine.parse_single_page(doc, n, tmp_path, "v").to_dict()
            for n in (12, 32, 39, 53, 54, 56, 58, 59, 66, 84, 85, 91, 118, 119)
        }
    candidates = {r["page"]: r for r in plan_pages({"pages": list(pages.values())})}
    assert set(candidates) == set(pages) - {12}
    assert not pages[12]["tables"]
    assert all(l["zone"] == "footer" for l in pages[12]["textLines"] if "Page 12/" in l["text"])
    assert candidates[32]["regions"][0]["kind"] == "figure"
    assert candidates[53]["regions"][0]["label"] == "10"
    assert pages[53]["figures"][0]["visual"]["status"] == "restricted"
    assert not pages[66]["tables"]
    assert [f["visual"]["figureType"] for f in pages[66]["figures"]] == ["forest", "forest"]
    for n, labels in (
        (39, ["4"]),
        (54, ["6"]),
        (56, ["7"]),
        (58, ["9", "10"]),
        (59, ["10"]),
        (66, ["15", "16"]),
        (85, ["18", "19"]),
        (91, ["23", "24"]),
    ):
        assert [r["label"] for r in candidates[n]["regions"]] == labels
    assert candidates[59]["regions"][0]["continuesFrom"] == 58
    assert candidates[85]["regions"][0]["continuesFrom"] == 84


def test_legacy_index_uses_ocr_boxes_and_avoids_forest_grids():
    bitmap = _page(
        12,
        textLines=[dict(text="Tab. 5 PK", bbox=_box(60, 60, 170, 76))],
        ocr={"mode": "mixed", "regions": [{"bbox": _box(60, 80, 545, 530)}]},
    )
    caption = "Figure 3 Forest plot"
    vector = _page(
        13,
        textLines=[dict(text=caption, bbox=_box(60, 60, 300, 78))],
        figures=[dict(figureLabel="3", caption=caption, visual={})],
        tables=[dict(bbox=_box(60, 84, 528, 298), data=[["Subgroup", "CI"], ["A", "10"]])],
    )
    plan = plan_pages({"pdfIndexVersion": 2, "pages": [bitmap, vector]})
    assert plan[0]["regions"] == [dict(kind="table", label="5", bbox=_box(60, 80, 545, 530))]
    assert plan[1]["regions"] == [dict(kind="figure", label="3", bbox=_box(60, 84, 528, 298))]
    assert "table" not in plan[1]["kinds"]


@pytest.mark.parametrize("angle", [90, 180, 270])
def test_rotated_native_table_and_cell_coordinates_match_page_pixels(tmp_path, angle):
    source = tmp_path / "rotated-table.pdf"
    engine = PDFParseEngine(Store(tmp_path / "scratch"))
    with pymupdf.open() as pdf:
        p = pdf.new_page(width=320, height=640)
        for y in range(110, 291, 45):
            p.draw_line((35, y), (285, y))
        for x in range(35, 286, 125):
            p.draw_line((x, 110), (x, 290))
        for i in range(4):
            p.insert_text((43, 130 + i * 45), f"Group {i}")
            p.insert_text((190, 130 + i * 45), str(12 * i + 2))
        p.set_rotation(angle)
        expected = pymupdf.Rect(35, 110, 285, 290) * p.rotation_matrix
        first = pymupdf.Rect(35, 110, 160, 155) * p.rotation_matrix
        pdf.save(source)
    (page,) = engine.parse_document(source, "isolated", "v", "check").pages
    (table,) = page.tables
    assert table.bbox.rect() == expected
    assert all(line.zone == "table" for line in page.textLines)
    (box,) = [
        table.cellBboxes[r][c]
        for r, row in enumerate(table.data)
        for c, text in enumerate(row)
        if text == "Group 0"
    ]
    assert box == _box(*first)
    (candidate,) = plan_pages({"pages": [page.to_dict()]})
    (region,) = candidate["regions"]
    assert region["bbox"] == _box(*expected)
    pix = pymupdf.Pixmap(render_png(source, 1, region["bbox"]))
    assert abs(pix.width - expected.width * 220 / 72) < 2
    assert abs(pix.height - expected.height * 220 / 72) < 2


@pytest.mark.parametrize("claim, conflict", [("逐月下降", True), ("总体下降", False)])
def test_vector_trend_preserves_external_native_ticks_and_title(tmp_path, monkeypatch, claim, conflict):
    """A drawn axis and curve do not include their separately typeset labels."""
    path = tmp_path / "vector.pdf"
    with pymupdf.open() as doc:
        p = doc.new_page()
        p.insert_text((56, 84), "月度记录", fontname="china-s")
        p.draw_polyline([(103, 133), (103, 296), (508, 296)], width=1)
        p.insert_text((56, 123), "月用电量 (kWh)", fontname="china-s", fontsize=10)
        for i in range(4):
            y = 296 - 50*i
            p.draw_line((103, y), (508, y), color=(.72, .73, .74), width=.5)
            p.insert_text((63, y+2), str(8000 + 1000*i), fontsize=10)
        points = []
        for i, value in enumerate([10800, 10000, 9600, 10200, 9500, 9000]):
            x = 121 + 73*i
            p.insert_text((x-7, 314), f"{i+1}月", fontname="china-s", fontsize=10)
            points.append((x, 296-(value-8000)/20))
        color = (.02, .42, .49)
        p.draw_polyline(points, color=color, width=2.4)
        for point in points:
            p.draw_circle(point, 4, color=color, width=2, fill=(1, 1, 1))
        p.insert_text((56, 351), "图 1 三栋楼合计月用电量变化", fontname="china-s")
        p.insert_text((56, 380), f"如图 1 所示，园区合计用电量从 1 月到 6 月{claim}。", fontname="china-s")
        doc.save(path)
    monkeypatch.setattr(ocr, "read_image", lambda *a, **kw: pytest.fail("native vector does not need OCR"))
    store = Store(tmp_path / "scratch")
    snapshots = SnapshotService(store)
    snapshots.create_project("demo")
    from server import adapters
    from test_full_review import answer
    profile = adapters._Profile("https://api.deepseek.com/v1/chat/completions", "deepseek-flash",
                                "synthetic", remote=True, verified=True)
    monkeypatch.setattr(adapters, "_profiles", {"session-plot": profile})
    calls = []
    def simulated(_profile, request, timeout, *, pdf_vision=False):
        content = request["messages"][1]["content"]
        body = json.loads(content[0]["text"] if pdf_vision else content)
        calls.append(body)
        if "targets" not in body:
            assert pdf_vision
            result = {"pages": [{"id": "U1", "status": "ok", "pageRole": "figure",
                                 "blocks": [{"kind": "figure", "label": "图 1 三栋楼合计月用电量变化",
                                             "columns": ["横轴", "纵轴"], "rows": [["3月", "9600"], ["4月", "10200"]]}]}]}
        else:
            result = answer(body)
            if pdf_vision and conflict:
                main = next(u for u in body["units"] if claim in u["text"])
                data = [u for u in body["units"] if u.get("source") == "vision" and " ｜ " in u["text"]]
                next(r for r in result["receipts"] if r["id"] == main["id"])["verdict"] = "issue"
                result["findings"] = [{"targetId": main["id"], "category": "图文差异",
                                       "severity": "Error", "minTier": "standard",
                                       "source": {"id": main["id"], "quote": claim},
                                       "related": [{"id": r["id"], "quote": r["text"]} for r in data],
                                       "reason": "3月到4月图中曲线回升。纵轴刻度范围为 8000 至 11000。"}]
        return {"content": json.dumps(result)}
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", staticmethod(simulated))
    task, _ = snapshots.create_review("demo", "vector", str(path), "session-plot", pdf_vision=True)
    result = Orchestrator(store, ResultService(store)).start_review("demo", task["taskId"])
    assert result["status"] == "completed" and not result.get("restrictedNote")
    assert result["coverage"]["modelReview"]["calls"] == len(calls)
    assert sum("targets" not in body for body in calls) == 1
    reviewed = [u for body in calls if body.get("imagePages") == [1] for u in body["units"]]
    assert any(u.get("axis") == "y" and "kWh" in u["text"] for u in reviewed), [(u["text"], u.get("axis")) for u in reviewed]
    assert any(u["text"] == "8000" for u in reviewed)
    assert {t["kind"] for body in calls for t in body.get("targets", [])} == {"main", "synthesis"}
    index = PDFParseEngine(store).load_index("demo", result["documentVersion"])
    page, = index.pages
    figure, = page.figures
    visual = figure["visual"]
    assert visual["axisStatus"] == "located" and visual["status"] == "ok"
    assert visual["scale"] == {"months": [1, 2, 3, 4, 5, 6], "yTicksTopToBottom": [11000, 10000, 9000, 8000]}
    assert len(visual["textLines"]) == 11 and all(l["source"] == "text" for l in visual["textLines"])
    assert visual["axisLabels"][0]["text"] == "月用电量 (kWh)"
    assert visual["bbox"]["x0"] < 56 and visual["bbox"]["y1"] >= 316
    assert next(l for l in page.textLines if l.text == "月度记录").zone == "body"
    assert next(l for l in page.textLines if l.text == figure["caption"]).zone == "body"
    candidate, = plan_pages(index.to_dict())
    assert candidate["kinds"] == ["figure"] and candidate["regions"][0]["bbox"] == visual["bbox"]
    if conflict:
        hit, = result["findings"]
        assert hit["ruleId"] == "MODEL-PDF-VISION" and hit["severity"] == "Error"
        compact = hit["reason"].replace(" ", "").replace(",", "")
        assert all(k in compact for k in ("3月", "4月", "回升", "纵轴刻度", "8000", "11000"))
    else:
        assert not result["findings"]
