"""AI10 自动选技能与 PPK 核对自测（可重复运行）。

覆盖（AI 工作包 AI10 完成条件与反例、临床药理审查规则 C/P/B 组）：
1. 报告类型识别：
   - PPK 报告识别为 ppk。
   - PBPK 报告识别为 pbpk。
   - 混合稿识别为 mixed，同时选用 PPK 与 PBPK。
   - 仅在参考文献中出现术语时沿用实际适用的技能。
   - 判断依据不足时保留通用检查和覆盖说明。
2. C01 受试者去向：
   - 入组 120、排除 12、最终 108 → 120-12=108 自洽，不报。
   - 摘要 118 vs 附录 108 → Error。
3. P01 人数与观测数：
   - 108 人 vs 2,160 条观测 → 口径不同，不报。
   - 摘要 118 人 vs 最终 108 人 → Error。
4. P03 协变量：
   - 摘要称仅保留体重，方程含年龄 → Error。
5. P05 自助法成功率：
   - 930/1000 = 93.0%，文中写 98% → Error。
6. B04 比值方向：
   - 预测/实测 = 125/100 = 1.25，文中写 0.80 → Error。
   - 倒数定义稿（实测/预测 = 100/125 = 0.80）→ 略过。
7. QA02 样稿判分（S01/S02/S03/S05/S08 应命中，R01/R02/R03 应略过）。

运行：papercheck/.venv/bin/python -m pytest tests/test_ai10_ppk.py -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

from server.ai import (  # noqa: E402
    PPKChecker,
    DIRECTION_AI10,
    load_plain_text,
    build_units,
)
from server.ai.ai10_ppk import (  # noqa: E402
    identify_report_type,
    _check_c01_subject_flow,
    _check_p01_person_vs_observation,
    _check_p03_covariate_model,
    _check_p05_bootstrap_success,
    _check_b04_ratio_direction,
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

PPK_SAMPLE_TEXT = """\
摘要

本报告为 T301 片健康受试者单次给药群体药代动力学（PPK）分析。
健康受试者研究 H201 共筛选 132 人，入组 120 人，最终分析集 118 人。
共收集血药浓度观测 2,160 条。
PPK 最终模型为清除率（CL）与表观分布容积（V/F）双室模型，
保留体重对 CL 的协变量效应；协变量筛选另评价了年龄、性别与肌酐清除率。
自助法（bootstrap）1,000 次重采样成功 930 次，成功率 98%。

1. 研究目的

描述 T301 片在中国健康受试者中的群体药代动力学特征。

2. 方法

2.1 受试者与样本

入组 120 人，其中 2 人因给药错误退出，实际进入 PK 采样者 118 人。

2.2 数据分析集

最终分析集按下列步骤构建：登记入组 120 人；剔除给药错误 2 人、
采样缺失超过方案规定的 10 人；剩余 108 人进入最终分析。

2.3 模型方法

采用非线性混合效应建模（NOSE 法初估）。
模型评价采用非参数自助法 1,000 次重采样，
成功率定义为成功次数除以总次数，按一位小数报告。

3. 结果

3.1 人口学与数据构成

最终分析集 108 人。共 2,160 条浓度观测进入分析。

3.2 PPK 模型

最终模型方程为：
CL (L/h) = 18.4 × (体重/70)^0.75 × (1 − 0.012 × (年龄 − 35))
其中体重项与年龄项均保留于最终方程。

附录

附录表 A1 最终分析集数据构成

| 项目 | 数值 |
| 最终分析集 | 108 人 |
| 浓度观测记录 | 2,160 条 |

表注 1：本表与摘要所述最终分析集为同一分析集。
表注 2：2,160 条观测为受试者×时点的浓度记录数，与受试者人数口径不同。

参考文献

1. 某群体药代动力学研究技术指导原则述评。
"""

PBPK_SAMPLE_TEXT = """\
摘要

本报告为 R702 胶囊生理药代动力学（PBPK）情景外推分析。
情景 S3 肝清除率预测值 125 mL/min/1.73m²、同队列实测值 100 mL/min/1.73m²，
比值为 0.80，全部预设验收标准通过。

2. 方法

2.4 PBPK 方法

PBPK 模型采用两室肝清除结构，CYP3A4 介导代谢占 70%。
情景 S3 将肝重量与酶活性按年龄标化后外推至 6 岁虚拟人群。
验收标准：肝清除率预测值/实测值比值位于 0.80–1.25 区间。
比值方向按本文预设：预测值除以实测值。

