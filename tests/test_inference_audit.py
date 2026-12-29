"""AI22 统计推断与制剂比较。所有正文、原生文档和表格均为本机合成。"""
from pathlib import Path
import sys

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, PPKChecker, aggregate_review, build_units, validate_candidate
from server.ai.inference_audit import check_inference_audit
from server.ai.pipeline import ReviewPipeline
from server.ai.stat_audit import check_stat_audit
from server.docxparse import DocxParseEngine
from server.pdfparse import PDFParseEngine
from server.store import Store


RATE = [
    ["组别", "受试者总数（例）", "头痛人数（例）", "发生率（%）"],
    ["低剂量组", "64", "15", "21.4"], ["高剂量组", "61", "14", "23.0"],
]
QUANTILES = [
    ["剂量", "第25百分位数", "中位数", "第75百分位数"],
    ["10 mg", "1.20", "2.50", "2.40"], ["20 mg", "1.00", "1.75", "2.60"],
]
WALD = "组间均值差按试验组减对照组计算，采用同一标准误在点估计两侧构造对称的Wald置信区间。"
DIFF = "第12周评分的组间均值差为1.43分，95%置信区间为[0.88，1.40]分。"
ALPHA = "主要终点的双侧检验采用预先规定的显著性水平α=0.01。"
CLAIM = "组间比较的双侧P值为0.015，差异有统计学意义。"
DIRECT = "达峰浓度的比值按受试制剂与参比制剂的几何均值直接相除计算，受试制剂作分子，参比制剂作分母。"
RAW = "受试制剂的几何均值为146 ng/mL，参比制剂的几何均值为160 ng/mL。"
RATIO = "达峰浓度几何均值比（T/R）为109.59%。"
RULE = "本研究仅以AUC为主要药代终点。方案要求几何均值比的90%置信区间整体落在80.00%至125.00%之内，含端点。"
ACTUAL = "受试制剂与参比制剂的AUC几何均值比为108.12%，90%置信区间为93.06%～125.62%。"
VERDICT = "就AUC而言，两制剂达到方案规定的生物等效性标准。"


def _make_table(rows, title="表1 结果", method="", note=""):
    headers, *body = [list(row) for row in rows]
    t = ParsedTable(title, 1, "caption", headers, body, 1)
    t.cell_ids = {(r, c): f"cell-{r}-{c}" for r, row in enumerate([headers, *body])
                  for c, value in enumerate(row) if value}
    units = [{"kind": "table_caption", "unit_id": t.unit_id, "text": title}]
    if method:
        units.insert(0, {"text": method})
    if note:
        units.append({"kind": "footnote", "text": note})
    return build_units(units), t


def _review(doc, tables=()):
    result = check_inference_audit(doc, list(tables))
    assert result.direction == "AI22"
    anchors = {u.unit_id: u.text for u in doc.units}
    for t in tables:
        anchors.update({loc: [t.header, *t.rows][r][c] for (r, c), loc in t.cell_ids.items()})
    assert len({f["localId"] for f in result.findings}) == len(result.findings)
    for f in result.findings:
        assert not validate_candidate(f)
        assert f["severity"] == "Error" and f["minTier"] == "relaxed" and f["related"]
        for source in [f["source"], *f["related"]]:
            assert source["excerpt"] in anchors[source["unitId"]]
            if "offset" in source:
                assert 0 <= source["offset"] < len(anchors[source["unitId"]])
    return result.findings


def _text(*parts):
    return _review(build_units([{"text": s} if isinstance(s, str) else s for s in parts]))


def _table(*args, **kwargs):
    doc, t = _make_table(*args, **kwargs)
    return _review(doc, [t])


