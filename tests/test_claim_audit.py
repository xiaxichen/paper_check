"""Synthetic clinical report fragments. Run without a provider or an account."""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai.ai04_numeric import ParsedTable
from server.ai.ai07_review import aggregate_review
from server.ai.claim_audit import check_claim_audit
from server.ai.findings import validate_candidate
from server.ai.units import build_units, load_plain_text


def audit(*inputs, tables=()):
    doc = build_units([{"text": x} if isinstance(x, str) else x for x in inputs])
    result = check_claim_audit(doc, list(tables))
    assert result.direction == "AI16"
    texts = {unit.unit_id: unit.text for unit in doc.units}
    for table in tables:
        for (row, col), token in table.cell_ids.items():
            if 0 < row <= len(table.rows) and col < len(table.rows[row - 1]):
                texts[token] = table.rows[row - 1][col]
    assert len({f["localId"] for f in result.findings}) == len(result.findings)
    for f in result.findings:
        assert validate_candidate(f) == []
        assert (f["severity"], f["minTier"], f["modelConsult"]) == ("Warning", "standard", "rule-only")
        assert f["related"] and f["source"] != f["related"][0]
        for anchor in [f["source"], *f["related"]]:
            start = anchor.get("offset", 0)
            assert anchor["excerpt"] and texts[anchor["unitId"]].startswith(anchor["excerpt"], start)
    return result.findings


@pytest.mark.parametrize("text,rule", [
    ("两组疗效差异无统计学意义，因此两组疗效等效。", "NONSIG-EQUIVALENCE"),
    ("差异未达到统计学意义，故试验药不劣于对照药。", "NONSIG-EQUIVALENCE"),
    ("两种制剂的 AUC 无显著差异（P = 0.15），据此判定两制剂生物等效。", "NONSIG-EQUIVALENCE"),
    ("两组间未观察到显著差异。由此可见，两组疗效具有等效性。", "NONSIG-EQUIVALENCE"),
    ("两组差异不显著，说明达到了非劣效。", "NONSIG-EQUIVALENCE"),
    ("组间差异无统计学意义，因此非劣性成立。", "NONSIG-EQUIVALENCE"),
    ("两组未见显著差异，故研究药物非劣于对照药物。", "NONSIG-EQUIVALENCE"),
    ("随机对照研究显示两组疗效差异无统计学意义，说明两组疗效等效。", "NONSIG-EQUIVALENCE"),
    ("There was no significant difference, therefore the treatments were equivalent.", "NONSIG-EQUIVALENCE"),
    ("仅凭探索性分析即可确证该药有效。", "EXPLORATORY-CONFIRM"),
    ("探索性亚组分析显示应答率较高，因此证实该药具有临床获益。", "EXPLORATORY-CONFIRM"),
    ("这项事后分析观察到缓解，因此可以确认疗效。", "EXPLORATORY-CONFIRM"),
    ("暴露量与不良反应呈正相关，因此证实暴露量升高导致不良反应。", "ASSOCIATION-CAUSAL"),
    ("暴露量与事件发生率显著相关。由此证明两者存在因果关系。", "ASSOCIATION-CAUSAL"),
    ("相关分析显示 AUC 与头痛发生率正相关，故 AUC 升高引起头痛。", "ASSOCIATION-CAUSAL"),
    ("PBPK 模型预测 AUC 增加 30%，因此证实临床实测 AUC 增加 30%。", "PREDICTION-OBSERVED"),
    ("模型预测 Cmax 为 2.4 ng/mL，因此患者实际观察到 Cmax 为 2.4 ng/mL。", "PREDICTION-OBSERVED"),
    ("将 PPK 模型预测值作为血药浓度的实测值纳入计算。", "PREDICTION-OBSERVED"),
    ("虚拟受试者的模拟结果显示暴露提高，故临床已观察到暴露提高。", "PREDICTION-OBSERVED"),
    ("方案预设主要终点为 PFS。研究结果报告的主要终点为 OS。", "PRIMARY-ENDPOINT"),
    ("方案预设主要终点为 PFS，但结果报告的主要终点为 OS。", "PRIMARY-ENDPOINT"),
    ("研究方法规定主要终点为 AUC0-t，实际报告的主要终点为 Cmax。", "PRIMARY-ENDPOINT"),
    ("本研究主要终点为 AUC。结果显示主要终点为 Cmax。", "PRIMARY-ENDPOINT"),
    ("方案将无进展生存期（PFS）设为主要终点。结果显示主要终点为客观缓解率。", "PRIMARY-ENDPOINT"),
    ("研究方案预设主要终点为第 12 周糖化血红蛋白。实际报告的主要终点为第 12 周空腹血糖。", "PRIMARY-ENDPOINT"),
])
def test_explicit_inferences_and_two_verbatim_excerpts(text, rule):
    hit, = audit(text)
    assert hit["ruleId"] == "AI16-" + rule
    source, related = hit["source"], hit["related"][0]
    assert related["offset"] + len(related["excerpt"]) <= source["offset"]
    assert hit["category"] == {
        "PREDICTION-OBSERVED": "结论与明细", "PRIMARY-ENDPOINT": "终点一致性"
    }.get(rule, "论证跳跃")


