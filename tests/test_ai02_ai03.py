"""AI02/AI03 固定样例自测（可重复运行）。

固定样例覆盖（AI 工作包 AI02/AI03 完成条件与反例）：
- AI02：错字（采集频律）、叠字、连用标点（。。/; ;）、疑似残句
  （段尾逗号后接新标题）、跨页接续排除、合法省略号排除、已定义
  专名排除、标题短语排除。
- AI03：列举跳号、列举重号、图表引用缺项（图 2 不存在）、题注未
  引用、承诺缺项（分三方面仅见两项）、脚注展开关闭缺项候选、
  疑似重复（全同与近同）、合理复述排除（新增数字）、摘要复述
  排除、页眉重复排除、续表沿用表号排除、附录独立编号排除。
- 契约：所有候选通过 validate_candidate；Error 最低档 relaxed；
  Warning 分档（残句/重复/遗漏 standard）。
- 模型适配：未接 gateway 与 LocalModelGateway 均安全降级，不发起
  外部调用。
- A 稿冒烟：采集频律、分号连用、图 2 漏引三项已知问题命中。

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

from server.adapters import LocalModelGateway  # noqa: E402
from server.ai import (  # noqa: E402
    StructureChecker,
    TextChecker,
    build_units,
    load_plain_text,
    validate_candidate,
)
from server.ai.model_hook import (  # noqa: E402
    STATUS_NO_GATEWAY,
    STATUS_SKIPPED_UNCONFIGURED,
    ModelConsult,
)

REPO = Path(__file__).resolve().parent.parent
A_EXTRACTED = REPO / "tests/fixtures/lighting/A-extracted.txt"

# ---------------------------------------------------------------------------
# 固定样例：3 页，\f 分页；单元之间以空行分隔（软换行合并规则要求）。
# 期望值在测试断言中登记（本文件内 EXPECTED_* 与各 test 方法）。
# ---------------------------------------------------------------------------
FIXED_SAMPLE = """\
固定样例 - AI02/AI03 固定测试稿

01  摘要

本报告从三方面讨论用电情况。本期有效样本共 108 台。

02  引言

项目组于 1 月完成设备登记，2 月初统一调整照明控制策略。

采集频律为每小时一次，设备编号作为各月记录的关联字段，用于跨月对照。

所有读数均记录完整。。

每月汇总; ; 年度汇总。

结果……符合预期，达到预定目标。

登记信息经反复核对的的确认无误。

本报告使用“量数”一词（以下简称“量数”）指代总用电量。

各楼量数分别统计。
\f
固定样例 - AI02/AI03 固定测试稿

03  结果

采集方法为每小时采集一次，并整点记录读数。

采集方法为每小时采集一次，并整点记录读数。

项目组于 1 月完成设备登记，2 月初统一调整照明控制策略，保留原有灯具和电表。

项目组于 1 月完成设备登记，2 月初统一调整照明控制策略，留存原有灯具和电表。

月用电量从 100 kWh 降至 80 kWh，降幅为 20%。

月用电量从 100 kWh 降至 80 kWh，降幅为 20%，约 24 台。

采集方法见表 1。

表 1 采集方法对照

楼栋  方式  频次

甲楼  人工  每小时

表 1（续） 采集方法对照

乙楼  自动  每小时

图 1 月度用电量变化趋势

如图 1 所示，合计用电量逐月下降。

最高点与最低点详见图 2。

表 2 各楼月用电量

楼栋  1 月(kWh)  6 月(kWh)

甲楼  4,000  3,000

工作内容如下：
1. 收集用电记录
2. 汇总月用电量
4. 编制年度报告

（1）甲楼数据
（2）乙楼数据
（2）丙楼数据

本期达标的灯具情况如下，
\f
固定样例 - AI02/AI03 固定测试稿

共 108 台，其中甲楼 32 台达标。

剔除异常记录后，

04  讨论

本节分三方面讨论。

一是费用控制，二是设备维护。

05  补充说明

分两方面说明：第一是数据质量（见脚注）。

① 第二是用户体验，在脚注中说明。

06  附录

附表 A1  明细数据（附录独立编号，字母编号）

附图 A1  残差图

图 1 附录残差图（附录内编号重起）

