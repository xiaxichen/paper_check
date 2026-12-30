"""BE06 任务编排状态与断点恢复。

状态机按契约第 2 节流转：
  queued → indexing → reviewing → aggregating → completed/partial
  任意阶段可 → interrupted（进程中断）→ 校验版本后恢复
  indexing 全不可读 → failed
  reviewing 无可交付 → failed
  aggregating 未落盘 → failed

事件序列 sequence 单调递增（旧事件不覆盖新状态）。
执行记录（unitId/attempt、每单元回执、过期与重复回执单列）。
coverage 统计（已核查单元、受限位置及原因）。
中断恢复：应用退出后按保存点继续，恢复先核对文件版本（SHA-256），
版本不符保留旧任务并提示另建。
仅对未确认位置进行受限补查，不在任务级重复发送整稿。
零发现也完成回执。

持久化：任务与执行记录落盘到 tasks.json（JSON，与 BE02 一致）。
AI 独立审查。保存完成后公布可回查的意见。
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from copy import copy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import diagnostic_log as diag
from . import progress, review_summary
from .ai.chapters import ChapterReview, ReviewPaused
from .adapters import LocalToolPermissionBroker, verified_model_matches

from .models import (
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
    review_model_fields,
)
from .store import PROJECTS_DIR, TASKS_FILE, Store, atomic_write_json, read_json, utc_now_iso
from .local_files import check_id, file_lock, local_path, reading
from .ai.pipeline import ReviewPipeline
from .results import ResultService, assign_ids
from .review_diagnostics import diagnostic

logger = logging.getLogger(__name__)

# 合法状态转换表（契约第 2 节）
VALID_TRANSITIONS: dict[str, set[str]] = {
    STATUS_QUEUED: {STATUS_INDEXING, STATUS_INTERRUPTED, STATUS_FAILED},
    STATUS_INDEXING: {STATUS_REVIEWING, STATUS_INTERRUPTED, STATUS_FAILED},
    STATUS_REVIEWING: {STATUS_AGGREGATING, STATUS_INTERRUPTED, STATUS_FAILED},
    STATUS_AGGREGATING: {STATUS_COMPLETED, STATUS_PARTIAL, STATUS_INTERRUPTED, STATUS_FAILED},
    STATUS_INTERRUPTED: {STATUS_QUEUED, STATUS_INDEXING, STATUS_REVIEWING, STATUS_AGGREGATING, STATUS_FAILED},
    STATUS_COMPLETED: set(),
    STATUS_PARTIAL: set(),
    STATUS_FAILED: set(),
}


def _new_event_id() -> str:
    return f"evt-{uuid.uuid4().hex[:12]}"


@dataclass
class UnitExecution:
    """单个检查单元的执行记录。"""
    unit_id: str
    task_id: str
    document_version: str
    attempt: int = 1
    status: str = "pending"  # pending | running | completed | failed | retry_limit
    started_at: str = ""
    completed_at: str = ""
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "unitId": self.unit_id,
            "taskId": self.task_id,
            "documentVersion": self.document_version,
            "attempt": self.attempt,
            "status": self.status,
            "startedAt": self.started_at,
            "completedAt": self.completed_at,
            "result": self.result,
            "error": self.error,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "UnitExecution":
        return cls(
            unit_id=d.get("unitId", ""),
            task_id=d.get("taskId", ""),
            document_version=d.get("documentVersion", ""),
            attempt=d.get("attempt", 1),
            status=d.get("status", "pending"),
            started_at=d.get("startedAt", ""),
            completed_at=d.get("completedAt", ""),
            result=d.get("result", {}),
            error=d.get("error", ""),
        )


@dataclass
class TaskEvent:
    """任务事件（状态变更、单元完成、中断等）。"""
    event_id: str
    sequence: int
    event_type: str  # status_change | unit_complete | unit_fail | interrupt | resume | retry_limit | zero_findings
    timestamp: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "eventId": self.event_id,
            "sequence": self.sequence,
            "eventType": self.event_type,
            "timestamp": self.timestamp,
            "data": self.data,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "TaskEvent":
        return cls(
            event_id=d.get("eventId", ""),
            sequence=d.get("sequence", 0),
            event_type=d.get("eventType", ""),
            timestamp=d.get("timestamp", ""),
            data=d.get("data", {}),
        )


class Orchestrator:
    """BE06 核心：任务编排状态与断点恢复。

    线程安全：单实例内对状态变更加锁。
    """

    def __init__(self, store: Store, result_service: Any | None = None, *, on_progress=None):
        self.store = store
        self._lock = threading.Lock()
        # A pause request must be able to run while the worker holds _lock.
        self._control_lock = threading.Lock()
        self._pause = threading.Event()
        self._active = None
        # 注入服务或在任务交付时使用本机默认服务。
        self.result_service = result_service
        self.on_progress = on_progress
        self._recover_checkpoints()

    @contextmanager
    def _worker_lease(self, *, startup: bool = False):
        """The OS releases this lock even if the previous kernel died abruptly."""
        with ExitStack() as stack:
            try:
                stack.enter_context(file_lock(self.store.root / ".review.lock"))
            except (BlockingIOError, PermissionError):
                if not startup:
                    raise ApiError(ErrorCode.INVALID_REQUEST, "其他内核正在审查，请稍后重试", 409)
                yield False
                return
            yield True

    @property
    def _active_file(self) -> Path:
        return self.store.root / ".active-review.json"

    def _recover_checkpoints(self) -> None:
        """匹配独占执行实例遗留的任务标识、版本和最近计时保存点。"""
        with self._worker_lease(startup=True) as acquired:
            file = self._active_file
            if not acquired or file.is_symlink() or not file.is_file():
                return
            try:
                marker = read_json(file)
                if not isinstance(marker, dict):
                    return
                project_id = check_id(marker.get("projectId"), "projectId")
                task_id = check_id(marker.get("taskId"), "taskId")
                root = self.store.root
                project = root / PROJECTS_DIR / project_id
                tasks = project / TASKS_FILE
                if (project.parent != root / PROJECTS_DIR or tasks.resolve() != tasks or not tasks.is_file()
                        or self.store.resolve_project_dir(project_id) != project):
                    return
                task = self.store.verify_task_ownership(project_id, task_id)
                if (task and task["projectId"] == project_id
                        and marker.get("documentVersion", task["documentVersion"]) == task["documentVersion"]
                        and task.get("status") in (STATUS_INDEXING, STATUS_REVIEWING, STATUS_AGGREGATING)):
                    progress.recover_time(task, marker)
                    task["interruptedAtPhase"] = task["status"]
                    task["interruptedAt"] = utc_now_iso()
                    task["interruptReason"] = "上次内核退出，待校验快照后恢复"
                    self._transition(task, STATUS_INTERRUPTED, task["interruptReason"])
                    self._save_task(project_id, task)
                file.unlink(missing_ok=True)
            except (ApiError, OSError, KeyError, ValueError, TypeError, AttributeError, RuntimeError, OverflowError):
                # One broken checkpoint must not block the rest of the user's history.
                logger.warning("上次审查保存点暂时无法恢复，其余历史记录仍可打开。")

    def _run_with_checkpoint(self, project_id: str, task: dict) -> None:
        """Only clear the marker on ordinary exit, after saving the terminal state."""
        from .review_scope import require_permission
        require_permission(task)
        atomic_write_json(self._active_file, {
            "projectId": project_id, "taskId": task["taskId"], "documentVersion": task["documentVersion"],
        })
        profile = task.get("modelConfigId")
        with (diag.context(taskRef=diag.ref(task["taskId"]), profileRef=diag.ref(profile)),
              diag.step("review.task") as info, progress.running(task, self._active_file) as clock):
            with self._control_lock:
                self._pause.clear()
                self._active = task
            try:
                self._run_orchestration(project_id, task)
            except ReviewPaused:
                with diag.step("review.pause") as paused:
                    self._handle_interrupt(project_id, task, "已按请求暂停，已完成的检查和分组回执均已保留",
                                           interrupt_kind=clock.pause or "manual")
                    paused["status"] = task["status"]
            except Exception as exc:
                self._handle_interrupt(project_id, task, str(exc))
                info["status"] = task["status"]
                raise
            finally:
                with self._control_lock:
                    self._active = None
                    self._pause.clear()
            info["status"] = task["status"]
            if task["status"] == STATUS_INTERRUPTED:
                info["outcome"] = "cancelled"
            elif task["status"] in (STATUS_FAILED, STATUS_PARTIAL):
                info["outcome"] = task["status"]
                review = task.get("coverage", {}).get("modelReview")
                if isinstance(review, dict) and isinstance(review.get("diagnostic"), dict):
                    info["code"] = diagnostic(review["diagnostic"].get("code"))["code"]
            if isinstance(task.get("findings"), list):
                info["count"] = len(task["findings"])
        self._active_file.unlink(missing_ok=True)

    def request_interrupt(self, project_id: str, task_id: str, interrupt_kind: str = "manual") -> dict:
        """Only the worker writes task history, once all in-flight work has drained."""
        if interrupt_kind not in ("manual", "exit"):
            raise ApiError(ErrorCode.INVALID_REQUEST, "请选择暂停审查或暂停后退出。")
        with self._control_lock:
            task = self._active
            if (not task or task["projectId"] != project_id or task["taskId"] != task_id
                    or task["status"] not in (STATUS_INDEXING, STATUS_REVIEWING)):
                raise ApiError(ErrorCode.INVALID_REQUEST, "该任务当前没有可暂停的审查阶段。", 409)
            progress.request_pause(task, interrupt_kind)
            self._pause.set()
            return {"projectId": project_id, "taskId": task_id, "status":task["status"], "accepted": True,
                    "documentVersion": task["documentVersion"], "progress": progress.snapshot(task)}

    def _pause_if_requested(self):
        if self._pause.is_set():
            raise ReviewPaused()

    # ---- 任务加载与保存 ---------------------------------------------------

    def _load_task(self, project_id: str, task_id: str) -> dict:
        if not self.store.resolve_project_dir(project_id):
            raise ApiError(ErrorCode.PROJECT_NOT_FOUND, "当前项目不存在", 404)
        tasks = self.store.load_tasks(project_id)
        task = next((t for t in tasks if t["taskId"] == task_id), None)
        if task is None:
            raise ApiError(ErrorCode.NOT_FOUND, f"任务不存在：{task_id}", 404)
        return task

    def _save_task(self, project_id: str, task: dict) -> None:
        task["progress"] = progress.snapshot(task)
        self.store.replace_task(project_id, task)
        progress.committed(task)
        if self.on_progress:
            try:
                self.on_progress(task)
            except Exception:
                logger.warning("进度提醒暂未保存，审查任务已保存。")

    def _next_sequence(self, task: dict) -> int:
        """获取下一个单调递增的事件序号。"""
        events = task.get("events", [])
        if not events:
            return task.get("sequence", 0) + 1
        max_seq = max(task.get("sequence", 0), max(e.get("sequence", 0) for e in events))
        return max_seq + 1

    def _append_event(self, task: dict, event_type: str, data: dict[str, Any] | None = None) -> TaskEvent:
        """追加事件，sequence 单调递增。"""
        seq = self._next_sequence(task)
        event = TaskEvent(
            event_id=_new_event_id(),
            sequence=seq,
            event_type=event_type,
            timestamp=utc_now_iso(),
            data=data or {},
        )
        task.setdefault("events", []).append(event.to_dict())
        task["sequence"] = seq
        return event

    def _transition(self, task: dict, new_status: str, reason: str = "",
                    *, interrupt_kind: str = "unexpected") -> None:
        """状态转换，校验合法性。"""
        old_status = task.get("status", STATUS_QUEUED)
        valid = VALID_TRANSITIONS.get(old_status, set())
        if new_status not in valid:
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                f"非法状态转换：{old_status} → {new_status}。允许的目标：{sorted(valid)}",
            )
        self._append_event(task, "status_change", {
            "from": old_status,
            "to": new_status,
            "reason": reason,
        })
        progress.transition(task, new_status,
                            interrupt_kind=interrupt_kind if new_status == STATUS_INTERRUPTED else None)
        task["status"] = new_status
        if new_status == STATUS_FAILED:
            task["failureReason"] = reason
            task.setdefault("coverage", {}).update(failedAt=old_status, failureReason=reason)

    # ---- 执行记录管理 -----------------------------------------------------

    def _get_executions(self, task: dict) -> list[dict]:
        return task.get("executions", [])

    def _set_executions(self, task: dict, executions: list[dict]) -> None:
        task["executions"] = executions

    def _find_execution(self, executions: list[dict], unit_id: str) -> dict | None:
        for ex in executions:
            if ex.get("unitId") == unit_id:
                return ex
        return None

    # ---- coverage 统计 ----------------------------------------------------

    def _compute_coverage(self, task: dict) -> dict[str, Any]:
        """计算 coverage：已核查单元数、受限位置及原因。"""
        executions = self._get_executions(task)
        total_units = len(executions)
        completed_units = sum(1 for e in executions if e.get("status") == "completed")
        failed_units = [
            e for e in executions if e.get("status") in ("failed", "retry_limit")
        ]
        restricted = []
        for e in failed_units:
            restricted.append({
                "unitId": e.get("unitId", ""),
                "reason": e.get("error", "unknown"),
                "attempts": e.get("attempt", 0),
            })

        # 合并解析阶段的 coverage
        parse_coverage = task.get("coverage", {})
        result = {
            "totalUnits": total_units,
            "completedUnits": completed_units,
            "pendingUnits": sum(1 for e in executions if e.get("status") in ("pending", "running")),
            "failedUnits": len(failed_units),
            "restrictedUnits": restricted,
        }
        # 保留解析阶段 coverage 的字段
        for k, v in parse_coverage.items():
            if k not in result:
                result[k] = v
        return result

    # ---- 文件版本校验（恢复前必核） ---------------------------------------

    def _verify_snapshot_sha256(self, task: dict) -> tuple[bool, str]:
        """核对快照文件 SHA-256 是否与任务记录一致。

        版本不符时保留旧任务并提示另建（契约 §2 约束）。
        """
        snap_path = task.get("snapshotPath", "")
        expected_sha = task.get("sourceSha256", "")
        if not snap_path or not expected_sha:
            return False, "任务记录缺少快照路径或校验和"
        snap = local_path(snap_path)
        folder = self.store.snapshots_dir(task["projectId"]) / check_id(task["documentVersion"], "documentVersion")
        if snap.parent != folder or snap.resolve()!=snap:
            return False, "稿件快照位置与当前任务版本不符"
        if not snap.exists():
            return False, "快照文件不存在，请重新选稿。"
        digest = hashlib.sha256()
        with reading(snap) as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        actual_sha = digest.hexdigest()
        if actual_sha != expected_sha:
            return False, f"快照 SHA-256 不匹配：期望 {expected_sha[:16]}…，实际 {actual_sha[:16]}…"
        return True, ""

    # ---- 公共接口：启动编排 ------------------------------------------------

    def start_review(self, project_id: str, task_id: str) -> dict:
        """启动审查任务：queued → indexing → reviewing → aggregating → completed/partial。

        同步执行（V1 本机服务，单任务单线程）。
        中断时保存保存点，恢复时按保存点继续。
        """
        with self._lock, self._worker_lease():
            task = self._load_task(project_id, task_id)

            # 旧任务必须经过 resume_review 的快照、模型和本轮权限校验。
            if task["status"] == STATUS_INTERRUPTED:
                raise ApiError(ErrorCode.INVALID_REQUEST, "本轮已中断，请选择「继续审查」并核对原模型。", 409)
            if task["status"] != STATUS_QUEUED:
                raise ApiError(
                    ErrorCode.INVALID_REQUEST,
                    f"任务当前状态为 {task['status']}，无法启动审查",
                )

            if task.get("pdfVision") is True and (task.get("format") != "pdf" or not verified_model_matches(task)):
                raise ApiError(ErrorCode.INVALID_REQUEST, "请重新选择并验证本轮支持 PDF 读图的原模型。")
            if task.get("recheckOf") and not verified_model_matches(task):
                raise ApiError(ErrorCode.INVALID_REQUEST, "本轮模型已失效，请重新选择并验证原模型。")
            self._run_with_checkpoint(project_id, task)
            return task

    def _run_orchestration(self, project_id: str, task: dict) -> None:
        """执行完整编排流程。"""
        # 如果是从 interrupted 恢复，先校验版本
        if task["status"] == STATUS_INTERRUPTED:
            ok, reason = self._verify_snapshot_sha256(task)
            if not ok:
                self._append_event(task, "resume_failed", {"reason": reason})
                self._save_task(project_id, task)
                raise ApiError(
                    ErrorCode.INVALID_REQUEST,
                    f"恢复失败：{reason}。请另建任务。",
                )
            # 恢复到中断前的阶段
            resume_phase = task.get("interruptedAtPhase", STATUS_INDEXING)
            self._transition(task, resume_phase, "恢复中断任务")
            task.pop("interruptReason", None)
            self._save_task(project_id, task)
        else:
            self._transition(task, STATUS_INDEXING, "开始索引")
            self._save_task(project_id, task)

        # Phase 1: indexing
        if task["status"] == STATUS_INDEXING:
            self._phase_indexing(project_id, task)

        # Phase 2: reviewing
        if task["status"] == STATUS_REVIEWING:
            self._pause_if_requested()
            pipeline = self._phase_reviewing(project_id, task)
        else:
            pipeline = None

        # Phase 3: aggregating
        if task["status"] == STATUS_AGGREGATING:
            self._phase_aggregating(project_id, task, pipeline)

        self._save_task(project_id, task)

    def _phase_indexing(self, project_id: str, task: dict) -> None:
        """索引阶段：调用 BE03/BE04 解析器。"""
        task_id = task["taskId"]
        document_version = task["documentVersion"]
        fmt = task.get("format", "pdf")

        try:
            ok, reason = self._verify_snapshot_sha256(task)
            if not ok:
                raise ApiError(ErrorCode.INVALID_REQUEST,reason)
            if fmt == "pdf":
                from .pdfparse import PDFParseEngine
                engine = PDFParseEngine(self.store)
            else:
                from .docxparse import DocxParseEngine
                engine = DocxParseEngine(self.store)

            last_saved = 0

            def pages_read(processed, total, restricted):
                # 快速连续解析时合并写盘，大稿按实际完成的页数刷新。
                nonlocal last_saved
                now = time.monotonic()
                if total > 10 and processed not in (0, 1, total) and now - last_saved < .25:
                    return
                last_saved = now
                progress.update(task, unit="pages", total=total, completed=processed-restricted,
                                restricted=restricted)
                self._append_event(task, "pages_read", {"processed": processed, "total": total})
                self._save_task(project_id, task)

            index = engine.parse_document(
                snapshot_path=task["snapshotPath"],
                project_id=project_id,
                document_version=document_version,
                task_id=task_id,
                **({"on_pages": pages_read} if fmt == "pdf" else
                   {"full_review": bool(task.get("fullReview")),
                    "word_tables_version": task.get("wordTablesVersion", 1),
                    **({"word_image_text": True} if task.get("wordImageText") and task.get("fullReview") else {})}),
            )
            task["coverage"] = index.coverage
            if (not index.coverage.get("readablePageCount", index.coverage.get("okPageCount"))
                    and not (fmt=="pdf" and task.get("pdfVision") is True and index.pages
                             and any(p.status!="failed" for p in index.pages))):
                raise ApiError(ErrorCode.INVALID_REQUEST, "整稿没有可读取内容，请检查文件后重试")
            self._append_event(task, "indexing_complete", {
                "totalPages": index.totalPageCount,
                "restrictedPages": len(index.coverage.get("restrictedPages", [])),
            })
            self._transition(task, STATUS_REVIEWING, "索引完成，进入审查")
            progress.update(task, phase="local", step="locating")
            task["coverage"] = self._compute_coverage(task)
            self._save_task(project_id, task)
        except Exception as exc:
            self._append_event(task, "indexing_failed", {"error": str(exc)})
            self._transition(task, STATUS_FAILED, f"索引失败：{exc}")
            self._save_task(project_id, task)
            raise

    def _phase_reviewing(self, project_id: str, task: dict) -> ReviewPipeline:
        """每轮只运行已授权的模型任务。恢复时只接受本轮同版本的 AI 回执。"""
        pipeline = ReviewPipeline(self.store, task)
        if task.get("materials"):
            self._read_materials(project_id, task, pipeline)

        def persist_chapter(kind, detail):
            if pipeline.vision:
                pipeline.vision.progress()
            role = detail.get("role") or detail.get("agentId", "").partition("-")[0]
            if role == "vision" and pipeline.vision:
                current = task["coverage"].setdefault("modelReview", {})
                current["calls"] = max(current.get("calls", 0), pipeline.vision.meter.count())
            if role in ("vision", "semantic"):
                group = task["coverage"]["chapterReview"][role]
                # 恢复正文复核时会先加载已保存的读图回执，避免短暂退回读图。
                restored = (role == "vision" and task["progress"]["step"] == "semantic"
                            and group["reused"] + group["restricted"] + group["skipped"] == group["total"])
                if not restored:
                    # FullReview has already counted actual sends, excluding local preparation failures.
                    single_text = role == "semantic" and not pipeline.vision and group["total"] == 1
                    progress.update(task, phase="ai", step=role, unit=None if single_text else "batches",
                                    total=None if single_text else group["total"], completed=group["completed"],
                                    restricted=group["restricted"], skipped=group["skipped"],
                                    reused=group["reused"], planAdjusted=bool(
                                        role == "semantic" and pipeline.vision
                                        and pipeline.vision.coverage.get("planAdjusted")))
            else:
                progress.update(task)
            self._append_event(task, kind, detail)
            self._save_task(project_id, task)

        pipeline.dispatcher = ChapterReview(task, pipeline.path.parent, persist_chapter, self._pause.is_set)
        if not any(u.text.strip() and not u.unread for u in pipeline.doc.units) and not (
                pipeline.vision and pipeline.vision.plan):
            self._transition(task, STATUS_FAILED, "整稿没有可审查文字或表格")
            self._save_task(project_id, task)
            raise ApiError(ErrorCode.INVALID_REQUEST, "整稿没有可审查文字或表格")

        prior = next((e for e in self._get_executions(task)
                      if e.get("unitId") == "semantic" and e.get("status") == "completed"
                      and e.get("documentVersion") == task["documentVersion"]
                      and e.get("taskId") == task["taskId"]
                      and e.get("result", {}).get("direction") == "semantic"), None)
        task["coverage"]["modelCallLimit"] = task["modelCallLimit"]
        task["coverage"].setdefault("modelReview", {"status": "pending", "calls": 0, "reason": ""})
        self._set_executions(task, [prior or UnitExecution(
            "semantic", task["taskId"], task["documentVersion"]).to_dict()])
        task["coverage"] = self._compute_coverage(task)
        task["coverage"]["permissions"] = LocalToolPermissionBroker().permission_snapshot(
            task["taskId"], pdf_vision=pipeline.vision is not None)
        if task.get("materials") and len(task["materials"]["files"])>1:
            task["coverage"]["permissions"].update(policy="readonly-report-and-selected-evidence",
              materialFingerprint=task["materials"]["fingerprint"], materialCount=len(task["materials"]["files"])-1)
        self._save_task(project_id, task)

        self._pause_if_requested()
        if not prior:
            step = "vision" if pipeline.vision and pipeline.vision.plan else "semantic"
            progress.update(task, phase="ai", step=step)
            self._append_event(task, "ai_started", {"step": step})
            self._save_task(project_id, task)
            prior = self._execute_model(task, pipeline)
            self._set_executions(task, [prior])
        model = prior["result"]["modelReview"]
        task["coverage"]["modelReview"] = model
        task["coverage"] = self._compute_coverage(task)
        progress.update(task)
        self._save_task(project_id, task)
        if prior["status"] != "completed" or model.get("status") == "failed" or model.get("allRequestsFailed"):
            reason = model.get("reason") or "没有收到有效的模型答复，请检查模型配置后重试。"
            with self._control_lock:
                self._transition(task, STATUS_FAILED, "本轮 AI 审查未能完成。" + reason)
            self._save_task(project_id, task)
            return pipeline
        self._append_event(task, "reviewing_complete", {
            "totalUnits": 1, "completedUnits": 1, "failedUnits": 0,
            "hasFindings": bool(prior["result"].get("findings")),
        })
        with self._control_lock:
            self._pause_if_requested()
            self._transition(task, STATUS_AGGREGATING, "审查完成，进入汇总")
        # Reserve the same ID across a crash between the two atomic writes
        # (results/<id>.json, then tasks.json). Keep it private until delivery.
        task["pendingResultId"] = f"result-{uuid.uuid4().hex[:12]}"
        self._save_task(project_id, task)
        return pipeline

    def _execute_model(self, task: dict, pipeline: ReviewPipeline) -> dict:
        """The model runner owns the call budget and retries. Never replay a whole manuscript here."""
        from .ai.full_review import FullReview
        from .review_scope import require_permission
        from .triage import capture

        record = UnitExecution("semantic", task["taskId"], task["documentVersion"],
                               status="running", started_at=utc_now_iso())
        with diag.context(unit="semantic", attempt=1), diag.step("review.unit") as info:
            try:
                self._pause_if_requested()
                require_permission(task)
                with pipeline.dispatcher.scope():
                    visual = {}
                    if pipeline.vision:
                        try:
                            _, visual = pipeline.vision.review()
                        finally:
                            meter = task["coverage"].setdefault("modelReview", {})
                            meter["calls"] = max(meter.get("calls", 0), pipeline.vision.meter.count())
                    if task["progress"]["step"] != "semantic":
                        progress.update(task, phase="ai", step="semantic")
                        self._save_task(task["projectId"], task)
                    self._pause_if_requested()
                    runner = FullReview(pipeline, task)
                    issue = visual.get("diagnostic") or {}
                    if issue.get("code") in {"http_401","http_402","http_403","thinking_rejected"}:
                        runner.stop = issue.get("title") or "请检查模型服务。"
                    result, meta = runner.run()
                capture(self.store, task, pipeline, meta)
                receipt = result.to_dict()
                if receipt.get("direction") != "semantic" or not task["coverage"].get("fullReview"):
                    raise ValueError("缺少模型审查记录")
            except ReviewPaused:
                raise
            except Exception as exc:
                # Never persist arbitrary upstream text or file paths in task records.
                logger.warning("AI 审查未能交付，异常类型 %s", type(exc).__name__)
                last = task["coverage"].get("modelReview", {})
                meta = {"status":"failed", "calls":last.get("calls",0),
                        "reason":"审查记录未能完整保存，请检查模型及存储后另开一轮。"}
                receipt = {"direction":"semantic","findings":[]}
            failed = meta.get("status") not in ("completed","partial") or meta.get("allRequestsFailed")
            record.status = "failed" if failed else "completed"
            record.completed_at = utc_now_iso()
            record.result = {**receipt, "modelReview":meta}
            if failed:
                record.error = meta.get("reason") or "没有收到可核对的模型答复。"
            count = len(receipt["findings"])
            info.update(count=count, status=record.status,
                        outcome="failed" if failed else ("partial" if meta["status"] == "partial" else "ok"))
            if meta.get("diagnostic"):
                info["code"] = diagnostic(meta["diagnostic"].get("code"))["code"]
            self._append_event(task, "unit_fail" if failed else "unit_complete", {
                "unitId":"semantic", "attempt":1, "calls":meta.get("calls",0), "findingsCount":count,
            })
        return record.to_dict()

    def _read_materials(self, project_id, task, pipeline):
        from .ai.material_review import MaterialReview
        last = 0
        def record(number, total):
            nonlocal last
            now = time.monotonic()
            if number == total or now-last > .35:
                self._append_event(task,"materials_read",{"processed":number,"total":total})
                self._save_task(project_id,task)
                last = now
        pipeline.materials = MaterialReview(pipeline,task,self._pause_if_requested,record)

    def _phase_aggregating(self, project_id: str, task: dict,
                           pipeline: ReviewPipeline | None = None) -> None:
        """核实引用位置，保存成功后再公布结果。"""
        if pipeline is None:
            pipeline = ReviewPipeline(self.store, task)
            if task.get("materials"):
                self._read_materials(project_id,task,pipeline)
        results = [e["result"] for e in self._get_executions(task)
                   if e["status"] == "completed" and e.get("result", {}).get("direction") == "semantic"
                   and e.get("unitId") == "semantic" and e.get("taskId") == task["taskId"]
                   and e.get("documentVersion") == task["documentVersion"]]
        if not results:
            # 早期版本在汇总前中断，旧占位回执需要重跑。
            self._transition(task, STATUS_FAILED, "缺少可回查的审查记录，请重新提交")
            return
        coverage = self._compute_coverage(task)
        if (pipeline.vision and coverage.get("pdfVision",{}).get("status")=="partial" and
                coverage.get("modelReview",{}).get("status")=="completed"):
            coverage["modelReview"].update(status="partial",reason=coverage["pdfVision"]["reason"])
        summary = pipeline.aggregate(results, coverage)
        coverage = task["coverage"] = summary["coverage"]
        limitations = [
            f"第 {page['pageNo']} 页受限：" + "、".join(
                r.get("detail") or r.get("reason", "未读") for r in page.get("reasons", [])
            ) for page in coverage.get("restrictedPages", [])
        ]
        limitations.extend(f"{u['unitId']} 未完成" for u in coverage["restrictedUnits"])
        material_gaps = coverage.get("materials",{}).get("limited",[])
        if material_gaps:
            limitations.append(f"{len(material_gaps)} 项关联材料读取或核对受限，请查看材料范围。")
        model = coverage.get("modelReview", {})
        if (any(r["direction"] == "semantic" for r in results)
                and model.get("status") != "completed"):
            limitations.append("AI 仍有未核实的内容。" + (model.get("reason") or "模型服务不可用"))
        if summary.get("counts",{}).get("dropped") or coverage.get("unverifiedEvidence"):
            limitations.append("部分证据未能回查")
        if task.get("fullReview"):
            full = coverage.setdefault("fullReview", dict(status="partial", items=[], groups={},
                candidates=[], gaps=[], excluded=[], calls=model.get("calls",0)))
            if limitations:
                full["status"] = "partial"
                for reason in limitations:
                    if reason.startswith("AI 仍有未核实的内容") and full["items"]:
                        continue
                    full["gaps"].append({"location": "整轮核查", "reason": reason})
            elif full["status"] != "complete":
                limitations.append("本轮还有待核对的位置。")
        status = STATUS_PARTIAL if limitations else STATUS_COMPLETED
        result_id = task.get("resultId") or task.get("pendingResultId") or f"result-{uuid.uuid4().hex[:12]}"
        service = self.result_service or ResultService(self.store)
        # 重开内核时，进度和结果指针应通过同一个当前存储实例提交。
        if type(service) is ResultService and service.store is not self.store and service.store.root == self.store.root:
            service = copy(service)
            service.store = self.store
        try:
            # A crash can leave a fully written result before tasks.json gets its
            # pointer. Recover that exact, verified result without overwriting it.
            pending = task.get("pendingResultId")
            if task.get("resultId") or (pending and (self.store.results_dir(project_id) / f"{result_id}.json").is_file()):
                finalized = service.reload(project_id, result_id)
                if (finalized["taskId"] != task["taskId"]
                        or finalized["documentVersion"] != task["documentVersion"]
                        or finalized["projectId"] != project_id
                        or finalized["resultId"] != result_id
                        or finalized["status"] not in (STATUS_COMPLETED, STATUS_PARTIAL)
                        or not isinstance(finalized.get("findings"), list)
                        or finalized.get("findingsCount") != len(finalized["findings"])):
                    raise ApiError(ErrorCode.INVALID_REQUEST, "已保存的结果归属不符")
                status = finalized["status"]
                task["coverage"] = finalized["coverage"]
            else:
                finalized = service.finalize(
                    project_id=project_id, document_version=task["documentVersion"],
                    task_id=task["taskId"], result_id=result_id,
                    findings=summary["findings"], coverage=coverage,
                    restricted_note="；".join(limitations), task_status=status,
                    locator_query=pipeline.query,
                )
        except Exception as exc:
            reason = "结果固化校验失败" if isinstance(exc, ApiError) else "结果保存失败"
            self._append_event(task, "results_finalize_failed", {"error": reason})
            task.pop("resultId", None)
            self._transition(task, STATUS_FAILED, reason)
            return
        task.pop("pendingResultId", None)
        task["resultId"] = result_id
        task["finalizedAt"] = utc_now_iso()
        # Task history and the versioned BE07 result must expose the same IDs.
        task["findings"] = finalized.get("findings") if "findings" in finalized else assign_ids(summary["findings"])
        task["restrictedNote"] = finalized.get("restrictedNote", "；".join(limitations))
        self._append_event(task, "results_finalized", {
            "resultId": result_id, "findingsCount": finalized["findingsCount"],
        })
        self._transition(task, status, "部分范围受限" if limitations else "审查已完成")
        if task.get("archive"):
            from .project_outputs import file_result
            file_result(self.store,task)
        self._append_event(task, "aggregating_complete", {
            "totalFindings": len(task["findings"]), "status": status,
        })

    # ---- 中断处理 ---------------------------------------------------------

    def _handle_interrupt(self, project_id: str, task: dict, reason: str,
                          *, interrupt_kind: str = "unexpected") -> None:
        """处理中断：保存当前进度，标记 interrupted。"""
        try:
            current_phase = task.get("status", STATUS_QUEUED)
            if current_phase in (STATUS_COMPLETED, STATUS_PARTIAL, STATUS_FAILED, STATUS_INTERRUPTED):
                return
            if current_phase == STATUS_QUEUED:
                current_phase = STATUS_INDEXING

            # 记录中断信息
            task["interruptedAt"] = utc_now_iso()
            task["interruptedAtPhase"] = current_phase
            task["interruptReason"] = reason

            # 尝试转换到 interrupted 状态
            self._transition(task, STATUS_INTERRUPTED, reason, interrupt_kind=interrupt_kind)

            self._append_event(task, "interrupt", {
                "reason": reason,
                "phase": current_phase,
                "interruptKind": interrupt_kind,
            })
            self._save_task(project_id, task)
            logger.info("任务 %s 中断：%s", task["taskId"], reason)
        except Exception as exc:
            # 保留运行标记供重开恢复，暂停保存失败时请求方应收到错误。
            logger.exception("中断处理失败：task=%s", task.get("taskId", "?"))
            raise ApiError(ErrorCode.IO_ERROR, "审查进度保存失败，请检查本机存储后重开软件。", 500) from exc

    def handle_external_interrupt(self, project_id: str, task_id: str, reason: str) -> dict:
        """外部中断（如进程退出）：保存保存点。"""
        with self._lock:
            task = self._load_task(project_id, task_id)
            self._handle_interrupt(project_id, task, reason)
            return task

    # ---- 恢复接口 ---------------------------------------------------------

    def resume_review(self, project_id: str, task_id: str, model_config_id: str | None = None) -> dict:
        """恢复中断的任务。

        恢复先核对文件版本（SHA-256），版本不符保留旧任务并提示另建。
        """
        with self._lock, self._worker_lease():
            task = self._load_task(project_id, task_id)

            if task["status"] != STATUS_INTERRUPTED:
                raise ApiError(
                    ErrorCode.INVALID_REQUEST,
                    f"任务当前状态为 {task['status']}，仅 interrupted 状态可恢复",
                )

            # 校验版本
            ok, reason = self._verify_snapshot_sha256(task)
            if not ok:
                self._append_event(task, "resume_rejected", {"reason": reason})
                self._save_task(project_id, task)
                raise ApiError(
                    ErrorCode.INVALID_REQUEST,
                    f"恢复被拒绝：{reason}。请另建任务。",
                )

            # Volatile credential IDs can change across launches. Resume only
            # when the user explicitly reselected the exact same endpoint/model.
            previous_id = task.get("modelConfigId") or ""
            if previous_id == "server-env" or previous_id.startswith("session-"):
                from .adapters import model_binding
                active = model_config_id or previous_id
                binding = model_binding(active)
                needs_verified = task.get("pdfVision") is True or task.get("recheckOf")
                if (not binding or task.get("modelBinding") != binding or
                        (needs_verified and not verified_model_matches({**task, "modelConfigId": active}))):
                    raise ApiError(ErrorCode.INVALID_REQUEST,
                                   "请重新选择本轮原有的模型和服务地址。任务已保留，尚未发送稿件。")
                if active != previous_id:
                    task["modelConfigId"] = active
                    self._append_event(task, "model_reconnected", {"sameDestination": True})
                    self._save_task(project_id, task)
            # 恢复执行
            self._run_with_checkpoint(project_id, task)
            return task

    # ---- 进度查询 ---------------------------------------------------------

    def get_progress(self, project_id: str, task_id: str, after_sequence: int = 0) -> dict[str, Any]:
        """获取任务进度。

        after_sequence：上次事件序号，只返回该序号之后的事件（增量）。
        """
        task = self._load_task(project_id, task_id)
        events = task.get("events", [])

        # 增量：只返回 after_sequence 之后的事件
        if after_sequence > 0:
            events = [e for e in events if e.get("sequence", 0) > after_sequence]

        executions = self._get_executions(task)
        coverage = task.get("coverage", {})

        return {
            "projectId": task.get("projectId", ""),
            "taskId": task.get("taskId", ""),
            "documentVersion": task.get("documentVersion", ""),
            "status": task.get("status", ""),
            "sequence": task.get("sequence", 1),
            "progress": progress.snapshot(task),
            "interruptReason": task.get("interruptReason"),
            "failureReason": task.get("failureReason"),
            "events": events,
            "coverage": review_summary.progress_coverage(coverage),
            **review_summary.summary(task),
            "executionSummary": {
                "total": len(executions),
                "completed": sum(1 for e in executions if e.get("status") == "completed"),
                "failed": sum(1 for e in executions if e.get("status") in ("failed", "retry_limit")),
                "pending": sum(1 for e in executions if e.get("status") in ("pending", "running")),
            },
            "findingsCount": len(task.get("findings", [])),
            "resultId": task.get("resultId"),
            **({"archive": task["archive"]} if task.get("archive") else {}),
            **review_model_fields(task),
        }

    # ---- BE07 固化接口 ---------------------------------------------------------