@pytest.mark.parametrize("text", [
    "两组疗效差异无统计学意义（P = 0.23）。",
    "结果未显示两组等效，差异无统计学意义。",
    "两组无显著差异，因此不能证明两组等效。",
    "两组无显著差异，因此尚未证实非劣效。",
    "两组无显著差异，因此非劣效性没有得到证实。",
    "两组无显著差异，故无需再进行等效性研究。",
    "两组差异无统计学意义，因此证明等效的说法不成立。",
    "两组差异无统计学意义，因此可认为两者等效的推论需谨慎对待。",
    "文献[8]报道两组无显著差异，因此两组等效。",
    "作者写道“差异不显著，因此两组等效”。",
    "差异不显著，因此两组疗效等效吗？",
    "如果两组无显著差异，因此能够认定等效吗？",
    "两组差异不显著，因此可能等效。",
    "两组差异不显著，95% 置信区间位于预设界值内，因此两组等效。",
    "两组无显著差异。双单侧检验达到预设标准，因此两组等效。",
    "两组未见显著差异；并且 TOST 通过，因此两组生物等效。",
    "两组无显著差异，因此应开展等效性检验。",
    "两组未见显著差异，据此认为两组不等效。",
    "控制多重性后两组差异不显著，因此按照预设顺序开展下一步非劣效检验。",
    "按方案进行多重性调整和层级检验。两组差异不显著，因此两组等效。",
    "基线年龄差异无统计学意义，故两组样本可比。",
    "探索性分析提示可能获益，仍需通过确证性试验验证。",
    "探索性分析发现改善，结合独立验证结果，因此证实疗效。",
    "探索性亚组分析用于生成假设。主要终点达到预设标准，证实了有效性。",
    "探索性分析显示症状改善，因此尚无法确证有效。",
    "相关性分析显示暴露与疗效相关，因此有必要研究其因果关系。",
    "两者显著相关，因此拟评估两者的因果效应。",
    "两者显著相关，因此可能存在因果联系。",
    "两者显著相关，未能证明存在因果关系。",
    "两者显著相关，因此采用工具变量分析推断因果效应。",
    "相关分析结果与随机对照试验一致，因此证实用药导致风险升高。",
    "PBPK 模型预测 AUC 增加，临床实际观察到 AUC 也增加。",
    "PBPK 模型预测值与实测值相符，因此表明模型能描述临床实测结果。",
    "PBPK 模型预测表明实测值的偏倚较低。",
    "将 PBPK 模型预测值作为实测值的参考。",
    "PBPK 模型预测 AUC 增加，因此与临床实测结果进行比较。",
    "预测数据用于拟合，实测数据用于外部验证。",
    "模型模拟结果显示，温度升高，因此实际观测值也升高。",
    "成人队列无显著差异，因此儿童队列将继续开展非劣效研究。",
    "研究 A 的两组无显著差异，因此研究 B 的两组等效。",
    "第 4 周两组差异不显著，因此第 8 周两组等效。",
    "儿童暴露与疗效相关，因此成人暴露导致疗效改善。",
    "PBPK 模型预测 Cmax 升高，因此临床实测 AUC 升高。",
    "方案预设主要终点为 PFS。结论强调 OS 有所延长。",
    "研究预设主要终点为 PFS。结果显示次要终点为 OS。",
    "方案预设共同主要终点为 PFS 和 OS。结果显示主要终点为 OS。",
    "方案预设主要终点为 AUC0-t。结果报告的主要终点为 AUC0-∞。",
    "方案预设主要终点为 PFS，但结果中说明方案已经修订，主要终点为 OS。",
    "方案预设主要终点为 PFS，结果显示次要终点为 ORR，主要终点为 PFS。",
    "方案预设主要终点为 PFS。经批准修订为 OS。结果显示主要终点为 OS。",
    "方案预设主要终点为 PFS。研究报告的主要终点为无进展生存期（PFS）。",
    "方案预设主要终点为 PFS。结果报告的主要终点为 OS 和 PFS。",
    "方案预设主要终点为 PFS。结果报告的主要终点为 OS，PFS。",
    "研究 A 预设主要终点为 PFS。研究 B 结果显示主要终点为 OS。",
    "研究 ABC-101 预设主要终点为 PFS。研究 ABC-102 结果显示主要终点为 OS。",
    "方案预设成人主要终点为 PFS。结果显示儿童主要终点为 OS。",
    "预设第 4 周主要终点为收缩压。结果显示第 8 周主要终点为舒张压。",
    "预设第 1 次访视主要终点为 PFS。结果第 2 次访视报告的主要终点为 OS。",
    "方案预设主要终点为 PFS。结果显示主要终点未达到显著，OS 为次要终点。",
])
def test_distinct_questions_and_qualified_statements(text):
    assert audit(text) == []


def test_same_section_consecutive_paragraphs_and_breaks():
    a = {"text": "两组疗效差异无统计学意义。", "unit_id": "left", "line": 3}
    b = {"text": "因此，两组疗效等效。", "unit_id": "right", "line": 4}
    hit, = audit(a, b)
    assert (hit["source"]["unitId"], hit["related"][0]["unitId"]) == ("right", "left")
    assert not audit(a, "另一个问题是治疗持续时间。", b)
    assert not audit(a, dict(b, section="另一试验"))
    assert not audit(a, dict(b, page=2))
    assert not audit(a, dict(b, unread=True))
    assert not audit(a, dict(b, kind="header"))
    assert not audit(a, dict(b, kind="table_row"))
    assert not audit({"text": a["text"] + b["text"], "section": "参考文献"})
    assert not audit({"text": a["text"] + b["text"], "section": "文献综述"})
    assert not audit({"text": a["text"] + b["text"], "section": "非劣效性试验"})
    assert not audit("按预设非劣效界值评价。", a["text"] + b["text"])


