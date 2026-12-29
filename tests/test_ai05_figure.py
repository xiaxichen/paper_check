"""AI05 图形、题注及趋势核查自测（可重复运行）。

固定样例覆盖（AI 工作包 AI05 完成条件与反例）：
- 图题-正文对象冲突：图题写"月用水量"、正文写"用电量" → Error
- 趋势冲突：正文"逐月下降"，表格 3 月→4 月回升 → Error，reason 指明回升线段
- 总体下降允许中途回升：首尾下降、中途回升 → 不报
- 逐月上升 + 中途回落 → Error
- 图号缺号：图 1 跳至图 3 → Warning
- 受限：仅有图题可读、无表格佐证 → notes 受限记录，不生成 finding
- 多系列无合计行：口径归属不明 → notes 交 AI06/AI07，不产出趋势冲突
- 一致不报：图题、正文、表格数据一致 → 零发现
- 契约：所有候选通过 validate_candidate；Error 最低档 relaxed；无 id
- A 稿冒烟：图题用水量 vs 正文用电量命中（试验记录 08）

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

from server.ai import (  # noqa: E402
    DIRECTION_AI05,
    FigureChecker,
    build_units,
    load_plain_text,
    review_plain_text,
    validate_candidate,
)
from server.ai.ai05_figure import (  # noqa: E402
    FigureDataPoint,
    _analyze_trend_from_points,
    _extract_table_series,
)
from server.ai.findings import CATEGORIES  # noqa: E402
from server.ai.model_hook import (  # noqa: E402
    STATUS_NO_GATEWAY,
    STATUS_SKIPPED_UNCONFIGURED,
    ModelConsult,
)
from server.adapters import LocalModelGateway  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
A_EXTRACTED = REPO / "tests/fixtures/lighting/A-extracted.txt"

# ---------------------------------------------------------------------------
# 固定样例
# 表格行之间用空行分隔（与 A 稿格式一致，确保每行被解析为独立 table_row）
# ---------------------------------------------------------------------------

# 样例 1：图题对象与正文对象冲突（试验记录 08 的文字层证据）
FIXED_SAMPLE_CAPTION_OBJECT = """\
AI05 固定样例 - 图题对象冲突
\f
01  月度记录

 图 1 三栋楼合计月用水量变化

如图 1 所示, 园区合计用电量从 1 月到 6 月逐月下降。
"""

# 样例 2：趋势冲突（正文"逐月下降"，表格 3 月→4 月回升）
FIXED_SAMPLE_TREND_CONFLICT = """\
AI05 固定样例 - 趋势冲突
\f
01  月度记录

 图 1 三栋楼合计月用电量变化

如图 1 所示, 园区合计用电量逐月下降。
\f
表1    月度用电量明细

 月份    月用电量(kWh)

 1 月    10,800

 2 月    10,500

 3 月    9,600

 4 月    10,200

 5 月    9,800

 6 月    9,000
"""

# 样例 3：总体下降允许中途回升（临床药理审查规则反例）
FIXED_SAMPLE_OVERALL_DOWN = """\
AI05 固定样例 - 总体下降允许回升
\f
01  月度记录

 图 1 三栋楼合计月用电量变化

如图 1 所示, 园区合计用电量总体下降。
\f
表1    月度用电量明细

 月份    月用电量(kWh)

 1 月    10,800

 2 月    10,500

 3 月    9,600

 4 月    10,200

 5 月    9,800

 6 月    9,000
"""

# 样例 4：逐月上升 + 中途回落 → 冲突
FIXED_SAMPLE_TREND_UP_CONFLICT = """\
AI05 固定样例 - 逐月上升中途回落
\f
01  月度记录

 图 1 三栋楼合计月用电量变化

如图 1 所示, 园区合计用电量逐月上升。
\f
表1    月度用电量明细

 月份    月用电量(kWh)

 1 月    8,000

 2 月    8,500

 3 月    8,200

 4 月    8,800

 5 月    9,200
