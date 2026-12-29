"""AI21 合成对照组：单位换算、预测值和实测值的除式、自定义接受范围。"""
from pathlib import Path
import sys

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import PBPKChecker, PPKChecker, ParsedTable, aggregate_review, build_units, validate_candidate
from server.ai.pharm_audit import check_pharm_audit
from server.ai.pipeline import ReviewPipeline
from server.docxparse import DocxParseEngine
from server.pdfparse import PDFParseEngine
from server.store import Store


CL = "最终模型的典型清除率为1.2 L/h。"
BAD_CL = "按相同人群换算，典型清除率为1200 mL/min。"
DEF = "定义倍数误差为预测值除以实测值。"
RATIO = "AUC预测值为120 ng·h/mL，实测值为80 ng·h/mL，预测值/实测值为0.67。"
RULE = "事先规定每项预测值/实测值均应在0.5至2.0之间。"
VALUES = "AUC预测值/实测值为1.12，Cmax预测值/实测值为2.34。"
ALL = "所有评价指标均在预设范围内。"


def _check(*texts):
    doc = build_units([{"text": t} if isinstance(t, str) else t for t in texts])
    result = check_pharm_audit(doc, [])
    assert result.direction == "AI21"
    anchors = {u.unit_id: u.text for u in doc.units}
    for f in result.findings:
        assert not validate_candidate(f)
        assert f["severity"] == "Error" and f["minTier"] == "relaxed"
        assert f["checkedScope"] == []
        for ref in [f["source"], *f["related"]]:
            assert ref["excerpt"] in anchors[ref["unitId"]]
            assert 0 <= ref["offset"] < len(anchors[ref["unitId"]])
    return result.findings


def _table(headers, rows, *, caption="表 1 模型结果", before=(), after=()):
    t = ParsedTable(caption, 1, "caption", headers, rows, 1)
    t.cell_ids = {(r, c): f"cell-{r}-{c}" for r, row in enumerate([headers, *rows])
                  for c, value in enumerate(row) if value}
    doc = build_units([*[{"text": v} for v in before],
                       {"kind": "table_caption", "text": caption, "unit_id": "caption"},
                       *[{"kind": "table_row", "text": "  ".join(row), "unit_id": t.cell_ids[r, 0]}
                         for r, row in enumerate([headers, *rows])], *[{"text": v} for v in after]])
    return doc, t


def test_clearance_conversion_two_anchors_show_work():
    f, = _check(CL, BAD_CL)
    assert f["ruleId"] == "AI21-CLEARANCE-UNIT"
    assert "1.2 L/h = 20 mL/min" in f["reason"] and "1200" in f["reason"]
    assert f["source"]["excerpt"] == BAD_CL[:-1]
    assert f["related"][0]["excerpt"] == CL[:-1]
    assert f["source"]["offset"] == BAD_CL.index("1200")


@pytest.mark.parametrize("text", [
    "清除率为1.2 L/h，即1200 mL/min。", "最终模型CL为1.2L/h（1200mL/min）。",
    "最终模型典型清除率为1.2升/小时。折算为1200毫升/分钟。",
    "清除率为1.2 L·h⁻¹，折合1200 mL·min⁻¹。",
    "清除率为１．２ Ｌ／ｈ，即１２００ ｍＬ／ｍｉｎ。",
    "清除率为20 mL/min，相当于1200 L/h。", "表观清除率（CL/F）为1.2 L/h，折合1200 mL/min。",
    "The typical clearance was 1.2 L/h, equivalent to 1200 mL/min.",
    "最终模型的典型清除率为1.2 L/h。最终模型的典型清除率为1200 mL/min。",
    "模型 V2 典型清除率为1.2 L/h。按模型 V2 换算，典型清除率为1200 mL/min。",
])
def test_equivalent_units_and_explicit_conversion_errors(text):
    issue, = _check(text)
    assert issue["ruleId"] == "AI21-CLEARANCE-UNIT"


