"""仅用合成文本与原生表格核对 AI14 的统计判定、证据和反例。"""
from decimal import Decimal, ROUND_HALF_DOWN, ROUND_HALF_UP
from pathlib import Path
import sys

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, aggregate_review, build_units, validate_candidate
from server.ai.pipeline import ReviewPipeline
from server.ai.stat_audit import _grim_reason, check_stat_audit
from server.docxparse import DocxParseEngine
from server.pdfparse import PDFParseEngine
from server.store import Store


def _audit(*texts):
    doc = build_units([{"text": t} if isinstance(t, str) else t for t in texts])
    result = check_stat_audit(doc, [])
    assert result.direction == "AI14"
    originals = {unit.unit_id: unit.text for unit in doc.units}
    for item in result.findings:
        assert not validate_candidate(item)
        assert item["checkedScope"] == []
        for source in [item["source"], *item["related"]]:
            text = originals[source["unitId"]]
            assert source["excerpt"] in text
            assert 0 <= source["offset"] < len(text)
    return result.findings


def _table(headers, rows, title="表 1 统计结果", footnote=""):
    table = ParsedTable(title, 1, "caption", headers, rows, 1)
    table.cell_ids = {(r, c): f"cell-{r}-{c}" for r, row in enumerate([headers, *rows])
                      for c, value in enumerate(row) if value}
    units = [{"kind": "table_caption", "text": title, "unit_id": "caption"}]
    if footnote:
        units.append({"kind": "footnote", "text": footnote})
    return build_units(units), table


@pytest.mark.parametrize("text,reason", [
    ("单项整数评分（1～7分），n=28，均值为5.19。", "[145.18, 145.46]"),
    ("单项Likert评分（1至7分），有效样本量28例，平均值5.19分。", "样本量为 28"),
    ("有效样本量为7，单题评分为整数，算术均值2.50。", "保留 2 位"),
    ("整数评分（-5至5分），N=7，均值=-2.50。", "[-17.535, -17.465]"),
    ("每人完成3个整数条目，条目平均分为3.35，n=7。", "分母为 21"),
    ("单项整数评分范围1至5分，100人，均值=5.1。", "超出文中评分范围"),
    ("单项整数评分（1～7分），Ｎ＝２８，均值为５．１９。", "145.18"),
    ("Single-item Likert rating (n=28), mean = 5.19.", "145.18"),
    ("单项整数评分，样本量为7，平均2.50分。", "保留 2 位"),
    ("单题评分按1至5分计，计分步长为1分，n=7，均分2.50。", "保留 2 位"),
])
def test_grim_clear_bases_and_exact_rounded_total(text, reason):
    finding, = _audit(text)
    assert (finding["ruleId"], finding["severity"], finding["minTier"]) == ("AI14-GRIM-MEAN", "Warning", "standard")
    assert reason in finding["reason"]
    assert "造假" not in finding["reason"]
    assert finding["source"]["excerpt"] == text[:-1]