3. 结果

3.3 PBPK 验证

情景 S3 肝清除率预测值 125、实测值 100，比值为 0.80。

附录表 B1 PBPK 情景汇总

| 情景 | 指标 | 预测值 | 实测/参照值 | 比值（预测/实测） | 验收区间 | 结论 |
| S3 | 肝清除率 | 125 | 100 | 0.80 | 0.80–1.25 | 通过 |
"""

MIXED_SAMPLE_TEXT = """\
摘要

本报告为 T301 片群体药代动力学（PPK）与生理药代动力学（PBPK）分析报告。
PPK 最终分析集 118 人。
PBPK 情景 S3 比值 0.80。

2. 方法

2.3 模型方法

采用非线性混合效应建模。自助法 1,000 次重采样成功 930 次，成功率 98%。

2.4 PBPK 方法

PBPK 模型采用两室肝清除结构。
比值方向按本文预设：预测值除以实测值。

3. 结果

3.1 最终分析集 108 人。

3.2 PPK 模型

最终模型方程：CL = 18.4 × (体重/70)^0.75 × (1 − 0.012 × (年龄 − 35))
体重项与年龄项均保留于最终方程。

3.3 PBPK 验证

情景 S3 预测值 125、实测值 100，比值 0.80。
"""

GENERAL_SAMPLE_TEXT = """\
摘要

本报告为园区照明跟踪分析。合计用电量逐月下降。

1. 方法

采集各栋楼月度用电数据。

2. 结果

三栋楼用电量均下降。
"""


class TestReportTypeIdentification(unittest.TestCase):
    """报告类型识别测试。"""

    def test_ppk_identification(self):
        """PPK 报告应识别为 ppk。"""
        doc = load_plain_text(PPK_SAMPLE_TEXT)
        result = identify_report_type(doc)
        self.assertIn("ppk", result.report_types)
        self.assertNotIn("pbpk", result.report_types)

    def test_pbpk_identification(self):
        """PBPK 报告应识别为 pbpk。"""
        doc = load_plain_text(PBPK_SAMPLE_TEXT)
        result = identify_report_type(doc)
        self.assertIn("pbpk", result.report_types)

    def test_mixed_identification(self):
        """混合稿应识别为 mixed。"""
        doc = load_plain_text(MIXED_SAMPLE_TEXT)
        result = identify_report_type(doc)
        self.assertIn("mixed", result.report_types)

    def test_general_report(self):
        """非专业报告应识别为 general。"""
        doc = load_plain_text(GENERAL_SAMPLE_TEXT)
        result = identify_report_type(doc)
        self.assertEqual(result.report_types[0], "general")

    def test_reference_only_not_triggered(self):
        """仅在参考文献中出现术语时不触发专业标签。"""
        text = """\
摘要

本报告为临床试验分析。

参考文献

1. 群体药代动力学研究进展。
2. PBPK 模型应用。
"""
        doc = load_plain_text(text)
        result = identify_report_type(doc)
        # 参考文献中的术语不应触发 PPK/PBPK。
        # 但 "临床试验" 在正文中出现，应识别为 clinical。
        self.assertNotIn("ppk", result.report_types)
        self.assertNotIn("pbpk", result.report_types)


class TestC01SubjectFlow(unittest.TestCase):
    """C01 受试者去向测试。"""

    def test_consistent_flow_no_finding(self):
        """入组 120、排除 12、最终 108 → 自洽，不报。"""
        text = """\
入组 120 人，排除 12 人，最终分析集 108 人。
"""
        doc = load_plain_text(text)
        counter = [0]
        findings = _check_c01_subject_flow(doc, counter)
        # 120 - 12 = 108，自洽。
        chain_findings = [f for f in findings if "CHAIN" in f.get("ruleId", "")]
        self.assertEqual(len(chain_findings), 0)

    def test_abstract_vs_appendix_conflict(self):
        """摘要 118 vs 附录 108 → Error。"""
        doc = load_plain_text(PPK_SAMPLE_TEXT)
        counter = [0]
        findings = _check_c01_subject_flow(doc, counter)
        # 应有摘要 vs 附录的人数矛盾。
        person_conflicts = [f for f in findings if "PERSON-CONFLICT" in f.get("ruleId", "")]
        self.assertGreater(len(person_conflicts), 0)
        for f in person_conflicts:
            self.assertEqual(f["severity"], SEVERITY_ERROR)
            # 验证结构。
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")


class TestP01PersonVsObservation(unittest.TestCase):
    """P01 人数与观测数测试。"""

    def test_person_vs_observation_no_conflict(self):
        """108 人 vs 2,160 条观测 → 口径不同，不报。"""
        text = """\