def test_stable_separate_comparisons_in_same_unit():
    text = "两组差异不显著，因此两组等效。暴露量与疗效相关，因此证实存在因果关系。"
    doc = load_plain_text(text)
    first = check_claim_audit(doc, [])
    assert first.to_dict() == check_claim_audit(doc, []).to_dict()
    combined = aggregate_review([first])
    assert len(combined["findings"]) == 2
    assert all(f["related"] and f["minTier"] == "standard" for f in combined["findings"])


def test_cross_section_primary_endpoint_is_unique_and_scoped():
    design = {"text": "主要终点为 PFS，次要终点为 OS。", "section": "1 研究 A 方法", "page": 1}
    outcome = {"text": "主要终点为 OS。", "section": "2 研究 A 结果", "page": 9}
    hit, = audit(design, outcome)
    assert (hit["source"]["page"], hit["related"][0]["page"]) == (9, 1)
    assert "PFS" in hit["reason"] and "OS" in hit["reason"]
    assert not audit(design, dict(outcome, section="2 研究 B 结果"))
    assert not audit(design, dict(outcome, text="主要终点为 PFS。"), outcome)
    assert not audit(design, dict(design, text="主要终点为 ORR。"), outcome)
    assert not audit(design, dict(design, text="共同主要终点为 ORR 和 PFS。"), outcome)


def model_table(**override):
    return ParsedTable(**{
        "caption": "表 2 模型验证", "page": 3,
        "header": ["参数", "预测值（mg/L）", "实测值（mg/L）"],
        "rows": [["Cmax", "2.5", "1.7"]],
        "cell_ids": {(1, 0): "metric", (1, 1): "predicted", (1, 2): "observed"},
        **override,
    })


def test_table_conflict_preserves_observed_and_predicted_cells():
    text = "表 2 显示，实测 Cmax 为 2.5 mg/L。"
    hit, = audit(text, tables=[model_table()])
    assert hit["ruleId"] == "AI16-PREDICTION-OBSERVED"
    assert [(s["unitId"], s["excerpt"], s["page"]) for s in hit["related"]] == [
        ("observed", "1.7", 3), ("predicted", "2.5", 3),
    ]
    swapped = model_table(header=["PK 参数", "观测值", "模型预测值"],
                          rows=[["Cmax (mg/L)", "1.7", "2.50"]])
    swapped.cell_ids[1, 1], swapped.cell_ids[1, 2] = "observed", "predicted"
    swapped_hit, = audit("Cmax 的实测值为 2.5 mg/L，见表 2。", tables=[swapped])
    assert [s["unitId"] for s in swapped_hit["related"]] == ["observed", "predicted"]


@pytest.mark.parametrize("override", [
    {"caption": "表 21 模型验证"},
    {"printed_label": ""},
    {"printed_label": "12"},
    {"merged_cells": {(1, 1)}},
    {"caption": "表 2 成人模型验证"},
    {"header": ["参数", "预测值（mg/L）", "实测值（μg/L）"]},
    {"header": ["参数", "预测值（mg/L）", "预测值（mg/L）"]},
    {"header": ["参数", "预测值（mg/L）", "实测值（mg/L）", "队列"]},
    {"rows": [["Cmax", "2.5", "2.5"]]},
    {"rows": [["Cmax", "2.5", "2.47"]]},
    {"rows": [["Cmax", "2.5", "1.7"], ["Cmax", "1.2", "2.5"]]},
    {"rows": [["Cmax", "2.5"]]},
    {"rows": [["Cmax", "2.5", "<1.7"]]},
    {"cell_ids": {(1, 1): "predicted"}},
    {"cell_ids": {(1, 1): "merged", (1, 2): "merged"}},
])
def test_table_ambiguity_qualifiers_and_rounding(override):
    text = "如表 2 所示，实测 Cmax 为 2.5 mg/L。"
    assert not audit(text, tables=[model_table(**override)])
    assert not audit(text, tables=[model_table(), model_table()])


@pytest.mark.parametrize("text", [
    "实测 Cmax 为 2.5 mg/L。", "表 2 显示，实测 Cmax 为 1.7 mg/L。",
    "表 2 显示，实测 Cmax 为 2.5 μg/L。", "表 2 显示，实测 Cmax 为 2.5。",
    "表 2 和表 3 显示，实测 Cmax 为 2.5 mg/L。",
    "表 2 显示，成人队列实测 Cmax 为 2.5 mg/L。",
    "表 2 显示，实测 Cmax 为 2.5 mg/L 至 3.0 mg/L。",
    "表 2 显示，预测 Cmax 为 2.5 mg/L，实测 Cmax 为 1.7 mg/L。",
])
def test_table_checks_require_direct_unambiguous_citation(text):
    assert not audit(text, tables=[model_table()])


