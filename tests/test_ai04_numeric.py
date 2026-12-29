"""AI04 口径归一与表内数值校验自测（可重复运行）。

固定样例覆盖（AI 工作包 AI04 完成条件与反例）：
- 分项合计错：32 + 26 + 23 = 81，合计误写 84 → Error
- 分母错/比例错：18 ÷ 24 = 75%，文中写 80% → Error
- 变化率错：100→80，降幅 20%，文中写 25% → Error
- 舍入差不报：75.0% vs 75% 一致 → 不报
- 人数与记录混淆：108 人 vs 2,160 条观测 → 不混报
- 跨章口径矛盾：摘要 118 人 vs 附录表 A1 108 人 → Error
- 单位换算一致：1 μg/mL = 1,000 ng/mL → 不报
- 登记 120 台、剔除 12 台、有效 108 台 → 相互吻合，不报
- 契约：所有候选通过 validate_candidate；Error 最低档 relaxed
- A 稿冒烟：81≠84、18/24≠80%、20%≠25% 三项已知问题命中

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

from server.ai import (  # noqa: E402
    DIRECTION_AI04,
    NumericChecker,
    ParsedTable,
    build_units,
    load_plain_text,
    parse_tables_from_text,
    validate_candidate,
)
from server.ai.ai04_numeric import (  # noqa: E402
    convert_value,
    decimals_of,
    parse_number,
    within_rounding_tolerance,
)
from server.ai.model_hook import (  # noqa: E402
    STATUS_NO_GATEWAY,
    STATUS_SKIPPED_UNCONFIGURED,
    ModelConsult,
)
from server.adapters import LocalModelGateway  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
A_EXTRACTED = REPO / "tests/fixtures/lighting/A-extracted.txt"

# ---------------------------------------------------------------------------
# 固定样例：构造含已知数值问题的文档
# 表格行之间用空行分隔（与 A 稿格式一致，确保每行被解析为独立 table_row）
# ---------------------------------------------------------------------------

FIXED_SAMPLE_SUM = """\
AI04 固定样例 - 分项合计校验
\f
表 1 各楼有效样本与达标情况

 楼栋    有效样本(台)    达标台数(台)

 甲楼    40    32

 乙楼    38    26

 丙楼    30    23

 合计    108    84
"""

# 32+26+23=81 ≠ 84 → Error
# 40+38+30=108 = 108 → OK


FIXED_SAMPLE_PCT = """\
AI04 固定样例 - 百分比分母校验
\f
另行抽检 24 份巡检单，其中 18 份合格，合格率为 80%(18/24)。
"""

# 18/24 = 75% ≠ 80% → Error


FIXED_SAMPLE_CHANGE = """\
AI04 固定样例 - 变化率校验
\f
单台月用电量从 100 kWh 降至 80 kWh，降幅为 25%。
"""

# (100-80)/100 = 20% ≠ 25% → Error


FIXED_SAMPLE_ROUNDING = """\
AI04 固定样例 - 舍入差不报
\f
合格率为 75%(18/24)，与计算结果一致。
"""

# 18/24 = 75.0%，显示 75% → 舍入差，不报


FIXED_SAMPLE_PERSON_OBS = """\
AI04 固定样例 - 人数与观测数区分
\f
最终分析集共 108 名受试者，提供 2,160 条浓度记录。
摘要称最终分析集 118 人。
"""

# 108 人 vs 2,160 条观测 → 口径不同，不混报
# 118 人 vs 108 人（同一分析集）→ 跨位置矛盾


FIXED_SAMPLE_CROSS_PERSON = """\
AI04 固定样例 - 跨位置人数矛盾
\f
01  摘要

本次分析的有效样本共 118 台灯具。
\f
02  附录

附表 A1  有效样本明细