@pytest.mark.parametrize("text", [
    "单项整数评分（1～7分），n=28，均值为5.18。",
    "整数评分，N=8，均值2.12。", "整数评分，N=8，均值2.13。",
    "整数评分，N=8，均值-2.12。", "整数评分，N=8，均值-2.13。",
    "整数评分，N=7，均值2.4。", "整数评分，N=100，均值5.19。",
    "整数评分，n=0，均值2.50。", "整数评分，n=-7，均值2.50。",
    "整数评分，n=12.5，均值5.19。", "整数评分，n=7，均值5.19%。",
    "整数评分，N=28，均值为5.19e-2。", "Likert量表，N=28，均值为5.19。",
    "各条目均为整数评分，N=28，均值5.19。", "评分范围1至7分，N=28，均值5.19。",
    "单项连续评分，N=28，均值5.19。", "VAS连续整数评分，N=28，均值5.19。",
    "整数评分，调整均值5.19，N=28。", "整数评分，N=28，加权均值为5.19。",
    "单项整数评分，n=28，采用多重插补，均值5.19。", "浓度均值5.19，n=28。",
    "A组n=28，B组n=31，单项整数评分均值5.19。", "整数评分，n=28，均值5.19与均值5.21。",
    "单项整数评分，N=28。均值为5.19。", "整数评分，n=28，最小二乘均值5.19。",
    "每人完成3个整数条目，条目平均分为3.33，n=7。", "整数条目平均分3.35，n=7。",
    "单题非整数评分，n=28，均值5.19。", "整数评分，n=7，均值5.19/10。",
    "单项整数评分，n=28，均值为5.18，95%CI[1-5]。",
    "单题整数评分，样本量=7~10，均值2.50。", "整数评分均值为3.50，样本量为7或10。",
    "样本量为1,007人，单项整数评分均值为5.19。", "7名受试者对两个单项整数评分求平均，均值为5.19。",
    "本研究共28人，A组整数评分均值5.19。", "本次试验纳入28名患者，其中男性单项整数评分均值5.19。",
    "本项采用插补。单项整数评分，N=28，均值为5.19。", "单项整数评分，N=28，均值为5.19。后者为多重插补值。",
])
def test_grim_counterexamples(text):
    assert not _audit(text)


def test_grim_matches_exhaustive_integer_totals_at_both_tie_rules():
    # 枚举所有可达整数总分，独立于实现中的上下界整除算法。
    for n in range(1, 13):
        for digits in (1, 2):
            unit = Decimal(1).scaleb(-digits)
            possible = {(Decimal(s) / n).quantize(unit, rounding=mode)
                        for s in range(-n, n + 1) for mode in (ROUND_HALF_UP, ROUND_HALF_DOWN)}
            for i in range(-(10 ** digits), 10 ** digits + 1):
                mean = i * unit
                reason = _grim_reason(str(mean), n, "整数评分（-1至1分）")
                assert bool(reason) == (mean not in possible), (mean, n, digits)


@pytest.mark.parametrize("text,rule", [
    ("P=1.20。", "P-RANGE"), ("p值为−.002。", "P-RANGE"),
    ("Ｐ＝１．５。", "P-RANGE"), ("P-value = 105%。", "P-RANGE"),
    ("p<0。", "P-RANGE"), ("P > 1。", "P-RANGE"), ("P≤−0.1。", "P-RANGE"),
    ("95% CI [1.20, 0.90]。", "CI-ORDER"), ("95％置信区间为（−0.10，−0.20）。", "CI-ORDER"),
    ("90%置信区间下限为1.2，上限为1.0。", "CI-ORDER"),
    ("95% confidence interval: 0.9 to −1.2.", "CI-ORDER"),
    ("95% CI 23%–17%。", "CI-ORDER"), ("90%CI 1.30-0.99。", "CI-ORDER"),
    ("90%CI［1.21，1.01］。", "CI-ORDER"),
    ("标准差为−0.40。", "NEGATIVE-SPREAD"), ("样本方差=-3。", "NEGATIVE-SPREAD"),
    ("标准误=-0.08。", "NEGATIVE-SPREAD"), ("SD=-0.02。", "NEGATIVE-SPREAD"),
    ("标准差（SD）为−0.20。", "NEGATIVE-SPREAD"), ("P值等于1.20。", "P-RANGE"),
])
def test_impossible_statistic_has_specific_evidence_and_relaxed_error(text, rule):
    item, = _audit(text)
    assert (item["ruleId"], item["minTier"], item["severity"]) == ("AI14-" + rule, "relaxed", "Error")
    assert item["category"] == "统计报告"


@pytest.mark.parametrize("text", [
    "P=.000。", "p值为0.0000。", "P = 0。", "P≤0。",
])
def test_printed_zero_is_a_precision_warning(text):
    item, = _audit(text)
    assert item["ruleId"] == "AI14-P-ZERO" and item["minTier"] == "standard"
    assert "精度" in item["reason"]