@pytest.mark.parametrize("premise,claim,rule", [
    ("本研究纳入 18 名健康志愿者，随访中未报告严重不良反应。", "该药对任何患者都完全安全。", "ZERO-EVENT-SAFETY"),
    ("在 24 例患者中，SAE 共 0 例。", "据此证实本品零风险。", "ZERO-EVENT-SAFETY"),
    ("纳入 32 例受试者，未见严重不良事件。", "本品不存在任何风险。", "ZERO-EVENT-SAFETY"),
    ("研究甲中 36 例患者未发生严重不良事件。", "研究甲据此认定该药绝对安全。", "ZERO-EVENT-SAFETY"),
    ("本研究采用开放标签单臂设计。", "疼痛评分的改善全部归因于试验药。", "SINGLE-ARM-CAUSAL"),
    ("该临床试验未设置平行对照组。", "基线后症状减轻，研究者认为改善仅由给药造成。", "SINGLE-ARM-CAUSAL"),
    ("本试验为单组前后比较。", "干预是评分下降的唯一原因。", "SINGLE-ARM-CAUSAL"),
    ("模型开发人群均为健康成年志愿者。", "该模型可直接应用于儿童患者。", "PEDIATRIC-EXTRAPOLATION"),
    ("仅使用健康成年人的数据进行模型拟合。", "因此患儿可沿用成人剂量。", "PEDIATRIC-EXTRAPOLATION"),
    ("PBPK 模型的验证人群限于健康成人。", "现有给药方案完全适用于儿科人群。", "PEDIATRIC-EXTRAPOLATION"),
    ("同一组受试者既用于模型开发又用于验证。", "模型已完成独立的外部验证。", "VALIDATION-REUSE"),
    ("验证集复用了拟合受试者的记录。", "该模型通过外部独立验证。", "VALIDATION-REUSE"),
    ("建模与验证使用的患者完全相同。", "因此模型已通过独立外部验证。", "VALIDATION-REUSE"),
])
def test_local_claims_require_both_assertion_and_design(premise, claim, rule):
    hit, = audit(premise, claim)
    assert hit["ruleId"] == "AI16-" + rule
    assert hit["source"]["excerpt"] == claim.rstrip("。")
    assert hit["related"][0]["excerpt"] == premise.rstrip("。")
    assert hit["category"] == ("结论与明细" if rule == "VALIDATION-REUSE" else "论证跳跃")
    assert not audit(claim)
    assert not audit(premise)
    assert not audit(premise, "另一项研究有单独的资料来源。", claim)
    assert not audit(premise, dict(text=claim, section="新研究"))
    assert not audit(premise, dict(text=claim, page=8))
    assert not audit(premise, dict(text=claim, unread=True))
    assert not audit(premise, "文献报道，" + claim)


@pytest.mark.parametrize("text,rule", [
    ("9 名患者均未出现严重不良事件，因此本品对所有人都绝对安全。", "ZERO-EVENT-SAFETY"),
    ("试验为单臂设计，体征改善完全由治疗引起。", "SINGLE-ARM-CAUSAL"),
    ("建模样本仅有健康成人，儿童可直接采用相同给药方案。", "PEDIATRIC-EXTRAPOLATION"),
    ("拟合和验证来自同一批受试者，故模型已通过独立外部验证。", "VALIDATION-REUSE"),
])
def test_explicit_assertions_inside_one_sentence(text, rule):
    hit, = audit(text)
    assert hit["ruleId"] == "AI16-" + rule
    assert hit["source"]["offset"] >= len(hit["related"][0]["excerpt"])


@pytest.mark.parametrize("a,b", [
    ("12 例患者中未观察到严重不良事件。", "现有证据不足以说明该药对所有人绝对安全。"),
    ("17 例受试者未报告严重不良反应。", "本组患者耐受性良好，仍需扩大样本。"),
    ("研究甲有 22 例受试者未报告严重不良事件。", "研究乙认为本品对全部患者绝对安全。"),
    ("12 例受试者在第 4 周未出现严重不良事件。", "第 8 周结果表明本品绝对安全。"),
    ("未观察到严重不良事件。", "该药对所有人绝对安全。"),
    ("100 例患者中严重不良事件发生率为 0.5%。", "该药绝对安全。"),
    ("15 例患者中未见严重不良事件增加。", "该药完全安全。"),
    ("18 名志愿者未见严重不良事件。", "本次观察中所有受试者均未见新增安全风险。"),
    ("30 例受试者中未出现严重不良事件。", "研究期间所有入组受试者风险为零。"),
    ("18 名受试者中未见严重不良事件。", "是否足以认定本品完全安全？"),
    ("12例受试者中未出现严重不良事件。", "研究者提出本品绝对安全的说法缺乏依据。"),
    ("观察期间18例患者未见严重不良反应。", "本品在这18例受试者中完全安全。"),
    ("本项目未观察到一例严重不良事件。", "本品绝对安全。"),
    ("本研究采用单臂设计。", "评分改善可能与用药有关。"),
    ("本研究采用单臂设计。", "治疗仅由研究护士给予，观察到评分改善。"),
    ("本研究采用单臂设计。", "症状缓解尚无法完全归因于治疗。"),
    ("该试验为单臂研究。", "借助历史对照证明评分下降完全由治疗引起。"),
    ("研究 A 为单臂试验。", "研究 B 评分提高完全由治疗引起。"),
    ("研究设计并非单臂设计。", "症状好转完全归因于用药。"),
    ("研究为平行随机对照研究。", "疼痛的减轻完全归因于治疗。"),
    ("本研究采用单臂设计。", "体征变化由治疗、饮食和自然病程共同造成。"),
    ("模型只在健康成人中验证。", "儿童给药方案仅用于探索性研究，尚待验证。"),
    ("模型仅由健康成人数据构建。", "儿童患者是否可直接沿用成人给药方案？"),
    ("模型开发和验证限于健康成人。", "已结合儿童数据和体重校正，儿童可直接采用该给药方案。"),
    ("健康成人数据仅用于模型开发。", "使用儿科人群进行外部验证后，患儿可直接使用相同给药方案。"),
    ("模型在健康成人和儿童中进行了验证。", "儿童可直接使用该模型。"),
    ("健康成人与儿童共同参与模型开发。", "儿童模型可直接用于儿科研究。"),
    ("研究 A 的模型开发限于健康成人。", "研究 B 表明儿科可直接应用该模型。"),
    ("同一批患者用于拟合和验证。", "本研究未开展独立外部验证。"),
    ("同一批受试者按患者编号拆分为建模与验证两组。", "模型已通过独立外部验证。"),
    ("建模队列经留出形成不同的拟合和验证集。", "模型已通过独立外部验证。"),
    ("拟合与验证来自同一批受试者。", "另用全新队列开展评估，模型通过独立外部验证。"),
    ("模型拟合和验证使用同一组患者。", "本次完成内部验证，后续计划独立外部验证。"),
    ("模型 V1 使用同一批患者建模和验证。", "模型 V2 已通过独立外部验证。"),
    ("拟合和内部验证使用同一组受试者。", "另一项研究已完成模型的独立外部验证。"),
    ("模型拟合和验证使用相同类型的患者。", "模型通过独立外部验证。"),
    ("同一批受试者用于拟合和验证。", "新招募的其他受试者已完成独立外部验证。"),
    ("建模与验证使用同一批受试者。", "模型通过独立外部验证的说法缺少支持。"),
])
def test_local_counterexamples(a, b):
    assert audit(a, b) == []


