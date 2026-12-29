"""I02 独立实测序列复用疑点与反例，含真实表格单元格回查。"""
from pathlib import Path
import sys

import pymupdf
import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, build_units, validate_candidate
from server.ai.pipeline import ReviewPipeline
from server.ai.table_reuse import check_table_reuse
from server.locator import LocatorQuery, load_locator_index
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


CAPTION = "表 1 两个独立队列的实测浓度"
TABLE = [
    ["实测时间（h）", "队列 A（ng/mL）", "队列 B（ng/mL）"],
    ["0.25", "5.78", "5.78"],
    ["1.45", "8.53", "8.53"],
    ["2.18", "4.69", "4.69"],
    ["4.00", "1.40", "1.40"],
]


def make_table(rows=TABLE, transpose=False):
    cells = [list(r) for r in (zip(*rows) if transpose else rows)]
    table = ParsedTable(CAPTION, 1, "caption", cells[0], cells[1:], 1)
    table.cell_ids = {
        (r, c): f"loc-docx-cell-1-{r}-{c}" for r, row in enumerate(cells)
        for c, text in enumerate(row) if text
    }
    doc = build_units([{"unit_id": "caption", "kind": "table_caption", "text": CAPTION}])
    return doc, table


@pytest.mark.parametrize("transpose", [False, True])
def test_two_genuine_anchors_one_standard_warning(transpose):
    doc, table = make_table(transpose=transpose)
    result = check_table_reuse(doc, [table, table])
    assert result.direction == "AI13"
    finding, = result.findings
    assert validate_candidate(finding) == []
    assert (finding["category"], finding["severity"], finding["minTier"]) == ("I02", "Warning", "standard")
    assert finding["source"]["locationId"] == table.cell_ids[1, 1]
    assert finding["related"][0]["locationId"] == table.cell_ids[(2, 1) if transpose else (1, 2)]
    assert "2–5" in finding["reason"] and "4.69" in finding["reason"]


@pytest.mark.parametrize("explanation", [
    "两组共用对照组。", "来自同一批数据。", "本表数值已四舍五入。", "按显示精度报告。",
    "BLQ 均按 LLOQ/2 替代。", "此处为统一填充值。", "两组使用相同给药方案。",
    "采用固定采样时刻。", "该列来自合并单元格。",
])
def test_explanations_and_footnotes(explanation):
    doc, table = make_table()
    doc.units.extend(build_units([{"kind": "footnote", "text": "表注：" + explanation}]).units)
    assert not check_table_reuse(doc, [table]).findings


@pytest.mark.parametrize("values", [
    ["0.00"] * 4, ["2.81"] * 4, ["BLQ", "未测", "—", "NA"],
    ["1", "2", "3", "4"], ["5.7", "8.5", "4.6", "1.4"],
])
def test_zero_fill_blq_and_low_precision_excluded(values):
    doc, table = make_table()
    for row, value in zip(table.rows, values):
        row[1] = row[2] = value
    assert not check_table_reuse(doc, [table]).findings


def test_different_units_fixed_schedule_merged_cells_and_precision():
    doc, table = make_table()
    table.header[2] = "队列 B（mg/mL）"
    assert not check_table_reuse(doc, [table]).findings
    doc, table = make_table()
    for i, row in enumerate(table.rows):
        row[0] = str(i)
    assert not check_table_reuse(doc, [table]).findings
    doc, table = make_table()
    table.cell_ids[2, 2] = table.cell_ids[2, 1]
    assert not check_table_reuse(doc, [table]).findings
    doc, table = make_table()
    table.rows[1][2] += "0"
    assert not check_table_reuse(doc, [table]).findings
    doc, table = make_table()
    table.rows[1][2] = "8.54"
    assert not check_table_reuse(doc, [table]).findings


def test_subsequence_and_template():
    doc, table = make_table()
    table.rows[0][2] = "1.31"
    issue, = check_table_reuse(doc, [table]).findings
    assert "3–5" in issue["reason"] and "1.31" not in issue["reason"]
    assert issue["source"]["unitId"] == table.cell_ids[2, 1]
    doc, table = make_table()
    table.header[1:] = ["队列甲采样时间", "队列乙采样时间"]
    assert not check_table_reuse(doc, [table]).findings
    doc, table = make_table()
    table.header[2] = table.header[1]
    assert not check_table_reuse(doc, [table]).findings


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
def test_actual_parsed_cell_locations(tmp_path, fmt):
    path = tmp_path / ("test." + fmt)
    if fmt == "docx":
        report = Document()
        report.add_paragraph("两个独立队列的实测值见表 1。")
        report.add_paragraph(CAPTION)
        cells = report.add_table(rows=len(TABLE), cols=3)
        for i, row in enumerate(TABLE):
            for j, cell in enumerate(row):
                cells.cell(i, j).text = cell
        report.save(path)
    else:
        with pymupdf.open() as report:
            page = report.new_page()
            page.insert_text((60, 70), "两个独立队列的实测值见表 1。", fontname="china-s", fontsize=10)
            page.insert_text((60, 90), CAPTION, fontname="china-s", fontsize=10)
            for i, row in enumerate(TABLE):
                for j, cell in enumerate(row):
                    x, y = 60 + 130*j, 110 + 27*i
                    page.draw_rect((x, y, x + 130, y + 27), width=.4)
                    page.insert_text((x+2, y+15), cell, fontname="china-s", fontsize=10)
            report.save(path)
    store = Store(tmp_path / "db")
    service = SnapshotService(store)
    project = service.create_project(name="合成试验")["projectId"]
    task, _ = service.create_review(project, "request-1", str(path))
    result = Orchestrator(store).start_review(project, task["taskId"])
    pipeline = ReviewPipeline(store, result)
    checked = check_table_reuse(pipeline.doc, pipeline.tables)
    finding, = checked.findings
    locator = LocatorQuery(load_locator_index(store, project, result["documentVersion"]))
    left = locator.locate_source(finding["source"])
    right = locator.locate_source(finding["related"][0])
    assert left.found and right.found and left.locationId != right.locationId
    assert left.excerpt == right.excerpt == "5.78"
    results = ResultService(store)
    for tier, count in (("relaxed", 0), ("standard", 1), ("strict", 1)):
        view = results.query(project, task["taskId"], result["resultId"], tier)
        issues = [f for f in view["findings"] if f["category"] == "I02"]
        assert len(issues) == count
