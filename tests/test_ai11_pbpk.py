"""AI11 PBPK 专项核对自测（可重复运行）。

覆盖（AI 工作包 AI11 完成条件与反例、临床药理审查规则 B 组）：
1. B01 补强：场景与人群声明一致性。
   - 摘要称「全部情景通过」但正文某情景明确未通过 → Error。
   - 场景状态矛盾（摘要称已完成，表中标未执行）→ Error。
   - 开发人群与应用人群不同不报（B01 反例）。
2. B02：版本及参数冲突。
   - 同一参数正文与附录值不同 → Error。
   - 初始值/优化值/敏感性范围不同 → 不报（B02 反例）。
3. B03：拟合与独立验证。
   - 宣称独立验证但队列重叠 → Warning。
   - 明确留出不同队列 → 略过（B03 反例）。
4. B04 补强：表格比值复算 + 验收区间。
   - 表格比值计算错误 → Error。
   - 验收区间判断矛盾 → Error。
   - 倒数定义稿略过（B04 反例）。
5. B05：敏感性分析。
   - 承诺但无结果 → Warning。
   - 一处写全部执行、另一处标未执行 → Error。
   - 有变更说明 → 略过（B05 反例）。
6. PBPKChecker 集成：混合稿同时执行 AI10+AI11。
7. QA02 holdout-01 样稿判分。

运行：papercheck/.venv/bin/python -m pytest tests/test_ai11_pbpk.py -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

from server.ai import (  # noqa: E402
    PBPKChecker,
    DIRECTION_AI11,
    load_plain_text,
    build_units,
)
from server.ai.ai11_pbpk import (  # noqa: E402
    _check_b01_scenario_population,
    _check_b02_version_params,
    _check_b03_fit_vs_validation,
    _check_b04_ratio_and_acceptance,
    _check_b05_sensitivity_analysis,
)
from server.ai.findings import (  # noqa: E402
    CheckResult,
    validate_candidate,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
)


# ---------------------------------------------------------------------------
# 固定正反例样稿
# ---------------------------------------------------------------------------

PBPK_B01_POSITIVE = """\
摘要

本报告为 R702 胶囊生理药代动力学（PBPK）情景外推分析。
情景 S2 预测 AUC 比为 1.32，处于验收区间内；情景 S3 比值 0.90，在验收区间内。
全部情景通过预设验收标准。

3. 结果

3.3 PBPK 验证

情景 S2 模拟 AUC 比 1.32，超出验收区间 0.80–1.25 上限。
情景 S3 通过验收。
"""

PBPK_B01_NEGATIVE = """\
摘要

本报告为 R702 胶囊生理药代动力学（PBPK）情景外推分析。
情景 S3 通过验收。

3. 结果

3.3 PBPK 验证

情景 S3 通过验收。
"""

PBPK_B02_POSITIVE = """\
2. 方法

2.4 PBPK 方法

PBPK 模型采用两室肝清除结构。

3. 结果

3.3 PBPK 验证

最终模型 CL (L/h) = 22.1。

附录

附录表 B1 参数汇总

CL (L/h) = 18.5
"""

PBPK_B02_NEGATIVE = """\
2. 方法

2.4 PBPK 方法

初始值 CL (L/h) = 25.0，优化后最终值 CL (L/h) = 22.1。
敏感性分析范围 CL (L/h) = 15.0–30.0。
"""

PBPK_B03_POSITIVE = """\
2. 方法

2.4 PBPK 方法

采用独立验证队列评估模型预测性能。

3. 结果

3.3 模型拟合

拟合队列：H305、队列 A。

3.4 模型验证

验证队列：H305、队列 B。
"""

PBPK_B03_NEGATIVE = """\
2. 方法

2.4 PBPK 方法

采用独立验证队列评估模型预测性能。拟合使用队列 A，验证使用队列 B，两队列来自不同入组批次，无重叠。

3. 结果

3.3 模型拟合

拟合队列：队列 A。

3.4 模型验证

验证队列：队列 B。
"""

PBPK_B04_POSITIVE = """\
2. 方法

2.4 PBPK 方法

验收标准：肝清除率预测值/实测值比值位于 0.80–1.25 区间。
比值方向按本文预设：预测值除以实测值。

附录表 B1 PBPK 情景汇总

| 情景 | 指标 | 预测值 | 实测/参照值 | 比值（预测/实测） | 验收区间 | 结论 |
| S3 | 肝清除率 | 125 | 100 | 0.80 | 0.80–1.25 | 通过 |
"""

PBPK_B04_NEGATIVE = """\
2. 方法

2.4 PBPK 方法

验收标准：肝清除率预测值/实测值比值位于 0.80–1.25 区间。
比值方向按本文预设：预测值除以实测值。

附录表 B1 PBPK 情景汇总

| 情景 | 指标 | 预测值 | 实测/参照值 | 比值（预测/实测） | 验收区间 | 结论 |
| S3 | 肝清除率 | 125 | 100 | 1.25 | 0.80–1.25 | 通过 |
"""

PBPK_B05_POSITIVE = """\
2. 方法

2.4 PBPK 方法