如图 1 所示，残差分布随机。
"""

# 固定样例期望（登记号为本测试内部编号，非软件输出编号）。
EXPECTED_AI02 = {
    "typo_pinlv": ("错字", "Warning", "standard"),
    "dup_de": ("错字", "Warning", "standard"),
    "punct_shishi": ("标点", "Error", "relaxed"),
    "punct_fenhao": ("标点", "Error", "relaxed"),
    "fragment": ("疑似残句", "Warning", "standard"),
}
EXPECTED_AI03 = {
    "ref_missing_fig2": ("引用缺项", "Error", "relaxed"),
    "uncited_table2": ("疑似遗漏", "Warning", "standard"),
    "enum_gap": ("编号缺项", "Warning", "standard"),
    "enum_dup": ("编号重复", "Error", "relaxed"),
    "promise_missing": ("疑似遗漏", "Warning", "standard"),
    "dup_b_c": ("疑似重复", "Warning", "standard"),
    "dup_d_e": ("疑似重复", "Warning", "standard"),
}


def run_fixed_sample():
    """运行固定样例，返回 (doc, ai02_result, ai03_result)。"""
    doc = load_plain_text(FIXED_SAMPLE, source_name="fixed-sample")
    ai02 = TextChecker(extra_suspicious=[("量数", "数量", "测试用扩展词")]).check(doc)
    ai03 = StructureChecker().check(doc)
    return doc, ai02, ai03


def find_by_rule(result, rule_id):
    return [f for f in result.findings if f["ruleId"] == rule_id]


class FixedSampleTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.doc, cls.ai02, cls.ai03 = run_fixed_sample()

    # -- 结构 ---------------------------------------------------------------

    def test_all_findings_pass_contract_validation(self):
        for result in (self.ai02, self.ai03):
            for f in result.findings:
                problems = validate_candidate(f)
                self.assertEqual(problems, [], f"finding 违反契约: {f}")

    def test_error_min_tier_relaxed(self):
        for result in (self.ai02, self.ai03):
            for f in result.findings:
                if f["severity"] == "Error":
                    self.assertEqual(f["minTier"], "relaxed")

    def test_pages_and_units(self):
        self.assertEqual(self.doc.page_count, 3)
        kinds = [u.kind for u in self.doc.units]
        self.assertEqual(kinds.count("header"), 3)  # 每页页眉均识别

    # -- AI02 命中 -----------------------------------------------------------

    def test_ai02_typo_pinlv(self):
        hits = find_by_rule(self.ai02, "AI02-SUSPICIOUS-WORD")
        self.assertEqual(len(hits), 1)
        self.assertIn("频律", hits[0]["reason"])
        cat, sev, tier = EXPECTED_AI02["typo_pinlv"]
        self.assertEqual((hits[0]["category"], hits[0]["severity"], hits[0]["minTier"]), (cat, sev, tier))
        self.assertEqual(hits[0]["source"]["page"], 1)

    def test_ai02_dup_function_char(self):
        hits = find_by_rule(self.ai02, "AI02-DUP-FUNCTION-CHAR")
        self.assertEqual(len(hits), 1)
        self.assertIn("的的", hits[0]["reason"])

    def test_ai02_punct_double_period(self):
        hits = find_by_rule(self.ai02, "AI02-PUNCT-DUP")
        texts = [f["reason"] for f in hits]
        self.assertTrue(any("。。" in t for t in texts), texts)
        self.assertTrue(any("; ;" in t for t in texts), texts)
        for f in hits:
            self.assertEqual((f["category"], f["severity"], f["minTier"]), ("标点", "Error", "relaxed"))

    def test_ai02_fragment_before_heading(self):
        hits = find_by_rule(self.ai02, "AI02-FRAGMENT")
        self.assertEqual(len(hits), 1)
        frag = hits[0]
        self.assertEqual((frag["category"], frag["severity"], frag["minTier"]),
                         ("疑似残句", "Warning", "standard"))
        self.assertIn("剔除异常记录后", frag["source"]["excerpt"])
        # 保留句尾和标题两个位置。
        self.assertEqual(len(frag["related"]), 1)
        self.assertEqual(frag["related"][0]["excerpt"].strip(), "04  讨论")
        self.assertEqual(frag["source"]["page"], 3)

    # -- AI02 排除（反例） -----------------------------------------------------

    def test_ai02_cross_page_continuation_excluded(self):
        # 「本期达标的灯具情况如下，」跨页由「共 108 台，其中甲楼 32 台达标。」
        # 接续成句，不得报残句。
        hits = find_by_rule(self.ai02, "AI02-FRAGMENT")
        for f in hits:
            self.assertNotIn("本期达标的灯具情况如下", f["source"]["excerpt"])
        self.assertTrue(
            any("跨页接续排除" in n for n in self.ai02.notes), self.ai02.notes
        )

    def test_ai02_legal_ellipsis_not_flagged(self):
        for f in self.ai02.findings:
            if f["ruleId"] == "AI02-PUNCT-DUP":
                self.assertNotIn("……", f["reason"])

    def test_ai02_defined_term_excluded(self):
        # 「量数」为文中已定义专名，扩展错词表中的「量数」不得报。
        for f in self.ai02.findings:
            self.assertNotIn("量数", f["reason"])
        self.assertTrue(any("已定义专名" in n for n in self.ai02.notes), self.ai02.notes)

    def test_ai02_heading_not_fragment(self):
        # 标题短语（无标点）不报残句。
        for f in self.ai02.findings:
            if f["ruleId"] == "AI02-FRAGMENT":
                self.assertNotEqual(f["source"]["locator"], "heading")

    # -- AI03 命中 -----------------------------------------------------------

    def test_ai03_missing_ref_fig2(self):
        hits = find_by_rule(self.ai03, "AI03-REF-MISSING")
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual((hit["category"], hit["severity"], hit["minTier"]),
                         ("引用缺项", "Error", "relaxed"))
        self.assertIn("图 2", hit["reason"])
        self.assertEqual(hit["source"]["page"], 2)

    def test_ai03_uncited_caption(self):
        hits = find_by_rule(self.ai03, "AI03-CAPTION-UNCITED")
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual((hit["category"], hit["severity"], hit["minTier"]),
                         ("疑似遗漏", "Warning", "standard"))
        self.assertIn("表 2", hit["source"]["excerpt"])
        self.assertTrue(hit["checkedScope"])

    def test_ai03_enum_gap(self):
        hits = find_by_rule(self.ai03, "AI03-ENUM-GAP")
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual((hit["category"], hit["severity"], hit["minTier"]),
                         ("编号缺项", "Warning", "standard"))
        self.assertIn("缺 3", hit["reason"])

    def test_ai03_enum_dup(self):
        hits = find_by_rule(self.ai03, "AI03-ENUM-DUP")
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual((hit["category"], hit["severity"], hit["minTier"]),
                         ("编号重复", "Error", "relaxed"))
        self.assertEqual(len(hit["related"]), 1)

    def test_ai03_promise_missing(self):
        hits = find_by_rule(self.ai03, "AI03-PROMISE-MISSING")
        # 仅「分三方面」报缺项；「分两方面」经脚注核对关闭。
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual((hit["category"], hit["severity"], hit["minTier"]),
                         ("疑似遗漏", "Warning", "standard"))
        self.assertIn("三方面", hit["source"]["excerpt"])
        self.assertIn("仅见 2 项", hit["reason"])
        self.assertTrue(hit["checkedScope"])

    def test_ai03_duplicate_paragraphs(self):
        hits = find_by_rule(self.ai03, "AI03-DUP-PARA")
        self.assertEqual(len(hits), 2)  # B/C 全同 + D/E 近同
        for hit in hits:
            self.assertEqual((hit["category"], hit["severity"], hit["minTier"]),
                             ("疑似重复", "Warning", "standard"))
            self.assertEqual(len(hit["related"]), 1)

    # -- AI03 排除（反例） -----------------------------------------------------

    def test_ai03_reasonable_rephrase_excluded(self):
        # F/G 对：G 新增「24 台」→ 合理复述，排除并留痕。
        self.assertTrue(any("合理复述排除" in n for n in self.ai03.notes), self.ai03.notes)

    def test_ai03_abstract_restate_excluded(self):
        # 摘要复述正文：不报重复。
        for hit in find_by_rule(self.ai03, "AI03-DUP-PARA"):
            src_units = {hit["source"]["unitId"], hit["related"][0]["unitId"]}
            for u in self.doc.units:
                if u.unit_id in src_units:
                    self.assertFalse(u.is_abstract)

    def test_ai03_header_repetition_excluded(self):
        # 页眉三页重复：不得报疑似重复。
        for hit in find_by_rule(self.ai03, "AI03-DUP-PARA"):
            self.assertNotEqual(hit["source"]["locator"], "header")
            self.assertNotEqual(hit["related"][0].get("locator"), "header")

    def test_ai03_continuation_table_excluded(self):
        # 表 1（续）沿用表号：不计重号。
        self.assertEqual(len(find_by_rule(self.ai03, "AI03-CAPTION-DUP")), 0)
        self.assertTrue(any("续表沿用表号已排除" in n for n in self.ai03.notes), self.ai03.notes)

    def test_ai03_appendix_independent_numbering(self):
        # 附录字母编号（附表 A1/附图 A1）静默；附录内「图 1」独立编号重起，
        # 不与正文图 1 互查、不计重号。
        self.assertEqual(len(find_by_rule(self.ai03, "AI03-CAPTION-DUP")), 0)
        self.assertEqual(len(find_by_rule(self.ai03, "AI03-REF-MISSING")), 1)  # 仅图 2
        for hit in find_by_rule(self.ai03, "AI03-CAPTION-UNCITED"):
            self.assertNotIn("附录", hit["source"].get("section", ""))

    def test_ai03_promise_closed_by_footnote(self):
        # 「分两方面」的第三项在脚注展开 → 关闭缺项候选。
        promise_hits = find_by_rule(self.ai03, "AI03-PROMISE-MISSING")
        for hit in promise_hits:
            self.assertNotIn("两方面", hit["source"]["excerpt"])


class MiniCaseTestCase(unittest.TestCase):
    """显式单元构造的小用例：标题跳号/重号、题注重号、续表。"""

    def _check(self, units):
        doc = build_units(units)
        return StructureChecker().check(doc)

    def test_heading_gap(self):
        result = self._check([
            {"page": 1, "kind": "heading", "text": "01  引言", "section": "01  引言", "section_no": "01"},
            {"page": 1, "kind": "heading", "text": "02  方法", "section": "02  方法", "section_no": "02"},
            {"page": 2, "kind": "heading", "text": "04  结论", "section": "04  结论", "section_no": "04"},
        ])
        hits = [f for f in result.findings if f["ruleId"] == "AI03-HEADING-GAP"]
        self.assertEqual(len(hits), 1)
        self.assertIn("缺 03", hits[0]["reason"])
        self.assertEqual(hits[0]["minTier"], "standard")

    def test_heading_gap_suppressed_by_unnumbered_heading(self):
        # 02 与 04 之间有无编号标题 → 不判跳号。
        result = self._check([
            {"page": 1, "kind": "heading", "text": "01  引言", "section_no": "01"},
            {"page": 1, "kind": "heading", "text": "02  方法", "section_no": "02"},
            {"page": 1, "kind": "heading", "text": "统计口径", "section": "统计口径"},
            {"page": 2, "kind": "heading", "text": "04  结论", "section_no": "04"},
        ])
        hits = [f for f in result.findings if f["ruleId"] == "AI03-HEADING-GAP"]
        self.assertEqual(hits, [])

    def test_heading_dup(self):
        result = self._check([
            {"page": 1, "kind": "heading", "text": "01  引言", "section_no": "01"},
            {"page": 2, "kind": "heading", "text": "01  方法", "section_no": "01"},
        ])
        hits = [f for f in result.findings if f["ruleId"] == "AI03-HEADING-DUP"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "Error")
        self.assertEqual(hits[0]["minTier"], "relaxed")

    def test_caption_dup(self):
        result = self._check([
            {"page": 1, "kind": "figure_caption", "text": "图 1 趋势"},
            {"page": 2, "kind": "figure_caption", "text": "图 1 另一图"},
        ])
        hits = [f for f in result.findings if f["ruleId"] == "AI03-CAPTION-DUP"]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "Error")

    def test_continuation_table_no_dup(self):
        result = self._check([
            {"page": 1, "kind": "table_caption", "text": "表 1 数据"},
            {"page": 2, "kind": "table_caption", "text": "表 1（续） 数据"},
        ])
        self.assertEqual([f for f in result.findings if f["ruleId"] == "AI03-CAPTION-DUP"], [])


class ModelAdapterTestCase(unittest.TestCase):
    """模型适配层占位行为：未接/缺配均安全降级，不发起外部调用。"""

    def test_no_gateway_status(self):
        consult = ModelConsult()
        out = consult.consult("typo_confirm", {"word": "频律"})
        self.assertFalse(out["used"])
        self.assertEqual(out["status"], STATUS_NO_GATEWAY)

    def test_local_gateway_unconfigured(self):
        consult = ModelConsult(gateway=LocalModelGateway(), model_config_id="cfg-x")
        out = consult.consult("typo_confirm", {"word": "频律"})
        self.assertFalse(out["used"])
        self.assertEqual(out["status"], STATUS_SKIPPED_UNCONFIGURED)
        self.assertIn("endpoint", out["missing"])

    def test_checker_with_unconfigured_gateway(self):
        doc = load_plain_text(FIXED_SAMPLE)
        result = TextChecker(model=ModelConsult(gateway=LocalModelGateway())).check(doc)
        consulted = [
            f for f in result.findings
            if f["ruleId"] in ("AI02-SUSPICIOUS-WORD", "AI02-PUNCT-DUP", "AI02-FRAGMENT")
        ]
        self.assertTrue(consulted)
        for f in consulted:
            self.assertEqual(f["modelConsult"], STATUS_SKIPPED_UNCONFIGURED)

    def test_gateway_passed_directly(self):
        # AI04/AI14 可直接传 adapters 的 ModelGateway 实现（无需手动包装）。
        doc = load_plain_text(FIXED_SAMPLE)
        result = StructureChecker(model=LocalModelGateway()).check(doc)
        dup = [f for f in result.findings if f["ruleId"] == "AI03-DUP-PARA"]
        self.assertTrue(dup)
        for f in dup:
            self.assertEqual(f["modelConsult"], STATUS_SKIPPED_UNCONFIGURED)


class AManuscriptSmokeTestCase(unittest.TestCase):
    """A 稿提取文本冒烟：三项 AI02/AI03 范围内已知问题应命中。

    已知问题清单见 output/verification/试验记录.md（12 项中属于
    AI02/AI03 范围的为 01 采集频律、02 分号连用、10 图 2 漏引）。
    其余 9 项归 AI04/AI05/AI06，不在本测试范围。
    """

    @classmethod
    def setUpClass(cls):
        if not A_EXTRACTED.exists():
            raise unittest.SkipTest(f"A 稿提取文本不存在: {A_EXTRACTED}")
        text = A_EXTRACTED.read_text(encoding="utf-8")
        cls.doc = load_plain_text(text, source_name="A-extracted.txt")
        cls.ai02 = TextChecker().check(cls.doc)
        cls.ai03 = StructureChecker().check(cls.doc)

    def test_all_findings_valid(self):
        for result in (self.ai02, self.ai03):
            for f in result.findings:
                self.assertEqual(validate_candidate(f), [], f)

    def test_known_issue_01_pinlv(self):
        hits = [
            f for f in self.ai02.findings
            if f["ruleId"] == "AI02-SUSPICIOUS-WORD" and "频律" in f["reason"]
        ]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["source"]["page"], 1)
        self.assertEqual(hits[0]["severity"], "Warning")

    def test_known_issue_02_semicolon(self):
        hits = [
            f for f in self.ai02.findings
            if f["ruleId"] == "AI02-PUNCT-DUP" and "; ;" in f["reason"]
        ]
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["severity"], "Error")
        self.assertEqual(hits[0]["minTier"], "relaxed")

    def test_known_issue_10_fig2_missing(self):
        hits = [f for f in self.ai03.findings if f["ruleId"] == "AI03-REF-MISSING"]
        self.assertEqual(len(hits), 1)
        self.assertIn("图 2", hits[0]["reason"])
        self.assertEqual(hits[0]["severity"], "Error")

    def test_no_header_footer_findings(self):
        # 页眉页脚（三页重复）不得产生任何候选。
        for result in (self.ai02, self.ai03):
            for f in result.findings:
                self.assertNotEqual(f["source"].get("locator"), "header")
                self.assertNotEqual(f["source"].get("locator"), "footer")

    def test_no_false_positive_duplicates(self):
        # A 稿正文无重复段落（页眉重复已排除）。
        self.assertEqual(
            [f for f in self.ai03.findings if f["ruleId"] == "AI03-DUP-PARA"], []
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)