@pytest.mark.parametrize("first,second", [
    (CL, BAD_CL.replace("1200", "20")), (CL, BAD_CL.replace("1200", "20.8")),
    ("清除率为20 mL/min。", "换算为1.2 L/h。"),
    ("清除率为1.20 L/h。", "换算为20.08 mL/min。"),
    ("清除率为1.2 L/h。", "换算为1200 mL/h。"),
    ("清除率为1.2 L/h。", "换算为0.02 L/min。"),
    ("初始模型的典型清除率为1.2 L/h。", BAD_CL),
    ("肾清除率为1.2 L/h。", "按相同人群换算，肝清除率为1200 mL/min。"),
    ("最终模型CL/F=1.2 L/h。", "按相同人群换算，CL=1200 mL/min。"),
    ("模型 V1 典型清除率为1.2 L/h。", "按模型 V2 换算，典型清除率为1200 mL/min。"),
    ("最终模型成人的典型清除率为1.2 L/h。", "儿童换算后典型清除率为1200 mL/min。"),
    ("队列甲典型清除率为1.2 L/h。", "按队列乙换算，典型清除率为1200 mL/min。"),
    ("清除率为1.2 L/h。", "其他人群清除率为1200 mL/min。"),
    (CL, "按相同人群换算，清除率中位数为1200 mL/min。"),
    (CL, "调整体重后换算，典型清除率为1200 mL/min。"),
    (CL, "按相同人群换算，典型清除率为1200 mL/min/1.73m²。"),
    (CL, "按相同人群换算，典型清除率为1200 mL/min/kg。"),
    (CL, "按相同人群换算，典型清除率为1200 mL/min·kg⁻¹。"),
    (CL, "按体表面积归一化换算，典型清除率为1200 mL/min。"),
    (CL, "按相同人群换算，典型清除率为1200 ML/min。"),
    (CL, "典型清除率为1200 mL/min。"),
    (CL, "按相同人群换算，典型清除率为1200 L/h。"),
    ("最终模型典型清除率为1.2 L/h/kg。", BAD_CL),
    ("最终模型典型清除率为1.2±0.3 L/h。", BAD_CL),
    ("最终模型典型清除率为1.2 L/h。", "按相同人群换算，典型清除率为1200 mL/min（仅为示例）。"),
    ("最终模型典型清除率为1.2 L/h。", "按相同人群换算，典型清除率为1200 mL/min，后者为候选值。"),
    (CL, "按相同人群换算，典型清除率为1200 mL/min，未采用相同模型。"),
    (CL, "按相同人群换算，典型清除率为1200 mL/min，仅供参考。"),
])
def test_clearance_rounding_denominator_and_context(first, second):
    assert not _check(first, second)


def test_scope_break_and_table_footnote():
    assert not _check(CL, {"kind": "heading", "text": "另一个研究"}, BAD_CL)
    assert not _check(CL, {"text": "", "unread": True}, BAD_CL)
    assert not _check(CL, {"text": BAD_CL, "section": "参考文献"})
    assert not _check(CL, BAD_CL, {"kind": "footnote", "text": "清除率已经按体重标准化。"})
    assert not _check(CL, {"page": 2, "text": BAD_CL})


def test_ratio_orientation_preserves_four_evidence_fragments():
    item, = _check(DEF, RATIO)
    assert item["ruleId"] == "AI21-RATIO-DIRECTION"
    assert "120 / 80 = 1.50" in item["reason"] and "0.67" in item["reason"]
    assert item["source"]["excerpt"] == "预测值/实测值为0.67"
    assert [s["excerpt"] for s in item["related"]] == ["AUC预测值为120 ng·h/mL", "实测值为80 ng·h/mL", DEF[:-1]]
    assert item["source"]["offset"] == RATIO.index("0.67")


@pytest.mark.parametrize("text,ratio", [
    ("Cmax预测值120 ng/mL，观测值80 ng/mL，实测值除以预测值为1.50。", "80 / 120 ≈ 0.67"),
    ("AUC0-t预测值120，实测值80，预测值÷实测值为0.67。", "120 / 80 = 1.50"),
    ("AUC预测值120，观测值80，预测值／观测值为0.67。", "120 / 80 = 1.50"),
    (DEF + "AUC预测值为120，实测值为80，倍数误差为0.67。", "120 / 80 = 1.50"),
    ("Predicted AUC was 120 ng·h/mL, observed AUC was 80 ng·h/mL, predicted/observed ratio was 0.67.",
     "120 / 80 = 1.50"),
])
def test_ratio_explicit_formula_and_reversed_arithmetic(text, ratio):
    item, = _check(text)
    assert ratio in item["reason"]


