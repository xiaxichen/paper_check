"""Synthetic cross-report checks for P01, with no runtime, document or API access."""
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai.comparison_facts import compare_facts, extract_segment


def row(text, location, section="", fields=()):
    return {"text": text, "location": location, "section": section, "fields": list(fields)}


def manuscript(task, *texts, chunk=500):
    rows = [row(text, f"U{i}") if isinstance(text, str) else text for i, text in enumerate(texts, 1)]
    state, facts = {}, []
    for i in range(0, len(rows), chunk):
        part = extract_segment(rows[i:i+chunk], state, final=i+chunk >= len(rows))
        facts.extend(part)
        state = json.loads(json.dumps(state))
    assert "exclusion" not in state
    return [dict(f, taskId=task, reportPath=f"{task}/报告.docx", documentVersion=f"{task}-v1") for f in facts]


def compare(*prose):
    return compare_facts([f for n, text in enumerate(prose) for f in manuscript(str(n), text)])


@pytest.mark.parametrize("claim", [
    "同一批入组受试者最终共纳入118例。", "同一批最终入组 118 例。", "本研究共入组 118 人。",
    "最终入组人数为 118 名。", "共计118位受试者入组。", "本研究纳入118例受试者。",
    "本研究入组数为118。", "本研究共纳入 １１８ 例（受试者）。",
])
def test_qa10_real_phrasings_and_verbatim_evidence(claim):
    left = manuscript("A", "CL-101 临床试验报告", "研究编号 CL-101。", claim)
    right = manuscript("B", "临床药理报告", "研究编号 CL-101。", "同一批入组受试者最终共纳入108例。")
    item, = compare_facts(right + left)["findings"]
    assert item["severity"] == "Error"
    assert all(word in item["reason"] for word in ("CL-101", "入组人数", "118", "108"))
    assert item["evidence"] == left + right
    assert left[0]["location"] == "U3" and left[0]["excerpt"] == claim
    assert "118" not in item["key"] and "U3" not in item["key"]


@pytest.mark.parametrize("target, category", [(108, "agreements"), (109, "findings")])
@pytest.mark.parametrize("statement", [
    "同一批仅排除10例，其余全部进入最终分析集{n}人。",
    "仅剔除 10 人，其余均入分析集，共 {n} 例。",
    "仅排除10人，其余{n}例均进入全分析集（FAS）。",
    "仅有10例被排除，其余都纳入分析集。分析集人数为{n}。",
])
def test_qa11_explanation_requires_stated_set_relation(statement, target, category):
    result = compare("CL-101 入组118人。", "研究编号 CL-101。" + statement.format(n=target))
    item, = result[category]
    assert "118 − 10 ＝ 108" in item["reason"] and str(target) in item["reason"]
    assert {e["metric"] for e in item["evidence"]} == {"入组人数", "排除人数", "分析集人数"}
    assert len(item["evidence"]) == 3 and sum(map(len, result.values())) == 1


def test_qa11_explicit_routing_can_come_from_third_manuscript():
    result = compare("CL-101 最终入组118人。", "CL-101 仅排除10人，其余全部进入最终分析集。", "CL-101 最终分析集108人。")
    item, = result["agreements"]
    assert len({f["taskId"] for f in item["evidence"]}) == 3


@pytest.mark.parametrize("explanation", [
    "仅排除10人。", "排除10人，去向见下文。", "仅排除10人，其余部分进入分析集。",
    "仅排除10人，其余均未进入分析集。", "10人缺席随访。", "仅排除10人，其余全部进入全分析集。",
    "并非仅排除10例，其余均进入分析集。", "仅排除10例，其余均进入分析集的计划尚未执行。",
])
def test_qa11_missing_or_different_target_stays_pending(explanation):
    result = compare("CL-101 入组118人。", "CL-101 " + explanation + "分析集108人。")
    assert not result["findings"] and not result["agreements"] and result["pending"]


def test_qa11_missing_visit_does_not_cancel_enrollment_conflict():
    item, = compare("CL-101 入组118人。", "CL-101 入组108人，10人仅为随访缺席。")["findings"]
    assert "入组人数" in item["reason"] and "去向" not in item["reason"]


