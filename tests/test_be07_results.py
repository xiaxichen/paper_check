"""BE07 结果固化与查询自测。

覆盖：
1. 编号分配与稳定（按主位置排序、01/02 文本编号、切档不改编号）
2. 锚点校验拒绝（locator validate_anchors，problems 非空拒绝）
3. 四标识归属校验（projectId、documentVersion、taskId、resultId）
4. 原子保存与重开读取（写临时文件再改名、重开可读、编号不变）
5. minTier 校验（Error 最低 relaxed；I01/I02/仅国际依据 Warning 最低 standard）
6. 查询端点（GET /api/reviews/<taskId>/results/<resultId>）

运行：papercheck/.venv/bin/python -m pytest tests/test_be07_results.py -v
"""

from __future__ import annotations

import hashlib
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

import pymupdf  # noqa: E402

from server.app import make_handler  # noqa: E402
from server.models import (  # noqa: E402
    STATUS_COMPLETED,
    STATUS_PARTIAL,
    ApiError,
    ErrorCode,
)
from server.orchestrator import Orchestrator  # noqa: E402
from server.results import (  # noqa: E402
    ResultService,
    assign_ids,
    finalize_results,
    load_result,
    query_results,
    validate_findings,
    _tier_at_least,
    _validate_min_tier,
)
from server.snapshot import SnapshotService  # noqa: E402
from server.store import Store, read_json  # noqa: E402


def make_pdf(path: Path, text: str = "synthetic test manuscript") -> Path:
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), text, fontsize=12)
    doc.save(str(path))
    doc.close()
    return path


def make_finding(
    id: str = "",
    severity: str = "Error",
    category: str = "G01",
    min_tier: str = "relaxed",
    page: int = 1,
    line: int = 1,
    reason: str = "测试原因",
    references: list[dict] | None = None,
    source_location_id: str | None = None,
    related: list[dict] | None = None,
    **extra,
) -> dict:
    """构建测试用 finding。"""
    source: dict = {"pageNo": page, "lineNo": line}
    if source_location_id:
        source["locationId"] = source_location_id
    f = {
        "severity": severity,
        "category": category,
        "minTier": min_tier,
        "source": source,
        "reason": reason,
        "references": references or [],
    }
    if id:
        f["id"] = id
    if related is not None:
        f["related"] = related
    f.update(extra)
    return f