@pytest.mark.parametrize("text", [
    "定义倍数误差为实测值除以预测值。" + RATIO.replace("预测值/实测值", "实测值/预测值"),
    RATIO.replace("0.67", "1.50"), RATIO.replace("0.67", "1.51"),
    RATIO.replace("80 ng·h/mL", "80 mg·h/L"), RATIO.replace("80 ng·h/mL", "80"),
    RATIO.replace("80 ng·h/mL", "0 ng·h/mL"), RATIO.replace("实测值为80", "Cmax实测值为80"),
    RATIO.replace("0.67", "0.67%"), RATIO.replace("0.67", "0.67至1.50"),
    RATIO.replace("0.67", "0.67e-1"), RATIO.replace("预测值/实测值为", "绝对倍数误差为"),
    "AUC预测值为120，实测值为80，倍数误差为0.67。", "基于几何均值，" + RATIO,
    "甲组Cmax预测值120，乙组实测值80，预测值/实测值0.67。",
    "成人Cmax预测值120，儿童实测值80，预测值/实测值0.67。",
    "队列A的预测值120、队列B的实测值80，预测值/实测值0.67。",
    "AUC预测值120 ng h/L，观测值80 ng h/mL，预测值/实测值0.67。",
    "AUC预测值120，实测值80，预测值和实测值的比值为0.67。",
    "AUC预测值120，实测值80，预测值/实测值为0.67（采用倒数）。",
    "AUC预测值120，实测值80，预测值/实测值为0.67（均为约数）。",
])
def test_ratio_counterexamples(text):
    assert not _check(text)


def test_acceptance_links_rule_actual_ratio_and_universal_conclusion():
    item, = _check(RULE, VALUES, ALL)
    assert item["ruleId"] == "AI21-ACCEPTANCE-ALL"
    assert item["source"]["excerpt"] == ALL[:-1]
    assert [s["excerpt"] for s in item["related"]] == [RULE[:-1], "Cmax预测值/实测值为2.34"]
    assert "Cmax" in item["reason"] and "2.34" in item["reason"] and "[0.5, 2.0]" in item["reason"]


@pytest.mark.parametrize("low,high,value", [("0.50", "2", "0.42"), ("0.8", "1.25", "1.27"),
                                             ("0.33", "3", "3.25"), ("0.75", "1.33", "0.64")])
def test_no_fixed_acceptance_limits(low, high, value):
    rule = f"预设实测值/预测值的可接受范围为[{low}, {high}]。"
    item, = _check(rule, f"Cmax实测值/预测值为{value}。", "所有指标均达标。")
    assert f"[{low}, {high}]" in item["reason"]