def test_qa11_boundaries_on_both_sides_of_a_relation():
    rows = ["研究编号 CL-101。", "第一阶段", "甲组", "仅排除10人。", "其余均进入全分析集。", "FAS共108人。"]
    left = manuscript("A", "CL-101 第一阶段甲组入组118人。")
    normal = manuscript("B", *rows)
    assert normal == manuscript("B", *rows, chunk=1)
    item, = compare_facts(left + normal)["agreements"]
    assert [(f["taskId"], f["location"]) for f in item["evidence"]] == [
        ("A", "U1"), ("B", "U4"), ("B", "U5"), ("B", "U6")]
    assert "118 − 10 ＝ 108" in item["reason"]


def test_qa12_stage_is_preserved_with_nested_headings_and_overwritten_at_new_study():
    left = manuscript("A", "研究编号 CL-101。", "第一阶段", "甲组", "共入组118人。", chunk=1)
    same = manuscript("B", "CL-101 第一阶段，甲组共入组108人。")
    later = manuscript("B", row("甲组共入组108人。", "U1", "CL-101 第二阶段"))
    assert len(compare_facts(left + same)["findings"]) == 1
    assert "第一阶段" in same[0]["scope"] and "甲组" in same[0]["scope"]
    assert not compare_facts(left + later)["findings"]
    new = manuscript("C", "研究编号 CL-101。", "第一阶段", "研究编号 CL-102。", "共入组108人。")
    assert new[0]["scope"] == "CL-102"
    same_ordinal = manuscript("B", "CL-101 第1阶段甲组入组108人。")
    assert len(compare_facts(left + same_ordinal)["findings"]) == 1


@pytest.mark.parametrize("alternative", [
    "CL-102 甲组全分析集108人。", "CL-101 乙组全分析集108人。", "CL-101 甲组符合方案集108人。",
    "CL-101 甲组全分析集共2,160条观测。", "CL-101 甲组全分析集队列B共108人。",
])
def test_qa13_scope_and_population_must_match(alternative):
    left = "CL-101 甲组全分析集118人。"
    assert len(compare(left, "CL-101 甲组FAS共108人。")["findings"]) == 1
    result = compare(left, alternative)
    assert not result["findings"] and not result["agreements"]
    assert len(result["pending"]) == 2
    assert all("分开核对" in item["reason"] for item in result["pending"])


def test_qa14_precision_converted_values_and_dimensions():
    claim = "CL-101 肝清除率为6 L/h。"
    result = compare(claim, "CL-101 肝清除率为100 mL/min。")
    assert not result["findings"] and len(result["agreements"]) == 1
    item, = compare(claim, "CL-101 肝清除率为200 mL/min。")["findings"]
    assert "12.00 L/h" in item["reason"] and "200 mL/min" in item["reason"]
    for other in ("肝清除率为100 mL/min/kg", "肾清除率为200 mL/min", "肝清除率为12"):
        result = compare(claim, "CL-101 " + other)
        assert not result["findings"] and not result["agreements"] and result["pending"]
    assert len(compare(claim, "CL-101 肝清除率为6.5 L/h")["agreements"]) == 1
    # Each narrow interval overlaps the broad one, yet all three share no value.
    assert len(compare(claim, "CL-101 肝清除率为5.6 L/h", "CL-101 肝清除率为6.4 L/h")["findings"]) == 1
    split = compare(claim, "CL-101 肝清除率为100 mL/min/kg。")
    assert all("分母" in item["reason"] for item in split["pending"])
    assert any("L/h/kg" in item["reason"] for item in split["pending"])
    assert len(compare("CL-101 肝清除率均值为6 L/h", "CL-101 肝清除率平均值为200 mL/min")["findings"]) == 1
    assert not compare("CL-101 肝清除率均值为6 L/h", "CL-101 肝清除率中位数为200 mL/min")["findings"]


@pytest.mark.parametrize("unclear", [
    "入组108人。", "CL-101和CL-102共入组108人。", "CL-101共108人。",
    "CL-101甲组与乙组共入组108人。", "CL-101 FAS（PPS）108人。", "CL-101 甲、乙组共入组108人。",
])
def test_qa15_ambiguous_scope_or_metric(unclear):
    result = compare("CL-101入组118人。", unclear)
    assert result["pending"] and not result["findings"] and not result["agreements"]
    assert any("待确认" in item["reason"] for item in result["pending"])


