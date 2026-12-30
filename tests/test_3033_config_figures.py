"""Local OCR evidence remains distinct from a model's explicit page-image receipt."""
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import sys

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai.pipeline import _visual_gaps
from server.ai.units import TextUnit
from server.source_coverage import preflight, reconcile


def box(x, y, right, bottom):
    return dict(x0=x, y0=y, x1=right, y1=bottom)


def test_actual_image_vs_directory_table_scan_and_unlabelled_raster():
    area = box(60,145,515,366)
    title = dict(text="Figure 1. End points ........ 9", bbox=box(60,92,435,114))
    figure = dict(figureLabel="4", visual=dict(bbox=area, status="restricted", detail="图像模糊"))
    layouts = [
        dict(textLines=[title],figures=[dict(figureLabel="1",visual={})]),
        dict(tables=[dict(tableLabel="4",bbox=area)],imageRegions=[dict(bbox=area)]),
        dict(ocr={"mode":"scan","status":"ok"},imageRegions=[dict(bbox=box(0,0,600,800))]),
        dict(figures=[figure,figure],imageRegions=[dict(bbox=area)]),
        dict(imageRegions=[dict(bbox=area)]),
    ]
    parsed = {"pages":[dict(pageNo=i, width=600,height=800, **row) for i,row in enumerate(layouts,1)]}
    gaps = _visual_gaps(parsed,"pdf",False)
    assert [gap["location"] for gap in gaps] == ["第 4 页 · 图 4", "第 5 页 · 图形区域"]
    assert "模糊" in gaps[0]["reason"]
    assert not _visual_gaps(parsed,"pdf",True)


def test_same_figure_number_distinct_positions_and_page_receipts():
    fig = lambda y:dict(figureNo=1, figureLabel="1", visual={"bbox":box(50,y,450,y+150),"status":"ok"})
    page = dict(pageNo=2,width=600,height=800,figures=[fig(80),fig(80),fig(320)])
    gaps = _visual_gaps({"pages":[page]},"pdf",False)
    assert len(gaps) == 2 and len({gap["location"] for gap in gaps}) == 2
    assert all("第 2 页" in row["location"] and "图 1" in row["location"] for row in gaps)


@pytest.mark.parametrize("hidden", [True,False])
def test_docx_ocr_only_for_visible_drawing_and_preserves_unread_body(tmp_path,hidden):
    raw = pymupdf.Pixmap(pymupdf.csRGB,(0,0,16,16), False)
    raw.clear_with(210)
    doc = Document()
    run = doc.add_paragraph("此段还有正文。").add_run()
    run.add_picture(BytesIO(raw.tobytes("png")))
    run.font.hidden = hidden
    path = tmp_path / "合成.docx"
    doc.save(path)
    scope = preflight([(path,path.name)])
    loc = SimpleNamespace(zone="figure",axis="x",paragraphNo=1)
    index = SimpleNamespace(format="docx",get_unit=lambda _:loc)
    unit = TextUnit("axis",1,1,1,"paragraph","TEST_AXIS")
    pipe = SimpleNamespace(query=SimpleNamespace(index=index),doc=SimpleNamespace(units=[unit]),materials=None)
    mapping = reconcile(scope,pipe)
    assert ("axis" in mapping) == (not hidden)
    assert "TEST_AXIS" not in str(scope)
    assert any(g["location"]=="第 1 段" and "尚未取得" in g["reason"] for g in scope["gaps"]) or (
        hidden and any("隐藏" in e["reason"] for e in scope["excluded"]))