def test_event_rate_real_headers_denominator_and_actual_anchors():
    doc, t = _make_table(RATE, "表1　第4周头痛发生情况", "按组内受试者总数计算发生率，百分比保留一位小数。")
    issue, = _review(doc, [t, t])
    assert issue["ruleId"] == "AI22-EVENT-RATE" and issue["source"]["locationId"] == "cell-1-3"
    assert [r["excerpt"] for r in issue["related"][:2]] == ["15", "64"]
    assert "23.4%" in issue["reason"] and "21.4%" in issue["reason"]
    t.rows[0][-1] = "23.4"
    assert not _review(doc, [t])


@pytest.mark.parametrize("h", [
    ["总例数", "恶心人数", "恶心发生率"], ["组内总人数", "发生头晕人数", "发生率"],
    ["受试者总数(例)", "发生不良事件的受试者数", "发生率"],
    ["N", "Participants with rash", "Incidence"], ["组内人数", "头痛发生人数", "发生率"],
])
def test_named_events_and_percent_sign_in_value(h):
    issue, = _table([h, ["43", "8", "14.2%"]], "表1 不良事件")
    assert issue["ruleId"] == "AI22-EVENT-RATE" and "18.6%" in issue["reason"]


@pytest.mark.parametrize("method", [
    "本表为暴露调整发生率。", "发生率按人年计算。", "采用加权发生率。", "使用Kaplan-Meier估计。",
    "本表报告标准化发生率。", "小样本比例经校正。", "本表采用累积发生率。", "本表按不同分母计算。",
])
@pytest.mark.parametrize("where", ["method", "note"])
def test_special_denominators_and_adjustment(method, where):
    assert not _table(RATE, "表 1 头痛", **{where: method})


@pytest.mark.parametrize("headers,row", [
    (["组内人数", "头痛次数", "发生率（%）"], ["65", "16", "2.2"]),
    (["组内人数", "头痛人数", "恶心发生率（%）"], ["65", "16", "2.2"]),
    (["组内人数", "头痛人数", "恶心人数", "发生率（%）"], ["65", "16", "2", "2.2"]),
    (["组内人数", "头痛人数", "发生率"], ["65", "16", "2.2"]),
    (["组内人数", "女性人数", "发生率（%）"], ["65", "16", "2.2"]),
    (["组内人数", "头痛人数", "发生率（%）"], ["0", "0", "20.0"]),
    (["组内人数", "头痛人数", "发生率（%）"], ["8", "1", "12"]),
    (["组内人数", "头痛人数", "发生率（%）"], ["8", "1", "13"]),
    (["组内人数", "头痛人数", "发生率（%）"], ["80", "1-2", "1.0"]),
])
def test_count_rate_counterexamples(headers, row):
    assert not _table([headers, row], "表1 头痛发生情况")


def test_ai10_previously_covered_event_rate_is_not_repeated():
    doc, t = _make_table([["组别", "总人数", "发生人数", "发生率（%）"], ["A", "64", "15", "21.4"]])
    assert not _review(doc, [t])
    assert [f["ruleId"] for f in PPKChecker(tables=[t]).check(doc).findings] == ["AI10-C02-EVENT-RATE"]


@pytest.mark.parametrize("label", ["校正后", "KM估计", "人年发生率", "加权值", "小样本校正"])
def test_row_labels_can_qualify_the_summarized_rate(label):
    assert not _table([RATE[0], [label, "64", "15", "21.4"]], "表1 头痛发生情况")


def test_out_of_range_percent_in_person_count_table():
    f, = _table([RATE[0], ["甲组", "64", "15", "123.4"]], "表1 头痛发生情况")
    assert "23.4%" in f["reason"]