@pytest.mark.parametrize("text", [
    "下列指标P=1。", "p=0.01。", "p=1.5e-3。", "P=1.23×10⁻⁴。", "p=2.12 × 10^-5。",
    "P=2/100。", "P=0,031。", "P=12%。", "P>−0.10。", "P<1.2。", "P≥1。", "P<.001。",
    "血压MAP=110 mmHg。", "P=3.5 kPa。", "功率P=2。", "LogP=2.9。", "浓度CP=2.1。",
    "单侧95%CI下限为2.0。", "95% CI [-2.1,-1.2]。", "95% CI [-1.1, +0.1]。",
    "95% CI [1.0,1.0]。", "95% CI [90%, 1.2]。", "心脏指数 CI 3.4-2.2。",
    "估计值1.3，95% CI [1.1,1.2]，P=0.70。", "SD=0。", "协方差为-3。", "ΔSD=-0.3。",
    "均值为-1.2，标准差为0.3。", "随机效应方差估计值为-0.10。",
    "示例：P=1.2。", "P=1.2e-9999。", "P=123456789012345678901234567890。",
    "临床模型 p=2, q=1。", "P=1.4 h。", "P=0.000 1。", "P = 3 个单位。",
    "P = 1.25 10^-4。", "P = 1.25 · 10⁻⁴。", "各访视CI=2.4,2.1。",
])
def test_precision_units_different_tests_and_non_statistical_numbers(text):
    assert not _audit(text)


@pytest.mark.parametrize("text", [
    "两组差异有统计学意义（α=0.05，P=0.20）。",
    "α=0.05，P=0.003，差异无统计学意义。",
    "显著性水平设为5%，两组差异未达到统计学意义（P<.05）。",
    "按α=.01，组间差异具有统计学意义，P>.01。",
    "检验水准为0.01。P=0.031，差异有统计学意义。",
    "以 P<0.05 为差异有统计学意义。P=0.062，差异显著。",
    "At alpha=.05, the result was not statistically significant (p=.002).",
    "试验组与对照组的差异有统计学意义（α=0.05，P=0.20）。",
    "组间无显著差异（α=0.05，P=.01）。", "α=.05，P=1.2×10⁻³，差异无统计学意义。",
])
def test_claim_requires_a_reported_level_and_unambiguous_comparison(text):
    item, = _audit(text)
    assert (item["ruleId"], item["severity"], item["minTier"]) == ("AI14-P-SIGNIFICANCE", "Warning", "standard")
    assert "检验水准" in item["reason"]


@pytest.mark.parametrize("text", [
    "差异有统计学意义（P=0.20）。", "P=0.03，差异有统计学意义，α=0.05。",
    "P=0.020，差异无统计学意义，α=0.01。", "α=.05，P=.05，差异有统计学意义。",
    "α=0.051，P=0.05，差异无统计学意义。", "α=.05，P≤.05，差异无统计学意义。",
    "α=.05，P<.30，差异有统计学意义。", "α=0.05，两组P=0.01及P=0.10，差异有统计学意义。",
    "α=0.05，P=0.02，多重性校正后差异无统计学意义。",
    "α=0.05，P=0.16，差异有临床意义。", "α=.05，P=.02，达到等效性，差异无统计学意义。",
    "组A具有统计学意义，但组B的P=.32，α=.05。", "本研究P<0.05为差异有统计学意义。",
    "α=0.05，P=0.004，差异不具有统计学意义的可能性小。", "α=.05，P=.20，差异不具有统计学意义。",
    "α=.05，P=.2，A组有统计学意义，B组暂无资料。",
    "显著性水平α=0.05，肺部症状差异有统计学意义，胃部症状P=0.21。",
    "P=0.20，α=0.05，尚无证据认为差异有统计学意义。", "P=0.20，α=0.05，无法证明两组差异有统计学意义。",
    "主要终点α=0.05。次要终点P=0.02，差异无统计学意义。",
])
def test_no_inferred_significance_or_decision_at_rounded_boundary(text):
    assert not _audit(text)