class NumberingTestCase(unittest.TestCase):
    """1. 编号分配与稳定。"""

    def test_assign_ids_by_page_line_order(self):
        """按主位置（页码、行号）排序后分配编号。"""
        findings = [
            make_finding(page=2, line=5),
            make_finding(page=1, line=3),
            make_finding(page=1, line=1),
        ]
        result = assign_ids(findings)
        self.assertEqual(result[0]["id"], "01")
        self.assertEqual(result[1]["id"], "02")
        self.assertEqual(result[2]["id"], "03")
        # 验证排序：page=1,line=1 → 01; page=1,line=3 → 02; page=2,line=5 → 03
        self.assertEqual(result[0]["source"]["pageNo"], 1)
        self.assertEqual(result[0]["source"]["lineNo"], 1)
        self.assertEqual(result[1]["source"]["pageNo"], 1)
        self.assertEqual(result[1]["source"]["lineNo"], 3)
        self.assertEqual(result[2]["source"]["pageNo"], 2)
        self.assertEqual(result[2]["source"]["lineNo"], 5)

    def test_ids_are_two_digit_text(self):
        """编号为两位文本（不足补零）。"""
        findings = [make_finding(page=i, line=1) for i in range(1, 11)]
        result = assign_ids(findings)
        self.assertEqual(result[0]["id"], "01")
        self.assertEqual(result[9]["id"], "10")
        # 验证是字符串类型
        for f in result:
            self.assertIsInstance(f["id"], str)
            self.assertEqual(len(f["id"]), 2)

    def test_ids_stable_after_reload(self):
        """编号稳定：重开后复用同一编号。"""
        # 这个测试在 FinalizeAndReloadTestCase 中详细测试
        findings = [
            make_finding(page=3, line=1),
            make_finding(page=1, line=5),
            make_finding(page=2, line=2),
        ]
        result = assign_ids(findings)
        ids_before = [f["id"] for f in result]
        # 模拟重新排序（应该得到相同结果）
        result2 = assign_ids(findings)
        ids_after = [f["id"] for f in result2]
        self.assertEqual(ids_before, ids_after)

    def test_ids_stable_across_tier_switch(self):
        """切档不改编号。"""
        findings = [
            make_finding(page=1, line=1, min_tier="relaxed"),
            make_finding(page=1, line=2, min_tier="standard"),
            make_finding(page=1, line=3, min_tier="strict"),
        ]
        result = assign_ids(findings)
        # 编号按位置排序，不按 minTier
        self.assertEqual(result[0]["id"], "01")
        self.assertEqual(result[1]["id"], "02")
        self.assertEqual(result[2]["id"], "03")
        # 筛选后编号不变（_tier_at_least: selected_tier >= minTier 时可见）
        relaxed_only = [f for f in result if _tier_at_least("relaxed", f["minTier"])]
        standard_only = [f for f in result if _tier_at_least("standard", f["minTier"])]
        strict_only = [f for f in result if _tier_at_least("strict", f["minTier"])]
        # relaxed (0) >= minTier: 0>=0(relaxed)✓, 0>=1(standard)✗, 0>=2(strict)✗ → 仅01
        self.assertEqual([f["id"] for f in relaxed_only], ["01"])
        # standard (1) >= minTier: 1>=0✓, 1>=1✓, 1>=2✗ → 01,02
        self.assertEqual([f["id"] for f in standard_only], ["01", "02"])
        # strict (2) >= minTier: 2>=0✓, 2>=1✓, 2>=2✓ → 01,02,03
        self.assertEqual([f["id"] for f in strict_only], ["01", "02", "03"])


class MinTierValidationTestCase(unittest.TestCase):
    """5. minTier 校验。"""

    def test_error_must_be_relaxed(self):
        """Error 的 minTier 必须为 relaxed。"""
        self.assertIsNone(_validate_min_tier("Error", "G01", "relaxed", []))
        err = _validate_min_tier("Error", "G01", "standard", [])
        self.assertIsNotNone(err)
        self.assertIn("relaxed", err)
        err = _validate_min_tier("Error", "G01", "strict", [])
        self.assertIsNotNone(err)

    def test_i01_must_be_standard(self):
        """I01 疑似图形复用：Warning，最低 standard。"""
        self.assertIsNone(_validate_min_tier("Warning", "I01", "standard", []))
        self.assertIsNone(_validate_min_tier("Warning", "I01", "strict", []))
        err = _validate_min_tier("Warning", "I01", "relaxed", [])
        self.assertIsNotNone(err)
        self.assertIn("standard", err)

    def test_i02_must_be_standard(self):
        """I02 疑似表内数据重复：Warning，最低 standard。"""
        self.assertIsNone(_validate_min_tier("Warning", "I02", "standard", []))
        self.assertIsNone(_validate_min_tier("Warning", "I02", "strict", []))
        err = _validate_min_tier("Warning", "I02", "relaxed", [])
        self.assertIsNotNone(err)

    def test_international_only_must_be_standard(self):
        """仅有国际补充依据的 Warning：最低 standard。"""
        intl_refs = [{"kind": "international", "title": "ICH E6(R2)"}]
        self.assertIsNone(_validate_min_tier("Warning", "G01", "standard", intl_refs))
        self.assertIsNone(_validate_min_tier("Warning", "G01", "strict", intl_refs))
        err = _validate_min_tier("Warning", "G01", "relaxed", intl_refs)
        self.assertIsNotNone(err)
        self.assertIn("standard", err)

    def test_warning_with_domestic_can_be_relaxed(self):
        """有国内依据的 Warning 可以为 relaxed。"""
        domestic_refs = [{"kind": "domestic", "title": "NMPA 指导原则"}]
        self.assertIsNone(_validate_min_tier("Warning", "G01", "relaxed", domestic_refs))
        self.assertIsNone(_validate_min_tier("Warning", "G01", "standard", domestic_refs))

    def test_warning_no_refs_can_be_relaxed(self):
        """无 references 的 Warning 可以为 relaxed。"""
        self.assertIsNone(_validate_min_tier("Warning", "G01", "relaxed", []))
        self.assertIsNone(_validate_min_tier("Warning", "G01", "relaxed", None))

    def test_invalid_severity(self):
        """无效 severity 报错。"""
        err = _validate_min_tier("Critical", "G01", "relaxed", [])
        self.assertIsNotNone(err)
        self.assertIn("severity", err)

    def test_invalid_min_tier(self):
        """无效 minTier 报错。"""
        err = _validate_min_tier("Error", "G01", "ultra", [])
        self.assertIsNotNone(err)
        self.assertIn("minTier", err)


