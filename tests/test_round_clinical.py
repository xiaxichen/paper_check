"""Synthetic two-round clinical findings and the new manuscript locations."""
from copy import deepcopy
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_archive_integration import api
import test_round_diff_contract as rounds
from server.ai import PBPKChecker, build_units
from server.ai.ai12_guideline import GuidelineGapChecker
from server.ai.material_gaps import BLQ, PARAM, PROMISE
from server.ai.round_clinical import positive_evidence


COUNT = "甲组共有86条BLQ记录。"
HANDLING = "甲组BLQ记录均采用LLOQ/2替代。"
FIT = "V2关键参数肝清除率为拟合最终值。"
SOURCE = "V2肝清除率数据来源为数据集A。"
METHOD = "V2肝清除率采用最小二乘法。"
INTRO = "本研究采用 PBPK 模型 V2。"
PLAN = "将对关键参数肝清除率进行敏感性分析，报告参数变动对 AUC 的影响。"
RESULT = "肝清除率变动 ±20% 时，AUC 增加 8%。"
CHANGE = "肝清除率的敏感性分析结果另卷提交。"


def manuscript(*rows):
    return build_units({"line": i, "unit_id": f"row{i}", **({"text": r} if isinstance(r, str) else r)}
                       for i, r in enumerate(rows, 1))


def old(rule, *rows):
    doc = manuscript(*rows)
    checker = PBPKChecker() if rule == PROMISE else GuidelineGapChecker(report_types=("pbpk",))
    item, = [f for f in checker.check(doc).findings if f["ruleId"] == rule]
    return item


def test_relocated_trigger_and_earlier_disclosure_are_both_linked():
    previous = old(BLQ, COUNT)
    snapshot = deepcopy(previous)
    doc = manuscript(HANDLING, "插入段落。", {"page": 4, "text": "甲组共有 86 条 BLQ 记录。"})
    saved = deepcopy(doc)
    assert positive_evidence(previous, doc) == ["row3", "row1"]
    assert previous == snapshot and doc == saved
    assert positive_evidence(previous, manuscript(COUNT + HANDLING)) == ["row1"]
    assert positive_evidence(previous, manuscript(COUNT, "各组BLQ记录均排除。")) == ["row1", "row2"]


@pytest.mark.parametrize("rows", [
    (HANDLING,), ("乙组共有86条BLQ记录。", HANDLING), (COUNT.replace("86", "186"), HANDLING),
    (COUNT, "除甲组外，各组BLQ记录均采用LLOQ/2替代。"),
    (COUNT, "甲组BLQ记录尚未确定是否剔除。"), (COUNT, "甲组BLQ记录可能被剔除。"),
    (COUNT, "甲组BLQ记录全部剔除？"), (COUNT, "甲组BLQ记录拟采用LLOQ/2替代。"),
    (COUNT, "甲组BLQ全部剔除或替代。"), (COUNT, "甲组BLQ全部剔除，全部替代。"),
    (COUNT, "甲组BLQ应该剔除。"), (COUNT, "甲组BLQ剔除尚在讨论。"),
    (COUNT, HANDLING.replace("甲", "乙")), (COUNT, HANDLING, "甲组BLQ记录全部剔除。"),
    (COUNT, "甲组BLQ按0处理。", "甲组BLQ全部剔除。"),
    (COUNT, {"text": HANDLING, "unread": True}), (COUNT, {"text": HANDLING, "section": "参考文献"}),
    ({"text": COUNT, "unread": True}, HANDLING), (COUNT, "甲组母药BLQ记录全部剔除。"),
])
def test_blq_requires_original_count_and_same_unambiguous_group(rows):
    assert positive_evidence(old(BLQ, COUNT), manuscript(*rows)) is None


@pytest.mark.parametrize("before", [(), (SOURCE,), (METHOD,)])
def test_parameter_disclosures_are_reassembled_on_the_new_manuscript(before):
    previous = old(PARAM, FIT, *before)
    doc = manuscript(FIT, SOURCE, METHOD)
    assert positive_evidence(previous, doc) == ["row1", "row2", "row3"]
    assert positive_evidence(previous, manuscript(FIT, "V2肝清除率取自文献 Smith。")) == ["row1", "row2"]
    assert positive_evidence(previous, manuscript(FIT, METHOD)) is None
    assert positive_evidence(previous, manuscript(FIT, SOURCE)) is None