def test_an_explicit_common_rule_is_linked_and_conflicting_levels_stop_propagation():
    method = "本研究统一采用双侧检验，α=0.05。"
    result = "两组差异有统计学意义（P=0.24）。"
    item, = _audit(method, result)
    assert item["related"][0]["excerpt"] == method[:-1]
    assert item["source"]["unitId"] != item["related"][0]["unitId"]
    assert not _audit(method, "关键次要终点α=0.01。", result)
    assert not _audit(method, "分析时采用Bonferroni校正。", result)
    assert not _audit({"text": "P=1.20。", "section": "参考文献"}, {"text": "P=1.20。", "unread": True})


@pytest.mark.parametrize("method,statement", [
    ("检验水准设为双侧α=0.05。", "主要终点的组间差异有统计学意义（P=0.081）。"),
    ("采用双侧检验，显著性水平设定为5%。", "两组差异无统计学意义（P=.014）。"),
    ("双侧 α = .01。", "主要终点差异有统计学意义（P=.031）。"),
    ("以P<0.05为差异有统计学意义。", "两组差异有统计学意义（P=0.081）。"),
    ("The two-sided significance level was set at 0.05.", "The difference was statistically significant (p=.081)."),
])
@pytest.mark.parametrize("separate", [False, True])
def test_unqualified_local_declaration_is_linked_to_the_very_next_result(method, statement, separate):
    texts = [method, statement] if separate else [method + statement]
    issue, = _audit(*texts)
    assert issue["ruleId"] == "AI14-P-SIGNIFICANCE"
    assert issue["source"]["excerpt"] == statement[:-1]
    ref, = issue["related"]
    assert ref["excerpt"] == method[:-1]
    assert (issue["source"]["unitId"] != ref["unitId"]) == separate


@pytest.mark.parametrize("method,statement", [
    ("检验水准设为双侧α=0.10。", "主要终点的组间差异有统计学意义（P=0.081）。"),
    ("探索性分析预设双侧α=0.10。", "主要终点的组间差异有统计学意义（P=0.081）。"),
    ("按Bonferroni法校正后，各项检验α=0.0125。", "次要终点未达统计学显著性（P=0.001）。"),
    ("多重性检验采用双侧α=0.05。", "两组差异有统计学意义（P=.20）。"),
    ("主要终点的双侧α=0.05。", "次要终点差异有统计学意义（P=.20）。"),
    ("成年组采用双侧α=0.05。", "儿童组差异有统计学意义（P=.20）。"),
    ("A组采用双侧α=0.05。", "B组差异有统计学意义（P=.20）。"),
    ("检验水准设为双侧α=0.05。", "经多重校正后，差异无统计学意义（P=.031）。"),
    ("采用双侧α=0.05或α=0.10。", "差异有统计学意义（P=.081）。"),
    ("Cronbach's alpha = 0.80.", "The difference was not statistically significant (p=.18)."),
    ("All analyses for patients in cohort A used alpha=.05.", "Cohort B achieved a statistically significant result (p=.10)."),
])
def test_local_declaration_respects_population_endpoint_and_method(method, statement):
    assert not _audit(method, statement)
    assert not _audit(method + statement)


def test_local_declaration_stops_at_section_page_unread_or_intervening_text():
    level = "检验水准设为双侧α=0.05。"
    claim = "主要终点的组间差异有统计学意义（P=0.081）。"
    assert not _audit({"section": "统计学方法", "text": level}, {"section": "其他研究", "text": claim})
    assert not _audit({"page": 1, "text": level}, {"page": 2, "text": claim})
    assert not _audit(level, {"text": "分组", "kind": "heading"}, claim)
    assert not _audit(level, {"text": "", "unread": True}, claim)
    assert not _audit(level, "第一组完成随访。", claim)
    assert not _audit("采用Bonferroni校正。", level, claim)


