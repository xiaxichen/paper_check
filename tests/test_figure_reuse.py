"""合成 I01 样稿。相同模板、同一对照与真正重合的误差棒分别验证。"""
from io import BytesIO
from pathlib import Path
import sys

import pymupdf
import pytest
from docx import Document
from docx.shared import Inches

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.orchestrator import Orchestrator
from server.locator import LocatorQuery, load_locator_index
from server.store import Store
from server.snapshot import SnapshotService
from server.results import ResultService


def plot(color, *, different=False, template_only=False):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=390, height=194)
        page.draw_polyline([(20, 8), (20, 172), (372, 172)], width=1.5)
        if not template_only:
            points = [(62, 103), (133, 62), (216, 55 if different else 82), (273, 107), (335, 140)]
            page.draw_polyline(points, color=color, width=1.4)
            for x, y in points:
                page.draw_line((x, y-15), (x, y+15), width=1.8, color=color)
                for h in (y+15,y-15):
                    page.draw_line((x-6, h), (x+6, h), width=1.8, color=color)
                page.draw_circle((x,y), 4, color=color, fill=color)
        return page.get_pixmap(matrix=pymupdf.Matrix(2, 2)).tobytes("png")


def make_report(path, case):
    labels = ["图 1 独立队列甲实测血药浓度", "图 2 独立队列乙实测血药浓度"]
    images = [plot((0,0,0), template_only=case=="empty"),
              plot((0.1,0.3,0.7), template_only=case=="empty", different=case=="different")]
    if case=="shared":
        labels[1]+="（两图共用对照数据）"
    if case=="same":
        labels[1]=labels[1].replace("乙","甲")
    if path.suffix==".docx":
        doc=Document()
        for title, data in zip(labels, images):
            doc.add_picture(BytesIO(data), width=Inches(5))
            doc.add_paragraph(title)
        doc.save(path)
    else:
        with pymupdf.open() as pdf:
            for title,data in zip(labels,images):
                page=pdf.new_page()
                page.insert_image(pymupdf.Rect(50,80,440,274),stream=data)
                page.insert_text((64,300), title, fontname="china-s", fontsize=13)
            pdf.save(path)


@pytest.mark.parametrize("ext", ["docx", "pdf"])
@pytest.mark.parametrize("case", ["duplicate", "different","shared","same","empty"])
def test_plot_evidence(tmp_path, ext, case):
    path=tmp_path/("figures."+ext)
    make_report(path,case)
    store=Store(tmp_path/"data")
    snap=SnapshotService(store)
    snap.create_project("local")
    record,_=snap.create_review("local","r",str(path))
    results=ResultService(store)
    task=Orchestrator(store, results).start_review("local",record["taskId"])
    result=results.reload("local",task["resultId"])
    matches=[x for x in result["findings"] if x["category"]=="I01"]
    assert "AI13" in result["coverage"]["directions"], result["coverage"]
    assert len(matches)==int(case=="duplicate"), result["coverage"]["directions"]["AI13"]
    if case=="duplicate":
        entry=matches[0]
        assert entry["severity"]=="Warning" and entry["minTier"]=="standard"
        assert "5 处" in entry["reason"]
        query=LocatorQuery(load_locator_index(store, "local", task["documentVersion"]))
        assert "甲" in query.locate_source(entry["source"]).excerpt
        assert "乙" in query.locate_source(entry["related"][0]).excerpt
        for tier in ("relaxed", "standard", "strict"):
            rows=results.query("local",task["taskId"],task["resultId"],tier)["findings"]
            assert any(f["category"]=="I01" for f in rows) == (tier!="relaxed")
    if case=="empty":
        assert task["status"]=="partial"
        assert "误差棒" in result["restrictedNote"]