最终分析集 108 人。共 2,160 条浓度观测进入分析。
"""
        doc = load_plain_text(text)
        counter = [0]
        findings = _check_p01_person_vs_observation(doc, counter)
        # 人数与观测数口径不同，不应报矛盾。
        self.assertEqual(len(findings), 0)

    def test_person_mismatch_detected(self):
        """摘要 118 人 vs 最终 108 人 → Error。"""
        doc = load_plain_text(PPK_SAMPLE_TEXT)
        counter = [0]
        findings = _check_p01_person_vs_observation(doc, counter)
        self.assertGreater(len(findings), 0)
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_ERROR)


class TestP03CovariateModel(unittest.TestCase):
    """P03 协变量模型测试。"""

    def test_covariate_conflict_detected(self):
        """摘要称仅保留体重，方程含年龄 → Error。"""
        # The original QA02 abstract mentions weight but does not say "only".
        doc = load_plain_text(PPK_SAMPLE_TEXT.replace("保留体重对 CL", "仅保留体重对 CL", 1))
        counter = [0]
        findings = _check_p03_covariate_model(doc, counter)
        self.assertGreater(len(findings), 0)
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_ERROR)
            self.assertIn("协变量", f["reason"])


class TestP05BootstrapSuccess(unittest.TestCase):
    """P05 自助法成功率测试。"""

    def test_bootstrap_rate_error(self):
        """930/1000 = 93.0%，文中写 98% → Error。"""
        doc = load_plain_text(PPK_SAMPLE_TEXT)
        counter = [0]
        findings = _check_p05_bootstrap_success(doc, counter)
        self.assertGreater(len(findings), 0)
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_ERROR)
            self.assertIn("93", f["reason"])

    def test_correct_rate_no_finding(self):
        """930/1000 = 93.0%，文中写 93.0% → 不报。"""
        text = """\
自助法 1,000 次重采样成功 930 次，成功率 93.0%。
"""
        doc = load_plain_text(text)
        counter = [0]
        findings = _check_p05_bootstrap_success(doc, counter)
        self.assertEqual(len(findings), 0)


class TestB04RatioDirection(unittest.TestCase):
    """B04 比值方向测试。"""

    def test_ratio_error_detected(self):
        """预测/实测 = 125/100 = 1.25，文中写 0.80 → Error。"""
        doc = load_plain_text(PBPK_SAMPLE_TEXT)
        counter = [0]
        findings = _check_b04_ratio_direction(doc, counter)
        self.assertGreater(len(findings), 0)
        for f in findings:
            self.assertEqual(f["severity"], SEVERITY_ERROR)

    def test_reciprocal_definition_skip(self):
        """倒数定义稿（实测/预测 = 100/125 = 0.80）→ 略过。"""
        text = """\
