"""F03 合成验收。每次核对对象、证据和位置，避免命中数量恰巧相同。"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))

from server.ai import PBPKChecker, build_units, load_plain_text
from server.ai.ai11_pbpk import sensitivity_evidence_matches
from server.ai.findings import validate_candidate


INTRO = "本研究采用 PBPK 模型 V2。"
LIVER = "将对关键参数肝清除率进行敏感性分析，报告参数变动对 AUC 的影响。"
KIDNEY = LIVER.replace("肝", "肾")
RESULT = "肝清除率变动 ±20% 时，AUC 增加 8%。"
DEFER = "肝清除率的敏感性分析结果另卷提交。"


def check(*lines):
    doc = build_units(dict(text=item, line=i) if isinstance(item, str) else item
                      for i, item in enumerate((INTRO, *lines), 1))
    return PBPKChecker().check(doc)


def missing(result):
    rows = [f for f in result.findings if f["ruleId"] == "AI11-B05-SENSITIVITY-MISSING"]
    for row in rows:
        assert validate_candidate(row) == []
        assert row["severity"] == "Warning" and row["checkedScope"]
    return rows


@pytest.mark.parametrize("tail, count", [
    ("未提供其他数据。", 1), (RESULT.replace("肝", "肾"), 1), (RESULT, 0),
    (DEFER.replace("肝", "肾"), 1), (DEFER, 0),
])
def test_qa07_08_result_and_deferral(tail, count):
    doc = load_plain_text("\n\n".join((INTRO, LIVER, tail)))
    result = PBPKChecker().check(doc)
    rows = missing(result)
    assert len(rows) == count
    if count:
        assert rows[0]["source"]["excerpt"] == LIVER
        assert rows[0]["gapObject"]["parameter"] == "肝清除率"
        assert rows[0]["gapObject"]["endpoint"] == "AUC"
        assert rows[0]["gapObject"]["version"] == "V2"
    elif tail == DEFER:
        assert any(DEFER in note for note in result.notes)


def test_qa09_separate_changes_and_repeated_promises():
    lines = [LIVER, KIDNEY, RESULT, KIDNEY]
    for extra in ("", "变更说明：肝清除率的敏感性分析取消。"):
        rows = missing(check(*lines, extra))
        assert len(rows) == 1 and rows[0]["gapObject"]["parameter"] == "肾清除率"
        assert rows[0]["source"]["line"] == 3
        assert rows[0]["related"][0]["line"] == 5
    assert not missing(check(*lines, "经确认，取消肾清除率敏感性分析。"))


@pytest.mark.parametrize("other", [
    "肾清除率另卷提交。", "肝清除率 Cmax 另卷提交。", "肝清除率敏感性分析结果待补。",
    "肝清除率变动 ±20% 时，AUC 结果待补。", "肝清除率变动 ±20% 时，Cmax 增加 8%。",
    "肝清除率敏感性分析另卷提交的计划已撤回。", "V1 " + RESULT, "V1 " + DEFER,
    "将对肝清除率变动 ±20% 时的 AUC 变化进行评估。",
])
def test_wrong_or_planned_result_preserves_gap(other):
    assert len(missing(check("V2 " + LIVER, other))) == 1


def test_qa09_endpoint_parameter_pairs_and_partial_coverage():
    claim = LIVER.replace("肝清除率", "肝、肾清除率").replace("AUC", "AUC 与 Cmax")
    rows = missing(check(claim, RESULT, "肾清除率降低 20% 时，Cmax 无明显影响。"))
    assert [(r["gapObject"]["parameter"], r["gapObject"]["endpoint"]) for r in rows] == [
        ("肝清除率", "Cmax"), ("肾清除率", "AUC")]
    assert all(r["gapObject"]["endpoint"] in r["reason"] for r in rows)


def test_qa09_table_header_and_blank_cells():
    claim = LIVER.replace("AUC", "AUC 和 Cmax")
    table = [{"kind": "table_row", "text": line} for line in (
        "| 参数 | 变动 | AUC | Cmax |", "| 肝清除率 | ±20% | 无明显影响 | 待补 |",
        "| 肾清除率 | ±20% | 待补 | 4% |")]
    rows = missing(check(claim, *table))
    assert len(rows) == 1 and rows[0]["gapObject"]["endpoint"] == "Cmax"


@pytest.mark.parametrize("response, expected", [
    ("AUC 与 Cmax 均无明显影响。", []),
    ("AUC 增加 8%，Cmax 待补。", ["Cmax"]),
    ("AUC 待补，Cmax 增加 8%。", ["AUC"]),
])
def test_qa09_two_endpoints_in_one_sentence(response, expected):
    claim = LIVER.replace("AUC", "AUC 和 Cmax")
    rows = missing(check(claim, "肝清除率变动 ±20% 时，" + response))
    assert [r["gapObject"]["endpoint"] for r in rows] == expected


def test_qa09_concise_commitment_and_scope_from_heading():
    claim = "承诺报告肝清除率变动对 AUC 的影响。"
    assert len(missing(check(claim))) == 1
    assert not missing(check(claim, {"section": "肝清除率敏感性分析", "text": "变动 ±20% 时，AUC 下降 3%。"}))
    assert len(missing(check(claim, {"section": "参考文献", "text": RESULT}))) == 1


def test_study_scenario_and_parameter_change_are_local():
    claim = "研究A 场景S1 V2 " + LIVER.replace("参数变动", "参数变动 ±20%")
    result = "研究A 场景S1 V2 " + RESULT
    for a, b in (("研究A", "研究B"), ("S1", "S2"), ("20%", "30%")):
        assert len(missing(check(claim, result.replace(a, b)))) == 1
    assert not missing(check(claim, result))


def test_unread_page_only_affects_matching_parameter():
    result = check(LIVER, KIDNEY, {"page": 4, "unread": True, "section": "肾清除率敏感性分析结果"})
    assert [f["gapObject"]["parameter"] for f in missing(result)] == ["肝清除率"]
    assert result.restricted_gaps[0]["restrictedUnits"][0]["page"] == 4
    assert len(missing(check(LIVER, {"unread": True, "section": "其他试验页"}))) == 1
    for section in ("V1 肝清除率敏感性分析结果", "肝清除率敏感性分析 Cmax 结果"):
        assert len(missing(check(LIVER, {"unread": True, "section": section}))) == 1


def test_section_version_takes_precedence_over_model_intro():
    rows = missing(check({"section": "V1 模型方法", "text": LIVER}, RESULT))
    assert len(rows) == 1 and rows[0]["gapObject"]["version"] == "V1"
    assert not missing(check({"section": "V1 模型方法", "text": LIVER},
                             {"section": "V1 敏感性分析结果", "text": RESULT}))


def test_table_condition_and_endpoint_header():
    claim = LIVER.replace("参数变动", "参数变动 20%")
    header = {"kind": "table_row", "text": "参数 | 变动幅度 | AUC"}
    for change, count in (("20%", 0), ("30%", 1)):
        row = {"kind": "table_row", "text": f"肝清除率 | {change} | 无明显影响"}
        assert len(missing(check(claim, header, row))) == count


def test_conflicts_must_share_study_and_version():
    complete = "研究A V1 全部敏感性分析均已执行。"
    undone = "研究A V1 肾清除率敏感性分析未执行。"

    def errors(line):
        return [f for f in check(complete, line).findings if f["ruleId"].endswith("SENSITIVITY-CONFLICT")]

    assert not errors(undone.replace("V1", "V2"))
    assert not errors(undone.replace("研究A", "研究B"))
    row, = errors(undone)
    assert row["severity"] == "Error" and row["related"][0]["excerpt"] == undone
    assert row["minTier"] == "relaxed" and validate_candidate(row) == []


def test_qa21_attachment_scope_and_version():
    target = missing(check(LIVER))[0]["gapObject"]
    assert not sensitivity_evidence_matches(target, RESULT.replace("肝", "肾"), INTRO)
    assert not sensitivity_evidence_matches(target, "V1 " + RESULT, INTRO)
    assert sensitivity_evidence_matches(target, "V2 " + RESULT)
    assert sensitivity_evidence_matches(target, RESULT, INTRO)
    assert not sensitivity_evidence_matches(target, "V2 " + RESULT, "参考文献")
    assert not sensitivity_evidence_matches(target, "V2 肝清除率变动 ±20% 时，AUC 结果待补。")