@pytest.mark.parametrize("rows", [
    (FIT, SOURCE, METHOD.replace("肝", "肾")), (FIT, SOURCE.replace("V2", "V1"), METHOD),
    (FIT, "V2肝清除率初始值取自文献 Smith。"), (FIT, "V2肝清除率可能取自文献 Smith。"),
    (FIT, "V2肝清除率取自文献 Smith 的方案已被否决。"),
    (FIT, "V2肝清除率取自文献。", METHOD), (FIT, "V2肝清除率数据来源为待定。", METHOD),
    (FIT.replace("V2", "V3"), SOURCE, METHOD), (SOURCE, METHOD),
    (FIT, "V2肝清除率唯一来源为数据集A。", "V2肝清除率唯一来源为数据集B。", METHOD),
])
def test_source_and_method_have_to_match_the_fitted_value(rows):
    assert positive_evidence(old(PARAM, FIT), manuscript(*rows)) is None


def test_unchanged_text_with_new_model_or_heading_cannot_close_gap():
    fit, source = FIT[2:], "肝清除率取自文献 Smith。"
    previous = old(PARAM, INTRO, fit)
    assert positive_evidence(previous, manuscript(INTRO, fit, source)) == ["row2", "row3"]
    assert positive_evidence(previous, manuscript(INTRO.replace("V2", "V3"), fit, source)) is None
    assert positive_evidence(previous, manuscript(INTRO, {"text": fit, "section": "V3 参数"}, source)) is None


def test_table_retains_original_value_and_fills_the_actual_citation_column():
    def table(value="1.2", citation="", note=""):
        rows = (("参数名称", "拟合最终值", "引文", "备注"), ("肝清除率", value, citation, note))
        doc = manuscript(*({"kind": "table_row", "section": "模型 V2", "text": "  ".join(row)}
                           for row in rows))
        for i, (unit, row) in enumerate(zip(doc.units, rows)):
            unit.table_key = (0, 1)
            unit.cells = tuple((f"{i}-{j}", v) for j, v in enumerate(row) if v)
            unit.cell_positions = {f"{i}-{j}": (i, j) for j in range(len(row))}
        return doc

    result = GuidelineGapChecker(report_types=("pbpk",)).check(table())
    previous, = [f for f in result.findings if f["ruleId"] == PARAM]
    assert positive_evidence(previous, table(citation="Smith")) == ["row2"]
    assert positive_evidence(previous, table(note="Smith")) is None
    assert positive_evidence(previous, table(value="1.21", citation="Smith")) is None


@pytest.mark.parametrize("text", [
    RESULT, RESULT.replace("AUC", "模拟结果显示 AUC"), CHANGE, "经确认，取消肝清除率敏感性分析。",
])
def test_promised_result_or_explicit_change(text):
    previous = old(PROMISE, INTRO, PLAN)
    assert positive_evidence(previous, manuscript(INTRO, PLAN, text)) == ["row2", "row3"]
    assert positive_evidence(previous, manuscript(INTRO, text)) is None
    assert positive_evidence(previous, manuscript(INTRO.replace("V2", "V1"), PLAN, text)) is None


@pytest.mark.parametrize("text", [
    "肝清除率敏感性分析未执行。", "变更说明，肝清除率敏感性分析。", "肝清除率敏感性分析拟另卷提交。",
    RESULT.replace("肝", "肾"), RESULT.replace("AUC", "Cmax"), RESULT.replace("增加", "可能增加"),
    "V1 " + RESULT, "V1 " + CHANGE, "肝清除率敏感性分析结果待补。", "全部敏感性分析均已执行。",
    "肝清除率变动 ±20% 时，AUC 结果待补。", "肝清除率 Cmax 敏感性分析取消。",
    "肝清除率变动 ±20% 时，AUC 见表2。", "肝清除率变动 ±20% 时，AUC 结果参见附录 A3。",
    "肝清除率敏感性分析另卷提交尚在讨论。", RESULT + RESULT.replace("增加", "降低"),
    RESULT + "肝清除率敏感性分析未执行。", RESULT + CHANGE,
])
def test_deletion_failure_and_other_endpoints_preserve_uncertainty(text):
    assert positive_evidence(old(PROMISE, INTRO, PLAN), manuscript(INTRO, PLAN, text)) is None


