"""可加口径的独立回归，用临时生成的原生 DOCX、PDF 验证解析和单元格定位。"""

from pathlib import Path
import sys

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai.ai04_numeric import NumericChecker, ParsedTable
from server.ai.pipeline import ReviewPipeline
from server.ai.units import (
    DocumentText, KIND_FOOTNOTE, KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_TABLE_ROW, TextUnit,
)
from server.docxparse import index_docx
from server.pdfparse import index_pdf
from server.store import Store


def _sum_findings(tables, units=()):
    doc = DocumentText(units=list(units), page_count=1)
    checked = NumericChecker(tables=tables).check(doc)
    return [f for f in checked.findings if f["ruleId"] == "AI04-CALC-SUM"]


def _unit(i, text, kind=KIND_PARAGRAPH):
    return TextUnit(str(i), 1, i, i, kind, text)


def _table(*titles, first="组别", **kwargs):
    return ParsedTable(
        header=[first, *titles],
        rows=[[name, *([n] * len(titles))] for name, n in
              (("甲", "4"), ("乙", "3"), ("丙", "2"), ("合计", "8"))],
        **kwargs,
    )


def _review(path: Path, cache):
    store = Store(cache)
    index = (index_docx if path.suffix == ".docx" else index_pdf)(store, path, "p", "v", "task")
    task = dict(projectId="p", documentVersion="v", sourceSha256=index.snapshotSha256,
                format=path.suffix[1:], snapshotPath=str(path), coverage={})
    pipeline = ReviewPipeline(store, task)
    results = pipeline._base_check("AI04", {})["findings"]
    return pipeline.tables, [f for f in results if f["ruleId"] == "AI04-CALC-SUM"]


@pytest.mark.parametrize("suffix", [".docx", ".pdf"])
@pytest.mark.parametrize("total", ["12", "13"])
def test_independent_counts_in_real_files(tmp_path, suffix, total):
    path = tmp_path / ("counts" + suffix)
    rows = [
        ["项目", "人数", "事件次数"],
        ["咳嗽", "4", "5"], ["口干", "3", "4"], ["头痛", "2", "3"],
        ["合计", "8", total],
    ]
    caption = "表 8 随访记录"
    note = "注：同一人可报告多项，合计人数按受试者编号去重，次数逐项相加。"
    if suffix == ".docx":
        doc = Document()
        doc.add_paragraph(caption)
        table = doc.add_table(rows=len(rows), cols=len(rows[0]))
        for cells, values in zip(table.rows, rows):
            for cell, value in zip(cells.cells, values):
                cell.text = value
        doc.add_paragraph(note)
        doc.save(path)
    else:
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((50, 75), caption, fontname="china-s")
            for r in range(len(rows) + 1):
                page.draw_line((50, 90 + r * 30), (500, 90 + r * 30))
            for c in range(4):
                page.draw_line((50 + c * 150, 90), (50 + c * 150, 240))
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    page.insert_text((60 + c * 150, 110 + r * 30), value, fontname="china-s")
            page.insert_text((50, 270), note, fontname="china-s")
            pdf.save(path)
    tables, findings = _review(path, tmp_path / "cache")
    assert len(tables) == 1
    assert tables[0].rows == rows[1:]
    assert len(findings) == int(total != "12")
    if findings:
        assert findings[0]["source"]["unitId"] == tables[0].cell_ids[4, 2]
        assert findings[0]["source"]["excerpt"] == total
        assert "事件次数" in findings[0]["reason"]
        assert findings[0]["severity"] == "Error"


@pytest.mark.parametrize("title", [
    "均数", "平均值（分）", "人均费用", "中位数", "标准差", "百分比", "比率",
    "占比", "比例", "发生率（%）", "构成比（％）", "编号", "中心编号", "序号",
    "患者ID", "受试者号码", "Mean", "Median", "SD", "Rate", "Year", "年份",
])
def test_nonadditive_columns_do_not_mask_energy_sum(title):
    table = _table(title, "耗电量（kWh）", first="区域", caption="表1 能耗")
    findings = _sum_findings([table])
    assert len(findings) == 1
    assert "耗电量" in findings[0]["reason"]


