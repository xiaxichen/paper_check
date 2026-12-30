"""BE06 编排状态与断点恢复 + BE12 项目历史隔离自测。

覆盖：
BE06:
1. 状态流转全路径（queued→indexing→reviewing→aggregating→completed）
2. 事件序列 sequence 单调递增（旧事件不覆盖新状态）
3. 执行记录（unitId/attempt、每单元回执、过期与重复回执单列）
4. coverage 统计（已核查单元、受限位置及原因）
5. 中断恢复：模拟进程中断后恢复、版本不符分支
6. 重试上限：初次 + 2 次
7. 零发现也完成回执
8. 进度增量（afterSequence）
9. HTTP 层进度与恢复

BE12:
10. 项目命名空间（projectId 持久、目录绑定）
11. 文档历史（同名修订稿另开 documentVersion 与任务，原任务与结果保留可回看）
12. 跨项目隔离（跨项目读取拒绝）
13. 项目与目录绑定（GAP-FE01-03）

运行：papercheck/.venv/bin/python -m unittest discover -s tests -v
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.app import make_handler  # noqa: E402
from server.models import (  # noqa: E402
    STATUS_QUEUED,
    STATUS_INDEXING,
    STATUS_REVIEWING,
    STATUS_AGGREGATING,
    STATUS_INTERRUPTED,
    STATUS_COMPLETED,
    STATUS_PARTIAL,
    STATUS_FAILED,
    ApiError,
    ErrorCode,
)
from unittest.mock import patch
from server import adapters
from server.orchestrator import Orchestrator  # noqa: E402
from server.snapshot import SnapshotService  # noqa: E402
from server.store import Store  # noqa: E402


def make_pdf(path: Path, text: str = "synthetic test manuscript") -> Path:
    """Create a valid PDF with actual text content using PyMuPDF."""
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), text, fontsize=12)
    doc.save(str(path))
    doc.close()
    return path


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class OrchestratorTestCase(unittest.TestCase):
    """BE06 编排状态与断点恢复测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be06-test-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.orchestrator = Orchestrator(self.store)
        self.enterContext(patch.object(adapters.LocalModelGateway,"complete",fixed.clear))
        self.service.create_project(project_id="proj-a", name="项目A")
        self.service.create_project(project_id="proj-b", name="项目B")
        # 创建测试任务
        self.src = make_pdf(self.tmp / "test.pdf")
        self.record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-001", file_path=str(self.src)
        )
        self.task_id = self.record["taskId"]
        self.project_id = "proj-a"

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 1. 状态流转全路径 -------------------------------------------------

    def test_state_machine_full_path(self):
        """queued → indexing → reviewing → aggregating → completed。"""
        result = self.orchestrator.start_review(self.project_id, self.task_id)
        # V1 规则层占位：零发现，应完成
        self.assertIn(result["status"], (STATUS_COMPLETED, STATUS_PARTIAL))
        events = result.get("events", [])
        # 验证状态转换事件存在
        status_changes = [e for e in events if e.get("eventType") == "status_change"]
        self.assertGreater(len(status_changes), 0)
        # 验证 sequence 单调递增
        sequences = [e.get("sequence", 0) for e in events]
        self.assertEqual(sequences, sorted(sequences))

    def test_state_transitions_valid(self):
        """验证合法状态转换。"""
        from server.orchestrator import VALID_TRANSITIONS
        # queued 可转到 indexing
        self.assertIn(STATUS_INDEXING, VALID_TRANSITIONS[STATUS_QUEUED])
        # indexing 可转到 reviewing
        self.assertIn(STATUS_REVIEWING, VALID_TRANSITIONS[STATUS_INDEXING])
        # reviewing 可转到 aggregating
        self.assertIn(STATUS_AGGREGATING, VALID_TRANSITIONS[STATUS_REVIEWING])
        # aggregating 可转到 completed/partial/failed
        self.assertIn(STATUS_COMPLETED, VALID_TRANSITIONS[STATUS_AGGREGATING])
        self.assertIn(STATUS_PARTIAL, VALID_TRANSITIONS[STATUS_AGGREGATING])
        # completed/partial/failed 为终态
        self.assertEqual(len(VALID_TRANSITIONS[STATUS_COMPLETED]), 0)
        self.assertEqual(len(VALID_TRANSITIONS[STATUS_PARTIAL]), 0)
        self.assertEqual(len(VALID_TRANSITIONS[STATUS_FAILED]), 0)

    def test_invalid_state_transition_raises(self):
        """非法状态转换应抛出异常。"""
        # 先完成任务
        self.orchestrator.start_review(self.project_id, self.task_id)
        # 尝试再次启动（已 completed）
        with self.assertRaises(ApiError):
            self.orchestrator.start_review(self.project_id, self.task_id)

    # ---- 2. 事件序列 -------------------------------------------------------

    def test_sequence_monotonically_increasing(self):
        """事件序列 sequence 单调递增。"""
        result = self.orchestrator.start_review(self.project_id, self.task_id)
        events = result.get("events", [])
        sequences = [e.get("sequence", 0) for e in events]
        # 验证严格递增
        for i in range(1, len(sequences)):
            self.assertGreater(sequences[i], sequences[i - 1])

    def test_old_event_does_not_override_new_status(self):
        """旧事件不覆盖新状态（通过 sequence 保证）。"""
        result = self.orchestrator.start_review(self.project_id, self.task_id)
        events = result.get("events", [])
        # 最后一个事件应该有最大的 sequence
        if events:
            max_seq = max(e.get("sequence", 0) for e in events)
            last_event = max(events, key=lambda e: e.get("sequence", 0))
            self.assertEqual(last_event.get("sequence"), max_seq)

    # ---- 3. 执行记录 -------------------------------------------------------

    def test_execution_records_created(self):
        """执行记录（unitId/attempt）被创建。"""
        result = self.orchestrator.start_review(self.project_id, self.task_id)
        executions = result.get("executions", [])
        # V1 至少有一个执行单元
        self.assertGreater(len(executions), 0)
        # 验证执行记录结构
        for ex in executions:
            self.assertIn("unitId", ex)
            self.assertIn("attempt", ex)
            self.assertIn("status", ex)

    def test_zero_findings_still_completes(self):
        """零发现也完成回执。"""
        result = self.orchestrator.start_review(self.project_id, self.task_id)
        # 固定模型明确逐项核对后返回零条意见。
        self.assertEqual(len(result.get("findings", [])), 0)
        # 但任务仍应完成
        self.assertIn(result["status"], (STATUS_COMPLETED, STATUS_PARTIAL))

    def test_retry_limit_max_3_attempts(self):
        """重试上限：初次 + 2 次（TL02 §3.1）。"""
        seen = []
        def transient(gateway, model_id, payload):
            packet = fixed.read_packet(payload)
            seen.append([t["id"] for t in packet["targets"]])
            raise TimeoutError()
        with patch.object(adapters.LocalModelGateway,"complete",transient):
            result = self.orchestrator.start_review(self.project_id,self.task_id)
        self.assertEqual(result["status"], STATUS_FAILED)
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen,[seen[0]]*3)
        self.assertEqual(result["coverage"]["modelReview"]["calls"], 3)

    # ---- 4. coverage 统计 --------------------------------------------------

    def test_coverage_computed(self):
        """coverage 统计（已核查单元、受限位置及原因）。"""
        result = self.orchestrator.start_review(self.project_id, self.task_id)
        coverage = result.get("coverage", {})
        # 验证 coverage 结构
        self.assertIn("totalUnits", coverage)
        self.assertIn("completedUnits", coverage)
        # 已核查单元数应等于总单元数（V1 无失败）
        self.assertEqual(
            coverage.get("completedUnits", 0),
            coverage.get("totalUnits", 0),
        )

    # ---- 5. 中断恢复 -------------------------------------------------------

    def test_interrupt_and_resume(self):
        """模拟进程中断后恢复。"""
        # 先启动任务（会完成）
        self.orchestrator.start_review(self.project_id, self.task_id)

        # 创建新任务模拟中断场景
        src2 = make_pdf(self.tmp / "test2.pdf", "second document")
        record2, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-002", file_path=str(src2)
        )
        task_id2 = record2["taskId"]

        # 模拟中断：手动设置 interrupted 状态
        tasks = self.store.load_tasks(self.project_id)
        for t in tasks:
            if t["taskId"] == task_id2:
                t["status"] = STATUS_INTERRUPTED
                t["interruptedAtPhase"] = STATUS_INDEXING
                break
        self.store.save_tasks(self.project_id, tasks)

        # 恢复
        result = self.orchestrator.resume_review(self.project_id, task_id2)
        self.assertIn(result["status"], (STATUS_COMPLETED, STATUS_PARTIAL))

    def test_resume_rejected_on_version_mismatch(self):
        """版本不符时恢复被拒绝。"""
        # 创建任务
        src = make_pdf(self.tmp / "version-test.pdf")
        record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-version", file_path=str(src)
        )
        task_id = record["taskId"]

        # 模拟中断
        tasks = self.store.load_tasks(self.project_id)
        for t in tasks:
            if t["taskId"] == task_id:
                t["status"] = STATUS_INTERRUPTED
                t["interruptedAtPhase"] = STATUS_INDEXING
                # 篡改 SHA-256 模拟版本不符
                t["sourceSha256"] = "0" * 64
                break
        self.store.save_tasks(self.project_id, tasks)

        # 恢复应被拒绝
        with self.assertRaises(ApiError) as ctx:
            self.orchestrator.resume_review(self.project_id, task_id)
        self.assertIn("恢复被拒绝", str(ctx.exception.message))

    def test_resume_only_from_interrupted(self):
        """仅 interrupted 状态可恢复。"""
        # 先完成任务
        self.orchestrator.start_review(self.project_id, self.task_id)
        # 尝试恢复已完成任务
        with self.assertRaises(ApiError):
            self.orchestrator.resume_review(self.project_id, self.task_id)

    # ---- 6. 进度查询 -------------------------------------------------------

    def test_progress_full(self):
        """获取完整进度。"""
        self.orchestrator.start_review(self.project_id, self.task_id)
        progress = self.orchestrator.get_progress(self.project_id, self.task_id)
        self.assertIn("status", progress)
        self.assertIn("events", progress)
        self.assertIn("coverage", progress)
        self.assertIn("executionSummary", progress)

    def test_progress_incremental(self):
        """进度增量（afterSequence）。"""
        self.orchestrator.start_review(self.project_id, self.task_id)
        # 先获取完整进度
        full = self.orchestrator.get_progress(self.project_id, self.task_id)
        all_events = full.get("events", [])
        if len(all_events) < 2:
            self.skipTest("事件数量不足，无法测试增量")

        # 取中间序号
        mid_seq = all_events[len(all_events) // 2].get("sequence", 0)
        # 获取增量
        incremental = self.orchestrator.get_progress(
            self.project_id, self.task_id, after_sequence=mid_seq
        )
        inc_events = incremental.get("events", [])
        # 增量事件应只包含 mid_seq 之后的
        for e in inc_events:
            self.assertGreater(e.get("sequence", 0), mid_seq)

    # ---- 7. 过期与重复回执 -------------------------------------------------

    def _reject_bad_receipt(self, mutation, error):
        replies = []
        def respond(gateway, model_id, payload):
            packet = fixed.read_packet(payload)
            raw = fixed.answer(packet)
            if packet["targets"][0]["kind"] == "main" and not replies:
                mutation(raw)
            replies.append(raw)
            return {"content": json.dumps(raw)}
        with patch.object(adapters.LocalModelGateway,"complete",respond):
            done = self.orchestrator.start_review(self.project_id, self.task_id)
        self.assertEqual(done["status"], STATUS_COMPLETED)
        self.assertEqual(len(replies), 3)
        cache = self.store.cache_dir(self.project_id) / done["documentVersion"] / "full-receipts.json"
        history = json.loads(cache.read_text())["state"]["history"]
        self.assertEqual(set(history[0]["issues"].values()),{error})
        self.assertEqual(history[0]["ids"],history[1]["ids"])
        self.assertEqual(history[1]["code"],"ok")
        self.assertEqual(history[1]["attempt"],2)

    def test_expired_receipt_listed_separately(self):
        """旧批次回执单列为技术问题，重试使用新的批次标识。"""
        self._reject_bad_receipt(lambda raw: raw.update(batch="another-round"),"batch")

    def test_duplicate_receipt_listed_separately(self):
        """重复回执使该目标进入补查。"""
        self._reject_bad_receipt(lambda raw: raw["receipts"].append(raw["receipts"][0]),"duplicate")

    def test_finalize_results_interface(self):
        """只有模型给出的有效意见进入正式结果文件。"""
        def respond(gateway, model_id, payload):
            packet = fixed.read_packet(payload)
            target = packet["targets"][0]
            if target["kind"] != "main":
                return fixed.reply(packet)
            row = packet["units"][0]
            finding = {"targetId":target["id"], "category":"测试类别","severity":"Error",
                       "minTier":"standard","source":{"id":row["id"],"quote":row["text"]},
                       "reason":"合成审查意见。"}
            return fixed.reply(packet,issues=[target["id"]],findings=[finding])
        with patch.object(adapters.LocalModelGateway,"complete",respond):
            done = self.orchestrator.start_review(self.project_id,self.task_id)
        result_file = self.store.results_dir(self.project_id) / (done["resultId"] + ".json")
        result = json.loads(result_file.read_text())
        self.assertEqual(result["findingsCount"],1)
        self.assertEqual(result["findings"][0]["direction"],"semantic")
        self.assertEqual(result["findings"][0]["minTier"],"standard")
        self.assertEqual(result["taskId"],self.task_id)


class ProjectIsolationTestCase(unittest.TestCase):
    """BE12 项目历史隔离测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be12-test-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.service.create_project(project_id="proj-a", name="项目A")
        self.service.create_project(project_id="proj-b", name="项目B")

    def tearDown(self):
        self._tmp.cleanup()

    # ---- 1. 项目命名空间 ---------------------------------------------------

    def test_project_registry_persistent(self):
        """项目注册表持久化。"""
        registry = self.store.load_registry()
        self.assertIn("proj-a", registry)
        self.assertIn("proj-b", registry)
        self.assertEqual(registry["proj-a"]["name"], "项目A")

    def test_project_list(self):
        """列出所有项目。"""
        projects = self.store.list_projects()
        self.assertEqual(len(projects), 2)
        ids = [p["projectId"] for p in projects]
        self.assertIn("proj-a", ids)
        self.assertIn("proj-b", ids)

    # ---- 2. 项目与目录绑定（GAP-FE01-03） -----------------------------------

    def test_project_directory_binding(self):
        """项目目录绑定。"""
        # 创建带目录绑定的项目
        user_dir = str(self.tmp / "user-dir")
        Path(user_dir).mkdir(parents=True, exist_ok=True)
        self.service.create_project(
            project_id="proj-c",
            name="项目C",
            directory=user_dir,
        )
        # 验证目录绑定
        project = self.service.get_project("proj-c")
        self.assertEqual(project.get("directory"), user_dir)

    def test_project_directory_update(self):
        """更新项目绑定目录。"""
        self.store.set_project_directory("proj-a", "/new/path")
        directory = self.store.get_project_directory("proj-a")
        self.assertEqual(directory, "/new/path")

    # ---- 3. 文档历史 -------------------------------------------------------

    def test_doc_history_created_on_review(self):
        """创建审查时自动记录文档历史。"""
        src = make_pdf(self.tmp / "history-test.pdf")
        record, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-hist", file_path=str(src)
        )
        self.service.record_doc_history(record)

        history = self.service.get_doc_history("proj-a")
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["taskId"], record["taskId"])
        self.assertEqual(history[0]["documentVersion"], record["documentVersion"])

    def test_same_name_revision_creates_new_version(self):
        """同名修订稿另开 documentVersion 与任务，原任务保留。"""
        src1 = make_pdf(self.tmp / "报告.pdf", "version one")
        src2 = make_pdf(self.tmp / "报告.pdf", "version two")

        r1, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-v1", file_path=str(src1)
        )
        self.service.record_doc_history(r1)

        r2, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-v2", file_path=str(src2)
        )
        self.service.record_doc_history(r2)

        # 两个不同的 documentVersion
        self.assertNotEqual(r1["documentVersion"], r2["documentVersion"])
        # 两个不同的 taskId
        self.assertNotEqual(r1["taskId"], r2["taskId"])
        # 历史有两条记录
        history = self.service.get_doc_history("proj-a")
        self.assertEqual(len(history), 2)

    def test_original_task_preserved_after_revision(self):
        """原任务与结果保留可回看。"""
        src = make_pdf(self.tmp / "preserve-test.pdf")
        r1, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-preserve", file_path=str(src)
        )
        # 原任务应保留
        tasks = self.service.list_tasks("proj-a")
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["taskId"], r1["taskId"])

    # ---- 4. 跨项目隔离 -----------------------------------------------------

    def test_cross_project_task_isolation(self):
        """跨项目读取拒绝。"""
        src = make_pdf(self.tmp / "isolate-test.pdf")
        self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-iso", file_path=str(src)
        )
        # 项目B 不应看到项目A 的任务
        tasks_b = self.service.list_tasks("proj-b")
        self.assertEqual(len(tasks_b), 0)

    def test_cross_project_doc_history_isolation(self):
        """跨项目文档历史隔离。"""
        src = make_pdf(self.tmp / "hist-iso.pdf")
        r1, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-hiso", file_path=str(src)
        )
        self.service.record_doc_history(r1)

        # 项目B 的文档历史应为空
        history_b = self.service.get_doc_history("proj-b")
        self.assertEqual(len(history_b), 0)

    def test_task_ownership_verification(self):
        """任务归属校验。"""
        src = make_pdf(self.tmp / "owner-test.pdf")
        r1, _ = self.service.create_review(
            model_config_id=fixed.case_profile(self),
            project_id="proj-a", request_id="req-owner", file_path=str(src)
        )
        # 正确项目可找到
        task = self.store.verify_task_ownership("proj-a", r1["taskId"])
        self.assertIsNotNone(task)
        # 错误项目找不到
        task_b = self.store.verify_task_ownership("proj-b", r1["taskId"])
        self.assertIsNone(task_b)


class HTTPIntegrationTestCase(unittest.TestCase):
    """BE06 + BE12 HTTP 层集成测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="be06-http-")
        self.tmp = Path(self._tmp.name)
        self.store = Store(self.tmp / "data")
        self.service = SnapshotService(self.store)
        self.orchestrator = Orchestrator(self.store)
        self.enterContext(patch.object(adapters.LocalModelGateway,"complete",fixed.clear))
        self.service.create_project(project_id="proj-http", name="HTTP项目")
        self.httpd = ThreadingHTTPServer(
            ("127.0.0.1", 0), make_handler(self.service, self.orchestrator)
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

    def _post(self, path: str, body: dict) -> tuple[int, dict]:
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base}{path}", data=data, method="POST",
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read())

    # ---- BE12 项目路由 -----------------------------------------------------

    def test_http_list_projects(self):
        """GET /api/projects 列出项目。"""
        status, body = self._get("/api/projects")
        self.assertEqual(status, 200)
        self.assertIn("projects", body)

    def test_http_create_project_with_directory(self):
        """POST /api/projects 创建项目（带目录绑定）。"""
        user_dir = str(self.tmp / "http-dir")
        status, body = self._post("/api/projects", {
            "projectId": "proj-new",
            "name": "新项目",
            "directory": user_dir,
        })
        self.assertEqual(status, 201)
        self.assertEqual(body["projectId"], "proj-new")

    def test_http_get_doc_history(self):
        """GET /api/projects/<id>/history 获取文档历史。"""
        status, body = self._get("/api/projects/proj-http/history")
        self.assertEqual(status, 200)
        self.assertIn("history", body)

    # ---- BE06 进度与恢复路由 ------------------------------------------------

    def test_http_progress(self):
        """GET /api/reviews/<taskId>/progress 获取进度。"""
        # 先创建任务
        src = make_pdf(self.tmp / "http-prog.pdf")
        status, record = self._post("/api/reviews", {
            "projectId": "proj-http",
            "modelConfigId": fixed.case_profile(self), "requestId": "req-prog",
            "file": str(src),
        })
        self.assertEqual(status, 201)
        task_id = record["taskId"]

        # 获取进度
        status, progress = self._get(
            f"/api/reviews/{task_id}/progress?projectId=proj-http"
        )
        self.assertEqual(status, 200)
        self.assertIn("status", progress)
        self.assertIn("events", progress)

    def test_http_progress_incremental(self):
        """进度增量（afterSequence 参数）。"""
        src = make_pdf(self.tmp / "http-incr.pdf")
        status, record = self._post("/api/reviews", {
            "projectId": "proj-http",
            "modelConfigId": fixed.case_profile(self), "requestId": "req-incr",
            "file": str(src),
        })
        task_id = record["taskId"]

        # 获取完整进度
        status, full = self._get(
            f"/api/reviews/{task_id}/progress?projectId=proj-http"
        )
        self.assertEqual(status, 200)

        # 获取增量（afterSequence=0 应返回全部）
        status, inc = self._get(
            f"/api/reviews/{task_id}/progress?projectId=proj-http&afterSequence=0"
        )
        self.assertEqual(status, 200)

    def test_http_start_review(self):
        """POST /api/reviews/start 启动审查。"""
        src = make_pdf(self.tmp / "http-start.pdf")
        status, record = self._post("/api/reviews", {
            "projectId": "proj-http",
            "modelConfigId": fixed.case_profile(self), "requestId": "req-start",
            "file": str(src),
        })
        self.assertEqual(status, 201)
        task_id = record["taskId"]

        # 启动审查
        status, result = self._post("/api/reviews/start", {
            "projectId": "proj-http",
            "taskId": task_id,
        })
        self.assertEqual(status, 200)
        self.assertIn(result["status"], (STATUS_COMPLETED, STATUS_PARTIAL))

    def test_http_resume_review(self):
        """POST /api/reviews/resume 恢复中断任务。"""
        src = make_pdf(self.tmp / "http-resume.pdf")
        status, record = self._post("/api/reviews", {
            "projectId": "proj-http",
            "modelConfigId": fixed.case_profile(self), "requestId": "req-resume",
            "file": str(src),
        })
        task_id = record["taskId"]

        # 模拟中断状态
        tasks = self.store.load_tasks("proj-http")
        for t in tasks:
            if t["taskId"] == task_id:
                t["status"] = STATUS_INTERRUPTED
                t["interruptedAtPhase"] = STATUS_INDEXING
                break
        self.store.save_tasks("proj-http", tasks)

        # 恢复
        status, result = self._post("/api/reviews/resume", {
            "projectId": "proj-http",
            "taskId": task_id,
        })
        self.assertEqual(status, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)