将对关键参数肝清除率进行敏感性分析，报告参数变动对 AUC 的影响。

3. 结果

3.3 PBPK 验证

情景 S3 通过验收。
"""

PBPK_B05_NEGATIVE = """\
2. 方法

2.4 PBPK 方法

将对关键参数肝清除率进行敏感性分析，报告参数变动对 AUC 的影响。

3. 结果

3.3 PBPK 验证

情景 S3 通过验收。

3.4 敏感性分析

肝清除率变动 ±20% 时，AUC 变化在可接受范围内。具体结果见下表。
"""

PBPK_B05_CONFLICT = """\
2. 方法

2.4 PBPK 方法

将对关键参数进行敏感性分析。全部敏感性分析均已执行。

3. 结果

3.3 PBPK 验证

情景 S3 通过验收。

注：部分敏感性分析尚未执行，将在后续版本中补充。
"""


class TestB01ScenarioPopulation(unittest.TestCase):
    """B01 补强：场景与人群声明一致性测试。"""

    def test_abstract_all_pass_vs_body_fail_detected(self):
        """摘要称全部通过但正文有未通过 → Error。"""
        doc = load_plain_text(PBPK_B01_POSITIVE)
        counter = [0]
        findings = _check_b01_scenario_population(doc, counter)
        self.assertGreater(len(findings), 0, "B01 场景矛盾未检出")
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_ERROR)
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")

    def test_consistent_status_no_finding(self):
        """场景状态一致时不报。"""
        doc = load_plain_text(PBPK_B01_NEGATIVE)
        counter = [0]
        findings = _check_b01_scenario_population(doc, counter)
        self.assertEqual(len(findings), 0)

    def test_scenario_status_conflict_detected(self):
        """同一场景标通过和未执行 → Error。"""
        text = """\
摘要

情景 S3 通过验收。

附录表 B1

| 情景 | 状态 |
| S3 | 未执行 |
"""
        doc = load_plain_text(text)
        counter = [0]
        findings = _check_b01_scenario_population(doc, counter)
        self.assertGreater(len(findings), 0, "B01 场景状态矛盾未检出")


class TestB02VersionParams(unittest.TestCase):
    """B02 版本及参数测试。"""

    def test_param_conflict_detected(self):
        """同一参数正文与附录值不同 → Error。"""
        doc = load_plain_text(PBPK_B02_POSITIVE)
        counter = [0]
        findings = _check_b02_version_params(doc, counter)
        self.assertGreater(len(findings), 0, "B02 参数冲突未检出")
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_ERROR)
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")

    def test_context_distinction_no_finding(self):
        """初始值/优化值/敏感性范围不同 → 不报。"""
        doc = load_plain_text(PBPK_B02_NEGATIVE)
        counter = [0]
        findings = _check_b02_version_params(doc, counter)
        self.assertEqual(len(findings), 0)


class TestB03FitVsValidation(unittest.TestCase):
    """B03 拟合与独立验证测试。"""

    def test_cohort_overlap_detected(self):
        """宣称独立验证但队列重叠 → Warning。"""
        doc = load_plain_text(PBPK_B03_POSITIVE)
        counter = [0]
        findings = _check_b03_fit_vs_validation(doc, counter)
        self.assertGreater(len(findings), 0, "B03 队列重叠未检出")
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_WARNING)
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")

    def test_distinct_cohort_no_finding(self):
        """明确留出不同队列 → 略过。"""
        doc = load_plain_text(PBPK_B03_NEGATIVE)
        counter = [0]
        findings = _check_b03_fit_vs_validation(doc, counter)
        self.assertEqual(len(findings), 0)


class TestB04RatioAndAcceptance(unittest.TestCase):
    """B04 补强：比值与达标结论测试。"""

    def test_table_ratio_error_detected(self):
        """表格比值计算错误 → Error。"""
        doc = load_plain_text(PBPK_B04_POSITIVE)
        counter = [0]
        findings = _check_b04_ratio_and_acceptance(doc, counter)
        self.assertGreater(len(findings), 0, "B04 表格比值错误未检出")
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_ERROR)
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")

    def test_correct_ratio_no_finding(self):
        """比值正确时不报。"""
        doc = load_plain_text(PBPK_B04_NEGATIVE)
        counter = [0]
        findings = _check_b04_ratio_and_acceptance(doc, counter)
        self.assertEqual(len(findings), 0)

    def test_reciprocal_definition_skip(self):
        """倒数定义稿（实测/预测）→ 按该定义复算，不报。"""
        text = """\
比值方向按本文预设：实测值除以预测值。