@pytest.mark.parametrize("title", [
    "发生人数", "人数（人）", "受试者数", "患者例数", "病例数", "例数", "受试者人数",
])
@pytest.mark.parametrize("note", [
    "各项可重叠，次数逐项累加。", "允许一人多选。", "人数按编号去重。",
    "同一受试者可同时计入多组。", "各组并非互斥。", "一名患者同时出现了两种反应。",
])
def test_local_overlap_does_not_mask_event_count(title, note):
    table = _table(title, "事件次数", first="类别", caption="表2 记录")
    findings = _sum_findings([table], [_unit(1, note)])
    assert len(findings) == 1 and "事件次数" in findings[0]["reason"]


@pytest.mark.parametrize("note", [
    "各表现相互排斥，每人只归入一类。", "各组互斥，组内人数去重。",
    "每位受试者仅计入一个类别。", "发生人数按各分项相加。", "各组人员没有重叠。",
    "各表现的发生人数互不重叠。", "每人只计入最高等级。", "各分类均可直接加总。",
])
def test_explicit_partition(note):
    table = _table("发生人数", "事件次数", first="主要表现", caption="表7 发生情况")
    findings = _sum_findings([table], [_unit(1, note)])
    assert len(findings) == 2


@pytest.mark.parametrize("title", ["去重人数", "独立人数", "人数（按人去重）", "唯一患者数"])
def test_header_sets_are_not_additive(title):
    assert not _sum_findings([_table(title)])


@pytest.mark.parametrize("title", ["人数", "数量", "有效样本（台）", "能耗", "人次", "记录数", "事件数"])
def test_plain_additive_totals_remain_detectable(title):
    table = _table(title)
    findings = _sum_findings([table])
    assert len(findings) == 1
    assert "4 + 3 + 2" in findings[0]["reason"]


def test_adjacent_tables_and_numbered_references_do_not_leak():
    first = _table("人数", caption="表1 多项调查", unit_id="1")
    second = _table("人数", caption="表10 各组分布", unit_id="3")
    units = [
        _unit(1, first.caption, KIND_TABLE_CAPTION),
        _unit(2, "注：人数跨组去重。", KIND_FOOTNOTE),
        _unit(3, second.caption, KIND_TABLE_CAPTION),
        _unit(4, "参见表1，人数可重叠。"),
    ]
    findings = _sum_findings([first, second], units)
    assert len(findings) == 1 and "表10" in findings[0]["reason"]


def test_numbered_references_ignore_physical_table_numbers():
    first = _table("人数", caption="表5-2 记录", source_table_no=1)
    second = _table("人数", caption="表5-20 记录", source_table_no=2)
    units = [_unit(1, "参见表5-2，人数按人去重。表5-20各组相互独立。")]
    findings = _sum_findings([first, second], units)
    assert len(findings) == 1 and "表5-20" in findings[0]["reason"]


def test_text_only_rows_are_bound_to_their_caption():
    units = [
        _unit(1, "表4 记录", KIND_TABLE_CAPTION), _unit(2, "组别  人数  人次", KIND_TABLE_ROW),
        _unit(3, "A  2  5", KIND_TABLE_ROW), _unit(4, "B  3  6", KIND_TABLE_ROW),
        _unit(5, "合计  4  12", KIND_TABLE_ROW), _unit(6, "注：合计人数跨组去重。", KIND_FOOTNOTE),
    ]
    findings = _sum_findings(None, units)
    assert len(findings) == 1 and "人次" in findings[0]["reason"]