def test_distinct_study_identifiers_in_the_same_claim_are_ambiguous():
    result = compare("研究编号 CL-101 与 CL-102 共入组108人。", "CL-101 最终入组118人。")
    assert not result["findings"]
    assert any("研究号待确认" in item["reason"] for item in result["pending"])


def test_scope_headings_and_clause_prefixes_do_not_lose_the_analysis_set():
    left = manuscript("A", "研究编号 CL-101。", "甲组全分析集", "共118人。")
    right = manuscript("B", "CL-101 甲组FAS，共108例。")
    hit, = compare_facts(left + right)["findings"]
    assert "FAS" in hit["reason"] and "甲组" in hit["reason"]
    assert not compare_facts(left + manuscript("B", "CL-101 甲组PPS，共108例。"))["findings"]


def test_scope_prefix_only_applies_to_the_following_clause():
    grouped, other = manuscript("A", "研究编号 CL-101。", "甲组，入组118人。", "入组125人。")
    assert grouped["scope"] == "CL-101、甲组" and other["scope"] == "CL-101"


@pytest.mark.parametrize("not_actual", [
    "计划入组108例", "预计纳入108例", "拟入组108例", "入组约108例", "入组108例左右",
    "至少纳入108人", "入组率为108%", "未入组108例", "入组108人次", "入组108–120人",
])
def test_qa15_unreliable_quantities(not_actual):
    assert not manuscript("A", "CL-101 " + not_actual)


def test_qa16_one_item_per_metric_with_repeat_occurrences_and_stable_keys():
    a = manuscript("A", "CL-101 118例受试者入组，108例完成试验。", "同一批最终入组118人。")
    b = manuscript("B", "CL-101 入组108例，完成98例。")
    c = manuscript("C", "CL-101 同一批最终入组108例。")
    result = compare_facts(a + b + c)
    assert result == compare_facts(c + b + a)
    assert len(result["findings"]) == 2 and not result["pending"]
    hit, = [item for item in result["findings"] if "入组人数" in item["reason"]]
    assert len(hit["evidence"]) == 4 and len({f["taskId"] for f in hit["evidence"]}) == 3
    clean, = compare("CL-101 入组110例。", "CL-101 入组110例。", "CL-101 入组110例。")["agreements"]
    assert clean["key"] == hit["key"]
    diff, = compare("CL-101 入组110例。", "CL-101 入组108例。", "CL-101 入组118例。")["findings"]
    assert diff["key"] == hit["key"] and all(v in diff["reason"] for v in ("108", "110", "118"))


@pytest.mark.parametrize("wording", ["完成研究", "完成试验", "完成随访", "随机分组"])
def test_counts_do_not_become_study_identifiers_or_arm_numbers(wording):
    item, = compare(*(f"CL-101 同一批受试者{wording} {n} 例。" for n in (105, 100)))["findings"]
    assert all(f["scope"] == "CL-101" for f in item["evidence"])
    assert "105" not in item["key"] and "100" not in item["key"]


def test_single_manuscript_disagreement_is_not_a_cross_report_error():
    a = manuscript("A", "CL-101 入组108例。", "入组118例。")
    assert not compare_facts(a)["findings"]
    item, = compare_facts(a + manuscript("B", "CL-101 入组108人。"))["findings"]
    assert len(item["evidence"]) == 3 and "同一主稿" in item["reason"]


@pytest.mark.parametrize("date", ["截至 6 月底", "截至6月末", "数据截止日为6月底"])
def test_qa34_cutoff_and_issuance_date_are_separate(date):
    a = manuscript("A", "研究编号 CL-101。", "截至6月底", "甲组入组108例。", chunk=1)
    b = manuscript("B", "CL-101 甲组" + date + "入组118例。")
    assert len(compare_facts(a + b)["findings"]) == 1
    c = manuscript("C", "CL-101 甲组截至9月底入组118例。")
    assert not compare_facts(a + c)["findings"]
    d = manuscript("D", "CL-101 新版签发日为2026年6月30日。", "甲组入组118例。")
    pending = compare_facts(a + d)
    assert not pending["findings"] and any("统计时点待确认" in item["reason"] for item in pending["pending"])