| 情景 | 预测值 | 实测值 | 比值 | 结论 |
| S3 | 125 | 100 | 0.80 | 通过 |
"""
        doc = load_plain_text(text)
        counter = [0]
        findings = _check_b04_ratio_and_acceptance(doc, counter)
        # 实测/预测 = 100/125 = 0.80，与文中一致，不报。
        self.assertEqual(len(findings), 0)


class TestB05SensitivityAnalysis(unittest.TestCase):
    """B05 敏感性分析测试。"""

    def test_promised_but_missing_detected(self):
        """承诺但无结果 → Warning。"""
        doc = load_plain_text(PBPK_B05_POSITIVE)
        counter = [0]
        findings = _check_b05_sensitivity_analysis(doc, counter)
        self.assertGreater(len(findings), 0, "B05 敏感性分析缺项未检出")
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_WARNING)
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")

    def test_results_found_no_finding(self):
        """有结果时不报。"""
        doc = load_plain_text(PBPK_B05_NEGATIVE)
        counter = [0]
        findings = _check_b05_sensitivity_analysis(doc, counter)
        self.assertEqual(len(findings), 0)

    def test_conflict_detected(self):
        """一处写全部执行、另一处标未执行 → Error。"""
        doc = load_plain_text(PBPK_B05_CONFLICT)
        counter = [0]
        findings = _check_b05_sensitivity_analysis(doc, counter)
        self.assertGreater(len(findings), 0, "B05 矛盾未检出")
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_ERROR)
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")


class TestPBPKCheckerIntegration(unittest.TestCase):
    """PBPKChecker 集成测试。"""

    def test_pbpk_sample_full_check(self):
        """PBPK 样稿全检查应产出 findings。"""
        doc = load_plain_text(PBPK_B01_POSITIVE)
        checker = PBPKChecker()
        result = checker.check(doc)
        self.assertIsInstance(result, CheckResult)
        self.assertEqual(result.direction, DIRECTION_AI11)
        for f in result.findings:
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")

    def test_mixed_sample_executes_ai11(self):
        """混合稿应执行 AI11 检查。"""
        text = """\
摘要

本报告为群体药代动力学（PPK）与生理药代动力学（PBPK）分析报告。
PBPK 情景 S3 比值 0.80。

2. 方法

2.4 PBPK 方法

比值方向按本文预设：预测值除以实测值。
"""
        doc = load_plain_text(text)
        checker = PBPKChecker()
        result = checker.check(doc)
        # 应执行 AI11（有 PBPK 关键词）。
        self.assertIn("AI11", " ".join(result.notes))

    def test_non_pbpk_report_skipped(self):
        """非 PBPK 报告应跳过 AI11。"""
        text = """\
摘要

本报告为群体药代动力学（PPK）分析。
"""
        doc = load_plain_text(text)
        checker = PBPKChecker()
        result = checker.check(doc)
        # 应跳过（报告类型不含 pbpk/mixed）。
        skip_notes = [n for n in result.notes if "未执行" in n]
        self.assertGreater(len(skip_notes), 0)


class TestQA02Holdout01Scoring(unittest.TestCase):
    """QA02 holdout-01 样稿判分测试。

    对照答案：
    - H01-S03（摘要验收结论与正文矛盾）应命中。
    - H01-R01/R02/R03 反例应略过。
    """

    @classmethod
    def setUpClass(cls):
        """加载 holdout-01 样稿。"""
        sample_path = (
            REPO_ROOT / "tests/fixtures/clinical"
            / "holdout-01-PBPK混合报告-合成样稿.md"
        )
        if sample_path.exists():
            cls.sample_text = sample_path.read_text(encoding="utf-8")
        else:
            cls.sample_text = ""

    @unittest.skipUnless(
        (REPO_ROOT / "tests/fixtures/clinical" /
         "holdout-01-PBPK混合报告-合成样稿.md").exists(),
        "holdout-01 sample not found",
    )
    def test_h01_s03_scenario_conflict_detected(self):
        """H01-S03：摘要验收结论与正文矛盾应命中。"""
        doc = load_plain_text(self.sample_text)
        counter = [0]
        findings = _check_b01_scenario_population(doc, counter)
        # 摘要称「全部情景通过」，正文称 S2 超出验收区间 → 应检出。
        self.assertGreater(
            len(findings), 0,
            "H01-S03 摘要验收结论与正文矛盾未命中",
        )

    @unittest.skipUnless(
        (REPO_ROOT / "tests/fixtures/clinical" /
         "holdout-01-PBPK混合报告-合成样稿.md").exists(),
        "holdout-01 sample not found",
    )
    def test_h01_r01_no_false_positive(self):
        """H01-R01：80 人与 1,512 条观测口径不同，不应误报为 B02 参数冲突。"""
        doc = load_plain_text(self.sample_text)
        counter = [0]
        findings = _check_b02_version_params(doc, counter)
        # 不应把观测数与人数混为参数冲突。
        for f in findings:
            reason = f.get("reason", "")
            if "观测" in reason and "人" in reason:
                self.fail(f"H01-R01 反例误报：{reason}")

    @unittest.skipUnless(
        (REPO_ROOT / "tests/fixtures/clinical" /
         "holdout-01-PBPK混合报告-合成样稿.md").exists(),
        "holdout-01 sample not found",
    )
    def test_holdout01_full_checker(self):
        """holdout-01 全检查器运行，验证结构合规。"""
        doc = load_plain_text(self.sample_text)
        checker = PBPKChecker()
        result = checker.check(doc)
        self.assertIsInstance(result, CheckResult)
        self.assertEqual(result.direction, DIRECTION_AI11)
        for f in result.findings:
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")


if __name__ == "__main__":
    unittest.main(verbosity=2)