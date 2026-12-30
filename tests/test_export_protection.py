"""R16–R18、R20、R22：导出时验证同一轮结果、保留原件及已交付文件。"""

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from docx import Document
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))

from server.exporter import export_to_docx, export_to_xlsx
from server.models import ApiError, ErrorCode
from server.results import finalize_results
from server.snapshot import SnapshotService
from server.store import Store


class ExportProtectionTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.store = Store(self.base / "data")
        service = SnapshotService(self.store)
        service.create_project(project_id="p1")
        service.create_project(project_id="p2")
        self.source = self.base / "原稿.docx"
        doc = Document()
        doc.add_paragraph("合成样稿")
        doc.save(str(self.source))
        from chat_review_fixture import case_profile
        task, _ = service.create_review("p1", "req-1", str(self.source), case_profile(self))
        task_id = task["taskId"]
        finalize_results(self.store, "p1", task["documentVersion"], task_id, "r1", [])
        self.args = (self.store, "p1", task_id, "r1", "standard")

    def test_original_and_aliases_remain_intact(self):
        original = self.source.read_bytes()
        alias = self.base / "别名.docx"
        alias.symlink_to(self.source)
        hardlink = self.base / "同稿.docx"
        os.link(self.source, hardlink)
        for target in (self.source, alias, hardlink):
            with self.subTest(target=target), self.assertRaises(ApiError):
                export_to_docx(*self.args, target)
            self.assertEqual(self.source.read_bytes(), original)
        self.assertTrue(alias.is_symlink())
        self.source.unlink()
        with self.assertRaises(ApiError):
            export_to_docx(*self.args, self.source)
        self.assertFalse(self.source.exists())

    def test_every_project_storage_area_is_protected(self):
        alias = self.base / "别名"
        alias.symlink_to(self.store.cache_dir("p2"), target_is_directory=True)
        for root in (self.store.root, self.store.snapshots_dir("p1"),
                     self.store.results_dir("p2"), self.store.cache_dir("p2"), alias):
            with self.subTest(root=root), self.assertRaises(ApiError) as ctx:
                export_to_xlsx(*self.args, root / "nested" / "清单.xlsx")
            self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)
            self.assertFalse((root / "nested").exists())

    def test_no_extension_gets_correct_suffix_and_existing_output_survives(self):
        dest = self.base / "新目录" / "审核"
        xlsx = Path(export_to_xlsx(*self.args, dest)["path"])
        docx = Path(export_to_docx(*self.args, dest)["path"])
        self.assertEqual(xlsx, dest.with_suffix(".xlsx"))
        self.assertEqual(docx, dest.with_suffix(".docx"))
        self.assertEqual(load_workbook(xlsx).active["A9"].value, "序号")
        self.assertEqual(Document(str(docx)).tables[1].cell(0, 0).text, "序号")
        for export, path in ((export_to_xlsx, xlsx), (export_to_docx, docx)):
            old = path.read_bytes()
            with self.assertRaises(ApiError) as ctx:
                export(*self.args, path)
            self.assertEqual(ctx.exception.http_status, 409)
            self.assertEqual(path.read_bytes(), old)

    def test_conflicting_extension_refused_before_write(self):
        for export, name in ((export_to_xlsx, "a.docx"), (export_to_docx, "b.xlsx"),
                             (export_to_docx, "c.pdf")):
            path = self.base / name
            with self.subTest(name=name), self.assertRaises(ApiError) as ctx:
                export(*self.args, path)
            self.assertEqual(ctx.exception.code, ErrorCode.INVALID_REQUEST)
            self.assertFalse(path.exists())
        path = self.base / "报告.DOCX"
        self.assertEqual(export_to_docx(*self.args, path)["path"], str(path))

    def test_concurrent_creation_preserves_winner(self):
        dest = self.base / "同名.xlsx"
        link = os.link

        def publish_after_another_writer(temp_path, final_path):
            dest.write_bytes(b"other export")
            link(temp_path, final_path)

        with patch("server.exporter.os.link", side_effect=publish_after_another_writer):
            with self.assertRaises(ApiError) as ctx:
                export_to_xlsx(*self.args, dest)
        self.assertEqual(ctx.exception.http_status, 409)
        self.assertEqual(dest.read_bytes(), b"other export")
        self.assertFalse(list(self.base.glob(".papercheck-*")))

    def test_write_failure_leaves_no_partial_file_and_allows_retry(self):
        path = self.base / "清单.docx"
        original_result = (self.store.results_dir("p1") / "r1.json").read_bytes()
        with patch("server.exporter.os.fsync", side_effect=OSError("模拟磁盘错误")):
            with self.assertRaises(ApiError) as ctx:
                export_to_docx(*self.args, path)
        self.assertEqual(ctx.exception.code, ErrorCode.IO_ERROR)
        self.assertFalse(path.exists())
        self.assertFalse(list(self.base.glob(".papercheck-*")))
        self.assertEqual(export_to_docx(*self.args, path)["status"], "success")
        self.assertEqual((self.store.results_dir("p1") / "r1.json").read_bytes(), original_result)

    def test_mismatched_version_does_not_export(self):
        tasks = self.store.load_tasks("p1")
        tasks[0]["documentVersion"] = "another-version"
        self.store.save_tasks("p1", tasks)
        with self.assertRaises(ApiError):
            export_to_xlsx(*self.args, self.base / "错版.xlsx")
        self.assertFalse((self.base / "错版.xlsx").exists())