@pytest.mark.parametrize("point,ci", [
    ("风险比（HR）为0.76", "95% CI为1.13至1.46"),
    ("比值比为1.68", "95%置信区间为[0.6, 1.2]"),
    ("相对危险度的点估计值为0.55", "90% CI: 1.1–1.6"),
    ("hazard ratio was 0.76", "95% confidence interval [CI], 1.13–1.46"),
    ("odds ratio (OR) of 0.76", "95% CI, 1.13 to 1.46"),
    ("RR=0.76", "99% CI [1.13, 1.46]"),
    ("ＨＲ＝０．７６", "９５％ ＣＩ为１．１３至１．４６"),
])
def test_ci_point_separate_evidence_and_bilingual_ratios(point, ci):
    item, = _audit(f"{point}，{ci}。")
    assert (item["ruleId"], item["severity"], item["minTier"]) == ("AI14-CI-POINT", "Warning", "standard")
    assert item["source"]["excerpt"] == point
    assert item["related"][0]["excerpt"] == ci
    assert "区间之外" in item["reason"]


@pytest.mark.parametrize("text", [
    "风险比（HR）为0.76，95% CI为0.62至1.46。",
    "风险比（HR）为0.76，95% CI为0.77至1.46。",
    "风险比（HR）为0.76，95% CI为0.78至1.46。",
    "HR=.8, 95% CI .84 to 1.04.", "HR=1.00，95% CI 0.50-0.99。",
    "两组均值差为−2.3，95% CI为−3.4至−1.2。",
    "点估计为0.76，95% CI为1.13至1.46。", "HR=0.76。95%CI为1.13至1.46。",
    "HR=0.76，另一组的95% CI为1.13至1.46。", "HR=0.76，OR=1.22，95% CI为1.13至1.46。",
    "HR=0.76，95% CI为1.13至1.46，90% CI为0.72至0.82。",
    "HR=0.76，95% CI为1.13%至1.46%。", "HR=0.76，95% CI为−1.13至1.46。",
    "HR=0.76，95% CI为1.13至1.46（模型B）。", "相对风险降低率为0.76，95% CI为1.13至1.46。",
    "The age was 12 or 13 (95% CI, 18 to 20).", "心率HR=82，95%CI为91至98。",
    "The adjusted odds ratio was 0.76 (95% CI 1.13 to 1.46).",
    "HR=0.76，95% CI为1.13至1.46，该区间取自不同方法。",
])
def test_ci_point_requires_same_method_ratio_and_sufficient_separation(text):
    assert not _audit(text)


@pytest.mark.parametrize("method", [
    "采用bootstrap区间", "采用自助法计算区间", "区间由重抽样确定", "95% CI使用非中心方法",
    "采用截断区间", "点估计和区间使用不同方法", "点估计使用校正方法", "区间为贝叶斯后验区间",
    "CI computed by BCa", "The interval is bias-corrected", "CI based on a noncentral distribution",
])
def test_ci_point_checks_special_methods_and_footnotes(method):
    text = "风险比（HR）为0.76，95% CI为1.13至1.46。"
    assert not _audit(method + "。" + text)
    assert not _audit(method + "。", text)
    assert not _audit(text, {"kind": "footnote", "text": method + "。"})


def test_ci_point_unique_table_columns_and_robust_ordering():
    doc, table = _table(["终点", "HR", "95%CI"], [["甲", "0.76", "1.13至1.46"],
                                                  ["乙", "1.30", "1.13至1.46"], ["丙", "0.75", "1.13至0.50"]])
    point, order = check_stat_audit(doc, [table]).findings
    assert point["ruleId"] == "AI14-CI-POINT" and order["ruleId"] == "AI14-CI-ORDER"
    assert {r["excerpt"] for r in point["related"]} == {"1.13至1.46", "HR", "95%CI"}
    doc, t = _table(["RR", "OR", "95%CI"], [["1.02", "0.76", "1.13至1.46"]])
    assert not check_stat_audit(doc, [t]).findings
    doc, t = _table(["RR", "95%CI"], [["0.76", "1.13至1.46"]], footnote="区间采用bootstrap。")
    assert not check_stat_audit(doc, [t]).findings