def test_promised_study_scenario_change_and_endpoint_column_must_align():
    claim = "研究A 场景S1 V2 " + PLAN.replace("参数变动", "参数变动 ±20%")
    previous = old(PROMISE, claim)
    response = "研究A 场景S1 V2 " + RESULT
    assert positive_evidence(previous, manuscript(claim, response)) == ["row1", "row2"]
    for a, b in (("研究A", "研究B"), ("S1", "S2"), ("20%", "30%")):
        assert positive_evidence(previous, manuscript(claim, response.replace(a, b))) is None
    header = {"kind": "table_row", "text": "参数 | 变动幅度 | AUC | Cmax"}
    row = {"kind": "table_row", "text": "研究A 场景S1 V2 肝清除率 | ±20% | 无明显影响 | 待补"}
    assert positive_evidence(previous, manuscript(claim, header, row)) == ["row1", "row3"]
    row["text"] = row["text"].replace("无明显影响 | 待补", "待补 | 无明显影响")
    assert positive_evidence(previous, manuscript(claim, header, row)) is None


def test_missing_contract_or_unknown_rule_is_inconclusive():
    previous = old(BLQ, COUNT)
    doc = manuscript(COUNT, HANDLING)
    for patch in ({"source": {}}, {"gapObject": None}, {"ruleId": "AI12-OTHER"}, {"gapObject": {}},
                  {"source": {"locator": "material", "excerpt": COUNT}}):
        assert positive_evidence({**previous, **patch}, doc) is None


@pytest.mark.skipif(os.name != "posix", reason="临时桌面项目使用 POSIX 文件夹授权")
@pytest.mark.parametrize("retain", [True, False])
def test_reopened_report_retains_only_verified_clinical_evidence(api, retain):
    api.bind()
    triggers = [COUNT, FIT, PLAN]
    revised = (triggers if retain else []) + [HANDLING, SOURCE, METHOD, RESULT]
    before = rounds.run_report(api, "clinical-old", rounds.word("模型报告", [INTRO, *triggers]), None)
    after = rounds.run_report(api, "clinical-new", rounds.word("模型报告", [INTRO, *revised]), None)
    api.restart()
    body = rounds.pair(before, after)
    diff = api.send(rounds.DIFF, body)
    expected = {BLQ: [COUNT, HANDLING], PARAM: [FIT, SOURCE, METHOD], PROMISE: [PLAN, RESULT]}
    rows = {i["before"]["ruleId"]: i for i in diff["items"] if i.get("before")}
    for rule, texts in expected.items():
        row = rows[rule]
        assert row["state"] == ("已解决" if retain else "本次未核实")
        assert rounds.proof(api, body, row, "before", 0)["reviewExcerpt"] == texts[0]
        if retain:
            for index, text in enumerate(texts):
                assert rounds.proof(api, body, row, "after", index)["reviewExcerpt"] == text


def test_append_main_confirmation_does_not_erase_opposing_attachment(api):
    api.bind()
    def run(key, extra):
        files = {"模型报告.docx":rounds.word("模型分析报告",["本研究采用群体药代动力学模型 V2。",COUNT,*extra]),
                 "甲说明.docx":rounds.word("V2 记录",["甲组BLQ记录全部剔除。"]),
                 "乙说明.docx":rounds.word("V2 记录",["甲组BLQ记录全部替代后纳入。"])}
        view = api.commit(api.upload(files),*files)
        job, = api.send(rounds.wire.SUBMIT,rounds.review(view,*["项目资料/"+n for n in files],request=key),
                        status=201)["tasks"]
        return api.start(job)
    a,b = run("a",[]), run("b",["甲组BLQ记录全部剔除。"])
    view = api.send(rounds.DIFF,rounds.pair(a,b))
    row, = [item for item in view["items"] if any((item[side] or {}).get("materialGap")=="conflict"
                                                   for side in ("before","after"))]
    assert row["state"]=="证据变化" and "仍有冲突" in row["reason"]
    assert row["before"]["ruleId"]==BLQ and row["after"]["ruleId"]=="MATERIAL-POLICY"