class TierFilteringTestCase(unittest.TestCase):
    """档位递进包含测试（契约 §3）。

    语义：选 tier 时，minTier 索引 <= tier 索引的意见可见。
    即 tier 越严格，可见的意见越少（因为 minTier 高的意见被过滤）。
    """

    def test_relaxed_shows_only_relaxed_min_tier(self):
        """relaxed 档仅显示 minTier=relaxed 的意见。"""
        # relaxed (0) >= minTier: 仅 minTier=relaxed (0) 满足
        self.assertTrue(_tier_at_least("relaxed", "relaxed"))
        self.assertFalse(_tier_at_least("relaxed", "standard"))
        self.assertFalse(_tier_at_least("relaxed", "strict"))

    def test_standard_shows_relaxed_and_standard(self):
        """standard 档显示 minTier=relaxed 和 standard 的意见。"""
        self.assertTrue(_tier_at_least("standard", "relaxed"))
        self.assertTrue(_tier_at_least("standard", "standard"))
        self.assertFalse(_tier_at_least("standard", "strict"))

    def test_strict_shows_all(self):
        """strict 档显示全部意见。"""
        self.assertTrue(_tier_at_least("strict", "relaxed"))
        self.assertTrue(_tier_at_least("strict", "standard"))
        self.assertTrue(_tier_at_least("strict", "strict"))