@pytest.mark.parametrize("text", [
    "双侧未校正 Z 检验，Z=2.00，P=0.20。",
    "未作多重性校正的双侧检验，Z=−2.00，P<0.001。",
    "双尾Z检验（Z=2.00，未经校正P值=1.20×10⁻³）。",
    "双侧未校正Z检验，P>0.20，Z值为2.00。",
    "The two-sided unadjusted z-test gave z = -2.00, p = .02.",
])
def test_two_sided_z_test_accounts_for_rounding_both_numbers(text):
    issue, = _audit(text)
    assert (issue["ruleId"], issue["severity"], issue["minTier"]) == ("AI14-Z-P", "Warning", "standard")
    assert "0.04496" in issue["reason"] and "0.04604" in issue["reason"]


@pytest.mark.parametrize("z,p", [
    # NIST §1.3.6.7.1 中 0 至 |Z| 的面积转为双尾概率，并保留报告精度。
    ("0.00", "=1"), ("1.00", "=0.31732"), ("1.96", "=0.0500"), ("−2.00", "=0.04550"),
    ("3.00", "=0.00270"), ("1.96", ">.05"), ("-1.96", "<.05"), ("2.00", "=0.0460"),
    ("2.00", "=4.55%"), ("2.00", "=4.55×10⁻²"), ("2.00", "=4.55e-2"), ("2", "=0.1"),
    ("0.00", ">=.9999"), ("3.00", "<0.01"), ("37.50", "=0.4"),
])
def test_z_test_interval_overlap_or_extreme_tail_is_left_alone(z, p):
    assert not _audit(f"双侧未校正 Z 检验，Z={z}，P{p}。")


@pytest.mark.parametrize("text", [
    "Z=2.00，P=0.20。", "单侧未校正 Z 检验，Z=2.00，P=.20。",
    "双侧 Z 检验，Z=2.00，P=.20。", "双侧 Z 检验，Z=2.00，校正P值=.20。",
    "双侧未校正 Z 检验，Z=2.00，P=.20，另一组P=.004。",
    "双侧未校正 Z 检验，Z=2.00，Z=1.24，P=.20。",
    "双侧未校正 Z 检验，终点A的Z=2.00，终点B的P=0.20。",
    "未校正的双侧置换检验，Z=2.00，P=0.20。", "未调整协变量的双侧模型，Z=2.00，P=.20。",
    "双侧未校正 Z 检验，Z=2.00。P=.20。", "双侧未校正 t 检验，t(28)=2.00，P=.20。",
    "双侧检验给出临界值Z=2.00，未校正P=.20。",
])
def test_z_test_only_for_one_explicit_unadjusted_pair(text):
    assert not _audit(text)


def test_z_table_exposes_all_test_conditions_and_invalid_p_is_reported_once():
    doc, table = _table(["指标", "Z值", "P值"], [["甲", "2.00", "0.20"], ["乙", "2.00", ".0455"],
                                                  ["丙", "2.00", "1.2"]], "表 1 双侧未校正 Z 检验")
    first, second = check_stat_audit(doc, [table]).findings
    assert first["ruleId"] == "AI14-Z-P"
    assert {s["excerpt"] for s in first["related"]} == {"Z值", "P值", "2.00", table.caption}
    assert second["ruleId"] == "AI14-P-RANGE"
    doc.units.append(build_units([{"kind": "footnote", "text": "P值已做多重性校正。"}]).units[0])
    issue, = check_stat_audit(doc, [table]).findings
    assert issue["ruleId"] == "AI14-P-RANGE"


def test_wrapped_lines_each_retain_their_own_literal_quote():
    parts = ("单项整数评分，n=28，", "均值为5.19。")
    item, = _audit({"text": " ".join(parts), "sub_lines": parts})
    assert item["source"]["excerpt"] == "均值为5.19"
    assert item["related"][0]["excerpt"] == parts[0]
    assert "_otherLines" not in item["source"]


def test_distinct_offsets_survive_review_on_the_same_line():
    text = "主要终点P=1.2，次要终点P=1.2。95%CI(0.9,0.7)。"
    result = check_stat_audit(build_units([{"text": text}]), [])
    assert len({item["localId"] for item in result.findings}) == 3
    aggregate = aggregate_review([result])
    assert aggregate["counts"]["error"] == 3
    assert [text[item["source"]["offset"]:] for item in aggregate["findings"][:2]] == [
        text[text.index("1.2"):], text[text.rindex("1.2"):]]


