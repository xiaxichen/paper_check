"""真实页面索引、原图与正文趋势对照。全程不访问外部服务。"""
import sys
from pathlib import Path

import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "papercheck"))

from server.ai.figure_reuse import _single_line_markers
from server.browser import evidence, preview_path
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def _chart(series, second=False):
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=400, height=180)
        page.draw_polyline([(15, 7), (15, 165), (380, 165)], width=1)
        color = (.45, .1, .57)
        pts = [(42+73*i, y) for i, y in enumerate(series)]
        page.draw_polyline(pts, color=color, width=2.4)
        for point in pts:
            page.draw_circle(point, 4, fill=(1, 1, 1), color=color, width=2.5)
        if second:
            page.draw_line((42, 128), (334, 62), color=(0, .45, .6), width=2.4)
        return page.get_pixmap(matrix=pymupdf.Matrix(2, 2))


def _pdf(path, title, series):
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_image((60, 70, 460, 250), stream=_chart(series).tobytes("png"))
        page.insert_text((124, 278), "图 7 样本体积随时间变化", fontname="china-s", fontsize=13)
        page.insert_text((54, 312), title, fontname="china-s", fontsize=13)
        doc.save(path)
    return path


def _review(tmp_path, report):
    store = Store(tmp_path/"store")
    snapshots = SnapshotService(store)
    snapshots.create_project("local")
    record, _ = snapshots.create_review("local", "case", str(report))
    results = ResultService(store)
    task = Orchestrator(store, results).start_review("local", record["taskId"])
    return store, results, task


@pytest.mark.parametrize("statement,series,expected", [
    ("图 7 中样本体积逐月下降。", (35, 61, 95, 69, 128), True),
    ("图 7 中样本体积逐月上升。", (146, 87, 112, 69, 41), True),
    ("图 7 中样本体积总体下降。", (35, 61, 95, 69, 128), False),
    ("图 7 中样本体积逐月下降。", (35, 61, 84, 98, 128), False),
    ("图 7 中样本体积并非逐月下降。", (35, 61, 95, 69, 128), False),
])
def test_relative_chart_direction(tmp_path, statement, series, expected):
    path = _pdf(tmp_path/"trend.pdf", statement, series)
    store, results, task = _review(tmp_path, path)
    hits = [x for x in task["findings"] if x["ruleId"] == "AI05-VISUAL-TREND"]
    assert bool(hits) == expected
    if expected:
        row, = hits
        assert row["severity"] == "Warning"
        params = {k:[task[k]] for k in ("projectId", "resultId", "documentVersion")}
        proof = evidence(store, results, task["taskId"], {**params, "findingId":[row["id"]]})
        assert "图 7" in proof["related"][0]["excerpt"]
        assert preview_path(store, proof, proof["source"]["locationId"]).read_bytes().startswith(b"\x89PNG")


def test_multi_line_is_not_a_confirmed_turn():
    assert not _single_line_markers(_chart((30, 45, 76, 64, 119), second=True))


def test_original_regression_assets(tmp_path):
    _, _, err = _review(tmp_path/"a", ROOT/"tests/fixtures/lighting/园区照明跟踪报告-A.pdf")
    _, _, clean = _review(tmp_path/"b", ROOT/"tests/fixtures/lighting/园区照明跟踪报告-B.pdf")
    turns = [r for r in err["findings"] if r["ruleId"] == "AI05-VISUAL-TREND"]
    assert len(turns) == 1 and "3 月至 4 月" in turns[0]["reason"]
    assert not clean["findings"]