@pytest.mark.parametrize("count,rate,hit", [
    ("严重不良事件人数", "不良事件发生率（%）", False),
    ("低血糖人数", "不良事件发生率（%）", False),
    ("低血糖人数", "事件发生率（%）", False),
    ("SAE人数", "AE发生率（%）", False),
    ("发生严重不良事件的受试者数", "不良事件发生率（%）", False),
    ("不良事件人数", "严重不良事件发生率（%）", False),
    ("低血糖人数", "低血糖发生率（%）", True),
    ("发生严重不良事件的受试者数", "严重不良事件发生率（%）", True),
    ("SAE人数", "严重不良事件发生率（%）", True),
    ("不良事件人数", "不良事件发生率（%）", True),
])
def test_explicit_incidence_label_includes_event_type_and_severity(count, rate, hit):
    rows = [["组别", "总人数", count, rate], ["A组", "100", "2", "25"]]
    assert bool(_table(rows, "表 1 不良事件汇总")) == hit


def test_generic_incidence_in_a_table_about_all_adverse_events_is_not_a_subtype_rate():
    rows = [["组别", "总人数", "低血糖人数", "发生率（%）"], ["A组", "100", "2", "25"]]
    assert not _table(rows, "表 1 所有不良事件发生率")
    issue, = _table(rows, "表 1 低血糖发生情况")
    assert issue["ruleId"] == "AI22-EVENT-RATE"


@pytest.mark.parametrize("key", [(0, 1), (0, 2), (0, 3), (1, 1), (1, 2), (1, 3)])
def test_merge_marker_suppresses_a_cell_even_with_distinct_ids(key):
    doc, t = _make_table(RATE, "表 1 头痛发生情况")
    t.merged_cells.add(key)
    assert not _review(doc, [t])
    t.merged_cells.clear()
    assert len(_review(doc, [t])) == 1


@pytest.mark.parametrize("codes", [("P01", "P02", "P03"), ("P11", "P12", "P13"), ("P25", "P50", "P75")])
def test_participant_identifiers_never_serve_as_percentile_labels(codes):
    p, q, r = codes
    text = f"各受试者的观测浓度为{p}=9.14，{q}=3.52，{r}=5.34，中位数为5.34。"
    assert not _text(text)
    rows = [["时点", *codes, "中位数"], ["给药前", "9.14", "3.52", "5.34", "5.34"]]
    assert not _table(rows, "表 1 受试者个体浓度分布")
    assert not _table(rows)
    assert not _table(list(zip(*rows)), "表 1 受试者个体浓度分布")


def test_percentile_shorthand_has_a_positive_control():
    rows = [["剂量", "P25", "中位数", "P75"], ["10 mg", "2.64", "1.52", "3.65"]]
    issue, = _table(rows, "表 1 百分位数汇总")
    assert issue["ruleId"] == "AI22-QUANTILE-ORDER"
    item, = _text("分布的P25为2.64，中位数为1.52，P75为3.65。")
    assert item["ruleId"] == "AI22-QUANTILE-ORDER"


@pytest.mark.parametrize("method", [
    "几何均值比T/R不采用直接相除。", "几何均值比T/R无需直接相除。", "几何均值比T/R并非直接计算。",
    "计算T/R时放弃直接相除的方法，改用模型。", "几何均值比T/R未直接相除。",
    "The geometric mean ratio T/R was not calculated by dividing raw values.",
])
def test_denied_geometric_mean_formula_is_not_arithmetic_evidence(method):
    values = "受试制剂几何均值为120，参比制剂几何均值为100。"
    result = "几何均值比为1.10。"
    assert not _text(method, values, result)
    assert not _text(method + values + result)
    assert not _table([["指标", "受试制剂几何均值", "参比制剂几何均值", "几何均值比（T/R）"],
                       ["Cmax", "120", "100", "1.10"]], method=method)


@pytest.mark.parametrize("source,other", [
    ("研究 A", "研究 B"), ("研究A", "研究B"), ("研究 甲", "研究 乙"),
    ("研究编号 PK-001", "研究编号 PK-002"), ("试验 1", "试验 2"),
    ("第一周期", "第二周期"), ("第 1 周期", "第 2 周期"), ("周期一", "周期二"),
    ("Study A", "Study B"), ("Period 1", "Period 2"), ("First period", "Second period"),
])
def test_study_and_period_must_match_the_positive_bioequivalence_claim(source, other):
    method = "方案规定几何均值比的90%置信区间应落在80%至125%之间。"
    data = source + " 的Cmax几何均值比的90%置信区间为76%至100%。"
    claim = " 达到生物等效性标准。"
    assert not _text(method, data, other + claim)
    issue, = _text(method, data, source + claim)
    assert issue["ruleId"] == "AI22-BE-INTERVAL" and "76%" in issue["reason"]