@pytest.mark.parametrize("cell", ["", "—", "未提供", "<1", "2人", "NaN", "inf", "2,,0"])
def test_partial_or_malformed_cells_do_not_form_a_sum(cell):
    table = _table("人数", "记录数")
    table.rows[2][1] = cell
    findings = _sum_findings([table])
    assert len(findings) == 1 and "记录数" in findings[0]["reason"]


def test_nested_totals_are_not_added_to_their_parts():
    table = ParsedTable(
        header=["项目", "人数"],
        rows=[["甲", "2"], ["乙", "3"], ["第一组小计", "5"],
              ["丙", "4"], ["丁", "5"], ["第二组小计", "9"], ["总计", "14"]],
    )
    assert not _sum_findings([table])


def test_merged_numeric_cells_do_not_mask_intact_columns():
    table = _table("人数", "人次", merged_cells={(1, 1), (2, 1)})
    findings = _sum_findings([table])
    assert len(findings) == 1 and "人次" in findings[0]["reason"]


def test_person_overlap_and_event_exclusivity_are_different_scopes():
    note = "分项人数可能交叉。每次事件仅归入一类，事件次数可直接相加。"
    table = _table("人数", "事件数", first="主要症状")
    findings = _sum_findings([table], [_unit(1, note)])
    assert len(findings) == 1 and "事件数" in findings[0]["reason"]


def test_an_event_table_can_have_mutually_exclusive_study_arms():
    table = _table("发生人数", first="治疗组", caption="表5 各治疗组不良事件汇总")
    assert len(_sum_findings([table])) == 1


def test_same_values_are_additive_when_they_sum_event_counts():
    table = _table("发生人次", "报告例次", "事件数", first="反应名称")
    assert len(_sum_findings([table], [_unit(1, "可能一人多项，人数按人去重。")])) == 3


def test_duplicate_people_implicit_in_dimension():
    table = _table("发生人数", "发生次数", first="主要表现")
    findings = _sum_findings([table])
    assert len(findings) == 1 and "发生次数" in findings[0]["reason"]


def test_pure_text_sum_keeps_decimal_display_tolerance():
    table = ParsedTable(header=["项目", "用电量（kWh）"],
                        rows=[["餐厅", "1.2"], ["宿舍", "2.24"], ["合计", "3.4"]])
    assert not _sum_findings([table])
    table.rows[-1][-1] = "3.5"
    assert len(_sum_findings([table])) == 1


@pytest.mark.parametrize("note", [
    "一人可归入多项，各表现人数不能直接相加。",
    "人数有重叠，不可逐项累加。", "各组非互斥，不适合直接求和。",
    "人数跨组去重而事件次数逐项相加。", "仅按合计人数去重，每人只计一次。",
    "各项按独立受试者统计，分项人数之和可大于总人数。",
])
def test_negative_or_event_expressions_do_not_confirm_person_addition(note):
    table = _table("人数", "事件次数", first="类别")
    findings = _sum_findings([table], [_unit(1, note)])
    assert len(findings) == 1 and "事件次数" in findings[0]["reason"]


@pytest.mark.parametrize("note", [
    "每人仅归一类。", "各表现的人员相互独立。", "各项目组互不交叉。",
    "人数合计为各项人数之和。", "人数可加，事件次数另计。",
])
def test_more_partition_descriptions(note):
    table = _table("人数", first="症状")
    assert len(_sum_findings([table], [_unit(1, note)])) == 1


def test_two_native_tables_separated_by_a_plain_explanation(tmp_path):
    path = tmp_path / "adjacent.docx"
    doc = Document()
    for label in ("3", "4"):
        doc.add_paragraph(f"表 {label} 各组人数")
        data = _table("人数", "事件次数")
        table = doc.add_table(rows=5, cols=3)
        for row, values in zip(table.rows, [data.header, *data.rows]):
            for cell, value in zip(row.cells, values):
                cell.text = value
        if label == "3":
            doc.add_paragraph("本表按人去重，分项人数可重叠。")
    doc.save(path)
    tables, findings = _review(path, tmp_path / "cache")
    assert len(tables) == 2
    assert [f["source"]["unitId"] for f in findings] == [
        tables[0].cell_ids[4, 2], tables[1].cell_ids[4, 1], tables[1].cell_ids[4, 2],
    ]