@pytest.mark.parametrize("plan,report", [
    ("主要终点是第 8 周缓解率，次要终点为第 16 周缓解率。", "第 16 周主要终点缓解率为 42%。"),
    ("第 8 周 ORR 为主要终点，第 16 周客观缓解率为次要终点。", "主要终点第 16 周 ORR 为 61%。"),
    ("以第 8 周糖化血红蛋白为主要终点，第 16 周 HbA1c 为次要终点。", "第 16 周的 HbA1c 为主要终点。"),
])
def test_secondary_timepoint_reported_as_primary(plan, report):
    design = dict(text=plan, section="1 试验 A 方法", page=2)
    actual = dict(text=report, section="2 试验 A 结果", page=7)
    hit, = audit(design, actual)
    assert (hit["ruleId"], hit["category"]) == ("AI16-ENDPOINT-TIMEPOINT", "终点一致性")
    assert len(hit["related"]) == 2
    assert "16" in hit["related"][0]["excerpt"] and "8" in hit["related"][1]["excerpt"]
    assert not audit(design, dict(actual, section="2 试验 B 结果"))
    assert not audit(design, dict(actual, section="2 试验 A 方案修订结果"))
    assert not audit(design, dict(actual, text=report.replace("16", "8")))
    assert not audit(design, dict(actual, text=report.replace("16", "24")))
    assert not audit(design, dict(actual, text=report.replace("主要", "次要")))


@pytest.mark.parametrize("plan,report", [
    ("第 12 周应答率为主要终点。", "第 24 周应答率为主要终点。"),
    ("主要终点为第12周应答率，次要终点为第24周应答率。", "第12周主要终点应答率为62%，第24周次要终点应答率为65%。"),
    ("第12周应答率和第24周应答率为共同主要终点。", "第24周应答率为主要终点。"),
    ("主要终点为第12周应答率，次要终点为第24周缓解率。", "主要终点为第24周应答率。"),
    ("主要终点为第12周应答率，次要终点为第24周应答率。", "主要终点为第24周缓解率。"),
    ("主要终点为第12周应答率，次要终点为第24周应答率。", "方案修订后，将第24周应答率调整为主要终点。"),
    ("成人的主要终点为第12周应答率，次要终点为第24周应答率。", "儿童的主要终点为第24周应答率。"),
])
def test_timepoints_do_not_imply_a_conflict_alone(plan, report):
    assert not audit(dict(text=plan, section="方法"), dict(text=report, section="结果"))


def test_approved_timepoint_change_in_separate_paragraph():
    assert not audit(
        dict(text="主要终点为第8周应答率，次要终点为第24周应答率。", section="方法"),
        dict(text="方案修订后调整为第24周。", section="方法"),
        dict(text="主要终点第24周应答率为 72%。", section="结果"),
    )


# 1008. Use new formulations of the historical failure modes. The original
# preregistered material is never generated or modified by this test module.
@pytest.mark.parametrize("design,observation,claim", [
    ("方案按优效性设计，未预设等效性界值。", "两组疗效差异无统计学意义。", "据此已证明两组疗效完全等效。"),
    ("试验并未事先设定非劣效界值。", "两组间差别不显著。", "因此试验药非劣于阳性对照。"),
    ("等效界限未事先规定。", "双侧优效性检验结果不显著。", "由此判定两种方案等效。"),
    ("本研究没有预先指定等效界值。", "本次优效性检验失败。", "所以这两种治疗方案具有等效性。"),
    ("研究未实施正式的等效性检验。", "本试验未能证实优效性。", "据此认为两种治疗完全等效。"),
    ("未预设等效界值。", "主要终点的优效性未达标。", "由此证实两组等效。"),
    ("研究甲预先规定开展优效性分析，未设置等效界值。", "研究甲第8周差异不显著。", "所以两组临床等效。"),
])
def test_absent_margin_is_a_limitation_not_positive_support(design, observation, claim):
    hit, = audit(design, observation, claim)
    assert hit["ruleId"] == "AI16-NONSIG-EQUIVALENCE"
    assert [s["excerpt"] for s in hit["related"]] == [observation[:-1], design[:-1]]


def test_superiority_statement_can_intervene_without_swallowing_the_design():
    design = "本研究旨在评价优效性，未预设等效性界值。第16周优效性检验的 P 值为0.26。"
    hit, = audit(design, "两组差异不显著，据此判定两种制剂完全等效。")
    assert hit["ruleId"] == "AI16-NONSIG-EQUIVALENCE"
    assert "未预设等效性界值" in hit["related"][1]["excerpt"]
    assert hit["source"]["excerpt"] == "据此判定两种制剂完全等效"