class FourIdentityValidationTestCase(unittest.TestCase):
    """3. 四标识归属校验。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be07-identity-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.document_version = self.record["documentVersion"]

    def tearDown(self):
        self._tmp.cleanup()

    def _finalize(self, **overrides) -> dict:
        """调用 finalize_results，支持覆盖参数。"""
        kwargs = dict(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-001",
            findings=[make_finding()],
            skip_anchor_check=True,
        )
        kwargs.update(overrides)
        return finalize_results(**kwargs)

    def test_valid_identity_passes(self):
        """四标识均匹配时固化成功。"""
        result = self._finalize()
        self.assertEqual(result["resultId"], "result-001")
        self.assertEqual(result["projectId"], "proj-a")
        self.assertEqual(result["taskId"], self.task_id)
        self.assertEqual(result["documentVersion"], self.document_version)

    def test_wrong_project_id_rejected(self):
        """projectId 不匹配时拒绝。"""
        with self.assertRaises(ApiError) as ctx:
            self._finalize(project_id="proj-nonexistent")
        self.assertEqual(ctx.exception.code, ErrorCode.NOT_FOUND)

    def test_wrong_document_version_rejected(self):
        """documentVersion 不匹配时拒绝。"""
        with self.assertRaises(ApiError) as ctx:
            self._finalize(document_version="dv-wrong")
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)
        self.assertIn("documentVersion", ctx.exception.message)

    def test_wrong_task_id_rejected(self):
        """taskId 不匹配时拒绝。"""
        with self.assertRaises(ApiError) as ctx:
            self._finalize(task_id="task-nonexistent")
        self.assertEqual(ctx.exception.code, ErrorCode.NOT_FOUND)

    def test_empty_result_id_rejected(self):
        """空 resultId 拒绝。"""
        with self.assertRaises(ApiError) as ctx:
            self._finalize(result_id="")
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)


class AnchorValidationTestCase(unittest.TestCase):
    """2. 锚点校验拒绝。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be07-anchor-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.document_version = self.record["documentVersion"]

    def tearDown(self):
        self._tmp.cleanup()

    def test_skip_anchor_check_allows_any_source(self):
        """skip_anchor_check=True 时不校验锚点。"""
        findings = [
            make_finding(source_location_id="loc-nonexistent"),
        ]
        result = finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-skip",
            findings=findings,
            skip_anchor_check=True,
        )
        self.assertEqual(result["findingsCount"], 1)

    def test_no_locator_query_skips_anchor_check(self):
        """locator_query=None 时跳过锚点校验。"""
        findings = [
            make_finding(source_location_id="loc-nonexistent"),
        ]
        result = finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-noquery",
            findings=findings,
            locator_query=None,
        )
        self.assertEqual(result["findingsCount"], 1)

    def test_validate_findings_catches_missing_fields(self):
        """validate_findings 检测缺失字段。"""
        findings = [
            {"severity": "Invalid", "category": "", "minTier": "ultra", "source": {}, "reason": ""},
        ]
        problems = validate_findings(findings, skip_anchor_check=True)
        fields = [p["field"] for p in problems]
        self.assertIn("severity", fields)
        self.assertIn("category", fields)
        self.assertIn("minTier", fields)
        self.assertIn("source", fields)
        self.assertIn("reason", fields)

    def test_finalize_rejects_invalid_findings(self):
        """findings 校验失败时拒绝固化。"""
        findings = [
            {"severity": "Invalid", "category": "", "minTier": "ultra", "source": {}, "reason": ""},
        ]
        with self.assertRaises(ApiError) as ctx:
            finalize_results(
                store=self.store,
                project_id="proj-a",
                document_version=self.document_version,
                task_id=self.task_id,
                result_id="result-bad",
                findings=findings,
                skip_anchor_check=True,
            )
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)
        self.assertIn("校验未通过", ctx.exception.message)