@pytest.mark.parametrize("vertical", [False, True])
def test_quantile_order_works_on_both_axes_with_literal_anchors(vertical):
    rows = list(zip(*QUANTILES)) if vertical else QUANTILES
    issue, = _table(rows, "表1 达峰时间分布")
    assert issue["ruleId"] == "AI22-QUANTILE-ORDER" and issue["source"]["excerpt"] == "2.50"
    assert issue["related"][0]["excerpt"] == "2.40"
    assert issue["source"]["row"] == (2 if vertical else 1)
    assert issue["source"]["col"] == (1 if vertical else 2)


@pytest.mark.parametrize("head,row,hit", [
    (["最小值", "中位数", "最大值"], ["−1.0", "2.50", "2.40"], True),
    (["最大值", "最小值", "中位数"], ["1.0", "0.0", "0.5"], False),
    (["Min", "Median", "Max"], ["1.25", "0.85", "1.50"], True),
    (["Q1（h）", "中位数（h）", "Q3（h）"], ["1.3", "1.2", "1.8"], False),
    (["Q1（h）", "中位数（min）", "Q3（h）"], ["1.3", "90", "1.8"], False),
    (["P10", "P50", "P90"], ["1.01", "2.90", "2.40"], True),
    (["第一四分位数", "中位数", "第三四分位数"], ["1.20", "1.20", "1.20"], False),
    (["Q1", "Median", "Q3"], ["<0.50", "0.20", "0.90"], False),
    (["最小值", "中位数", "中位数", "最大值"], ["1.2", "1.3", "2.7", "1.9"], False),
    (["治疗前中位数", "治疗后中位数", "最大值"], ["7.5", "2.0", "5.0"], False),
])
def test_order_normalization_and_precision(head, row, hit):
    assert bool(_table([head, row], "表 1 分布")) is hit


def test_quantile_missing_or_merged_cell_excluded():
    doc, table = _make_table(QUANTILES)
    del table.cell_ids[1, 2]
    assert not _review(doc, [table])
    table.cell_ids[1, 2] = table.cell_ids[1, 3]
    assert not _review(doc, [table])


@pytest.mark.parametrize("sentence,hit", [
    ("最小值为1.20小时，中位数为2.50小时，最大值为2.40小时。", True),
    ("中位数2.50，最大值2.40。", True), ("Median 2.50, maximum 2.40.", True),
    ("第75百分位数2.40，第25百分位数1.00。", False),
    ("试验组中位数2.50，对照组最大值2.40。", False),
    ("中位数2.50小时，最大值150分钟。", False), ("最小值为1.0，最大值为1.0。", False),
])
def test_quantile_prose(sentence, hit):
    assert bool(_text(sentence)) is hit


@pytest.mark.parametrize("raw", ["1.43", "1.24", "−1.14"])
def test_explicit_symmetric_mean_difference_preserves_all_evidence(raw):
    issue, = _text(WALD, DIFF.replace("1.43", raw))
    assert issue["ruleId"] == "AI22-WALD-CENTER"
    assert "(0.88 + 1.40) / 2 = 1.14" in issue["reason"]
    assert "Wald" in issue["related"][-1]["excerpt"] and len(issue["related"]) == 2


