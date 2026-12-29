"""AI07 证据回查、分级与去重自测（可重复运行）。

覆盖（AI 工作包 AI07 完成条件与反例、接口契约主审汇总）：
1. 合并同一问题：
   - AI04-CROSS-VALUE + AI06-CROSS-CHAPTER-SUMMARY 同指一冲突 → 一条，
     保留全部 source/related、原始编号、首显档位、依据。
   - AI05-TREND-CONFLICT + AI06-UNIVERSAL-COUNTEREXAMPLE 同对象同方向 → 合并。
   - 相同句子中的独立问题分别保留（反例）。
   - 图题指标冲突与正文趋势冲突即使引用同一张图也分列（反例）。
2. 分级裁定：
   - Error 最低档 relaxed。
   - I01/I02 Warning 最低 standard。
   - 仅国际补充依据 Warning 最低 standard。
   - 切档不升级（合并组内取最宽松档）。
3. 证据回查（BE05 LocatorQuery）：
   - 锚点可回查 → 保留。
   - source 不可回查的 Error → 降级 Warning（standard）并留痕。
   - source 不可回查的 Warning → 剔除。
   - related 部分失配 → 剔除失配项并留痕。
4. 去重：同源同义合并；跨检查器同指一冲突合并为一条多证据。
5. 零发现路径：空候选 → 空清单 + 覆盖说明。
6. 到 BE07 finalize_results 的转换与全链路固化。
7. A 稿全链路（AI02–AI06 → AI07）汇总质量冒烟。

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

from server.ai import (  # noqa: E402
    aggregate_review,
    candidates_to_finalize_findings,
    to_finalize_payload,
)
from server.ai.ai07_review import (  # noqa: E402
    DIRECTION_AI07,
    adjudicate_min_tier,
    compute_conflict_signature,
    merge_candidates,
    recheck_evidence,
)
from server.ai.findings import (  # noqa: E402
    CheckResult,
    make_finding,
    make_source,
    validate_candidate,
)
from server.locator import (  # noqa: E402
    LOCATOR_PAGE_LINE,
    LocatorIndex,
    LocatorQuery,
    LocateUnit,
)

REPO = Path(__file__).resolve().parent.parent
A_EXTRACTED = REPO / "tests/fixtures/lighting/A-extracted.txt"


# ---------------------------------------------------------------------------
# 测试辅助
# ---------------------------------------------------------------------------

def make_locator_index(units: list[LocateUnit], dv: str = "dv-test") -> LocatorIndex:
    """构造内存 LocatorIndex 供 LocatorQuery 回查。"""
    idx = LocatorIndex(
        documentVersion=dv,
        taskId="task-test",
        snapshotSha256="sha-test",
        format="pdf",
        locationMethod="page-line",
        units=units,
    )
    for u in units:
        idx._unit_map[u.locationId] = u
    return idx


def page_line_unit(loc_id: str, page: int, line: int, excerpt: str) -> LocateUnit:
    return LocateUnit(
        locationId=loc_id,
        kind=LOCATOR_PAGE_LINE,
        excerpt=excerpt,
        documentVersion="dv-test",
        pageNo=page,
        lineNo=line,
    )


def cross_value_finding(direction: str, local_id: str) -> dict:
    """AI04/AI06 跨章数值冲突候选（摘要 118 vs 正文 108）。"""
    rule = "AI04-CROSS-VALUE" if direction == "AI04" else "AI06-CROSS-CHAPTER-SUMMARY"
    return make_finding(
        direction=direction,
        local_id=local_id,
        rule_id=rule,
        severity="Error",
        category="前后矛盾",
        min_tier="relaxed",
        source=make_source(page=1, excerpt="摘要 118 台", note="最终分析集=118"),
        related=[make_source(page=2, excerpt="正文 108 台", note="最终分析集=108")],
        reason=f"「最终分析集」摘要 118 vs 正文 108 矛盾（{direction}）。",
    )


# ---------------------------------------------------------------------------
# 1. 合并同一问题
# ---------------------------------------------------------------------------

class MergeSameIssueTestCase(unittest.TestCase):
    """合并：同一问题 → 一条多证据。"""

    def test_ai04_and_ai06_cross_chapter_merged(self):
        """AI04-CROSS-VALUE + AI06-CROSS-CHAPTER-SUMMARY 同指一冲突 → 一条。"""
        cr = CheckResult(direction="AI07-T", findings=[
            cross_value_finding("AI04", "AI04-X0001"),
            cross_value_finding("AI06", "AI06-X0001"),
        ])
        agg = aggregate_review([cr])
        self.assertEqual(len(agg["findings"]), 1)
        f = agg["findings"][0]
        self.assertEqual(f["severity"], "Error")
        self.assertEqual(f["minTier"], "relaxed")
        # 保留全部原始编号。
        self.assertEqual(sorted(f["originalIds"]), ["AI04-X0001", "AI06-X0001"])
        self.assertEqual(sorted(f["directions"]), ["AI04", "AI06"])
        # 保留两端证据（source + related）。source.note 可能带方向标注，
        # 用前缀匹配判断指标与值是否保留。
        locs = {f["source"].get("note", "")} | {r.get("note", "") for r in f["related"]}
        joined = " ".join(locs)
        self.assertIn("最终分析集=118", joined)
        self.assertIn("最终分析集=108", joined)

    def test_ai04_primary_evidence_preserved(self):
        """合并保留 AI04 原始证据（主候选优先 AI04）。"""
        cr = CheckResult(direction="AI07-T", findings=[
            cross_value_finding("AI04", "AI04-X0001"),
            cross_value_finding("AI06", "AI06-X0001"),
        ])
        agg = aggregate_review([cr])
        f = agg["findings"][0]
        # 主候选为 AI04（ruleId 优先），ruleId 应含 AI04-CROSS-VALUE。
        self.assertIn("AI04-CROSS-VALUE", f["ruleIds"])

    def test_trend_conflict_same_subject_merged(self):
        """AI05-TREND-CONFLICT + AI06-UNIVERSAL-COUNTEREXAMPLE 同对象同方向 → 合并。"""
        ai05 = make_finding(
            direction="AI05", local_id="AI05-T0001", rule_id="AI05-TREND-CONFLICT",
            severity="Error", category="图题冲突", min_tier="relaxed",
            source=make_source(page=3, excerpt="园区合计用电量从 1 月到 6 月逐月下降"),
            related=[make_source(page=3, excerpt="图 1", note="图 1")],
            reason="正文描述「园区合计用电量逐月下降」，但图数据显示总体上升。",
        )
        ai06 = make_finding(
            direction="AI06", local_id="AI06-U0001", rule_id="AI06-UNIVERSAL-COUNTEREXAMPLE",
            severity="Error", category="前后矛盾", min_tier="relaxed",
            source=make_source(page=3, excerpt="三栋楼均下降"),
            reason="园区合计用电量下降的全称结论与数据冲突。",
        )
        cr = CheckResult(direction="AI07-T", findings=[ai05, ai06])
        agg = aggregate_review([cr])
        # 同对象（园区合计）同方向（下降）→ 合并为一条。
        self.assertEqual(len(agg["findings"]), 1)
        f = agg["findings"][0]
        self.assertEqual(sorted(f["directions"]), ["AI05", "AI06"])
        self.assertEqual(sorted(f["originalIds"]), ["AI05-T0001", "AI06-U0001"])

    def test_independent_problems_separate(self):
        """反例：相同句子中的独立问题分别保留。"""
        f1 = make_finding(
            direction="AI02", local_id="AI02-W0001", rule_id="AI02-SUSPICIOUS-WORD",
            severity="Warning", category="词语误用", min_tier="relaxed",
            source=make_source(page=1, excerpt="采集频律"), reason="「频律」应为「频率」。",
        )
        f2 = make_finding(
            direction="AI02", local_id="AI02-P0002", rule_id="AI02-PUNCT-DUP",
            severity="Error", category="标点", min_tier="relaxed",
            source=make_source(page=1, excerpt="记录完整。。"), reason="重复句号。",
        )
        cr = CheckResult(direction="AI02", findings=[f1, f2])
        agg = aggregate_review([cr])
        self.assertEqual(len(agg["findings"]), 2)

    def test_caption_vs_trend_same_figure_separate(self):
        """反例：图题指标冲突与正文趋势冲突即使引用同一张图也分列。"""
        caption = make_finding(
            direction="AI05", local_id="AI05-C0001", rule_id="AI05-CAPTION-OBJECT",
            severity="Error", category="图题冲突", min_tier="relaxed",
            source=make_source(page=3, excerpt="图 1 三栋楼合计月用水量变化"),
            reason="图题为用水量，正文为用电量。",
        )
        trend = make_finding(
            direction="AI05", local_id="AI05-T0001", rule_id="AI05-TREND-CONFLICT",
            severity="Error", category="图题冲突", min_tier="relaxed",
            source=make_source(page=3, excerpt="园区合计用电量逐月下降"),
            reason="园区合计用电量下降与图数据冲突。",
        )
        cr = CheckResult(direction="AI05", findings=[caption, trend])
        agg = aggregate_review([cr])
        # 图题冲突与趋势冲突分列（不同 rule，不同签名）。
        self.assertEqual(len(agg["findings"]), 2)
        rules = {f["ruleId"] for f in agg["findings"]}
        self.assertEqual(rules, {"AI05-CAPTION-OBJECT", "AI05-TREND-CONFLICT"})

    def test_same_source_same_meaning_merged(self):
        """去重：同源同义（同方向同位置同摘录）合并。"""
        f1 = make_finding(
            direction="AI02", local_id="AI02-W0001", rule_id="AI02-SUSPICIOUS-WORD",
            severity="Warning", category="词语误用", min_tier="relaxed",
            source=make_source(page=1, line=5, excerpt="采集频律为每小时一次"),
            reason="「频律」应为「频率」。",
        )
        f2 = make_finding(
            direction="AI02", local_id="AI02-W0002", rule_id="AI02-SUSPICIOUS-WORD",
            severity="Warning", category="词语误用", min_tier="relaxed",
            source=make_source(page=1, line=5, excerpt="采集频律为每小时一次"),
            reason="「频律」应为「频率」（重试重复）。",
        )
        cr = CheckResult(direction="AI02", findings=[f1, f2])
        agg = aggregate_review([cr])
        self.assertEqual(len(agg["findings"]), 1)
        self.assertEqual(sorted(agg["findings"][0]["originalIds"]),
                         ["AI02-W0001", "AI02-W0002"])


# ---------------------------------------------------------------------------
# 2. 分级裁定
# ---------------------------------------------------------------------------

class TierAdjudicationTestCase(unittest.TestCase):
    """分级裁定。"""

    def test_error_min_tier_relaxed(self):
        self.assertEqual(adjudicate_min_tier("Error", "前后矛盾", [], "relaxed"), "relaxed")
        # 即使候选给了 standard，Error 仍强制 relaxed。
        self.assertEqual(adjudicate_min_tier("Error", "前后矛盾", [], "standard"), "relaxed")

    def test_i01_i02_min_standard(self):
        self.assertEqual(adjudicate_min_tier("Warning", "I01", [], "relaxed"), "standard")
        self.assertEqual(adjudicate_min_tier("Warning", "I02", [], "relaxed"), "standard")
        self.assertEqual(adjudicate_min_tier("Warning", "I01", [], "standard"), "standard")

    def test_international_only_min_standard(self):
        intl = [{"kind": "international", "title": "ICH E6(R2)", "version": "", "section": "", "relevance": ""}]
        self.assertEqual(adjudicate_min_tier("Warning", "疑似遗漏", intl, "relaxed"), "standard")

    def test_domestic_can_be_relaxed(self):
        domestic = [{"kind": "domestic", "title": "CDE 指导原则", "version": "", "section": "", "relevance": ""}]
        self.assertEqual(adjudicate_min_tier("Warning", "疑似遗漏", domestic, "relaxed"), "relaxed")

    def test_no_refs_warning_keeps_candidate_tier(self):
        self.assertEqual(adjudicate_min_tier("Warning", "疑似残句", [], "relaxed"), "relaxed")
        self.assertEqual(adjudicate_min_tier("Warning", "疑似残句", [], "strict"), "strict")

    def test_merge_tier_no_upgrade(self):
        """切档不升级：合并组内取最宽松档。"""
        f_err = make_finding(
            direction="AI04", local_id="A", rule_id="AI04-CROSS-VALUE",
            severity="Error", category="前后矛盾", min_tier="relaxed",
            source=make_source(page=1, excerpt="118", note="最终分析集=118"),
            related=[make_source(page=2, excerpt="108", note="最终分析集=108")],
            reason="矛盾",
        )
        merged = merge_candidates([f_err])
        self.assertEqual(merged["minTier"], "relaxed")

    def test_i01_finding_min_standard_after_merge(self):
        """I01 Warning 合并后最低 standard。"""
        i01 = make_finding(
            direction="AI13", local_id="I01-1", rule_id="AI13-FIG-REUSE",
            severity="Warning", category="I01", min_tier="standard",
            source=make_source(page=2, excerpt="图 2 与图 3 重合"),
            reason="两图实测点重合。",
        )
        merged = merge_candidates([i01])
        self.assertEqual(merged["minTier"], "standard")
        self.assertEqual(merged["severity"], "Warning")


# ---------------------------------------------------------------------------
# 3. 证据回查（BE05 LocatorQuery）
# ---------------------------------------------------------------------------

class EvidenceRecheckTestCase(unittest.TestCase):
    """证据回查：锚点经 LocatorQuery 校验。"""

    def setUp(self):
        self.units = [
            page_line_unit("loc-1-1", 1, 1, "摘要 118 台"),
            page_line_unit("loc-2-1", 2, 1, "正文 108 台"),
        ]
        self.query = LocatorQuery(make_locator_index(self.units))

    def test_valid_anchor_kept(self):
        """source/related 均可回查 → 原样保留。"""
        f = make_finding(
            direction="AI04", local_id="X1", rule_id="AI04-CROSS-VALUE",
            severity="Error", category="前后矛盾", min_tier="relaxed",
            source={"locationId": "loc-1-1", "page": 1, "excerpt": "摘要 118 台"},
            related=[{"locationId": "loc-2-1", "page": 2, "excerpt": "正文 108 台"}],
            reason="矛盾",
        )
        handled, trace = recheck_evidence(f, self.query)
        self.assertIsNotNone(handled)
        self.assertEqual(handled["severity"], "Error")
        self.assertEqual(len(handled["related"]), 1)
        self.assertEqual(trace, [])

    def test_error_source_unverifiable_downgraded(self):
        """source 不可回查的 Error → 降级 Warning（standard）并留痕。"""
        f = make_finding(
            direction="AI04", local_id="X1", rule_id="AI04-CROSS-VALUE",
            severity="Error", category="前后矛盾", min_tier="relaxed",
            source={"locationId": "loc-nonexistent", "page": 9, "excerpt": "幽灵"},
            reason="矛盾",
        )
        handled, trace = recheck_evidence(f, self.query)
        self.assertIsNotNone(handled)
        self.assertEqual(handled["severity"], "Warning")
        self.assertEqual(handled["minTier"], "standard")
        self.assertIn("unverifiedEvidence", handled)
        self.assertTrue(any("降级" in t for t in trace))

    def test_warning_source_unverifiable_dropped(self):
        """source 不可回查的 Warning → 剔除。"""
        f = make_finding(
            direction="AI02", local_id="W1", rule_id="AI02-SUSPICIOUS-WORD",
            severity="Warning", category="词语误用", min_tier="relaxed",
            source={"locationId": "loc-nonexistent", "page": 9, "excerpt": "幽灵"},
            reason="疑点",
        )
        handled, trace = recheck_evidence(f, self.query)
        self.assertIsNone(handled)
        self.assertTrue(any("剔除" in t for t in trace))

    def test_related_partial_mismatch_dropped(self):
        """related 部分失配 → 剔除失配项并留痕，source 可核则保留。"""
        f = make_finding(
            direction="AI04", local_id="X1", rule_id="AI04-CROSS-VALUE",
            severity="Error", category="前后矛盾", min_tier="relaxed",
            source={"locationId": "loc-1-1", "page": 1, "excerpt": "摘要 118 台"},
            related=[
                {"locationId": "loc-2-1", "page": 2, "excerpt": "正文 108 台"},
                {"locationId": "loc-bad", "page": 5, "excerpt": "失配"},
            ],
            reason="矛盾",
        )
        handled, trace = recheck_evidence(f, self.query)
        self.assertIsNotNone(handled)
        self.assertEqual(handled["severity"], "Error")
        self.assertEqual(len(handled["related"]), 1)
        self.assertEqual(handled["related"][0]["locationId"], "loc-2-1")
        self.assertTrue(any("剔除" in t for t in trace))

    def test_no_locator_query_skips_recheck(self):
        """locator_query=None 时不校验，原样返回。"""
        f = make_finding(
            direction="AI04", local_id="X1", rule_id="AI04-CROSS-VALUE",
            severity="Error", category="前后矛盾", min_tier="relaxed",
            source={"locationId": "loc-nonexistent", "page": 9, "excerpt": "幽灵"},
            reason="矛盾",
        )
        handled, trace = recheck_evidence(f, None)
        self.assertIsNotNone(handled)
        self.assertEqual(handled["severity"], "Error")
        self.assertEqual(trace, [])

    def test_aggregate_with_locator_drops_unverifiable(self):
        """aggregate_review 带 locator_query 时剔除不可回查条目。"""
        good = make_finding(
            direction="AI04", local_id="X1", rule_id="AI04-CROSS-VALUE",
            severity="Error", category="前后矛盾", min_tier="relaxed",
            source={"locationId": "loc-1-1", "page": 1, "excerpt": "摘要 118 台"},
            related=[{"locationId": "loc-2-1", "page": 2, "excerpt": "正文 108 台"}],
            reason="矛盾",
        )
        bad = make_finding(
            direction="AI02", local_id="W1", rule_id="AI02-SUSPICIOUS-WORD",
            severity="Warning", category="词语误用", min_tier="relaxed",
            source={"locationId": "loc-bad", "page": 9, "excerpt": "幽灵"},
            reason="疑点",
        )
        cr = CheckResult(direction="AI07-T", findings=[good, bad])
        agg = aggregate_review([cr], locator_query=self.query)
        # bad 被剔除，good 保留。
        self.assertEqual(len(agg["findings"]), 1)
        self.assertEqual(agg["counts"]["dropped"], 1)


# ---------------------------------------------------------------------------
# 4. 零发现路径
# ---------------------------------------------------------------------------

class ZeroFindingsTestCase(unittest.TestCase):
    """零发现路径。"""

    def test_empty_candidates(self):
        agg = aggregate_review([])
        self.assertEqual(agg["findings"], [])
        self.assertEqual(agg["counts"]["merged"], 0)
        self.assertIn("coverage", agg)

    def test_check_result_with_no_findings(self):
        cr = CheckResult(direction="AI02", findings=[], notes=["无异常"])
        agg = aggregate_review([cr])
        self.assertEqual(agg["findings"], [])
        # notes 记入覆盖说明。
        self.assertIn("AI02", agg["coverage"]["directions"])

    def test_review_plain_text_zero_then_aggregate(self):
        """干净文本零发现 → AI07 空清单。"""
        from server.ai import review_plain_text
        clean = "本报告数据完整，无异常。核对范围为本次随访。分析结果见下一节。"
        result = review_plain_text(clean)
        agg = aggregate_review(result)
        self.assertEqual(agg["findings"], [])


# ---------------------------------------------------------------------------
# 5. 到 BE07 finalize_results 的转换
# ---------------------------------------------------------------------------

class FinalizeConversionTestCase(unittest.TestCase):
    """检查器候选 → finalize_results 入参。"""

    def test_candidates_to_finalize_findings(self):
        cr = CheckResult(direction="AI07-T", findings=[cross_value_finding("AI04", "AI04-X1")])
        findings = candidates_to_finalize_findings([cr])
        self.assertEqual(len(findings), 1)
        # 通过 validate_candidate（契约结构）。
        # 注意：合并后的 finding 带主审追踪字段，validate_candidate 校验契约字段。
        for f in findings:
            problems = validate_candidate({k: f[k] for k in (
                "severity", "category", "minTier", "source", "related",
                "checkedScope", "references", "reason")})
            self.assertEqual(problems, [], f"契约校验失败：{problems}")

    def test_to_finalize_payload_shape(self):
        cr = CheckResult(direction="AI07-T", findings=[cross_value_finding("AI04", "AI04-X1")])
        payload = to_finalize_payload([cr])
        self.assertIn("findings", payload)
        self.assertIn("coverage", payload)
        self.assertIn("restricted_note", payload)
        self.assertIn("aggregate", payload)

    def test_finalize_roundtrip(self):
        """AI07 → BE07 finalize_results 全链路固化与查询。"""
        import tempfile
        import pymupdf
        from server.store import Store
        from server.snapshot import SnapshotService
        from server.results import finalize_results, query_results

        tmp = tempfile.mkdtemp()
        try:
            store = Store(Path(tmp) / "data")
            svc = SnapshotService(store)
            svc.create_project(project_id="proj-ai07", name="AI07")
            doc = pymupdf.open()
            doc.new_page().insert_text((72, 100), "test")
            pdf = Path(tmp) / "t.pdf"
            doc.save(str(pdf))
            doc.close()
            rec, _ = svc.create_review(
                project_id="proj-ai07", request_id="req-1", file_path=str(pdf)
            )
            cr = CheckResult(direction="AI07-T", findings=[cross_value_finding("AI04", "AI04-X1")])
            payload = to_finalize_payload([cr])
            res = finalize_results(
                store, "proj-ai07", rec["documentVersion"], rec["taskId"],
                "result-ai07", payload["findings"], coverage=payload["coverage"],
                skip_anchor_check=True,
            )
            self.assertEqual(res["findingsCount"], 1)
            self.assertEqual(res["errorCount"], 1)
            q = query_results(store, "proj-ai07", rec["taskId"], "result-ai07", tier="relaxed")
            self.assertEqual(q["findingsCount"], 1)
            self.assertEqual(q["findings"][0]["id"], "01")
        finally:
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 6. A 稿全链路冒烟
# ---------------------------------------------------------------------------

class AManuscriptSmokeTestCase(unittest.TestCase):
    """A 稿全链路（AI02–AI06 → AI07）汇总质量冒烟。"""

    def setUp(self):
        if not A_EXTRACTED.exists():
            self.skipTest(f"A 稿不存在：{A_EXTRACTED}")
        self.text = A_EXTRACTED.read_text(encoding="utf-8")

    def test_full_chain_aggregate(self):
        from server.ai import review_plain_text
        result = review_plain_text(self.text, source_name="A稿")
        agg = aggregate_review(result)
        findings = agg["findings"]
        # 汇总后应有发现（A 稿含多处预埋问题）。
        self.assertGreater(len(findings), 0)
        # 每条通过契约结构校验。
        for f in findings:
            problems = validate_candidate({k: f[k] for k in (
                "severity", "category", "minTier", "source", "related",
                "checkedScope", "references", "reason")})
            self.assertEqual(problems, [], f"契约校验失败：{problems}")
        # Error 最低档 relaxed。
        for f in findings:
            if f["severity"] == "Error":
                self.assertEqual(f["minTier"], "relaxed")

    def test_cross_value_converged_in_full_chain(self):
        """A 稿摘要 118 vs 正文 108 在 AI07 后收敛为一条（非两两爆炸）。"""
        from server.ai import review_plain_text
        result = review_plain_text(self.text, source_name="A稿")
        agg = aggregate_review(result)
        # 统计数值冲突类发现（前后矛盾 + 涉及 118/108）。
        value_conflicts = [
            f for f in agg["findings"]
            if "最终分析集" in str(f.get("source", {}).get("note", ""))
            or "118" in f["reason"] and "108" in f["reason"]
        ]
        # 收敛后应 ≤ 2 条（不同指标），而非 C(n,2) 爆炸。
        self.assertLessEqual(len(value_conflicts), 2)

    def test_merge_log_records_merges(self):
        """mergeLog 记录合并与回查留痕。"""
        from server.ai import review_plain_text
        result = review_plain_text(self.text, source_name="A稿")
        agg = aggregate_review(result)
        # mergeLog 为列表（可能为空，但结构存在）。
        self.assertIsInstance(agg["mergeLog"], list)
        # coverage 含各方向记录。
        self.assertIn("directions", agg["coverage"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