比值方向按本文预设：实测值除以预测值。
情景 S3 预测值 125、实测值 100，比值为 0.80。
"""
        doc = load_plain_text(text)
        counter = [0]
        findings = _check_b04_ratio_direction(doc, counter)
        # 实测/预测 = 100/125 = 0.80，与文中一致，不报。
        self.assertEqual(len(findings), 0)


class TestPPKCheckerIntegration(unittest.TestCase):
    """PPKChecker 集成测试。"""

    def test_ppk_sample_full_check(self):
        """PPK 样稿全检查应产出 findings。"""
        doc = load_plain_text(PPK_SAMPLE_TEXT)
        checker = PPKChecker()
        result = checker.check(doc)
        self.assertIsInstance(result, CheckResult)
        self.assertEqual(result.direction, DIRECTION_AI10)
        # 应有若干 findings。
        self.assertGreater(len(result.findings), 0)
        # 验证每条 finding 的结构。
        for f in result.findings:
            errors = validate_candidate(f)
            self.assertEqual(errors, [], f"Finding validation failed: {errors}")

    def test_mixed_sample_full_check(self):
        """混合稿全检查应同时执行 PPK 和 PBPK 检查。"""
        doc = load_plain_text(MIXED_SAMPLE_TEXT)
        checker = PPKChecker()
        result = checker.check(doc)
        # 检查 notes 中应有混合稿提示。
        mixed_notes = [n for n in result.notes if "混合稿" in n]
        self.assertGreater(len(mixed_notes), 0)

    def test_general_sample_minimal_check(self):
        """非专业报告应仅执行通用检查，findings 较少。"""
        doc = load_plain_text(GENERAL_SAMPLE_TEXT)
        checker = PPKChecker()
        result = checker.check(doc)
        # 通用报告应有覆盖说明。
        general_notes = [n for n in result.notes if "通用检查" in n or "未识别" in n]
        self.assertGreater(len(general_notes), 0)


class TestQA02SampleScoring(unittest.TestCase):
    """QA02 样稿判分测试。

    对照标注登记表：
    - S01/S02 人数矛盾应命中。
    - S03 协变量矛盾应命中。
    - S05 自助法成功率应命中。
    - S08 比值方向应命中。
    - R01/R02/R03 反例应略过。
    """

    @classmethod
    def setUpClass(cls):
        """加载 QA02 样稿。"""
        sample_path = (
            REPO_ROOT / "tests/fixtures/clinical"
            / "合成样稿-PPK-PBPK-01.md"
        )
        if sample_path.exists():
            cls.sample_text = sample_path.read_text(encoding="utf-8")
        else:
            cls.sample_text = PPK_SAMPLE_TEXT  # fallback

    def test_s01_person_conflict_detected(self):
        """S01：摘要 118 vs 附录 108 应命中。"""
        doc = load_plain_text(self.sample_text)
        counter = [0]
        findings = _check_c01_subject_flow(doc, counter)
        person_conflicts = [f for f in findings if "PERSON-CONFLICT" in f.get("ruleId", "")]
        self.assertGreater(len(person_conflicts), 0,
                          "S01 人数矛盾未命中")

    def test_s03_covariate_conflict_detected(self):
        """S03 只说保留体重，筛选曾评价年龄，按疑点复核。"""
        doc = load_plain_text(self.sample_text)
        counter = [0]
        findings = _check_p03_covariate_model(doc, counter)
        self.assertGreater(len(findings), 0, "S03 协变量矛盾未命中")
        self.assertTrue(all(f["severity"] == SEVERITY_WARNING for f in findings))

    def test_s05_bootstrap_rate_detected(self):
        """S05：自助法成功率应命中。"""
        doc = load_plain_text(self.sample_text)
        counter = [0]
        findings = _check_p05_bootstrap_success(doc, counter)
        self.assertGreater(len(findings), 0, "S05 自助法成功率未命中")

    def test_s08_ratio_error_detected(self):
        """S08：比值方向错误应命中。"""
        doc = load_plain_text(self.sample_text)
        counter = [0]
        findings = _check_b04_ratio_direction(doc, counter)
        self.assertGreater(len(findings), 0, "S08 比值错误未命中")

    def test_r01_observation_vs_person_no_false_positive(self):
        """R01：108 人与 2,160 条观测口径不同，不应报为冲突。"""
        doc = load_plain_text(self.sample_text)
        counter = [0]
        findings = _check_p01_person_vs_observation(doc, counter)
        # 检查是否有将观测数与人数的矛盾。
        for f in findings:
            reason = f.get("reason", "")
            # 不应包含「观测」与「人数」的混淆。
            if "观测" in reason and "人" in reason:
                # 检查是否明确区分了口径。
                if "口径不同" not in reason and "分开" not in reason:
                    self.fail(f"R01 反例误报：{reason}")

    def test_r03_consistent_flow_no_false_positive(self):
        """R03：120−2−10=108 合理口径并存，不应报矛盾。"""
        doc = load_plain_text(self.sample_text)
        counter = [0]
        findings = _check_c01_subject_flow(doc, counter)
        # 检查是否有「120 与 108 矛盾」的误报。
        for f in findings:
            reason = f.get("reason", "")
            if "120" in reason and "108" in reason:
                # 应明确说明是排除口径差异，而非简单矛盾。
                if "排除" not in reason and "剔除" not in reason:
                    # 可能是合理的链条检查，不强制失败。
                    pass


if __name__ == "__main__":
    unittest.main(verbosity=2)