@pytest.mark.parametrize("method,result", [
    (WALD, DIFF.replace("1.43", "1.14")), (WALD, DIFF.replace("1.43", "1.15")),
    (WALD, DIFF.replace("1.43", "1.1")), ("均值差采用Wald区间。", DIFF),
    ("均值差采用非对称Wald置信区间。", DIFF), ("均值差按bootstrap分位数报告。", DIFF),
    (WALD, DIFF.replace("1.43分", "1.43小时")), (WALD, DIFF.replace("组间均值差", "组间均值比")),
    (WALD, DIFF.replace("0.88，1.40", "1.40，0.88")), (WALD, DIFF.replace("95%", "经校正95%")),
    (WALD, DIFF.replace("95%", "对照组的95%")), (WALD, DIFF.replace("95%", "单侧95%")),
    ("小样本经调整，" + WALD, DIFF), ("以对数变换计算。" + WALD.replace("对称", "非对称"), DIFF),
])
def test_wald_needs_one_explicit_method_and_compatible_scale(method, result):
    assert not _text(method, result)


def test_wald_table_requires_original_method():
    rows = [["指标", "均值差", "95% CI"], ["评分", "1.43", "[0.88,1.40]"]]
    item, = _table(rows, method=WALD)
    assert item["ruleId"] == "AI22-WALD-CENTER"
    assert not _table(rows)


@pytest.mark.parametrize("level,p,claim,error", [
    ("0.01", "0.015", "有", True), ("0.01", "0.015", "无", False), ("0.05", "0.015", "有", False),
    ("0.05", "0.015", "无", True), ("0.01", "0.01", "有", False), ("0.01", "0.01", "无", False),
    ("0.10", "0.081", "无", True), ("0.10", "0.081", "有", False), ("1%", "0.015", "有", True),
])
def test_primary_level_explicit_not_default(level, p, claim, error):
    items = _text(ALPHA.replace("0.01", level), CLAIM.replace("0.015", p).replace("有", claim))
    assert bool(items) is error
    if error:
        assert items[0]["ruleId"] == "AI22-PRIMARY-ALPHA" and "主要终点" in items[0]["related"][0]["excerpt"]


@pytest.mark.parametrize("method,result", [
    (ALPHA, CLAIM.replace("组间比较", "次要终点组间比较")),
    (ALPHA, CLAIM.replace("组间比较", "安全性分析")), (ALPHA, "亚组" + CLAIM),
    (ALPHA.replace("双侧", "单侧"), CLAIM), ("按Bonferroni校正。" + ALPHA, CLAIM),
    (ALPHA, CLAIM.replace("双侧", "单侧")), (ALPHA, CLAIM.replace("P值为0.015", "P<0.1")),
    (ALPHA, CLAIM.replace("差异", "另一个终点差异")), (ALPHA, CLAIM.replace("统计学意义", "临床意义")),
    (ALPHA, CLAIM.replace("P值为0.015", "P=0.015，另有P=0.001")),
    (ALPHA, CLAIM.replace("0.015", "1.15")), (ALPHA, CLAIM.replace("0.015", "0.000")),
    (ALPHA, {"text": CLAIM, "section": "其他研究"}), (ALPHA, {"text": CLAIM, "unread": True}),
])
def test_primary_tests_are_not_inferred_across_contexts(method, result):
    assert not _text(method, result)


def test_no_double_report_under_ai14():
    for method, expected in [(ALPHA, "AI22-PRIMARY-ALPHA"), ("显著性水平统一采用双侧α=0.01。", "AI14-P-SIGNIFICANCE")]:
        doc = build_units([{"text": method}, {"text": CLAIM}])
        merged = aggregate_review([check_stat_audit(doc, []), check_inference_audit(doc, [])])
        item, = merged["findings"]
        assert item["ruleId"] == expected