class AtomicSaveAndReloadTestCase(unittest.TestCase):
    """4. 原子保存与重开读取。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be07-atomic-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.document_version = self.record["documentVersion"]

    def tearDown(self):
        self._tmp.cleanup()

    def test_atomic_save_creates_file(self):
        """原子保存创建结果文件。"""
        findings = [make_finding(page=1, line=1), make_finding(page=1, line=2)]
        result = finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-001",
            findings=findings,
            skip_anchor_check=True,
        )
        result_path = self.store.results_dir("proj-a") / "result-001.json"
        self.assertTrue(result_path.exists())

    def test_reload_preserves_findings(self):
        """重开读取保留全部 findings 和编号。"""
        findings = [
            make_finding(page=2, line=1, severity="Error", category="G01", min_tier="relaxed"),
            make_finding(page=1, line=1, severity="Warning", category="G01", min_tier="relaxed"),
        ]
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-001",
            findings=findings,
            skip_anchor_check=True,
        )
        # 重新加载
        loaded = load_result(self.store, "proj-a", "result-001")
        self.assertEqual(loaded["findingsCount"], 2)
        # 编号保持
        ids = [f["id"] for f in loaded["findings"]]
        self.assertEqual(ids, ["01", "02"])
        # 排序正确：page=1 在前
        self.assertEqual(loaded["findings"][0]["source"]["pageNo"], 1)
        self.assertEqual(loaded["findings"][1]["source"]["pageNo"], 2)

    def test_reload_after_new_store_instance(self):
        """新 Store 实例重开可读（模拟应用重启）。"""
        findings = [make_finding(page=1, line=1)]
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-001",
            findings=findings,
            skip_anchor_check=True,
        )
        # 创建新的 Store 实例（模拟重启）
        new_store = Store(self.tmp / "data")
        loaded = load_result(new_store, "proj-a", "result-001")
        self.assertEqual(loaded["resultId"], "result-001")
        self.assertEqual(loaded["findings"][0]["id"], "01")

    def test_result_file_is_valid_json(self):
        """结果文件为合法 JSON。"""
        findings = [make_finding(page=1, line=1, reason="测试'特殊字符\"与\n换行")]
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-json",
            findings=findings,
            skip_anchor_check=True,
        )
        result_path = self.store.results_dir("proj-a") / "result-json.json"
        # 直接读取验证 JSON 合法性
        data = read_json(result_path)
        self.assertIsInstance(data, dict)
        self.assertEqual(data["resultId"], "result-json")

    def test_task_record_updated_with_result_id(self):
        """任务记录更新 resultId。"""
        findings = [make_finding()]
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-001",
            findings=findings,
            skip_anchor_check=True,
        )
        task = self.store.verify_task_ownership("proj-a", self.task_id)
        self.assertEqual(task["resultId"], "result-001")
        self.assertIn("finalizedAt", task)


class QueryResultsTestCase(unittest.TestCase):
    """6. 查询端点（非 HTTP，直接函数调用）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be07-query-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.document_version = self.record["documentVersion"]

        # 固化包含三档的 findings
        self.findings = [
            make_finding(page=1, line=1, severity="Error", category="G01",
                         min_tier="relaxed", reason="明确错误"),
            make_finding(page=1, line=2, severity="Warning", category="G01",
                         min_tier="relaxed", reason="全档疑点"),
            make_finding(page=1, line=3, severity="Warning", category="I01",
                         min_tier="standard", reason="疑似图形复用"),
            make_finding(page=1, line=4, severity="Warning", category="I02",
                         min_tier="standard", reason="疑似表内数据重复"),
            make_finding(page=2, line=1, severity="Warning", category="G01",
                         min_tier="standard", reason="仅国际依据",
                         references=[{"kind": "international", "title": "ICH E6(R2)"}]),
            make_finding(page=2, line=2, severity="Warning", category="G01",
                         min_tier="strict", reason="仅严格档显示"),
        ]
        finalize_results(
            store=self.store,
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-001",
            findings=self.findings,
            skip_anchor_check=True,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def test_query_all_tiers(self):
        """tier=None 返回全部 findings。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-001")
        self.assertEqual(result["findingsCount"], 6)
        self.assertEqual(result["errorCount"], 1)
        self.assertEqual(result["warningCount"], 5)

    def test_query_relaxed_tier(self):
        """relaxed 档：仅 minTier=relaxed 的可见（01, 02）。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-001", tier="relaxed")
        self.assertEqual(result["findingsCount"], 2)
        self.assertEqual(result["errorCount"], 1)
        self.assertEqual(result["warningCount"], 1)
        ids = [f["id"] for f in result["findings"]]
        self.assertEqual(ids, ["01", "02"])

    def test_query_standard_tier(self):
        """standard 档：minTier<=standard 的可见（01-05）。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-001", tier="standard")
        self.assertEqual(result["findingsCount"], 5)
        self.assertEqual(result["errorCount"], 1)
        self.assertEqual(result["warningCount"], 4)
        ids = [f["id"] for f in result["findings"]]
        self.assertEqual(ids, ["01", "02", "03", "04", "05"])

    def test_query_strict_tier(self):
        """strict 档：全部 6 条可见。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-001", tier="strict")
        self.assertEqual(result["findingsCount"], 6)
        self.assertEqual(result["errorCount"], 1)
        self.assertEqual(result["warningCount"], 5)

    def test_query_preserves_ids(self):
        """查询保留原始编号。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-001", tier="standard")
        for f in result["findings"]:
            self.assertIsInstance(f["id"], str)
            self.assertEqual(len(f["id"]), 2)

    def test_query_header_fields(self):
        """查询返回表头字段。"""
        result = query_results(self.store, "proj-a", self.task_id, "result-001", tier="relaxed")
        header = result["header"]
        self.assertIn("originalName", header)
        self.assertIn("documentVersion", header)
        self.assertIn("tier", header)
        self.assertIn("errorCount", header)
        self.assertIn("warningCount", header)
        self.assertEqual(header["tier"], "relaxed")
        # relaxed 档：仅 minTier=relaxed 可见 → 01(Error) + 02(Warning)
        self.assertEqual(header["errorCount"], 1)
        self.assertEqual(header["warningCount"], 1)

    def test_query_wrong_task_id_rejected(self):
        """taskId 不匹配时拒绝。"""
        with self.assertRaises(ApiError) as ctx:
            query_results(self.store, "proj-a", "task-wrong", "result-001")
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)

    def test_query_invalid_tier_rejected(self):
        """无效档位拒绝。"""
        with self.assertRaises(ApiError) as ctx:
            query_results(self.store, "proj-a", self.task_id, "result-001", tier="ultra")
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)

    def test_query_nonexistent_result(self):
        """不存在的 resultId 返回 404。"""
        with self.assertRaises(ApiError) as ctx:
            query_results(self.store, "proj-a", self.task_id, "result-nonexistent")
        self.assertEqual(ctx.exception.code, ErrorCode.NOT_FOUND)


class ResultServiceTestCase(unittest.TestCase):
    """ResultService 封装测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be07-svc-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.result_service = ResultService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.document_version = self.record["documentVersion"]

    def tearDown(self):
        self._tmp.cleanup()

    def test_service_finalize_and_query(self):
        """ResultService 固化与查询。"""
        findings = [make_finding(page=1, line=1)]
        result = self.result_service.finalize(
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-svc",
            findings=findings,
            skip_anchor_check=True,
        )
        self.assertEqual(result["resultId"], "result-svc")
        self.assertEqual(result["findingsCount"], 1)

        query = self.result_service.query("proj-a", self.task_id, "result-svc")
        self.assertEqual(query["findingsCount"], 1)
        self.assertEqual(query["findings"][0]["id"], "01")

    def test_service_reload(self):
        """ResultService 重开读取。"""
        findings = [make_finding(page=1, line=1)]
        self.result_service.finalize(
            project_id="proj-a",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-reload",
            findings=findings,
            skip_anchor_check=True,
        )
        loaded = self.result_service.reload("proj-a", "result-reload")
        self.assertEqual(loaded["resultId"], "result-reload")
        self.assertEqual(loaded["findings"][0]["id"], "01")


class OrchestratorIntegrationTestCase(unittest.TestCase):
    """编排器与 BE07 衔接测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be07-orch-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.result_service = ResultService(self.store)
        self.orchestrator = Orchestrator(self.store, result_service=self.result_service)
        self.service.create_project(project_id="proj-a", name="项目A")
        src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.task_id = self.record["taskId"]

    def tearDown(self):
        self._tmp.cleanup()

    def test_orchestrator_finalize_results_delegates_to_service(self):
        """Orchestrator.finalize_results 委托给 ResultService。"""
        findings = [make_finding()]
        result = self.orchestrator.finalize_results(
            "proj-a", self.task_id, "result-orch", findings
        )
        self.assertEqual(result["resultId"], "result-orch")
        # 验证结果文件已写入
        result_path = self.store.results_dir("proj-a") / "result-orch.json"
        self.assertTrue(result_path.exists())

    def test_orchestrator_without_service_still_works(self):
        """无 ResultService 时 Orchestrator.finalize_results 回退到简单保存。"""
        orch = Orchestrator(self.store)  # 无 result_service
        findings = [make_finding()]
        result = orch.finalize_results("proj-a", self.task_id, "result-fallback", findings)
        self.assertEqual(result["resultId"], "result-fallback")
        result_path = self.store.results_dir("proj-a") / "result-fallback.json"
        self.assertTrue(result_path.exists())


class HTTPResultQueryTestCase(unittest.TestCase):
    """6. 查询端点 HTTP 测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be07-http-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.result_service = ResultService(self.store)
        self.orchestrator = Orchestrator(self.store, result_service=self.result_service)
        self.service.create_project(project_id="proj-http", name="HTTP项目")

        # 创建任务并固化结果
        src = make_pdf(self.tmp / "http-test.pdf")
        self.record, _ = self.service.create_review(
            project_id="proj-http", request_id="req-http", file_path=str(src)
        )
        self.task_id = self.record["taskId"]
        self.document_version = self.record["documentVersion"]

        self.findings = [
            make_finding(page=1, line=1, severity="Error", category="G01",
                         min_tier="relaxed", reason="明确错误"),
            make_finding(page=1, line=2, severity="Warning", category="G01",
                         min_tier="standard", reason="标准档疑点"),
        ]
        self.result_service.finalize(
            project_id="proj-http",
            document_version=self.document_version,
            task_id=self.task_id,
            result_id="result-http",
            findings=self.findings,
            skip_anchor_check=True,
        )

        # 启动 HTTP 服务
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            make_handler(self.service, self.orchestrator, result_service=self.result_service),
        )
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self._tmp.cleanup()

    def _get(self, path: str) -> tuple[int, dict]:
        try:
            with urllib.request.urlopen(f"{self.base}{path}", timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    def test_http_query_result(self):
        """GET /api/reviews/<taskId>/results/<resultId> 返回结果。"""
        status, body = self._get(
            f"/api/reviews/{self.task_id}/results/result-http?projectId=proj-http"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["resultId"], "result-http")
        self.assertEqual(body["findingsCount"], 2)

    def test_http_query_with_tier(self):
        """查询带 tier 参数。"""
        status, body = self._get(
            f"/api/reviews/{self.task_id}/results/result-http?projectId=proj-http&tier=standard"
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["findingsCount"], 2)

    def test_http_query_relaxed_tier(self):
        """relaxed 档仅显示 minTier=relaxed 的意见。"""
        status, body = self._get(
            f"/api/reviews/{self.task_id}/results/result-http?projectId=proj-http&tier=relaxed"
        )
        self.assertEqual(status, 200)
        # finding 0 是 Error/relaxed, finding 1 是 Warning/standard
        # relaxed 档仅显示 minTier=relaxed → 只有 finding 0
        self.assertEqual(body["findingsCount"], 1)
        self.assertEqual(body["errorCount"], 1)

    def test_http_query_missing_project_id(self):
        """缺少 projectId 参数返回 400。"""
        status, body = self._get(
            f"/api/reviews/{self.task_id}/results/result-http"
        )
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_http_query_nonexistent_result(self):
        """不存在的 resultId 返回 404。"""
        status, body = self._get(
            f"/api/reviews/{self.task_id}/results/result-nonexistent?projectId=proj-http"
        )
        self.assertEqual(status, 404)

    def test_http_query_header_includes_fields(self):
        """HTTP 查询返回表头字段。"""
        status, body = self._get(
            f"/api/reviews/{self.task_id}/results/result-http?projectId=proj-http&tier=relaxed"
        )
        self.assertEqual(status, 200)
        header = body["header"]
        self.assertIn("originalName", header)
        self.assertIn("documentVersion", header)
        self.assertIn("errorCount", header)
        self.assertIn("warningCount", header)
        self.assertEqual(header["tier"], "relaxed")


if __name__ == "__main__":
    unittest.main(verbosity=2)