@pytest.mark.parametrize("design,interpretation", [
    ("试验未预设等效性界值。", "两组差异不显著，本次分析未就两组是否等效作出判断。"),
    ("采用优效性设计，未预设等效界值。", "两组差异不显著，因此无法证明两组具有等效性。"),
    ("未预设等效界值。", "优效性检验失败，据此未作等效性判断。"),
    ("未预设等效界值。", "两组差异不显著，因此未得出两药等效的结论。"),
    ("未预设等效界值。", "两组差异无统计学意义，故仍需单独开展等效性研究。"),
    ("未预设等效性界值。", "尚未证明试验药优效，因此不主张两种药物等效。"),
    ("未预设等效界值。", "组间差异无统计学意义，因此本次试验未就等效性得出结论。"),
    ("试验按优效性设计，预设了等效界值。", "两组差异不显著，因此两组等效。"),
    ("虽未预设等效性界值，修订方案中规定了非劣效界值。", "两组差异不显著，因此非劣性成立。"),
    ("未预设等效界值。", "两组差异不显著，另行开展双单侧检验，因此证明两组等效。"),
    ("本试验非劣效界值为5%。", "优效性检验失败，置信区间仍位于预设范围内，因此非劣效。"),
    ("研究 A 未预设等效界值。", "研究 B 两组差异未达统计学意义，因此两组等效。"),
    ("未预设等效性界值。", "两组差异不显著，因此研究乙的两组等效。"),
    ("两组优效性检验不显著。", "这并非说明两组等效。"),
    ("两组优效性检验失败。", "研究未能证明两组等效。"),
    ("试验未预设等效性界值。", "优效性检验 P=0.67，因此试验药与对照药等效。"),
])
def test_superiority_does_not_override_support_or_scope(design, interpretation):
    assert not audit(design, interpretation)


_HEALTHY_ADULTS = "PBPK 模型用健康成人口服给药资料构建并验证。模拟对象仅限上述年龄范围。"
_LIMITS = "本研究未收集婴儿用药资料，模型也未纳入药物代谢酶成熟过程。"
_ASSERTED_SAFETY = "根据上述模拟结果，现已证实该固定剂量对 4 月龄婴儿安全。"


@pytest.mark.parametrize("adult,limitations,claim,count", [
    (_HEALTHY_ADULTS, _LIMITS, _ASSERTED_SAFETY, 3),
    (_HEALTHY_ADULTS, "研究未收集婴儿数据，未将酶成熟过程纳入模型。", _ASSERTED_SAFETY, 3),
    ("该模型基于健康成年志愿者的数据开发。", "新生儿临床资料未纳入建模。也没有考虑器官成熟度。",
     "据此可以确认该方案对新生儿用药安全。", 4),
    ("模型仅在健康成人中验证。", "模型开发时无婴儿药代数据，并且未考虑酶成熟函数。",
     "模拟已经证明本品用于婴儿治疗的安全性。", 3),
    ("在健康成人中建立药代模型。", "研究没有采集婴幼儿的数据，模型忽略了生理成熟度。",
     "根据该模型，婴幼儿用药的安全性已经得到证实。", 3),
])
def test_infant_claim_keeps_both_stated_limitations(adult, limitations, claim, count):
    hit, = audit(adult, limitations, claim)
    assert hit["ruleId"] == "AI16-PEDIATRIC-EXTRAPOLATION"
    assert hit["source"]["excerpt"] == claim.rstrip("。")
    assert len(hit["related"]) + 1 == count
    assert "成人" in hit["related"][0]["excerpt"] or "成年" in hit["related"][0]["excerpt"]
    assert "成熟" in hit["reason"] and "安全" in hit["reason"]


@pytest.mark.parametrize("adult,limits,claim", [
    (_HEALTHY_ADULTS, _LIMITS, "上述模拟仅用于成人，婴儿安全性仍需单独研究。"),
    (_HEALTHY_ADULTS, _LIMITS, "根据该模型，尚不能证实该剂量对婴儿安全。"),
    (_HEALTHY_ADULTS, _LIMITS, "根据该模型，是否足以确认该剂量对婴儿安全？"),
    (_HEALTHY_ADULTS, _LIMITS, "据此推测该剂量对婴儿可能安全，仍需验证。"),
    (_HEALTHY_ADULTS, _LIMITS, "上述模拟已证实该剂量对健康成人安全，婴儿仅用于后续探索。"),
    (_HEALTHY_ADULTS, _LIMITS, "根据模拟和独立临床试验，已证实该剂量对婴儿安全。"),
    (_HEALTHY_ADULTS, _LIMITS, "根据上述模拟，已证实该剂量对婴儿不安全。"),
    (_HEALTHY_ADULTS, _LIMITS, "根据模拟结果，固定剂量对婴儿的安全性仍不确定。"),
    (_HEALTHY_ADULTS, _LIMITS, "该模型已证实成人临床用药安全，婴儿安全问题尚须验证。"),
    (_HEALTHY_ADULTS, _LIMITS, "根据上述模拟，已证实该剂量对婴儿安全。另有独立临床研究支持上述结论。"),
    (_HEALTHY_ADULTS, _LIMITS, "上述模拟证实该剂量对婴儿安全。此结论基于独立婴儿临床研究。"),
    (_HEALTHY_ADULTS, _LIMITS, "该模型已证明剂量对婴儿安全的结论无事实依据。"),
    (_HEALTHY_ADULTS, "研究未收集婴儿数据，但已将成熟过程纳入模型。", _ASSERTED_SAFETY),
    (_HEALTHY_ADULTS, "模型未纳入婴儿数据但考虑了酶成熟过程。", _ASSERTED_SAFETY),
    (_HEALTHY_ADULTS, "研究未收集婴儿资料，模型没有考虑忽略成熟过程的简化方案。", _ASSERTED_SAFETY),
    (_HEALTHY_ADULTS, "模型未校正酶成熟过程。", _ASSERTED_SAFETY),
    (_HEALTHY_ADULTS, "未收集婴儿药代数据。", _ASSERTED_SAFETY),
    (_HEALTHY_ADULTS, "研究未单独列出婴儿用药资料，模型中未考虑器官成熟过程。", _ASSERTED_SAFETY),
    (_HEALTHY_ADULTS, "未收集婴儿资料，正文未单列成熟过程参数。", _ASSERTED_SAFETY),
    ("模型使用健康成人与婴儿数据联合构建。", _LIMITS, _ASSERTED_SAFETY),
    ("本研究使用健康成人数据。", _LIMITS, _ASSERTED_SAFETY),
    ("研究 A 用健康成人资料建立模型。", "研究 B 未收集婴儿数据，未考虑成熟过程。", _ASSERTED_SAFETY),
    ("模型甲仅在健康成人中验证。", _LIMITS, "模型乙的模拟结果已证实该剂量对婴儿安全。"),
    (_HEALTHY_ADULTS, _LIMITS, dict(text=_ASSERTED_SAFETY, section="其他试验")),
    (_HEALTHY_ADULTS, _LIMITS, dict(text=_ASSERTED_SAFETY, page=3)),
    (_HEALTHY_ADULTS, dict(text=_LIMITS, unread=True), _ASSERTED_SAFETY),
])
def test_infant_safety_requires_clear_link_and_no_independent_support(adult, limits, claim):
    assert not audit(adult, limits, claim)


