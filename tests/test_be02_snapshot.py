"""BE02 单文件快照与只读隔离自测（可重复运行）。

覆盖：
1. 快照创建与校验和（快照 SHA-256 == 原件 SHA-256，权限 0444）
2. 重复请求幂等（同项目同 requestId 重发返回原任务，不产生新快照）
3. 同 requestId 改指另一份稿件 → 冲突
4. 坏文件拒收（伪装格式、损坏文件、目录、多份、不存在、超上限）
5. 原件不被修改（提交前后原件 SHA-256 一致，mtime 不变）
6. 跨项目隔离（两个项目互不可见任务）
7. HTTP 层（真实启动服务，走端到端请求）

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "papercheck"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.app import make_handler  # noqa: E402
from server.models import ApiError, ErrorCode  # noqa: E402
from server.orchestrator import Orchestrator  # noqa: E402
from server.snapshot import MAX_FILE_BYTES, SnapshotService  # noqa: E402
from server.store import Store  # noqa: E402
from http.server import ThreadingHTTPServer  # noqa: E402


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def make_pdf(path: Path, text: str = "synthetic test manuscript") -> Path:
    path.write_bytes(b"%PDF-1.4\n%" + text.encode("utf-8") + b"\n%%EOF\n")
    return path


class SnapshotTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be02-test-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        self.service.create_project(project_id="proj-b", name="项目B")

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 1. 快照创建与校验和 --------------------------------------------

    def test_snapshot_created_with_checksum_and_readonly(self):
        src = make_pdf(self.tmp / "稿A.pdf")
        before_sha = sha256_of(src)
        before_mtime = src.stat().st_mtime_ns

        record, created = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(src)
        )
        self.assertTrue(created)
        self.assertEqual(record["status"], "queued")
        self.assertEqual(record["projectId"], "proj-a")
        self.assertEqual(record["format"], "pdf")
        self.assertEqual(record["sourceSha256"], before_sha)

        snap = Path(record["snapshotPath"])
        self.assertTrue(snap.is_file())
        self.assertEqual(sha256_of(snap), before_sha, "快照 SHA-256 应与原件一致")
        mode = stat.S_IMODE(snap.stat().st_mode)
        self.assertEqual(mode, 0o444, f"快照文件权限应为 0444，实际 {oct(mode)}")

        # 原件未被修改
        self.assertEqual(sha256_of(src), before_sha, "原件 SHA-256 不应变化")
        self.assertEqual(src.stat().st_mtime_ns, before_mtime, "原件 mtime 不应变化")

        # 任务已落盘到本项目
        tasks = self.service.list_tasks("proj-a")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["taskId"], record["taskId"])
        self.assertTrue(record["documentVersion"].startswith("dv-"))

    def test_docx_snapshot(self):
        src = self.tmp / "稿B.docx"
        src.write_bytes(b"PK\x03\x04" + b"\x00" * 100)  # 最小 OOXML 容器头
        record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-002", file_path=str(src)
        )
        self.assertEqual(record["format"], "docx")
        self.assertEqual(
            sha256_of(Path(record["snapshotPath"])), sha256_of(src)
        )

    # ---- 2. 重复请求幂等 --------------------------------------------------

    def test_idempotent_same_request_returns_original_task(self):
        src = make_pdf(self.tmp / "稿C.pdf")
        first, created1 = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-dup", file_path=str(src)
        )
        second, created2 = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-dup", file_path=str(src)
        )
        self.assertTrue(created1)
        self.assertFalse(created2, "重发不应新建任务")
        self.assertEqual(first["taskId"], second["taskId"])
        self.assertEqual(first["documentVersion"], second["documentVersion"])
        self.assertEqual(len(self.service.list_tasks("proj-a")), 1, "不应产生第二条任务")

    def test_same_request_different_file_conflicts(self):
        src1 = make_pdf(self.tmp / "稿D1.pdf", "first")
        src2 = make_pdf(self.tmp / "稿D2.pdf", "second-different-content")
        self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-conf", file_path=str(src1)
        )
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a", request_id="req-conf", file_path=str(src2)
            )
        self.assertEqual(ctx.exception.code, ErrorCode.REQUEST_CONFLICT)
        self.assertEqual(ctx.exception.http_status, 409)

    def test_same_file_new_request_creates_new_task(self):
        """同名修订稿/同稿另开任务：新请求号 → 新 taskId 与新快照。"""
        src = make_pdf(self.tmp / "稿E.pdf")
        first, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-e1", file_path=str(src)
        )
        second, created = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-e2", file_path=str(src)
        )
        self.assertTrue(created)
        self.assertNotEqual(first["taskId"], second["taskId"])
        self.assertNotEqual(first["documentVersion"], second["documentVersion"])
        self.assertNotEqual(first["snapshotPath"], second["snapshotPath"])
        self.assertEqual(len(self.service.list_tasks("proj-a")), 2)

    # ---- 3. 坏文件与非法输入拒收（R01/R18） --------------------------------

    def test_reject_disguised_format(self):
        fake = self.tmp / "伪装.pdf"
        fake.write_bytes(b"NOT A REAL PDF CONTENT")
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a", request_id="req-x1", file_path=str(fake)
            )
        self.assertEqual(ctx.exception.code, ErrorCode.CORRUPT_FILE)

    def test_reject_empty_file(self):
        empty = self.tmp / "空.pdf"
        empty.write_bytes(b"")
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a", request_id="req-x2", file_path=str(empty)
            )
        self.assertEqual(ctx.exception.code, ErrorCode.CORRUPT_FILE)

    def test_reject_directory(self):
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a", request_id="req-x3", file_path=str(self.tmp)
            )
        self.assertEqual(ctx.exception.code, ErrorCode.DIRECTORY_INPUT)

    def test_reject_multiple_files(self):
        src = make_pdf(self.tmp / "稿F.pdf")
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a",
                request_id="req-x4",
                file_path=f"{src};{src}",
            )
        self.assertEqual(ctx.exception.code, ErrorCode.MULTIPLE_FILES)

    def test_reject_missing_file(self):
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a",
                request_id="req-x5",
                file_path=str(self.tmp / "不存在.pdf"),
            )
        self.assertEqual(ctx.exception.code, ErrorCode.NOT_FOUND)

    def test_reject_unsupported_extension(self):
        txt = self.tmp / "说明.txt"
        txt.write_bytes(b"%PDF-1.4 fake")
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a", request_id="req-x6", file_path=str(txt)
            )
        self.assertEqual(ctx.exception.code, ErrorCode.UNSUPPORTED_FORMAT)

    def test_reject_oversized_file(self):
        big = self.tmp / "超大.pdf"
        with open(big, "wb") as fh:
            fh.write(b"%PDF-1.4\n")
            fh.seek(MAX_FILE_BYTES)
            fh.write(b"\x00")
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-a", request_id="req-x7", file_path=str(big)
            )
        self.assertEqual(ctx.exception.code, ErrorCode.TOO_LARGE)

    def test_reject_unknown_project(self):
        src = make_pdf(self.tmp / "稿G.pdf")
        with self.assertRaises(ApiError) as ctx:
            self.service.create_review(
            model_config_id=fixed.case_profile(self),
                project_id="proj-nope", request_id="req-x8", file_path=str(src)
            )
        self.assertEqual(ctx.exception.code, ErrorCode.PROJECT_NOT_FOUND)

    # ---- 4. 中文路径与同名文件 ---------------------------------------------

    def test_chinese_path_and_same_name_isolation(self):
        d1 = self.tmp / "项目材料"
        d1.mkdir()
        d2 = self.tmp / "另一目录"
        d2.mkdir()
        same_name_1 = make_pdf(d1 / "报告.pdf", "version one")
        same_name_2 = make_pdf(d2 / "报告.pdf", "version two")
        r1, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-cn1", file_path=str(same_name_1)
        )
        r2, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-b", request_id="req-cn1", file_path=str(same_name_2)
        )
        self.assertNotEqual(r1["taskId"], r2["taskId"])
        self.assertNotEqual(r1["snapshotPath"], r2["snapshotPath"])
        self.assertEqual(sha256_of(Path(r1["snapshotPath"])), sha256_of(same_name_1))
        self.assertEqual(sha256_of(Path(r2["snapshotPath"])), sha256_of(same_name_2))

    # ---- 5. 跨项目隔离（R22） ------------------------------------------------

    def test_project_isolation(self):
        src = make_pdf(self.tmp / "稿H.pdf")
        self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-iso", file_path=str(src)
        )
        self.assertEqual(len(self.service.list_tasks("proj-a")), 1)
        self.assertEqual(
            self.service.list_tasks("proj-b"), [], "项目B 不应看到项目A 的任务"
        )
        # 项目B 的同 requestId 不冲突（幂等按项目隔离）
        record, created = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-b", request_id="req-iso", file_path=str(src)
        )
        self.assertTrue(created)
        self.assertEqual(record["projectId"], "proj-b")

    def test_snapshot_directories_are_project_scoped(self):
        src = make_pdf(self.tmp / "稿I.pdf")
        record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-scope", file_path=str(src)
        )
        snap = Path(record["snapshotPath"])
        self.assertTrue(snap.is_relative_to(self.store.root / "projects" / "proj-a"))
        # 项目B 的快照区存在但为空
        b_snapshots = self.store.snapshots_dir("proj-b")
        self.assertEqual(list(b_snapshots.iterdir()), [])

    # ---- 6. HTTP 端到端 -------------------------------------------------------

    def test_http_end_to_end(self):
        store = Store(self.tmp / "http-data")
        service = SnapshotService(store)
        orchestrator = Orchestrator(store)
        service.create_project(project_id="proj-h", name="HTTP项目")
        httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(service, orchestrator)
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"
        try:
            # health
            with urllib.request.urlopen(f"{base}/api/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read())["status"], "ok")

            src = make_pdf(self.tmp / "稿HTTP.pdf")
            payload = json.dumps(
                {"projectId": "proj-h", "modelConfigId": fixed.case_profile(self), "requestId": "req-http", "file": str(src)}
            ).encode("utf-8")

            def post(path, body):
                req = urllib.request.Request(
                    f"{base}{path}", data=body, method="POST",
                    headers={"Content-Type": "application/json"},
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read())
                except urllib.error.HTTPError as err:
                    return err.code, json.loads(err.read())

            status, body = post("/api/reviews", payload)
            self.assertEqual(status, 201)
            self.assertEqual(body["status"], "queued")
            first_task_id = body["taskId"]

            # 重发 → 200 且同一任务
            status, body2 = post("/api/reviews", payload)
            self.assertEqual(status, 200)
            self.assertEqual(body2["taskId"], first_task_id)

            # 冲突 → 409
            other = make_pdf(self.tmp / "稿HTTP2.pdf", "different")
            status, body3 = post(
                "/api/reviews",
                json.dumps(
                    {"projectId": "proj-h", "modelConfigId": fixed.case_profile(self), "requestId": "req-http",
                     "file": str(other)}
                ).encode("utf-8"),
            )
            self.assertEqual(status, 409)
            self.assertEqual(body3["error"]["code"], ErrorCode.REQUEST_CONFLICT)

            # 坏文件 → 400 + 明确错误码
            fake = self.tmp / "坏.pdf"
            fake.write_bytes(b"garbage")
            status, body4 = post(
                "/api/reviews",
                json.dumps(
                    {"projectId": "proj-h", "modelConfigId": fixed.case_profile(self), "requestId": "req-http-bad",
                     "file": str(fake)}
                ).encode("utf-8"),
            )
            self.assertEqual(status, 400)
            self.assertEqual(body4["error"]["code"], ErrorCode.CORRUPT_FILE)

            # 任务列表
            with urllib.request.urlopen(
                f"{base}/api/projects/proj-h/tasks", timeout=5
            ) as resp:
                tasks = json.loads(resp.read())["tasks"]
            self.assertEqual(len(tasks), 1)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)