@pytest.mark.parametrize("texts", [
    (RULE.replace("0.5至2.0", "0.33至3.0"), VALUES, ALL), (VALUES, ALL), (RULE, VALUES),
    (RULE, VALUES.replace("2.34", "2.00"), ALL), (RULE, VALUES.replace("2.34", "0.5"), ALL),
    (RULE.replace("2.0", "1.995"), VALUES.replace("2.34", "2.00"), ALL),
    (RULE, VALUES, "除Cmax外，所有评价指标均在预设范围内。"), (RULE, VALUES, "部分指标满足预设标准。"),
    (RULE, VALUES, "并非所有评价指标均在预设范围内。"), (RULE, VALUES, "指标未全部达标。"),
    (RULE, VALUES, "所有样本均通过质控。"), (RULE, VALUES, "所有指标均未通过。"),
    (RULE, VALUES, "所有AUC指标均在预设范围内。"), (RULE.replace("每项", "AUC"), VALUES, ALL),
    (RULE, VALUES.replace("预测值/实测值", "实测值/预测值"), ALL),
    (RULE, RULE.replace("2.0", "3.0"), VALUES, ALL),
    (RULE.replace("事先规定", "文献建议"), VALUES, ALL),
    (RULE.replace("事先规定", "未规定"), VALUES, ALL),
    (RULE, "情景S3的" + VALUES, "情景S2的" + ALL),
    (RULE, VALUES, {"kind": "heading", "text": "其他研究"}, ALL),
    (RULE, VALUES, {"text": "", "unread": True}, ALL),
    (RULE, VALUES, {"text": ALL, "section": "参考文献"}),
    ("参数范围为0.5至2.0。", VALUES, ALL), ("采用两倍标准。", VALUES, ALL),
    (RULE, VALUES, "所有评价指标均在预设范围内？"), (RULE, VALUES, "按历史标准，所有评价指标达标。"),
    (RULE, VALUES, "如果采用三倍判据，所有指标均达标。"), (RULE, VALUES, "我们希望全部指标均达标。"),
    (RULE, VALUES, "全部指标满足条件才能达标。"), (RULE, VALUES, "所有指标符合标准的比例为80%。"),
    ("事先规定采样时间为0.5至2.0 h，记录预测值/实测值。", VALUES, ALL),
])
def test_no_guessed_limit_scope_or_universal_claim(texts):
    assert not _check(*texts)


def test_arithmetic_problem_does_not_create_secondary_acceptance_error():
    item, = _check(RULE, RATIO.replace("0.67", "2.34"), ALL)
    assert item["ruleId"] == "AI21-RATIO-DIRECTION"


@pytest.mark.parametrize("sentence", [
    "事先规定在第7至14天计算每项预测值/实测值。",
    "事先规定在2025-02-20评估所有预测值/实测值。",
    "事先规定每项预测值/实测值应在7至14天计算。",
    "事先规定每项预测值/实测值的访视窗口为第7至14天。",
    "事先规定每项预测值/实测值测定时间为7至14。",
    "事先规定每项预测值/实测值应在2025-02-20完成。",
    "事先规定每项预测值/实测值在7至14小时比较。",
    "事先规定每项预测值/实测值的剂量为7至14 mg。",
    "事先规定每项预测值/实测值的计算样本数为7至14例。",
    "Predicted/observed ratio must be assessed on days 7 to 14.",
    "The predefined predicted/observed window was 7 to 14 days.",
])
def test_acceptance_limit_is_directly_attached_to_ratio_not_calendar_or_quantity(sentence):
    reported = "AUC预测值/实测值为1.12。"
    assert not _check(sentence, reported, ALL)
    assert not _check(sentence + reported + ALL)


@pytest.mark.parametrize("sentence", [
    "成人AUC预测值为120，实测值为80，儿童AUC预测值/实测值为0.67。",
    "队列甲的AUC预测值为120，实测值为80，队列乙的AUC预测值/实测值为0.67。",
    "情景S1预测值为120，实测值为80，情景S2预测值/实测值为0.67。",
    "原型药AUC预测值为120，实测值为80，其他药AUC预测值/实测值为0.67。",
    "AUC预测值为120，实测值为80，试验组预测值/实测值为0.67。",
    "AUC预测值为120，实测值为80，预测值/实测值为0.67（儿童）。",
    "儿童AUC预测值/实测值为0.67，成人AUC预测值120，实测值80。",
    "Adults: predicted AUC 120, observed AUC 80, pediatric predicted/observed ratio = 0.67.",
])
def test_all_three_terms_must_describe_one_population_and_scenario(sentence):
    assert not _check(DEF, sentence)


@pytest.mark.parametrize("conversion", [
    "对应的肾血流量为1200 mL/min。", "对应的输注速度为 2 mL/min。",
    "对应的肾灌注量为1200 mL/min。", "对应另一种参数为1200 mL/min。",
    "换算后，独立测量值为1200 mL/min。", "即约 22 mL/min。",
    "约折合22 mL/min。", "即 22 mL/min 左右。", "对应的流速为22 mL/min。",
    "equivalent to an infusion rate of 2 mL/min.", "equivalent to roughly 22 mL/min.",
])
def test_elided_clearance_needs_an_exact_restatement_of_the_same_quantity(conversion):
    assert not _check("清除率为1.20 L/h，" + conversion)
    assert not _check("清除率为1.20 L/h。", conversion)