有效样本 108 人
"""

# 摘要 118 台 vs 附录 108 人 → 同一指标（有效样本），矛盾 → Error


FIXED_SAMPLE_CONSISTENT = """\
AI04 固定样例 - 相互吻合不报
\f
登记的 120 台灯具中，12 台存在记录缺失，剔除后有效样本共 108 台。
"""

# 120 - 12 = 108 → 一致，不报


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

def find_by_rule(result, rule_id):
    return [f for f in result.findings if f["ruleId"] == rule_id]


def run_checker(text: str, tables: list[ParsedTable] | None = None):
    doc = load_plain_text(text, source_name="ai04-test")
    checker = NumericChecker(tables=tables)
    return checker.check(doc)


# ---------------------------------------------------------------------------
# 工具函数测试
# ---------------------------------------------------------------------------

class UtilityTestCase(unittest.TestCase):
    def test_parse_number(self):
        self.assertEqual(parse_number("1,000"), 1000.0)
        self.assertEqual(parse_number("32"), 32.0)
        self.assertEqual(parse_number("75.5"), 75.5)
        self.assertIsNone(parse_number(""))
        self.assertIsNone(parse_number("abc"))

    def test_decimals_of(self):
        self.assertEqual(decimals_of("75"), 0)
        self.assertEqual(decimals_of("75.0"), 1)
        self.assertEqual(decimals_of("75.00"), 2)
        self.assertEqual(decimals_of("1,000"), 0)

    def test_within_rounding_tolerance(self):
        # 75.0 vs 75（0 位小数）：tolerance = 0.5，|75.0 - 75| = 0 ≤ 0.5 → True
        self.assertTrue(within_rounding_tolerance(75.0, 75.0, "75"))
        # 81 vs 84：差 3，tolerance = 0.5 → False
        self.assertFalse(within_rounding_tolerance(81, 84, "84"))
        # 75.0 vs 75.0：完全一致
        self.assertTrue(within_rounding_tolerance(75.0, 75.0, "75.0"))

    def test_convert_value(self):
        self.assertEqual(convert_value(1.0, "μg/mL", "ng/mL"), 1000.0)
        self.assertEqual(convert_value(1000.0, "ng/mL", "μg/mL"), 1.0)
        self.assertEqual(convert_value(1.0, "kWh", "Wh"), 1000.0)
        self.assertIsNone(convert_value(1.0, "kg", "mL"))


# ---------------------------------------------------------------------------
# 表格解析测试
# ---------------------------------------------------------------------------

class TableParseTestCase(unittest.TestCase):
    def test_parse_tables_from_text(self):
        doc = load_plain_text(FIXED_SAMPLE_SUM)
        tables = parse_tables_from_text(doc)
        self.assertGreaterEqual(len(tables), 1)
        t = tables[0]
        self.assertIn("表 1", t.caption)
        # 应有表头 + 数据行
        self.assertTrue(len(t.header) >= 2 or len(t.rows) >= 3)

    def test_parse_table_total_row_detection(self):
        doc = load_plain_text(FIXED_SAMPLE_SUM)
        tables = parse_tables_from_text(doc)
        self.assertGreaterEqual(len(tables), 1)
        t = tables[0]
        # 合计行应在某一行中
        all_rows_text = [cell for row in t.rows for cell in row]
        self.assertTrue(
            any("合计" in cell for cell in all_rows_text),
            f"Expected total row in {t.rows}"
        )


# ---------------------------------------------------------------------------
# 分项合计校验
# ---------------------------------------------------------------------------

class TableSumTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_SUM)

    def test_sum_mismatch_detected(self):
        """32+26+23=81 ≠ 84 → Error。"""
        hits = find_by_rule(self.result, "AI04-CALC-SUM")
        self.assertGreaterEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["severity"], "Error")
        self.assertEqual(hit["minTier"], "relaxed")
        self.assertEqual(hit["category"], "计算错误")
        # reason 应包含 81 和 84
        self.assertIn("81", hit["reason"])
        self.assertIn("84", hit["reason"])

    def test_sum_match_no_false_positive(self):
        """40+38+30=108 = 108 → 不报。"""
        hits = find_by_rule(self.result, "AI04-CALC-SUM")
        # 只应有一个命中（达标列 81≠84），有效样本列 108=108 不报
        for hit in hits:
            # 确保不是因为 108 列报错
            if "108" in hit["reason"] and "之和为 108" in hit["reason"]:
                self.fail(f"有效样本列 108=108 不应报错: {hit['reason']}")

    def test_all_findings_valid(self):
        for f in self.result.findings:
            problems = validate_candidate(f)
            self.assertEqual(problems, [], f"finding 违反契约: {f}")


# ---------------------------------------------------------------------------
# 百分比分母校验
# ---------------------------------------------------------------------------

class PercentageTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_PCT)

    def test_pct_mismatch_detected(self):
        """18/24=75% ≠ 80% → Error。"""
        hits = find_by_rule(self.result, "AI04-CALC-PCT")
        self.assertGreaterEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["severity"], "Error")
        self.assertEqual(hit["minTier"], "relaxed")
        self.assertIn("75", hit["reason"])
        self.assertIn("80", hit["reason"])

    def test_all_findings_valid(self):
        for f in self.result.findings:
            problems = validate_candidate(f)
            self.assertEqual(problems, [], f"finding 违反契约: {f}")


# ---------------------------------------------------------------------------
# 变化率校验
# ---------------------------------------------------------------------------

class ChangeRateTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_CHANGE)

    def test_change_rate_mismatch_detected(self):
        """(100-80)/100=20% ≠ 25% → Error。"""
        hits = find_by_rule(self.result, "AI04-CALC-CHANGE")
        self.assertGreaterEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["severity"], "Error")
        self.assertEqual(hit["minTier"], "relaxed")
        self.assertIn("20", hit["reason"])
        self.assertIn("25", hit["reason"])

    def test_all_findings_valid(self):
        for f in self.result.findings:
            problems = validate_candidate(f)
            self.assertEqual(problems, [], f"finding 违反契约: {f}")


# ---------------------------------------------------------------------------
# 舍入差不报
# ---------------------------------------------------------------------------

class RoundingTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_ROUNDING)

    def test_no_false_positive_on_rounding(self):
        """75.0% vs 75% 一致，不报。"""
        pct_hits = find_by_rule(self.result, "AI04-CALC-PCT")
        self.assertEqual(len(pct_hits), 0, f"舍入差不应报 PCT: {[f['reason'] for f in pct_hits]}")

    def test_all_findings_valid(self):
        for f in self.result.findings:
            problems = validate_candidate(f)
            self.assertEqual(problems, [], f"finding 违反契约: {f}")


# ---------------------------------------------------------------------------
# 人数与观测数区分
# ---------------------------------------------------------------------------

class PersonObsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_PERSON_OBS)

    def test_person_vs_obs_not_mixed(self):
        """108 人 vs 2,160 条观测 → 口径不同，不混报。"""
        for f in self.result.findings:
            if f["ruleId"] == "AI04-CROSS-VALUE":
                self.assertNotIn("2,160", f["reason"])
                self.assertNotIn("2160", f["reason"])

    def test_obs_exclusion_note(self):
        """应有观测数口径排除说明。"""
        self.assertTrue(
            any("观测" in n or "记录" in n for n in self.result.notes),
            f"Expected obs exclusion note, got: {self.result.notes}"
        )

    def test_all_findings_valid(self):
        for f in self.result.findings:
            problems = validate_candidate(f)
            self.assertEqual(problems, [], f"finding 违反契约: {f}")


# ---------------------------------------------------------------------------
# 跨位置人数矛盾
# ---------------------------------------------------------------------------

class CrossPersonTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_CROSS_PERSON)

    def test_cross_person_conflict_detected(self):
        """摘要 118 人 vs 附录 108 人 → Error。"""
        hits = find_by_rule(self.result, "AI04-CROSS-VALUE")
        self.assertGreaterEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["severity"], "Error")
        self.assertEqual(hit["minTier"], "relaxed")
        self.assertEqual(hit["category"], "前后矛盾")

    def test_all_findings_valid(self):
        for f in self.result.findings:
            problems = validate_candidate(f)
            self.assertEqual(problems, [], f"finding 违反契约: {f}")


# ---------------------------------------------------------------------------
# 相互吻合不报
# ---------------------------------------------------------------------------

class ConsistentTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_CONSISTENT)

    def test_consistent_no_findings(self):
        """120-12=108 一致，不报。"""
        sum_hits = find_by_rule(self.result, "AI04-CALC-SUM")
        cross_hits = find_by_rule(self.result, "AI04-CROSS-VALUE")
        self.assertEqual(len(sum_hits), 0)
        for hit in cross_hits:
            self.assertNotIn("120", hit["reason"])

    def test_all_findings_valid(self):
        for f in self.result.findings:
            problems = validate_candidate(f)
            self.assertEqual(problems, [], f"finding 违反契约: {f}")


# ---------------------------------------------------------------------------
# 单位换算一致
# ---------------------------------------------------------------------------

class UnitEquivalenceTestCase(unittest.TestCase):
    def test_unit_conversion_equal(self):
        """1 μg/mL = 1,000 ng/mL → 一致。"""
        self.assertEqual(convert_value(1.0, "μg/mL", "ng/mL"), 1000.0)
        self.assertEqual(convert_value(1000.0, "ng/mL", "μg/mL"), 1.0)


# ---------------------------------------------------------------------------
# 契约与模型适配
# ---------------------------------------------------------------------------

class ContractAndModelTestCase(unittest.TestCase):
    def test_error_min_tier_relaxed(self):
        result = run_checker(FIXED_SAMPLE_SUM)
        for f in result.findings:
            if f["severity"] == "Error":
                self.assertEqual(f["minTier"], "relaxed")

    def test_no_gateway_status(self):
        doc = load_plain_text(FIXED_SAMPLE_PCT)
        checker = NumericChecker(model=ModelConsult())
        result = checker.check(doc)
        for f in result.findings:
            self.assertEqual(f["modelConsult"], STATUS_NO_GATEWAY)

    def test_local_gateway_unconfigured(self):
        doc = load_plain_text(FIXED_SAMPLE_PCT)
        checker = NumericChecker(model=LocalModelGateway())
        result = checker.check(doc)
        for f in result.findings:
            self.assertEqual(f["modelConsult"], STATUS_SKIPPED_UNCONFIGURED)


# ---------------------------------------------------------------------------
# A 稿冒烟测试
# ---------------------------------------------------------------------------

class AManuscriptSmokeTestCase(unittest.TestCase):
    """A 稿提取文本冒烟：三项 AI04 范围内已知问题应命中。

    已知问题清单见 output/verification/试验记录.md：
    - 05: 32+26+23=81，合计误写 84
    - 06: 18÷24=75%，文中写 80%
    - 07: 100→80，降幅 20%，文中写 25%
    """

    @classmethod
    def setUpClass(cls):
        if not A_EXTRACTED.exists():
            raise unittest.SkipTest(f"A 稿提取文本不存在: {A_EXTRACTED}")
        text = A_EXTRACTED.read_text(encoding="utf-8")
        cls.doc = load_plain_text(text, source_name="A-extracted.txt")
        cls.result = NumericChecker().check(cls.doc)

    def test_all_findings_valid(self):
        for f in self.result.findings:
            self.assertEqual(validate_candidate(f), [], f)

    def test_known_issue_05_sum_mismatch(self):
        """32+26+23=81 ≠ 84 → Error。"""
        hits = find_by_rule(self.result, "AI04-CALC-SUM")
        self.assertGreaterEqual(len(hits), 1)
        found = any("81" in f["reason"] and "84" in f["reason"] for f in hits)
        self.assertTrue(found, f"Expected 81≠84 hit, got: {[f['reason'] for f in hits]}")

    def test_known_issue_06_pct_mismatch(self):
        """18/24=75% ≠ 80% → Error。"""
        hits = find_by_rule(self.result, "AI04-CALC-PCT")
        self.assertGreaterEqual(len(hits), 1)
        found = any("75" in f["reason"] and "80" in f["reason"] for f in hits)
        self.assertTrue(found, f"Expected 75%≠80% hit, got: {[f['reason'] for f in hits]}")

    def test_known_issue_07_change_rate_mismatch(self):
        """(100-80)/100=20% ≠ 25% → Error。"""
        hits = find_by_rule(self.result, "AI04-CALC-CHANGE")
        self.assertGreaterEqual(len(hits), 1)
        found = any("20" in f["reason"] and "25" in f["reason"] for f in hits)
        self.assertTrue(found, f"Expected 20%≠25% hit, got: {[f['reason'] for f in hits]}")

    def test_no_header_footer_findings(self):
        for f in self.result.findings:
            self.assertNotEqual(f["source"].get("locator"), "header")
            self.assertNotEqual(f["source"].get("locator"), "footer")


if __name__ == "__main__":
    unittest.main(verbosity=2)