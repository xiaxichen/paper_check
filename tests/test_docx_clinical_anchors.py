"""Clinical table evidence must survive XML order, review and index reload."""

from pathlib import Path
import sys

from docx import Document
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "papercheck"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.docxparse import DocxParseEngine
from server.locator import LocatorQuery, load_locator_index, validate_anchors
from server.results import ResultService


def add_table(doc, rows):
    table = doc.add_table(rows=len(rows), cols=len(rows[0]))
    for i, values in enumerate(rows):
        for j, value in enumerate(values):
            table.cell(i, j).text = value


def review(tmp_path, doc, proposals=()):
    path = tmp_path / "synthetic.docx"
    doc.save(path)
    store,completed,_ = fixed.exercise(tmp_path,path,proposals)
    assert completed["status"] == "completed"
    version = completed["documentVersion"]
    parsed = DocxParseEngine(store).load_index("trial", version)
    index = load_locator_index(store, "trial", version)
    query = LocatorQuery(index)
    findings = ResultService(store).reload("trial", completed["resultId"])["findings"]
    assert all(not item["problems"] for item in validate_anchors(findings, query))
    return parsed, query, findings


def test_xml_order_and_printed_labels_roundtrip(tmp_path):
    doc = Document()
    doc.add_heading("摘要", 1)
    doc.add_paragraph("本研究为群体药代动力学（PPK）分析。最终分析集 139 人。详见附录表 D4。")
    doc.add_heading("研究方法", 1)
    doc.add_paragraph("采用非线性混合效应模型。")
    doc.add_heading("附录", 1)
    doc.add_heading("附录表 D4  分析集人数", 2)
    add_table(doc, [["项目", "人数", "记录数"], ["最终分析集", "128 人", "512 条"]])
    doc.add_heading("附录表 E6  其他统计", 2)
    add_table(doc, [["组别", "例数"], ["乙组", "62"]])

    people = fixed.issue("前后矛盾","最终分析集 139 人",("128 人","128 人",2),reason="最终分析集分别记录了 139 人和 128 人。")
    parsed, query, findings = review(tmp_path, doc,[people])
    assert [t.sectionNo for t in parsed.tables] == [4, 5]
    assert [t.captionParagraphNo for t in parsed.tables] == [6, 7]
    assert [t.tableLabel for t in parsed.tables] == ["D4", "E6"]
    assert [t.tableLabel for t in parsed.pages[3].tables] == ["D4"]
    assert not parsed.pages[0].tables
    assert query.index.find_by_table_label("D4") == "loc-docx-tbl-1"
    assert query.index.find_by_table_label("E6") == "loc-docx-tbl-2"
    assert any(edge.resolved and edge.target.label == "D4" for edge in query.index.refEdges)
    mismatch = next(f for f in findings if "139" in f["reason"] and "128" in f["reason"])
    anchors = [mismatch["source"], *mismatch["related"]]
    assert {x["sectionNo"] for x in anchors} == {1, 4}
    cell = next(x for x in anchors if x.get("tableLabel") == "D4")
    assert query.locate_source(cell).excerpt == "128 人"
    assert "D4" in query.locate_source(cell).displayText


def test_repeated_captions_and_uncaptioned_tables_stay_in_their_sections(tmp_path):
    doc = Document()
    doc.add_heading("研究方法", 1)
    doc.add_paragraph("表 1  结果")
    add_table(doc, [["组", "值"], ["东", "12"]])
    doc.add_heading("研究结果", 1)
    doc.add_paragraph("表 1  结果")
    add_table(doc, [["组", "值"], ["西", "34"]])
    doc.add_paragraph("表 1 中数据另有说明。")
    add_table(doc, [["组", "值"], ["南", "56"]])
    doc.add_heading("附录", 1)
    add_table(doc, [["组", "值"], ["北", "78"]])
    doc.add_paragraph("表 D7  附录结果")

    parsed, query, _ = review(tmp_path, doc)
    assert [t.sectionNo for t in parsed.tables] == [1, 2, 2, 3]
    assert [t.captionParagraphNo for t in parsed.tables] == [2, 4, 0, 7]
    assert [t.afterParagraphNo for t in parsed.tables] == [2, 4, 5, 6]
    assert [len(p.tables) for p in parsed.pages] == [1, 2, 1]
    for n, expected in enumerate([1, 2, 2, 3], 1):
        assert query.locate(f"loc-docx-cell-{n}-1-1").detail["sectionNo"] == expected


@pytest.mark.parametrize("ratio_col", [1, 4])
def test_ratio_points_to_its_column_even_when_lower_limit_matches(tmp_path, ratio_col):
    doc = Document()
    doc.add_heading("PBPK 分析", 1)
    doc.add_paragraph("本研究开展生理药代动力学分析，数据见附录表 C9。")
    doc.add_heading("附录表 C9 PBPK 情景", 2)
    header = ["情景", "验收区间", "预测值", "实测/参照值", "结论"]
    values = ["S5", "0.75–1.25", "135", "100", "通过"]
    header.insert(ratio_col, "比值（预测/实测）")
    values.insert(ratio_col, "0.75")
    add_table(doc, [header, values])

    ratio = fixed.issue("比值",("S5","0.75",ratio_col+1),("比值（预测/实测）","比值（预测/实测）",ratio_col+1),
                        ("S5","S5",1),("S5","135",values.index("135")+1))
    _, query, findings = review(tmp_path,doc,[ratio])
    mismatch, = findings
    position = mismatch["source"]
    assert position["col"] == ratio_col and position["row"] == 1
    assert {r["excerpt"] for r in mismatch["related"]} >= {"S5","135"}
    assert position["tableLabel"] == "C9" and position["sectionNo"] == 2
    assert query.locate_source(position).excerpt == "0.75"
    assert any(query.locate_source(s).excerpt == "比值（预测/实测）" for s in mismatch["related"])


def test_guideline_gap_identifies_population_cell_instead_of_scenario(tmp_path):
    doc = Document()
    doc.add_heading("PBPK 模拟报告", 1)
    doc.add_paragraph("研究设计详见附录表 C7。")
    doc.add_heading("附录表 C7 模拟设置", 2)
    add_table(doc, [["情景", "人群", "指标"], ["S8", "成人虚拟人群", "清除率"]])
    population=fixed.issue("人群资料",("S8","成人虚拟人群",2),("S8","S8",1))
    _,query,findings = review(tmp_path,doc,[population])
    gap, = findings
    assert gap["source"]["sectionNo"] == 2
    assert gap["related"][0]["excerpt"]=="S8"
    assert query.locate_source(gap["source"]).excerpt == "成人虚拟人群"