"""

# 样例 5：图号缺号
FIXED_SAMPLE_FIG_GAP = """\
AI05 固定样例 - 图号缺号
\f
01  月度记录

 图 1 三栋楼合计月用电量变化

 图 3 各楼达标情况对比

如图 1 所示, 园区合计用电量逐月下降。
"""

# 样例 6：受限（仅图题可读，无表格佐证）
FIXED_SAMPLE_RESTRICTED = """\
AI05 固定样例 - 图形受限
\f
01  月度记录

 图 1 三栋楼合计月用电量变化

如图 1 所示, 园区合计用电量逐月下降。
"""

# 样例 7：多系列无合计行（口径归属不明）
FIXED_SAMPLE_MULTI_SERIES = """\
AI05 固定样例 - 多系列无合计
\f
01  月度记录

 图 1 各楼月用电量变化

如图 1 所示, 各楼月用电量逐月下降。
\f
表1    各楼月用电量

 楼栋    1 月(kWh)    6 月(kWh)

 甲楼    4,000        3,000

 丙楼    3,000        3,200
"""

# 样例 8：一致不报
FIXED_SAMPLE_CONSISTENT = """\
AI05 固定样例 - 一致不报
\f
01  月度记录

 图 1 三栋楼合计月用电量变化

如图 1 所示, 园区合计用电量逐月下降。
\f
表1    月度用电量明细

 月份    月用电量(kWh)

 1 月    10,800

 2 月    10,500

 3 月    9,600

 4 月    9,200

 5 月    9,100

 6 月    9,000