def test_gmr_follows_declared_formula_and_preserves_evidence():
    issue, = _text(DIRECT, RAW, RATIO)
    assert issue["ruleId"] == "AI22-GMEAN-RATIO" and "146 / 160 × 100%" in issue["reason"]
    assert "91.25%" in issue["reason"] and "109.59%" in issue["reason"]
    assert len(issue["related"]) == 3 and "分子" in issue["related"][-1]["excerpt"]
    assert not _text(DIRECT, RAW, RATIO.replace("109.59", "91.25"))
    reverse = "几何均值直接相除，参比制剂作分子，受试制剂作分母。"
    assert not _text(reverse, RAW, RATIO.replace("T/R", "R/T"))
    reverse_issue, = _text(reverse, RAW, RATIO.replace("T/R", "R/T").replace("109.59", "91.25"))
    assert "160 / 146" in reverse_issue["reason"] and "109.59%" in reverse_issue["reason"]


@pytest.mark.parametrize("method,summary,ratio", [
    (DIRECT, RAW, RATIO.replace("109.59%", "0.9125")), (DIRECT, RAW, RATIO.replace("109.59%", "91.50%")),
    ("采用对数转换后模型拟合几何均值比。", RAW, RATIO), ("", RAW, RATIO),
    (DIRECT, RAW.replace("160 ng/mL", "160 mg/L"), RATIO), (DIRECT, RAW.replace("160 ng/mL", "0 ng/mL"), RATIO),
    (DIRECT, RAW, RATIO.replace("T/R", "R/T")), (DIRECT, RAW, RATIO.replace("达峰浓度", "AUC")),
    (DIRECT, RAW.replace("146 ng/mL", "146"), RATIO), (DIRECT, RAW.replace("受试制剂", "参比制剂"), RATIO),
    (DIRECT, RAW, RATIO.replace("109.59%", "109.59")), (DIRECT, "空腹" + RAW, "餐后" + RATIO),
    (DIRECT, "校正后" + RAW, RATIO), (DIRECT, RAW, "最小二乘" + RATIO),
    (DIRECT, RAW.replace("均值", "均值估计范围"), RATIO), (DIRECT, RAW, "小样本" + RATIO),
])
def test_no_arithmetic_guess_for_model_outputs_or_mixed_metrics(method, summary, ratio):
    assert not _text(method, summary, ratio)


def test_geometric_mean_table_uses_the_formula_and_actual_cells():
    rows = [["参数", "受试制剂几何均值（ng/mL）", "参比制剂几何均值（ng/mL）", "几何均值比（T/R）（%）"],
            ["Cmax", "146", "160", "109.59"]]
    item, = _table(rows, method=DIRECT)
    assert item["source"]["excerpt"] == "109.59" and item["ruleId"] == "AI22-GMEAN-RATIO"
    rows[0][1] = "受试制剂几何均值（mg/L）"
    assert not _table(rows, method=DIRECT)


@pytest.mark.parametrize("data,edge", [
    (ACTUAL, "上限 125.62%"), (ACTUAL.replace("93.06%～125.62%", "74.24%至117.09%"), "下限 74.24%"),
    (ACTUAL.replace("93.06%～125.62%", "[0.7424,1.1709]"), "下限 0.7424"),
])
def test_bioequivalence_uses_both_bounds_of_the_prespecified_interval(data, edge):
    f, = _text(RULE, data, VERDICT)
    assert f["ruleId"] == "AI22-BE-INTERVAL" and edge in f["reason"]
    assert f["source"]["excerpt"] == VERDICT[:-1]
    assert "置信区间为" in f["related"][0]["excerpt"]
    assert "80.00%至125.00%" in f["related"][1]["excerpt"]