@pytest.mark.parametrize("claim", [
    "全部研究中心通过验收。", "模型稳定性指标均达标。", "所有指标的平均值均达标。",
    "所有模型的平均误差均达标。", "所有评价指标的均值均在预设范围内。",
    "所有临床疗效指标均满足标准。", "所有受试者的安全性指标均符合要求。",
    "全部质控样品均在预设范围内。", "模型收敛性和稳定性均达标。", "所有变量的中位数均达标。",
    "所有剂量组均通过验收。", "全部研究中心，均达标。", "All research centers passed acceptance.",
    "All mean ratios were within the predefined range.",
])
def test_unrelated_acceptance_claim_does_not_describe_the_individual_ratios(claim):
    assert not _check(RULE, VALUES, claim)
    assert not _check(RULE + VALUES + claim)


def test_intervening_result_breaks_shorthand_summary():
    assert not _check(RULE, VALUES, "以下仅评价装置性能。", ALL)


@pytest.mark.parametrize("claim", [
    ALL, "所有指标均达标。", "全部达标。", "所有预测值/实测值均在接受范围内。",
    "各项比值均符合预设标准。", "所有预测指标均满足要求。", "All ratios were within the predefined range.",
])
def test_explicit_acceptance_subjects_still_match(claim):
    f, = _check(RULE, VALUES, claim)
    assert f["ruleId"] == "AI21-ACCEPTANCE-ALL" and "Cmax" in f["reason"]
    assert "2.34" in f["related"][1]["excerpt"]


def test_shorthand_cl_and_matching_population_still_match():
    a, = _check("典型清除率为1.20 L/h，即22 mL/min。")
    b, = _check("成人AUC预测值为120，实测值为80，成人AUC预测值/实测值为0.67。")
    assert a["ruleId"] == "AI21-CLEARANCE-UNIT"
    assert b["ruleId"] == "AI21-RATIO-DIRECTION"


@pytest.mark.parametrize("header,label", [
    (["参数", "L/h", "mL/min"], "典型清除率"),
    (["组别", "清除率（L/h）", "清除率（mL/min）"], "甲组"),
    (["版本", "CL/F (L/h)", "CL/F (mL/min)"], "V3"),
])
def test_clearance_table_report_and_distinct_original_locations(header, label):
    doc, t = _table(header, [[label, "1.2", "1200"], [label, "1.2", "20"]])
    result = check_pharm_audit(doc, [t, t])
    item, = result.findings
    assert not validate_candidate(item)
    assert item["ruleId"] == "AI21-CLEARANCE-UNIT" and "20 mL/min" in item["reason"]
    assert item["source"]["locationId"] == t.cell_ids[1, 2]
    assert item["related"][0]["locationId"] == t.cell_ids[1, 1]
    t.cell_ids[1, 2] = t.cell_ids[1, 1]
    assert not check_pharm_audit(doc, [t]).findings


@pytest.mark.parametrize("headers,row", [
    (["参数", "L/h", "mL/min/1.73m²"], ["清除率", "1.2", "1200"]),
    (["参数", "L/h", "mL/min"], ["肾清除率", "1.2", "1200"]),
    (["组别", "CL (L/h)", "CL/F (mL/min)"], ["甲", "1.2", "1200"]),
    (["参数", "L/h", "mL/min"], ["清除率", "1.2"]),
    (["参数", "L/h", "mL/min"], ["体重校正清除率", "1.2", "1200"]),
    (["组别", "成人清除率 (L/h)", "儿童清除率 (mL/min)"], ["甲", "1.2", "1200"]),
])
def test_table_only_compares_an_unambiguous_parameter(headers, row):
    doc, t = _table(headers, [row])
    assert not check_pharm_audit(doc, [t]).findings