_POWER_EXAMPLE = "最终群体药代模型的典型清除率为 CL = 4.6 × (体重/60)^0.68，体重单位为kg，清除率单位为L/h。"
_WRONG_DIRECTION = "固定其余协变量，体重从60 kg增至90 kg时，模型预测的典型清除率随之下降。"


def power_findings(*inputs):
    doc = build_units([{"text": x} if isinstance(x, str) else x for x in inputs])
    hits = check_claim_audit(doc, []).findings
    original = {u.unit_id: u.text for u in doc.units}
    for hit in hits:
        assert hit["ruleId"] == "AI16-COVARIATE-DIRECTION"
        assert (hit["severity"], hit["minTier"], hit["category"]) == ("Error", "relaxed", "结论与明细")
        assert validate_candidate(hit) == []
        assert hit["related"] and hit["source"] != hit["related"][0]
        for anchor in [hit["source"], *hit["related"]]:
            assert original[anchor["unitId"]].startswith(anchor["excerpt"], anchor["offset"])
    return hits


@pytest.mark.parametrize("law,claim,expected", [
    (_POWER_EXAMPLE, _WRONG_DIRECTION, "上升"),
    ("模型中 CL=3.1*(WT/70)^(-0.42)。", "其他参数相同，体重从70kg降至45kg后，CL降低。", "上升"),
    ("TVCL = 5 × (WT/55kg) ** −0.35。", "其余协变量不变，体重由55增加到85 kg时，典型清除率增加。", "下降"),
    ("模型中典型分布容积=34×（体重／75）^0.8。", "其余条件保持不变，体重从75公斤变为65公斤时，模型预测的V升高。", "下降"),
    ("模型的 CL/F＝8.2 × (BW/65)^0.8。", "固定其他因素，体重由65 kg升至75 kg，表观清除率减小。", "上升"),
    ("模型参数 V/F=30*(WT/60)^1。", "固定其他参数，体重从60千克减少到45千克，典型表观分布容积增大。", "下降"),
    ("药代模型 Ka = 0.6 × (体重/50)^−1。", "固定其他协变量，体重从50 kg增至95 kg后，吸收速率常数升高。", "下降"),
    ("典型清除率（CL） = 4.3 × (体重/68)^0.5。", "其他条件不变，与参考体重68 kg相比，体重为90 kg时，CL更低。", "上升"),
    ("最终模型中 CL=4.6 × (体重/60)^0.68。", "固定其余参数，体重由80 kg减至60 kg时，模型预测的CL应增加。", "下降"),
])
def test_power_contradictions_keep_parameter_and_sign(law, claim, expected):
    hit, = power_findings(law, claim)
    assert f"应{expected}" in hit["reason"] and "体重指数" in hit["reason"]
    assert hit["related"][0]["excerpt"] == law.rstrip("。")
    assert hit["source"]["excerpt"] == claim.rstrip("。")


@pytest.mark.parametrize("slope", ["0.00001", "0.75", "2", "-0.00001", "−0.7", "(-2.25)"])
@pytest.mark.parametrize("new", [45, 90])
def test_sign_check_accepts_exactly_the_mathematical_direction(slope, new):
    expression = f"典型清除率模型为 CL = 3.45 × (体重/70)^{slope}。"
    change = f"固定其余协变量，体重从70 kg变为{new} kg时，CL"
    positive = slope[0] not in "-−("
    up = positive == (new > 70)
    assert not power_findings(expression, change + ("上升。" if up else "下降。"))
    assert len(power_findings(expression, change + ("下降。" if up else "上升。"))) == 1


def test_power_anchors_separate_condition_between_equation_and_result():
    condition = "其他协变量保持不变。"
    movement = "体重从60 kg增至90 kg时，模型预测的清除率降低。"
    hit, = power_findings(_POWER_EXAMPLE, condition, movement)
    assert [p["excerpt"] for p in hit["related"]] == [_POWER_EXAMPLE[:-1], condition[:-1]]
    hit, = power_findings("典型清除率 CL=2.6*(体重/60)^0.55，" + _WRONG_DIRECTION)
    assert hit["source"]["offset"] >= len(hit["related"][0]["excerpt"])
    assert hit["source"]["unitId"] == hit["related"][0]["unitId"]