@pytest.mark.parametrize("rule,data,verdict", [
    (RULE, ACTUAL, VERDICT.replace("达到", "未达到")), (RULE, ACTUAL, VERDICT.replace("达到", "有望达到")),
    (RULE, ACTUAL.replace("125.62", "125.00"), VERDICT), (RULE, ACTUAL.replace("125.62", "124.98"), VERDICT),
    (RULE.replace("125.00", "130.00"), ACTUAL, VERDICT), (RULE.replace("90%", "95%"), ACTUAL, VERDICT),
    (RULE, ACTUAL.replace("AUC", "Cmax"), VERDICT), (RULE, ACTUAL, VERDICT.replace("AUC", "Cmax")),
    (RULE.replace("AUC", "Cmax").replace("几何", "Cmax几何"), ACTUAL, VERDICT),
    (RULE.replace("几何均值比", "点估计"), ACTUAL, VERDICT), ("无等效标准。", ACTUAL, VERDICT),
    (RULE, ACTUAL.replace("几何均值比", "算术平均值"), VERDICT),
    (RULE, ACTUAL.replace("93.06%～125.62%", "125.62%～93.06%"), VERDICT),
    (RULE, ACTUAL.replace("93.06%", "93.06"), VERDICT), (RULE, ACTUAL.replace("125.62%", "125.62"), VERDICT),
    (RULE, ACTUAL.replace("90%", "95%"), VERDICT), (RULE, ACTUAL, "后续计划检验生物等效性。"),
    (RULE, "空腹条件下，" + ACTUAL, "餐后" + VERDICT),
    (RULE, "高变异药物使用标度化方法，" + ACTUAL, VERDICT),
    (RULE.replace("几何均值比", "几何均值比（T/R）"), ACTUAL.replace("几何均值比", "几何均值比（R/T）"), VERDICT),
])
def test_bioequivalence_cannot_be_decided_by_unrelated_or_absent_criteria(rule, data, verdict):
    assert not _text(rule, data, verdict)


def test_bioequivalence_table_keeps_criterion_and_all_corresponding_columns():
    rows = [["指标", "几何均值比（%）", "90%CI", "生物等效性判定"],
            ["AUC", "108.12", "[93.06%,125.62%]", "通过"]]
    item, = _table(rows, method=RULE)
    assert item["ruleId"] == "AI22-BE-INTERVAL" and item["source"]["excerpt"] == "通过"
    assert len(item["related"]) == 8
    rows[1][3] = "未达到"
    assert not _table(rows, method=RULE)


@pytest.mark.parametrize("claim", [
    "研究目标是达到生物等效性标准。", "如果两制剂达到方案规定的生物等效性标准，可以继续。",
    "既往研究中两制剂达到生物等效性标准。", "其他试验中两制剂达到生物等效性标准。",
    "为达到生物等效性标准还需补充资料。", "预期两制剂达到生物等效性标准。",
    "两制剂达到生物等效性标准？", "尚无证据证明两制剂生物等效。",
    "The products were not bioequivalent.", "The products were bioequivalent in a previous study.",
])
def test_be_positive_claim_must_be_an_actual_conclusion_in_this_study(claim):
    assert not _text(RULE, ACTUAL, claim)


@pytest.mark.parametrize("qualifier", ["增量的", "浓度变化的", "同期另一指标的", "其他方法的", "餐后的"])
def test_ci_cannot_be_taken_from_another_quantity(qualifier):
    assert not _text(RULE, ACTUAL.replace("，90%", f"，{qualifier}90%"), VERDICT)


@pytest.mark.parametrize("first,second", [
    ("男性", "女性"), ("队列A", "队列B"), ("第1周期", "第2周期"), ("空腹", "餐后"), ("健康", "患者"),
])
def test_gmr_mixed_cohorts_within_the_same_sentence(first, second):
    assert not _text(DIRECT, RAW.replace("受试制剂", first + "受试制剂").replace("参比制剂", second + "参比制剂"), RATIO)


def test_other_arithmetic_in_previous_sentence_does_not_define_a_geometric_mean_ratio():
    assert not _text("药物浓度直接计算回收率。", RAW, RATIO)


def test_report_specific_interval_not_a_fixed_window():
    criterion = "方案规定AUC几何均值比的95%置信区间应落在0.90至1.10之内。"
    data = "AUC几何均值比为101.00%，95% CI [91.00%,112.10%]。"
    issue, = _text(criterion, data, VERDICT)
    assert issue["ruleId"] == "AI22-BE-INTERVAL" and "0.90, 1.10" in issue["reason"]
    assert not _text(criterion.replace("1.10", "1.15"), data, VERDICT)