def test_merged_cells_in_native_word_file(tmp_path):
    path = tmp_path / "merged.docx"
    doc = Document()
    doc.add_paragraph("表 3 各组登记")
    data = _table("人数", "人次")
    table = doc.add_table(rows=5, cols=3)
    table.cell(1, 1).merge(table.cell(2, 1))
    for row, values in zip(table.rows, [data.header, *data.rows]):
        for cell, value in zip(row.cells, values):
            cell.text = value
    doc.save(path)
    tables, findings = _review(path, tmp_path / "cache")
    assert tables[0].merged_cells == {(1, 1), (2, 1)}
    assert [f["source"]["unitId"] for f in findings] == [tables[0].cell_ids[4, 2]]


def test_reference_before_unlabelled_sentence_does_not_leak_to_later_table():
    first = _table("人数", caption="表1 多选结果", unit_id="1")
    second = _table("人数", caption="表10 入组人数", unit_id="3")
    units = [
        _unit(1, first.caption, KIND_TABLE_CAPTION), _unit(3, second.caption, KIND_TABLE_CAPTION),
        _unit(4, "请另见表1。合计人数按人去重。"),
    ]
    findings = _sum_findings([first, second], units)
    assert len(findings) == 1 and "表10" in findings[0]["reason"]


def test_a_multi_table_sentence_is_split_by_reference():
    first = _table("人数", caption="表1 分项")
    second = _table("人数", caption="表10 互斥组")
    findings = _sum_findings([first, second], [_unit(1, "表1中人数可重叠，表10按互斥组统计。")])
    assert len(findings) == 1 and "表10" in findings[0]["reason"]


@pytest.mark.parametrize("note", [
    "各分类内去重，发生人数按分项累加。", "各组人数按人统计。",
    "按人统计，每例仅归入一个组。", "各组人数不去重。",
])
def test_populations_counted_by_person_can_still_be_additive(note):
    table = _table("人数")
    assert len(_sum_findings([table], [_unit(1, note)])) == 1


@pytest.mark.parametrize("note", [
    "各组可能重复计数，合计每名受试者仅计一次。",
    "总人数按唯一受试者编号统计。", "每人可同时计入不同组。",
])
def test_unique_subject_count_description_without_explicit_dedup_word(note):
    table = _table("人数", "事件次数", first="项目")
    findings = _sum_findings([table], [_unit(1, note)])
    assert len(findings) == 1 and "事件次数" in findings[0]["reason"]


def test_deduplication_of_events_when_explicitly_stated_is_column_specific():
    table = _table("发生人数", "事件数", "报告人次", first="主要表现")
    note = "同一事件可计入多个表现，合计事件数按事件编号去重，报告人次按分项相加。"
    findings = _sum_findings([table], [_unit(1, note)])
    assert len(findings) == 1 and "报告人次" in findings[0]["reason"]


def test_preceding_note_points_forward_when_it_names_next_table():
    first = _table("人数", caption="表3 入组", unit_id="1")
    second = _table("人数", caption="表4 统计", unit_id="3")
    units = [
        _unit(1, first.caption, KIND_TABLE_CAPTION), _unit(2, "下表合计按人员去重。"),
        _unit(3, second.caption, KIND_TABLE_CAPTION),
    ]
    findings = _sum_findings([first, second], units)
    assert len(findings) == 1 and "表3" in findings[0]["reason"]


def test_energy_total_and_thousands_separators():
    table = ParsedTable(header=["分区", "年用电量（kWh）"],
                        rows=[["一区", "1,200"], ["二区", "800"], ["合计", "2,010"]])
    findings = _sum_findings([table])
    assert len(findings) == 1 and "2000" in findings[0]["reason"]
