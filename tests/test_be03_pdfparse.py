"""BE03 PDF 解析与局部重读自测（可重复运行）。

覆盖：
1. 快照深度结构校验（魔数 + PyMuPDF 可打开）
2. 物理页序正确（页码从 1 起算，与 PyMuPDF 总页数一致）
3. 文字可提取（含行坐标；能取到"118"、"108"等关键数字）
4. 页图生成（PNG 写入 cache，非空文件）
5. 原件 SHA-256 前后不变（只读快照，不写原件）
6. 不可读页记录受限（扫描页/纯图页标记 restricted）
7. 表格区域提取（尽力而为）
8. 页眉页脚分离（按 y 坐标分区）
9. 局部重读（单页重试，更新索引）
10. 索引查询接口（load_index / get_page_index / get_restricted_areas）
11. SnapshotService 集成（queued→indexing 状态转换触发解析）
12. 缓存命中（同快照 SHA-256 复用索引）
13. 错误处理（不存在快照、非 PDF、零页 PDF、超范围页码）

测试输入：tests/fixtures/lighting/园区照明跟踪报告-A.pdf（只读原稿，复制到临时目录测试）。
另用 PyMuPDF 生成含扫描页的合成 PDF 验证受限记录。

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

import pymupdf  # noqa: E402

from server.models import ApiError, ErrorCode, STATUS_INDEXING, STATUS_QUEUED  # noqa: E402
from server.pdfparse import (  # noqa: E402
    PDFParseEngine,
    ParseIndex,
    PageIndex,
    RestrictedArea,
    TableRegion,
    TextLine,
    index_pdf,
)
from server.snapshot import SnapshotService  # noqa: E402
from server.store import Store  # noqa: E402
from chat_review_fixture import case_profile

REAL_PDF = REPO_ROOT / "tests/fixtures/lighting" / "园区照明跟踪报告-A.pdf"


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_scan_pdf(path: Path) -> Path:
    """生成含扫描页（无文字）的合成 PDF。

    Page 1: 正常文字（含 "118"）
    Page 2: 正常文字（含 "108"）
    Page 3: 纯图页（无文字，模拟扫描页）
    """
    doc = pymupdf.open()
    page1 = doc.new_page()
    page1.insert_text((72, 100), "Scan Test - Page 1", fontsize=14)
    page1.insert_text((72, 130), "Sample size is 118 devices.", fontsize=12)

    page2 = doc.new_page()
    page2.insert_text((72, 100), "Scan Test - Page 2", fontsize=14)
    page2.insert_text((72, 130), "After filtering, 108 remain.", fontsize=12)

    page3 = doc.new_page()
    # 纯矩形区域，无文字——模拟扫描页
    page3.draw_rect(pymupdf.Rect(72, 72, 540, 770), fill=(0.9, 0.9, 0.9))

    doc.save(str(path))
    doc.close()
    return path


class PDFParseTestCase(unittest.TestCase):
    """BE03 核心解析测试（直接用 PDFParseEngine）。"""

    def setUp(self):
        if not REAL_PDF.exists():
            self.skipTest(f"测试输入不存在：{REAL_PDF}")
        self._tmp = tempfile.TemporaryDirectory(prefix="be03-test-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.engine = PDFParseEngine(self.store)
        # 复制原稿到临时目录（只读原稿，不修改）
        self.src_copy = self.tmp / REAL_PDF.name
        shutil.copy2(REAL_PDF, self.src_copy)

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 1. 快照深度结构校验 ------------------------------------------------

    def test_validate_snapshot_real_pdf(self):
        self.engine.validate_snapshot(self.src_copy)
        # 不应抛异常

    def test_validate_snapshot_nonexistent(self):
        with self.assertRaises(ApiError) as ctx:
            self.engine.validate_snapshot(self.tmp / "no-such.pdf")
        self.assertEqual(ctx.exception.code, ErrorCode.NOT_FOUND)

    def test_validate_snapshot_not_pdf(self):
        bad = self.tmp / "bad.pdf"
        bad.write_bytes(b"NOT A PDF FILE")
        with self.assertRaises(ApiError) as ctx:
            self.engine.validate_snapshot(bad)
        self.assertEqual(ctx.exception.code, ErrorCode.CORRUPT_FILE)

    def test_validate_snapshot_zero_pages(self):
        """零页 PDF 应被拒绝（PyMuPDF 不产生零页文件，用截断的 PDF 模拟）。"""
        # 写一个只有 %PDF- 头但无页面的最小 PDF
        minimal_pdf = self.tmp / "minimal.pdf"
        minimal_pdf.write_bytes(
            b"%PDF-1.0\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n"
            b"2 0 obj<</Type/Pages/Kids[]/Count 0>>endobj\n"
            b"trailer<</Root 1 0 R>>\n%%EOF\n"
        )
        with self.assertRaises(ApiError) as ctx:
            self.engine.validate_snapshot(minimal_pdf)
        self.assertEqual(ctx.exception.code, ErrorCode.CORRUPT_FILE)

    # ---- 2. 物理页序正确 ----------------------------------------------------

    def test_page_sequence_correct(self):
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-001", "task-001"
        )
        # PyMuPDF 报告的总页数应与索引一致
        doc = pymupdf.open(str(self.src_copy))
        self.assertEqual(result.totalPageCount, doc.page_count)
        doc.close()
        # 页码从 1 起算，连续递增
        page_nos = [p.pageNo for p in result.pages]
        self.assertEqual(page_nos, list(range(1, result.totalPageCount + 1)))

    # ---- 3. 文字可提取（含行坐标；关键数字） --------------------------------

    def test_text_extraction_with_coordinates(self):
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-002", "task-002"
        )
        # 每页应有文字行
        for page in result.pages:
            self.assertGreater(len(page.textLines), 0,
                               f"Page {page.pageNo} has no text lines")
        # 行号从 1 起算，连续
        for page in result.pages:
            line_nos = [tl.lineNo for tl in page.textLines]
            self.assertEqual(line_nos, list(range(1, len(line_nos) + 1)))

    def test_key_numbers_extractable(self):
        """能取到"118"和"108"等关键数字。"""
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-003", "task-003"
        )
        all_text = ""
        for page in result.pages:
            for line in page.textLines:
                all_text += line.text + "\n"
        self.assertIn("118", all_text, "应能提取到关键数字 118")
        self.assertIn("108", all_text, "应能提取到关键数字 108")

    def test_line_coordinates_have_bbox(self):
        """每行文字应有有效 bbox 坐标。"""
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-004", "task-004"
        )
        for page in result.pages:
            for line in page.textLines:
                bbox = line.bbox
                self.assertGreaterEqual(bbox.x0, 0)
                self.assertGreaterEqual(bbox.y0, 0)
                self.assertGreater(bbox.x1, bbox.x0,
                                   f"Line {line.lineNo} has invalid bbox x range")
                self.assertGreater(bbox.y1, bbox.y0,
                                   f"Line {line.lineNo} has invalid bbox y range")

    # ---- 4. 页图生成 ----------------------------------------------------------

    def test_page_image_generation(self):
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-005", "task-005"
        )
        cache_dir = self.store.cache_dir("proj-a")
        # 每页应有 PNG 页图
        for page in result.pages:
            self.assertTrue(page.pageImagePath,
                           f"Page {page.pageNo} has no page image path")
            img_path = cache_dir / page.pageImagePath
            self.assertTrue(img_path.exists(),
                           f"Page image not found: {img_path}")
            self.assertGreater(img_path.stat().st_size, 1000,
                               f"Page image too small: {img_path}")

    # ---- 5. 原件 SHA-256 前后不变 ---------------------------------------------

    def test_original_sha256_unchanged(self):
        before_sha = sha256_of(REAL_PDF)
        before_mtime = REAL_PDF.stat().st_mtime_ns

        self.engine.parse_document(
            self.src_copy, "proj-a", "dv-006", "task-006"
        )

        after_sha = sha256_of(REAL_PDF)
        after_mtime = REAL_PDF.stat().st_mtime_ns
        self.assertEqual(before_sha, after_sha, "原件 SHA-256 不应变化")
        self.assertEqual(before_mtime, after_mtime, "原件 mtime 不应变化")

    def test_snapshot_sha_matches_original(self):
        """快照 SHA-256 应与原件一致。"""
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-007", "task-007"
        )
        self.assertEqual(
            result.snapshotSha256,
            sha256_of(self.src_copy),
            "索引中的 snapshotSha256 应与快照文件一致",
        )

    # ---- 6. 不可读页记录受限 --------------------------------------------------

    def test_scan_page_recorded_as_restricted(self):
        """扫描页（无文字）应标记为 restricted，记录原因。"""
        scan_pdf = make_scan_pdf(self.tmp / "scan-test.pdf")
        result = self.engine.parse_document(
            scan_pdf, "proj-scan", "dv-scan", "task-scan"
        )
        self.assertEqual(result.totalPageCount, 3)
        # Page 1, 2 应正常
        self.assertEqual(result.pages[0].status, "ok")
        self.assertEqual(result.pages[1].status, "ok")
        # Page 3 应标记受限
        page3 = result.pages[2]
        self.assertEqual(page3.status, "restricted")
        self.assertGreater(len(page3.restrictedAreas), 0)
        reason = page3.restrictedAreas[0].reason
        self.assertIn("no_text", reason)

    def test_restricted_areas_query(self):
        scan_pdf = make_scan_pdf(self.tmp / "scan-test2.pdf")
        self.engine.parse_document(
            scan_pdf, "proj-scan2", "dv-scan2", "task-scan2"
        )
        areas = self.engine.get_restricted_areas("proj-scan2", "dv-scan2")
        self.assertGreater(len(areas), 0)
        self.assertEqual(areas[0]["pageNo"], 3)
        self.assertIn("no_text", areas[0]["reason"])

    # ---- 7. 表格区域提取 ------------------------------------------------------

    def test_table_extraction(self):
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-008", "task-008"
        )
        # 园区照明报告 A 的第 2 页应有表格
        page2 = result.pages[1]
        self.assertGreater(len(page2.tables), 0,
                           "Page 2 should have tables")
        # 表格应有行列数据
        table = page2.tables[0]
        self.assertGreater(table.rows, 0)
        self.assertGreater(table.cols, 0)
        self.assertGreater(len(table.data), 0)

    # ---- 8. 页眉页脚分离 ------------------------------------------------------

    def test_header_footer_classification(self):
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-009", "task-009"
        )
        # 园区照明报告每页应有页眉和页脚
        for page in result.pages:
            zones = {tl.zone for tl in page.textLines}
            self.assertIn("header", zones,
                         f"Page {page.pageNo} should have header lines")
            self.assertIn("footer", zones,
                         f"Page {page.pageNo} should have footer lines")
            self.assertIn("body", zones,
                         f"Page {page.pageNo} should have body lines")

    # ---- 9. 局部重读（单页重试） -----------------------------------------------

    def test_retry_single_page(self):
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-010", "task-010"
        )
        # 重试第 2 页
        retry_result = self.engine.retry_page(
            self.src_copy, "proj-a", "dv-010", "task-010", 2
        )
        self.assertEqual(retry_result.pageNo, 2)
        self.assertEqual(retry_result.status, "ok")
        self.assertGreater(len(retry_result.textLines), 0)
        # 索引已更新
        loaded = self.engine.load_index("proj-a", "dv-010")
        self.assertIsNotNone(loaded)
        page2 = loaded.pages[1]
        self.assertEqual(page2.pageNo, 2)
        self.assertEqual(page2.status, "ok")

    def test_retry_out_of_range_page(self):
        self.engine.parse_document(
            self.src_copy, "proj-a", "dv-011", "task-011"
        )
        with self.assertRaises(ApiError) as ctx:
            self.engine.retry_page(
                self.src_copy, "proj-a", "dv-011", "task-011", 99
            )
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)

    # ---- 10. 索引查询接口 ------------------------------------------------------

    def test_load_index(self):
        self.engine.parse_document(
            self.src_copy, "proj-a", "dv-012", "task-012"
        )
        index = self.engine.load_index("proj-a", "dv-012")
        self.assertIsNotNone(index)
        self.assertEqual(index.totalPageCount, 3)
        self.assertEqual(len(index.pages), 3)
        self.assertEqual(index.documentVersion, "dv-012")
        self.assertEqual(index.taskId, "task-012")

    def test_load_index_not_found(self):
        result = self.engine.load_index("proj-a", "dv-nonexistent")
        self.assertIsNone(result)

    def test_get_page_index(self):
        self.engine.parse_document(
            self.src_copy, "proj-a", "dv-013", "task-013"
        )
        page1 = self.engine.get_page_index("proj-a", "dv-013", 1)
        self.assertIsNotNone(page1)
        self.assertEqual(page1.pageNo, 1)
        self.assertGreater(len(page1.textLines), 0)

        page99 = self.engine.get_page_index("proj-a", "dv-013", 99)
        self.assertIsNone(page99)

    def test_index_json_written_to_cache(self):
        self.engine.parse_document(
            self.src_copy, "proj-a", "dv-014", "task-014"
        )
        cache_dir = self.store.cache_dir("proj-a")
        index_path = cache_dir / "dv-014" / "parse-index.json"
        self.assertTrue(index_path.exists())
        data = json.loads(index_path.read_text(encoding="utf-8"))
        self.assertEqual(data["totalPageCount"], 3)
        self.assertEqual(data["documentVersion"], "dv-014")
        # 验证页图路径在索引中
        self.assertEqual(len(data["pagePaths"]), 3)

    # ---- 11. 缓存命中 ----------------------------------------------------------

    def test_cache_hit_same_snapshot(self):
        self.engine.parse_document(
            self.src_copy, "proj-a", "dv-015", "task-015"
        )
        # 再次解析同一快照——应复用索引
        result2 = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-015", "task-015"
        )
        self.assertEqual(result2.totalPageCount, 3)
        self.assertEqual(result2.taskId, "task-015")
        # 两次解析的页图路径应一致
        for p1, p2 in zip(
            self.engine.load_index("proj-a", "dv-015").pages,
            result2.pages,
        ):
            self.assertEqual(p1.pageImagePath, p2.pageImagePath)

    # ---- 12. 模块级便捷函数 ----------------------------------------------------

    def test_index_pdf_convenience(self):
        result = index_pdf(
            self.store, self.src_copy, "proj-a", "dv-016", "task-016"
        )
        self.assertIsInstance(result, ParseIndex)
        self.assertEqual(result.totalPageCount, 3)

    # ---- 13. coverage 结构 ------------------------------------------------------

    def test_coverage_structure(self):
        result = self.engine.parse_document(
            self.src_copy, "proj-a", "dv-017", "task-017"
        )
        cov = result.coverage
        self.assertEqual(cov["totalPageCount"], 3)
        self.assertEqual(cov["okPageCount"], 3)
        self.assertEqual(cov["restrictedPageCount"], 0)
        self.assertEqual(cov["okPages"], [1, 2, 3])
        self.assertIn("pageRange", cov)
        self.assertIn("parseNote", cov)


class SnapshotServiceIntegrationTestCase(unittest.TestCase):
    """BE03 与 BE02 SnapshotService 的集成测试。"""

    def setUp(self):
        if not REAL_PDF.exists():
            self.skipTest(f"测试输入不存在：{REAL_PDF}")
        self._tmp = tempfile.TemporaryDirectory(prefix="be03-int-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        self.src_copy = self.tmp / REAL_PDF.name
        shutil.copy2(REAL_PDF, self.src_copy)

    def tearDown(self):
        self._tmp.cleanup()

    def test_queued_to_indexing_triggers_parse(self):
        """start_indexing 应触发 PDF 解析并推进状态。"""
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-001",
            file_path=str(self.src_copy),
        )
        self.assertEqual(record["status"], STATUS_QUEUED)

        task = self.service.start_indexing("proj-a", record["taskId"])
        self.assertEqual(task["status"], STATUS_INDEXING)
        self.assertIn("coverage", task)
        self.assertEqual(task["coverage"]["okPageCount"], 3)

    def test_double_indexing_rejected(self):
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-002",
            file_path=str(self.src_copy),
        )
        self.service.start_indexing("proj-a", record["taskId"])
        with self.assertRaises(ApiError) as ctx:
            self.service.start_indexing("proj-a", record["taskId"])
        self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)

    def test_get_parse_index_via_service(self):
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-003",
            file_path=str(self.src_copy),
        )
        self.service.start_indexing("proj-a", record["taskId"])
        index = self.service.get_parse_index("proj-a", record["taskId"])
        self.assertIsNotNone(index)
        self.assertEqual(index.totalPageCount, 3)

    def test_get_restricted_areas_via_service(self):
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-004",
            file_path=str(self.src_copy),
        )
        self.service.start_indexing("proj-a", record["taskId"])
        areas = self.service.get_restricted_areas("proj-a", record["taskId"])
        # 园区照明报告 A 无受限页
        self.assertEqual(len(areas), 0)

    def test_original_file_unchanged_after_full_flow(self):
        """完整流程（创建审查→索引→查询）后原件不变。"""
        before_sha = sha256_of(REAL_PDF)
        before_mtime = REAL_PDF.stat().st_mtime_ns

        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-005",
            file_path=str(self.src_copy),
        )
        self.service.start_indexing("proj-a", record["taskId"])
        self.service.get_parse_index("proj-a", record["taskId"])

        self.assertEqual(sha256_of(REAL_PDF), before_sha)
        self.assertEqual(REAL_PDF.stat().st_mtime_ns, before_mtime)

    def test_scan_page_restricted_via_service(self):
        """含扫描页的 PDF 经完整流程后受限记录可查。"""
        scan_pdf = make_scan_pdf(self.tmp / "scan.pdf")
        record, _ = self.service.create_review(
            model_config_id=case_profile(self), project_id="proj-a", request_id="req-006",
            file_path=str(scan_pdf),
        )
        self.service.start_indexing("proj-a", record["taskId"])
        areas = self.service.get_restricted_areas("proj-a", record["taskId"])
        self.assertGreater(len(areas), 0)
        self.assertEqual(areas[0]["pageNo"], 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)