def test_english_wald_and_primary_threshold():
    wald, = _text("The mean difference used a symmetric Wald interval.",
                  "Mean difference was 0.16, 95% CI [0.04, 0.12].")
    assert wald["ruleId"] == "AI22-WALD-CENTER"
    level, = _text("The primary endpoint used a two-sided alpha of .01.",
                   "The difference was statistically significant (P=.015).")
    assert level["ruleId"] == "AI22-PRIMARY-ALPHA"


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
@pytest.mark.parametrize("positive", [True, False])
def test_synthetic_native_parser_and_review_recover_every_anchor(tmp_path, fmt, positive):
    path, store = tmp_path / f"synthetic.{fmt}", Store(tmp_path / "data")
    rate = [list(row) for row in RATE]
    quartiles = [list(row) for row in QUANTILES]
    if not positive:
        rate[1][-1] = "23.4"
        quartiles[1][2] = "1.50"
    body = [
        "按组内受试者总数计算发生率，百分比保留一位小数。", "表 1 第4周头痛发生情况", rate,
        "表 2 达峰时间分布", quartiles, WALD, DIFF if positive else DIFF.replace("1.43", "1.14"),
        ALPHA, CLAIM if positive else CLAIM.replace("有统计", "无统计"),
        DIRECT, RAW, RATIO if positive else RATIO.replace("109.59", "91.25"),
        RULE, ACTUAL, VERDICT if positive else VERDICT.replace("达到", "未达到"),
    ]
    if fmt == "docx":
        doc = Document()
        doc.add_heading("研究结果", level=1)
        for item in body:
            if isinstance(item, str):
                doc.add_paragraph(item)
            else:
                tab = doc.add_table(rows=len(item), cols=len(item[0]))
                for r, row in enumerate(item):
                    for c, value in enumerate(row):
                        tab.cell(r, c).text = value
        doc.save(path)
        engine = DocxParseEngine(store)
    else:
        with pymupdf.open() as doc:
            page, y = doc.new_page(width=800, height=880), 70
            for item in body:
                if isinstance(item, str):
                    page.insert_text((50, y), item, fontsize=9, fontname="china-s")
                    y += 36
                else:
                    for row in item:
                        for c, value in enumerate(row):
                            x = 50 + c * 156
                            page.draw_rect((x, y, x + 156, y + 30), width=.4)
                            page.insert_text((x + 3, y + 16), value, fontsize=9, fontname="china-s")
                        y += 30
                    y += 34
            doc.save(path)
        engine = PDFParseEngine(store)
    index = engine.parse_document(path, "test", "v1", "synthetic")
    pipeline = ReviewPipeline(store, {"projectId": "test", "documentVersion": "v1", "format": fmt,
                                      "sourceSha256": index.snapshotSha256, "snapshotPath": path,
                                      "coverage": {}})
    checked = check_inference_audit(pipeline.doc, pipeline.tables)
    review = pipeline.aggregate([checked.to_dict()], {})
    assert review["counts"]["dropped"] == review["counts"]["downgraded"] == 0
    if not positive:
        assert not review["findings"]
        return
    assert {f["ruleId"] for f in review["findings"]} == {
        "AI22-QUANTILE-ORDER", "AI22-WALD-CENTER", "AI22-PRIMARY-ALPHA", "AI22-EVENT-RATE",
        "AI22-GMEAN-RATIO", "AI22-BE-INTERVAL"}, [(u.kind, u.text) for u in pipeline.doc.units]
    assert len(review["findings"]) == 6
    for issue in review["findings"]:
        for ref in [issue["source"], *issue["related"]]:
            loc = pipeline.query.locate_source(ref)
            assert loc.found and ref["excerpt"] in loc.excerpt