"""


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

def find_by_rule(result, rule_id):
    return [f for f in result.findings if f["ruleId"] == rule_id]


def run_checker(text: str, **kwargs):
    doc = load_plain_text(text, source_name="ai05-test")
    checker = FigureChecker(**kwargs)
    return checker.check(doc)


# ---------------------------------------------------------------------------
# 工具函数测试
# ---------------------------------------------------------------------------

class UtilityTestCase(unittest.TestCase):
    def test_extract_table_series_row_mode(self):
        """行序表格（首列为月份标签）提取为单系列走势点。"""
        tdata = [
            ["月份", "月用电量(kWh)"],
            ["1 月", "10,800"],
            ["2 月", "10,500"],
            ["3 月", "9,600"],
        ]
        pts = _extract_table_series(tdata)
        self.assertEqual(len(pts), 3)
        self.assertEqual([p.month for p in pts], [1, 2, 3])
        self.assertEqual(pts[0].value, 10800.0)

    def test_extract_table_series_col_mode(self):
        """列式表格（表头为月份列）按行标签分系列提取。"""
        tdata = [
            ["楼栋", "1 月(kWh)", "6 月(kWh)"],
            ["甲楼", "4,000", "3,000"],
            ["丙楼", "3,000", "3,200"],
        ]
        pts = _extract_table_series(tdata)
        self.assertEqual(len(pts), 4)
        series = {p.series for p in pts}
        self.assertEqual(series, {"甲楼", "丙楼"})

    def test_extract_table_series_no_month(self):
        """无月份维度的表格返回空。"""
        tdata = [
            ["楼栋", "有效样本(台)"],
            ["甲楼", "40"],
        ]
        self.assertEqual(_extract_table_series(tdata), [])

    def test_analyze_trend_counts(self):
        """走势分析：首尾方向、回升/回落计数与单调判定。"""
        pts = [FigureDataPoint(month=m, value=v, series="合计") for m, v in
               [(1, 10800), (2, 10500), (3, 9600), (4, 10200), (5, 9800)]]
        a = _analyze_trend_from_points(pts)
        self.assertEqual(a["direction"], "下降")
        self.assertEqual(a["first"], 10800.0)
        self.assertEqual(a["last"], 9800.0)
        self.assertEqual(a["upward_reversals"], 1)
        self.assertEqual(a["downward_reversals"], 3)
        self.assertIsNone(a["monotonic_dir"])

        pts_mono = [FigureDataPoint(month=m, value=v, series="合计") for m, v in
                    [(1, 100), (2, 90), (3, 80)]]
        a2 = _analyze_trend_from_points(pts_mono)
        self.assertEqual(a2["monotonic_dir"], "单调下降")
        self.assertEqual(a2["upward_reversals"], 0)

    def test_analyze_trend_insufficient(self):
        a = _analyze_trend_from_points([FigureDataPoint(month=1, value=1.0)])
        self.assertIn("error", a)


# ---------------------------------------------------------------------------
# 图题-正文对象冲突
# ---------------------------------------------------------------------------

class CaptionObjectTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_CAPTION_OBJECT)

    def test_caption_object_conflict_detected(self):
        """图题写用水量、正文写用电量 → Error（工作包完成条件）。"""
        hits = find_by_rule(self.result, "AI05-CAPTION-OBJECT")
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["severity"], "Error")
        self.assertEqual(hit["minTier"], "relaxed")
        self.assertEqual(hit["direction"], DIRECTION_AI05)
        self.assertIn("用水量", hit["reason"])
        self.assertIn("用电量", hit["reason"])

    def test_no_duplicate_from_symmetric_pairs(self):
        """互斥对双向遍历不得产出重复候选。"""
        hits = find_by_rule(self.result, "AI05-CAPTION-OBJECT")
        self.assertEqual(len(hits), 1, f"got {len(hits)}: {[h['reason'] for h in hits]}")

    def test_source_and_related(self):
        hit = self.result.findings[0]
        self.assertIn("用水量", hit["source"]["excerpt"])
        self.assertGreaterEqual(len(hit["related"]), 1)
        for rel in hit["related"]:
            self.assertIn("用电量", rel["excerpt"])

    def test_contract_valid(self):
        for f in self.result.findings:
            self.assertEqual(validate_candidate(f), [], f)
            self.assertNotIn("id", f)


# ---------------------------------------------------------------------------
# 趋势-正文冲突
# ---------------------------------------------------------------------------

class TrendConflictTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_TREND_CONFLICT)

    def test_trend_conflict_detected(self):
        """正文"逐月下降"、3 月→4 月回升 → Error（工作包完成条件）。"""
        hits = find_by_rule(self.result, "AI05-TREND-CONFLICT")
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["severity"], "Error")
        self.assertEqual(hit["minTier"], "relaxed")
        self.assertIn("逐月下降", hit["reason"])

    def test_reason_points_reversal_segment(self):
        """reason 指明回升线段（3 月至 4 月，约 9,600 → 约 10,200）。"""
        hit = find_by_rule(self.result, "AI05-TREND-CONFLICT")[0]
        self.assertIn("3 月", hit["reason"])
        self.assertIn("4 月", hit["reason"])
        self.assertIn("回升", hit["reason"])
        self.assertIn("9600", hit["reason"])
        self.assertIn("10200", hit["reason"])

    def test_single_claim_no_duplicate(self):
        """同一趋势声明命中多个互斥关键词时只报一次。"""
        hits = find_by_rule(self.result, "AI05-TREND-CONFLICT")
        self.assertEqual(len(hits), 1)

    def test_contract_valid(self):
        for f in self.result.findings:
            self.assertEqual(validate_candidate(f), [], f)


class TrendAllowanceTestCase(unittest.TestCase):
    def test_overall_down_allows_rebound(self):
        """总体下降允许中途回升（反例）→ 不报。"""
        result = run_checker(FIXED_SAMPLE_OVERALL_DOWN)
        self.assertEqual(
            find_by_rule(result, "AI05-TREND-CONFLICT"), [],
            f"unexpected: {[f['reason'] for f in result.findings]}",
        )

    def test_monotonic_up_with_dip_conflicts(self):
        """逐月上升 + 中途回落 → Error，reason 指明回落线段。"""
        result = run_checker(FIXED_SAMPLE_TREND_UP_CONFLICT)
        hits = find_by_rule(result, "AI05-TREND-CONFLICT")
        self.assertEqual(len(hits), 1)
        self.assertIn("回落", hits[0]["reason"])
        self.assertIn("2 月", hits[0]["reason"])
        self.assertIn("3 月", hits[0]["reason"])


# ---------------------------------------------------------------------------
# 图号缺号
# ---------------------------------------------------------------------------

class FigureGapTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_FIG_GAP)

    def test_fig_gap_detected(self):
        """图 1 跳至图 3 → Warning（编号缺项）。"""
        hits = find_by_rule(self.result, "AI05-FIG-GAP")
        self.assertEqual(len(hits), 1)
        hit = hits[0]
        self.assertEqual(hit["severity"], "Warning")
        self.assertEqual(hit["minTier"], "standard")
        self.assertEqual(hit["category"], "编号缺项")
        self.assertIn("缺", hit["reason"])
        self.assertIn("2", hit["reason"])

    def test_contract_valid(self):
        for f in self.result.findings:
            self.assertEqual(validate_candidate(f), [], f)


# ---------------------------------------------------------------------------
# 受限记录
# ---------------------------------------------------------------------------

class RestrictedTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_RESTRICTED)

    def test_restricted_recorded_in_notes(self):
        """仅有图题可读、无表格佐证 → notes 受限记录（R11）。"""
        self.assertEqual(len(self.result.findings), 0)
        self.assertTrue(
            any("受限" in n and "图 1" in n for n in self.result.notes),
            f"notes: {self.result.notes}",
        )

    def test_restricted_mentions_ai08(self):
        self.assertTrue(any("AI08" in n for n in self.result.notes))

    def test_restricted_unit_flag(self):
        """unread 单元同样记受限。"""
        doc = build_units([
            {"page": 1, "kind": "figure_caption", "text": "图 1 月用电量变化"},
            {"page": 1, "kind": "paragraph", "text": "如图 1 所示, 用电量逐月下降。",
             "unread": True, "unread_note": "解析缺口"},
        ])
        result = FigureChecker().check(doc)
        self.assertTrue(any("受限" in n for n in result.notes))


# ---------------------------------------------------------------------------
# 多系列与一致样例
# ---------------------------------------------------------------------------

class MultiSeriesTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = run_checker(FIXED_SAMPLE_MULTI_SERIES)

    def test_no_trend_finding_without_total_row(self):
        """多系列无合计行：口径不明，不产出趋势冲突。"""
        self.assertEqual(find_by_rule(self.result, "AI05-TREND-CONFLICT"), [])

    def test_notes_flag_for_ai06_ai07(self):
        self.assertTrue(
            any("AI06" in n or "AI07" in n for n in self.result.notes),
            f"notes: {self.result.notes}",
        )

    def test_i01_hint_recorded(self):
        """多系列线索记入 notes 供 AI13（不生成 finding）。"""
        self.assertTrue(any("AI13" in n for n in self.result.notes))


class ConsistentTestCase(unittest.TestCase):
    def test_no_findings_when_consistent(self):
        """图题、正文、表格一致 → 零发现。"""
        result = run_checker(FIXED_SAMPLE_CONSISTENT)
        self.assertEqual(len(result.findings), 0)

    def test_category_in_vocabulary(self):
        """所有 finding 的 category 在词表内。"""
        for text in (
            FIXED_SAMPLE_CAPTION_OBJECT,
            FIXED_SAMPLE_TREND_CONFLICT,
            FIXED_SAMPLE_FIG_GAP,
        ):
            result = run_checker(text)
            for f in result.findings:
                self.assertIn(f["category"], CATEGORIES, f)


# ---------------------------------------------------------------------------
# 模型通道降级
# ---------------------------------------------------------------------------

class ModelChannelTestCase(unittest.TestCase):
    def test_no_gateway(self):
        result = run_checker(FIXED_SAMPLE_CAPTION_OBJECT)
        for f in result.findings:
            self.assertEqual(f["modelConsult"], STATUS_NO_GATEWAY)

    def test_local_gateway_unconfigured(self):
        result = run_checker(
            FIXED_SAMPLE_CAPTION_OBJECT, model=LocalModelGateway()
        )
        for f in result.findings:
            self.assertEqual(f["modelConsult"], STATUS_SKIPPED_UNCONFIGURED)

    def test_model_consult_direct(self):
        result = run_checker(
            FIXED_SAMPLE_CAPTION_OBJECT, model=ModelConsult()
        )
        for f in result.findings:
            self.assertEqual(f["modelConsult"], STATUS_NO_GATEWAY)


# ---------------------------------------------------------------------------
# review_plain_text 一键运行
# ---------------------------------------------------------------------------

class ReviewEntryPointTestCase(unittest.TestCase):
    def test_review_includes_ai05(self):
        res = review_plain_text(FIXED_SAMPLE_CAPTION_OBJECT)
        self.assertIn("AI05", res)
        self.assertEqual(res["AI05"]["direction"], DIRECTION_AI05)
        self.assertGreaterEqual(res["AI05"]["counts"]["total"], 1)

    def test_review_can_skip_ai05(self):
        res = review_plain_text(FIXED_SAMPLE_CAPTION_OBJECT, include_ai05=False)
        self.assertNotIn("AI05", res)


# ---------------------------------------------------------------------------
# A 稿冒烟测试
# ---------------------------------------------------------------------------

class AManuscriptSmokeTestCase(unittest.TestCase):
    """A 稿提取文本冒烟：AI05 范围内已知问题应命中。

    已知问题清单见 output/verification/试验记录.md：
    - 08: 第 3 页图题写用水量，纵轴为用电量（文字层证据：图题 vs 正文）
    - 09: 3 月到 4 月回升与"逐月下降"冲突（图内曲线证据，视觉通道未接，
      本构建不产出；此处仅验证不误报）
    """

    @classmethod
    def setUpClass(cls):
        if not A_EXTRACTED.exists():
            raise unittest.SkipTest(f"A 稿提取文本不存在: {A_EXTRACTED}")
        text = A_EXTRACTED.read_text(encoding="utf-8")
        cls.doc = load_plain_text(text, source_name="A-extracted.txt")
        cls.result = FigureChecker().check(cls.doc)

    def test_all_findings_valid(self):
        for f in self.result.findings:
            self.assertEqual(validate_candidate(f), [], f)

    def test_known_issue_08_caption_object(self):
        """图题用水量 vs 正文用电量 → Error（试验记录 08）。"""
        hits = find_by_rule(self.result, "AI05-CAPTION-OBJECT")
        self.assertGreaterEqual(len(hits), 1)
        found = any(
            "用水量" in f["reason"] and "用电量" in f["reason"] for f in hits
        )
        self.assertTrue(found, f"got: {[f['reason'] for f in hits]}")

    def test_known_issue_09_not_false_positive(self):
        """图内曲线趋势证据不可得（视觉未接），不得凭表 2 误报趋势冲突。

        表 2 合计行 10,800 → 9,000 为下降，与"逐月下降"一致；
        丙楼回升属单系列证据，不应计为图 1 合计口径的冲突。
        """
        hits = find_by_rule(self.result, "AI05-TREND-CONFLICT")
        self.assertEqual(
            hits, [],
            f"unexpected trend conflicts: {[f['reason'] for f in hits]}",
        )

    def test_no_fig_gap_in_a(self):
        """A 稿只有图 1，不应报图号缺号。"""
        self.assertEqual(find_by_rule(self.result, "AI05-FIG-GAP"), [])


if __name__ == "__main__":
    unittest.main()
