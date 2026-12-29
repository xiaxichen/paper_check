"""Same-manuscript and attachment pairing, QA-01–06 and QA-19–20."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import build_units
from server.ai.ai12_guideline import GuidelineGapChecker
from server.ai.scope_match import attachment_matches, attachment_policy, extract_scopes
from server.ai.units import KIND_FOOTNOTE, KIND_TABLE_ROW


BLQ = "AI12-GAP-GAP-BLQ-HANDLING"
PARAM = "AI12-GAP-GAP-PARAM-SOURCE"


def check(rule, *parts):
    doc = build_units([{"text": p} if isinstance(p, str) else p for p in parts])
    result = GuidelineGapChecker(report_types=("ppk" if rule == BLQ else "pbpk",)).check(doc)
    return [f for f in result.findings if f["ruleId"] == rule]


@pytest.mark.parametrize("text, expected", [
    ("", 1), ("乙组BLQ记录采用LLOQ/2替代。", 1), ("甲组BLQ记录采用LLOQ/2替代。", 0),
    ("各组BLQ记录均采用LLOQ/2替代。", 0), ("除甲组外，各组BLQ记录均采用LLOQ/2替代。", 1),
    ("除乙组外，各组BLQ记录均采用LLOQ/2替代。", 0), ("甲组BLQ记录拟采用LLOQ/2替代。", 1),
    ("甲组BLQ记录尚未确定是否剔除。", 1), ("甲组BLQ有86条，乙组BLQ全部剔除。", 1),
])
def test_blq_group(text, expected):
    rows = check(BLQ, "甲组共有86条BLQ记录。", text)
    assert len(rows) == expected
    if rows:
        assert rows[0]["gapObject"] == {"group": "甲组", "missing": "handling"}
        assert "86" in rows[0]["source"]["excerpt"] and rows[0]["checkedScope"]


def test_appendix_group_aliases_and_deduplication():
    intro = "甲乙组均有BLQ记录。"
    appendix = {"kind": KIND_FOOTNOTE, "section": "附录 A", "text": "BLOQ 与 BLQ 同义。甲组BLOQ均排除。"}
    assert len(check(BLQ, intro)) == 2
    row, = check(BLQ, intro, intro, appendix)
    assert row["gapObject"]["group"] == "乙组" and "乙组" in row["reason"]
    assert "附录 A" in str(row["checkedScope"])
    assert not check(BLQ, intro, appendix, "乙组BLOQ按0处理。")


@pytest.mark.parametrize("negative", ["若甲组出现5条BLQ记录。", "甲组BLQ 0条。", "甲组未检出BLQ。", "术语表中BLQ表示低于定量下限。"])
def test_blq_nonobservations(negative):
    assert not check(BLQ, negative)


@pytest.mark.parametrize("prefix", ["研究B 甲组 母药", "研究A 甲组 代谢物M1", "研究A 乙组 母药", "研究A 甲组 母药"])
def test_scope_axes(prefix):
    rows = check(BLQ, "研究A 甲组 母药共有86条BLQ记录。", prefix + "BLQ记录全部剔除。")
    assert len(rows) == int(prefix != "研究A 甲组 母药")


@pytest.mark.parametrize("text, expected", [
    ("", 1), ("V2关键参数肾清除率取自文献 Smith。", 1), ("V1关键参数肝清除率取自文献 Smith。", 1),
    ("V2关键参数肝清除率取自文献 Smith。", 0), ("V2肝清除率初始值取自文献 Smith。", 1),
    ("V2肝清除率数据来源未说明。", 1), ("V2肝清除率数据来源为数据集A，采用最小二乘法。", 0),
])
def test_matching_parameter_and_version(text, expected):
    rows = check(PARAM, "V2关键参数肝清除率为拟合最终值。", text)
    assert len(rows) == expected
    if rows:
        assert rows[0]["gapObject"]["version"] == "V2"
        assert rows[0]["gapObject"]["parameter"] == "肝清除率"


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("complete", [("肝",), ("肾",), ("肝", "肾")])
def test_two_parameter_table(reverse, complete):
    data = [{"kind": KIND_TABLE_ROW, "line": row, "section": "模型 V2",
             "text": f"{organ}清除率  拟合最终值  " + ("文献 Smith" if organ in complete else "")}
            for row, organ in enumerate("肾肝" if reverse else "肝肾", 1)]
    rows = check(PARAM, *data)
    assert [f["gapObject"]["parameter"] for f in rows] == [x+"清除率" for x in "肝肾" if x not in complete]
    for row in rows:
        assert row["gapObject"]["parameter"] in row["source"]["excerpt"]


def test_missing_data_and_method_are_distinct():
    fit = "V2关键参数肝清除率为拟合最终值。"
    data = "V2肝清除率所用数据来源为数据集 A。"
    method = "V2肝清除率采用最小二乘法。"
    row, = check(PARAM, fit, data)
    assert row["gapObject"]["missing"] == "method" and "未见说明：V2、肝清除率的估计方法" in row["reason"]
    row, = check(PARAM, fit, method)
    assert row["gapObject"]["missing"] == "source" and "未见说明：V2、肝清除率的数据来源" in row["reason"]
    assert not check(PARAM, fit, data, method)


def test_attachment_requires_same_scope():
    group = {"group": "甲组", "missing": "handling"}
    parameter = {"version": "V2", "parameter": "肝清除率", "missing": "both"}
    assert not attachment_matches(BLQ, group, "乙组BLQ均排除。")
    assert attachment_matches(BLQ, group, "甲组BLQ均排除。")
    assert attachment_policy(BLQ, "甲组BLQ均排除。", group) == "exclude"
    assert attachment_policy(BLQ, "甲组BLQ采用LLOQ/2替代。", group) == "replace"
    assert not attachment_matches(PARAM, parameter, "V2肾清除率取自文献 Smith。")
    assert attachment_matches(PARAM, parameter, "肝清除率取自文献 Smith。", "V2 参数表")
    assert not attachment_matches(PARAM, parameter, "V1肝清除率取自文献 Smith。", "V2 参数表")
    assert not attachment_matches(PARAM, parameter, "V2肝清除率取自数据集 A。")
    assert attachment_policy(PARAM, "V2肝清除率唯一来源为数据集 A。", parameter) == "source:数据集a"
    assert [x["parameter"] for x in extract_scopes("肝、肾清除率")] == ["肝清除率", "肾清除率"]


def test_version_in_preamble_and_override():
    intro = "本研究采用 PBPK 模型 V2。"
    fit = "关键参数肝清除率为拟合最终值。"
    reference = "关键参数肝清除率取自文献 Smith。"
    row, = check(PARAM, intro, fit, "V1" + reference)
    assert row["gapObject"]["version"] == "V2"
    assert not check(PARAM, intro, fit, reference)
    assert not check(PARAM, intro, "V3" + fit, "V3" + reference)
    assert not check(PARAM, "关键参数肾清除率的估计方法为最小二乘法。")


def test_table_coordinates_keep_the_actual_citation_column():
    parts = [["参数名称", "拟合最终值", "引文", "备注"],
             ["肝清除率", "1.2", "Smith", ""], ["肾清除率", "0.4", "", "Jones"]]
    doc = build_units([{"kind": KIND_TABLE_ROW, "line": i + 1, "text": "  ".join(row)}
                       for i, row in enumerate(parts)])
    for i, (unit, row) in enumerate(zip(doc.units, parts)):
        unit.table_key = (0, 1)
        unit.cells = tuple((f"{i}-{j}", value) for j, value in enumerate(row) if value)
        unit.cell_positions = {f"{i}-{j}": (i, j) for j in range(len(row))}
    result = GuidelineGapChecker(report_types=("pbpk",)).check(doc)
    row, = [f for f in result.findings if f["ruleId"] == PARAM]
    assert row["gapObject"]["parameter"] == "肾清除率"
    assert row["source"]["unitId"] == doc.units[2].unit_id


def test_large_unstructured_row_is_bounded():
    text = "、".join(f"研究A{i} V{i} {i}组 肝清除率" for i in range(200))
    assert len(extract_scopes(text)) <= 64