def test_table_all_checks_use_distinct_original_cells_and_headers():
    headers = ["项目", "n", "均值±SD", "P值", "α", "统计学意义", "95% CI", "标准误"]
    rows = [
        ["单项整数评分（1–7分）", "28", "5.19 ± 0.81", "0.20", "0.05", "有", "(1.20, 0.90)", "-0.8"],
        ["浓度", "28", "5.19 ± 0.81", "1.20", "0.05", "无", "(0.90, 1.20)", "0.8"],
    ]
    doc, table = _table(headers, rows)
    result = check_stat_audit(doc, [table, table])
    assert len(result.findings) == 5
    anchors = {v: ([headers, *rows][r][c]) for (r, c), v in table.cell_ids.items()}
    anchors["caption"] = table.caption
    for f in result.findings:
        assert not validate_candidate(f)
        for s in [f["source"], *f["related"]]:
            assert anchors[s["unitId"]] == s["excerpt"]
    cells = {f["ruleId"]: f["source"]["unitId"] for f in result.findings}
    assert cells == {"AI14-GRIM-MEAN": "cell-1-2", "AI14-CI-ORDER": "cell-1-6",
                     "AI14-P-SIGNIFICANCE": "cell-1-3", "AI14-P-RANGE": "cell-2-3",
                     "AI14-NEGATIVE-SPREAD": "cell-1-7"}


def test_table_split_limits_require_same_confidence_level_and_recoverable_headers():
    doc, t = _table(["指标", "95%CI上限", "95%CI下限"], [["比值", "0.81", "0.98"]])
    item, = check_stat_audit(doc, [t]).findings
    assert item["source"]["excerpt"] == "0.98" and item["related"][0]["excerpt"] == "0.81"
    t.header[2] = "90%CI下限"
    assert not check_stat_audit(doc, [t]).findings
    t.header[2] = "95%CI下限"
    t.cell_ids[1, 2] = t.cell_ids[1, 1]
    assert not check_stat_audit(doc, [t]).findings
    t.cell_ids[1, 2] = "another"
    del t.cell_ids[0, 2]
    assert not check_stat_audit(doc, [t]).findings


def test_adjusted_p_column_still_gets_a_domain_check():
    doc, t = _table(["参数", "P值", "校正后P值"], [["指标A", "1.14", ".074"], ["指标B", "0.013", "1.23"]])
    items = check_stat_audit(doc, [t]).findings
    assert [f["source"]["excerpt"] for f in items] == ["1.14", "1.23"]
    assert all(f["ruleId"] == "AI14-P-RANGE" for f in items)


@pytest.mark.parametrize("title,header,value", [
    ("表 1 结果", "单项整数评分均值（1～7分）", "5.19"),
    ("表 1 结果", "单题Likert平均分", "5.19"),
    ("表 1 每人完成3个整数条目", "条目平均分", "3.35"),
])
def test_score_type_can_be_stated_in_the_mean_header(title, header, value):
    doc, table = _table(["组别", "样本量", header], [["对照", "7", value]], title)
    item, = check_stat_audit(doc, [table]).findings
    assert item["ruleId"] == "AI14-GRIM-MEAN"
    assert header in [s["excerpt"] for s in item["related"]]


def test_table_caption_and_footnote_qualifications():
    headers, rows = ["组别", "有效人数", "平均分", "P-value", "显著性"], [["对照", "28", "5.19", "0.020", "无"]]
    title = "表 1 单项整数评分（α=0.05）"
    doc, t = _table(headers, rows, title)
    items = check_stat_audit(doc, [t]).findings
    assert len(items) == 2
    assert all(title in [s["excerpt"] for s in f["related"]] for f in items)
    doc, t = _table(headers, rows, title, "本表采用多重插补及多重性校正。")
    assert not check_stat_audit(doc, [t]).findings
    doc, t = _table(["组别", "n", "n", "均值"], [["试验组", "28", "20", "5.19"]], title)
    assert not check_stat_audit(doc, [t]).findings