@pytest.mark.parametrize("law", [
    "模型 CL = 0 × (WT/60)^0.68。", "模型 CL = -4.6 × (WT/60)^0.68。",
    "模型 CL = 4.6 × (WT/0)^0.68。", "模型 CL = 4.6 × (WT/-60)^0.68。",
    "模型 CL = 4.6 × (WT/60)^0。", "模型 CL = 4.6 × (WT/60)^-0.0。",
    "模型 CL = 4.6 × (WT/55)^0.75。", "模型 CL = 4.6 × (60/WT)^0.68。",
    "模型 CL = 4.6 × (WT/60g)^0.68。", "模型中体重单位为磅，CL=4.6×(WT/60)^0.68。",
    "模型 CL = 4.6 × (WT/60)^0.68 + 2。", "模型 CL = 4.6 × (WT/60)^0.68 × (AGE/50)^0.5。",
    "模型 CL=4.6 × (WT/60)^0.68 × exp(η)。", "模型 CL=4.6 × (WT/60)^0.68，含年龄交互项。",
    "模型 CL=4.6 × (WT/60)^0.68，另乘肾功能系数。", "模型 CL = 4.6 × (WT/60)^(0.68+theta)。",
    "模型 CL = 4.6 × (WT/60)^x。", "模型 CL = 4.6 × (WT/60)^0.68/WT。",
    "模型 log(CL) = 4.6 × (WT/60)^0.68。", "模型 CL = 4.6 × exp((WT/60)^0.68)。",
    "模型 CL=4.6 × (体重/60)^0.68，V=12×(体重/60)。", "模型 CL = 4.6 × (瘦体重/60)^0.68。",
    "模型 CL/F=4.6 × (体重/60)^0.68。", "模型 V=4.6 × (体重/60)^0.68。",
    "模型 CL（V）=4.6 × (体重/60)^0.68。", "模型 CL = 4.6 × (体重/60)^0.68，体重单位为 g。",
    "文献报告的模型为 CL=4.6*(WT/60)^0.68。", "示例模型 CL=4.6*(WT/60)^0.68。",
    "模型 CL=4.6*(WT/60)^abs(-0.68)。", "模型 CL=4.6*(WT/60)^0.68 + formula()。",
    "模型 CL = 4.6 × (WT/60)^1e20。", "模型 CL = 4.6 × (WT/60)^0.68，其他体重按分段模型处理。",
])
def test_restrict_power_grammar_to_a_single_explicit_term(law):
    assert not power_findings(law, _WRONG_DIRECTION)


@pytest.mark.parametrize("claim", [
    "固定其余条件，体重从60 kg增至90 kg时，模型预测的清除率上升。",
    "固定其余条件，体重从60 kg增至60 kg时，模型预测的清除率下降。",
    "固定其余条件，体重从60 kg变为0 kg时，模型预测的清除率升高。",
    "固定其余条件，体重从60 kg增至-3 kg时，模型预测的清除率下降。",
    "固定其余条件，体重从60 kg降至90 kg时，模型预测的清除率下降。",
    "固定其余条件，体重从60 磅增至90 kg时，模型预测的清除率下降。",
    "固定其余条件，体重从60 kg升至90 kg时，模型预测的分布容积下降。",
    "固定其余条件，体重从60 kg增至90 kg时，模型预测的 CL/F 下降。",
    "固定其余条件，体重从60 kg增至90 kg时，实测的清除率下降。",
    "固定其余条件，体重从60 kg增至90 kg时，模型预测的清除率可能下降。",
    "固定其余条件，体重从60 kg增至90 kg时，模型预测的清除率未下降。",
    "固定其余条件，体重从60 kg增至90 kg时，模型预测的清除率下降幅度较小。",
    "固定其余条件，体重从60 kg增至90 kg时，每公斤体重的清除率下降。",
    "体重从60 kg增至90 kg时，模型预测的清除率下降。",
    "未固定其余协变量，体重从60 kg增至90 kg时，模型预测的清除率下降。",
    "肾功能同步变化，固定其他协变量，体重从60 kg增至90 kg时，清除率下降。",
    "固定其余条件，体重从60 kg增至90 kg时，模型预测的个体清除率下降。",
    "固定其余条件，体重从60 kg增至90 kg时，模型预测的清除率下降吗？",
    "固定其余条件，体重从60 kg增至90 kg时，模型估计的清除率与分布容积均下降。",
])
def test_power_requires_explicit_unchanged_conditions_and_matching_quantity(claim):
    assert not power_findings(_POWER_EXAMPLE, claim)


@pytest.mark.parametrize("left,right", [
    ("成人", "儿童"), ("健康成人", "婴儿"), ("模型 A", "模型 B"),
    ("模型1", "模型2"), ("", "在另一项研究中，"),
    ("研究甲", "研究乙"), ("队列 01", "队列 02"), ("餐后", "空腹"),
])
def test_covariates_require_same_population_and_model(left, right):
    assert not power_findings(left + _POWER_EXAMPLE, right + _WRONG_DIRECTION)
    assert not power_findings(_POWER_EXAMPLE, dict(text=_WRONG_DIRECTION, section="其他研究"))
    assert not power_findings(_POWER_EXAMPLE, dict(text=_WRONG_DIRECTION, page=2))
    assert not power_findings(_POWER_EXAMPLE, "模型验证使用独立数据。", _WRONG_DIRECTION)