def test_ratio_only_table_and_summary_cite_the_correct_metric_and_headers():
    doc, t = _table(["评价指标", "预测值/实测值"], [["AUC", "1.12"], ["Cmax", "2.34"]],
                    before=[RULE], after=[ALL])
    item, = check_pharm_audit(doc, [t]).findings
    assert item["ruleId"] == "AI21-ACCEPTANCE-ALL"
    assert {s["excerpt"] for s in item["related"]} == {
        RULE[:-1], "评价指标", "预测值/实测值", "Cmax", "2.34"}
    del t.cell_ids[2, 1]
    assert not check_pharm_audit(doc, [t]).findings


def test_legacy_ai10_and_ai11_ownership():
    title = {"kind": "heading", "text": "PBPK 报告"}
    for paragraph, covered in [
        (CL + BAD_CL, "AI11-B02-PARAM-CONFLICT"),
        (DEF + "预测值为120，实测值为80，比值为0.67。", "AI10-B04-RATIO-ERROR"),
    ]:
        doc = build_units([title, {"text": paragraph}])
        result = check_pharm_audit(doc, [])
        assert not result.findings
        merged = aggregate_review([PPKChecker().check(doc), PBPKChecker().check(doc), result])
        assert [f["ruleId"] for f in merged["findings"]].count(covered) == 1
    doc, t = _table(["指标", "预测值", "实测值", "预测值/实测值"], [["AUC", "120", "80", "0.67"]],
                    caption="表 1 PBPK 预测表现")
    assert not check_pharm_audit(doc, [t]).findings
    assert any(f["ruleId"] == "AI11-B04-TABLE-RATIO-ERROR" for f in PBPKChecker().check(doc).findings)


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
def test_native_document_pipeline_anchors_all_three_calculations(tmp_path, fmt):
    path = tmp_path / f"synthetic.{fmt}"
    store = Store(tmp_path / "db")
    parts = ["群体药代动力学（PPK）分析。", CL, BAD_CL, DEF, RATIO, RULE, "表 1 模型预测比值"]
    rows = [["评价指标", "预测值/实测值"], ["AUC", "1.12"], ["Cmax", "2.34"]]
    if fmt == "docx":
        doc = Document()
        doc.add_heading("结果", level=1)
        for text in parts:
            doc.add_paragraph(text)
        tab = doc.add_table(rows=len(rows), cols=len(rows[0]))
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                tab.cell(r, c).text = value
        doc.add_paragraph(ALL)
        doc.save(path)
        engine = DocxParseEngine(store)
    else:
        with pymupdf.open() as doc:
            page = doc.new_page()
            for k, text in enumerate(parts):
                page.insert_text((60, 70 + k * 36), text, fontsize=9, fontname="china-s")
            for r, row in enumerate(rows):
                for c, value in enumerate(row):
                    x, y = 60 + c * 150, 315 + r * 32
                    page.draw_rect((x, y, x + 150, y + 32), width=.4)
                    page.insert_text((x + 3, y + 18), value, fontsize=9, fontname="china-s")
            page.insert_text((60, 460), ALL, fontsize=9, fontname="china-s")
            doc.save(path)
        engine = PDFParseEngine(store)
    parsed = engine.parse_document(path, "test", "v1", "synthetic")
    pipeline = ReviewPipeline(store, {"projectId": "test", "documentVersion": "v1", "format": fmt,
                                      "sourceSha256": parsed.snapshotSha256, "snapshotPath": path,
                                      "coverage": {}})
    result = check_pharm_audit(pipeline.doc, pipeline.tables)
    review = pipeline.aggregate([result.to_dict()], {})
    assert review["counts"]["error"] == 3, [(u.kind, u.text) for u in pipeline.doc.units]
    assert review["counts"]["dropped"] == review["counts"]["downgraded"] == 0
    assert {f["ruleId"] for f in review["findings"]} == {
        "AI21-ACCEPTANCE-ALL", "AI21-RATIO-DIRECTION", "AI21-CLEARANCE-UNIT"}
    for f in review["findings"]:
        for src in [f["source"], *f["related"]]:
            anchor = pipeline.query.locate_source(src)
            assert anchor.found and src["excerpt"] in anchor.excerpt