def test_cutoff_can_be_an_independent_sentence_before_the_first_count():
    first = "CL-101，数据截止日为2026年6月30日。甲组入组108例。"
    second = "CL-101 甲组截至2026-06-30入组118例。"
    assert len(compare(first, second)["findings"]) == 1
    pending = compare(first, second.replace("06-30", "09-30"))["pending"]
    assert len(pending) == 2 and all("统计时点" in r["reason"] for r in pending)


def test_table_cells_keep_exact_source_and_independent_column_scope():
    table = row("甲组 | 108 | 100 | 32", "T2", "表1 CL-101 第一阶段", [
        {"location": "T2B", "label": "甲组 入组人数（例）", "value": "108"},
        {"location": "T2C", "label": "甲组 完成人数（例）", "value": "100"},
        {"location": "T2D", "label": "甲组 平均年龄（岁）", "value": "32"},
    ])
    right = manuscript("B", table)
    assert [(f["location"], f["excerpt"], f["rowLocation"]) for f in right] == [
        ("T2B", "108", "T2"), ("T2C", "100", "T2")]
    result = compare_facts(manuscript("A", "CL-101 第一阶段甲组入组118例，完成100人。") + right)
    assert len(result["findings"]) == len(result["agreements"]) == 1


def test_dense_500_row_receipts_resume_and_keep_original_locations():
    texts = ["研究编号 CL-101。"] + ["第一阶段入组118例。"] * 498 + [
        "第一阶段仅排除10例。", "第一阶段其余均进入分析集。", "第一阶段分析集108人。"]
    a = manuscript("A", *texts)
    assert a == manuscript("A", *texts, chunk=179)
    b = manuscript("B", *["CL-101 第一阶段入组118例。"] * 1000)
    result = compare_facts(a + b)
    direct, = [item for item in result["agreements"] if "人数记载" in item["reason"]]
    assert len(direct["evidence"]) == 1498 and direct["evidence"][-1]["location"] == "U1000"
    assert len(result["agreements"]) == 2 and not result["findings"]


@pytest.mark.parametrize("heading", [True,False])
def test_qa34_data_versions_separate_while_page_layout_alone_does_not(heading):
    def versioned(task,version,people):
        claim = f"同一批最终入组 {people} 例。"
        text = [f"数据版本 {version}。",claim] if heading else [f"{version}"+claim]
        return manuscript(task,"研究编号 CL-101。",*text,chunk=1)
    original = versioned("A","V1",118)
    changed = compare_facts(original+versioned("B","V2",108))
    assert not changed["findings"] and len(changed["pending"])==2
    assert all("版本" in r["reason"] for r in changed["pending"])
    assert len(compare_facts(original+versioned("C","V1",108))["findings"])==1
    assert len(compare("CL-101 排版版本 V1，使用同一冻结数据，截至6月底，入组118例。",
                       "CL-101 排版版本 V2，使用同一冻结数据，截至6月底，入组108例。")["findings"])==1


@pytest.mark.parametrize(("first","second"), [
    ("截至6月底","截至9月底"),("数据版本 V1","数据版本 V2"),("第一阶段","第二阶段"),("甲组","乙组")
])
def test_introductory_context_before_first_study_identifier(first,second):
    for separate in (True,False):
        def doc(key,scope,n):
            lines = [scope,"研究编号 CL-101。",f"共入组{n}人。"] if separate else [
                f"CL-101 {scope}。入组{n}人。"]
            return manuscript(key,*lines,chunk=1)
        lhs = doc("A",first,118)
        assert not compare_facts(lhs+doc("B",second,108))["findings"]
        assert len(compare_facts(lhs+doc("B",first,108))["findings"])==1


@pytest.mark.parametrize("subset",["发生不良事件10人","中有10人脱落","完成随访108人","死亡10例","有8人退出研究"])
def test_subset_of_analysis_population_is_not_an_analysis_total(subset):
    result = compare("CL-101 甲组全分析集共118人。","CL-101 甲组全分析集"+subset+"。")
    assert not result["findings"]


def test_completion_within_same_analysis_population_still_compares():
    result = compare("CL-101 甲组全分析集完成随访102人。","CL-101 甲组全分析集完成随访108人。")
    item, = result["findings"]
    assert {f["metric"] for f in item["evidence"]}=={"完成人数"}