@pytest.mark.parametrize("fmt", ["pdf", "docx"])
def test_real_document_parser_recovers_synthetic_prose_and_cells(tmp_path, fmt):
    path = tmp_path / f"synthetic.{fmt}"
    body = "两组差异有统计学意义（显著性水平为0.05，P=0.20）。"
    method = "检验水准设为双侧α=0.05。"
    finding = "主要终点的组间差异有统计学意义（P=0.081）。"
    ratio = "风险比（HR）为0.76，95% CI为1.13至1.46。"
    z_test = ("双侧未校正Z检验，Z=2.00，", "P=0.20。")
    title = "表 1 单项整数评分"
    rows = [["组别", "样本量", "均值", "P值", "95%CI"], ["甲组", "28", "5.19", "1.20", "[1.5,0.9]"]]
    store = Store(tmp_path / "db")
    if fmt == "docx":
        doc = Document()
        doc.add_heading("结果", level=1)
        doc.add_paragraph("".join(z_test))
        doc.add_paragraph(body)
        doc.add_paragraph(method)
        doc.add_paragraph(finding)
        doc.add_paragraph(ratio)
        doc.add_paragraph(title)
        tab = doc.add_table(rows=len(rows), cols=len(rows[0]))
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                tab.cell(i, j).text = value
        doc.save(path)
        engine = DocxParseEngine(store)
    else:
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((60, 63), z_test[0], fontname="china-s", fontsize=10)
            page.insert_text((60, 77), z_test[1], fontname="china-s", fontsize=10)
            for k, text in enumerate([body, method, finding, ratio, title]):
                page.insert_text((60, 115 + 38 * k), text, fontname="china-s", fontsize=10)
            for i, row in enumerate(rows):
                for j, value in enumerate(row):
                    x, y = 60 + j * 94, 290 + i * 30
                    page.draw_rect((x, y, x + 94, y + 30), width=.4)
                    page.insert_text((x + 2, y + 18), value, fontsize=9, fontname="china-s")
            doc.save(path)
        engine = PDFParseEngine(store)
    parsed = engine.parse_document(path, "test", "v1", "synthetic")
    pipeline = ReviewPipeline(store, {"projectId": "test", "documentVersion": "v1", "format": fmt,
                                      "sourceSha256": parsed.snapshotSha256, "snapshotPath": path,
                                      "coverage": {}})
    result = check_stat_audit(pipeline.doc, pipeline.tables)
    reviewed = pipeline.aggregate([result.to_dict()], {})
    assert reviewed["counts"]["dropped"] == reviewed["counts"]["downgraded"] == 0
    assert {item["ruleId"] for item in reviewed["findings"]} == {
        "AI14-P-SIGNIFICANCE", "AI14-GRIM-MEAN", "AI14-P-RANGE", "AI14-CI-ORDER", "AI14-Z-P", "AI14-CI-POINT"}
    assert len(reviewed["findings"]) == 7
    decision = next(item for item in reviewed["findings"] if "0.081" in item["source"]["excerpt"])
    assert decision["source"]["locationId"] != decision["related"][0]["locationId"]
    assert "0.05" in decision["related"][0]["excerpt"]
    point = next(item for item in reviewed["findings"] if item["ruleId"] == "AI14-CI-POINT")
    assert "0.76" in point["source"]["excerpt"] and "1.13" in point["related"][0]["excerpt"]
    z = next(item for item in reviewed["findings"] if item["ruleId"] == "AI14-Z-P")
    if fmt == "pdf":
        assert z["source"]["locationId"] != z["related"][0]["locationId"]
        assert "P=" in z["source"]["excerpt"] and "Z=" in z["related"][0]["excerpt"]
    for finding in reviewed["findings"]:
        for src in [finding["source"], *finding["related"]]:
            anchor = pipeline.query.locate_source(src)
            assert anchor.found and src["excerpt"] in anchor.excerpt
