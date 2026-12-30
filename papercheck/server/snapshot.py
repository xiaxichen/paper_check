"""BE02 单文件快照与只读隔离（R01、R03、R04、R20、R22）。

受理「创建审查」请求：校验项目、文件数量、真实格式、可读性与资源上限，
为单份有效稿创建 taskId 与只读快照（复制 + SHA-256 + 权限 0444），
以 documentVersion 标识稿件版本。同项目同 requestId 重发返回原任务；
同一请求号改指另一份稿件时返回冲突，提示另建请求。

原件保护：全程只读打开源文件；快照复制前记录原件 SHA-256，
复制后复核原件未变化；任何流程不得写原件（TL02 §2.1、§6 放行约束）。
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import uuid
from contextlib import ExitStack, suppress
from pathlib import Path

from . import progress
from .local_files import (
    WINDOWS, check_id as _check_id, local_path, publish_file, reading, remove_owned, storage_error,
)
from .models import (
    STATUS_QUEUED,
    STATUS_INDEXING,
    STATUS_COMPLETED,
    STATUS_PARTIAL,
    STATUS_FAILED,
    ApiError,
    ErrorCode,
    TaskRecord,
    review_model_fields,
)
from .store import Store, atomic_write_json, read_json, utc_now_iso
from .adapters import model_task_fields, verified_model_matches

# ---- 常量与默认值 ----------------------------------------------------------
# 服务形态、只读快照、虚拟环境等按 TL02-接入与隔离方案评审 §1.1、§2.1 执行。
# 数值为工程默认，TL02 未另行规定，如有异议由 TL 登记变更。

MAX_FILE_BYTES = 200 * 1024 * 1024          # 单文件资源上限 200 MiB
COPY_CHUNK = 1024 * 1024                     # 1 MiB 分块复制

SUPPORTED_FORMATS = {"pdf", "docx"}
MAGIC_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    # 扩展名 -> 文件头魔数。防伪装格式（R01 明确错误状态）。
    "pdf": (b"%PDF-",),
    "docx": (b"PK\x03\x04",),  # OOXML 为 ZIP 容器
}

def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex}"


def sha256_of_file(path: Path) -> str:
    digest = hashlib.sha256()
    with reading(path) as fh:
        total = 0
        for chunk in iter(lambda: fh.read(COPY_CHUNK), b""):
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                raise ApiError(ErrorCode.TOO_LARGE, "原稿超过 200 MiB，请重新选稿。")
            digest.update(chunk)
    return digest.hexdigest()


def _file_stamp(path: Path) -> tuple[int, ...]:
    """A cheap final check for replacement or modification after hashing."""
    info = path.lstat()
    extra = info.st_birthtime_ns if WINDOWS else info.st_ctime_ns
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, extra


def detect_format(source: Path) -> str:
    """按扩展名 + 文件头魔数判定真实格式；伪装格式返回 unsupported_format。"""
    suffix = source.suffix.lower().lstrip(".")
    if suffix not in SUPPORTED_FORMATS:
        raise ApiError(
            ErrorCode.UNSUPPORTED_FORMAT,
            f"不支持的文件格式：.{suffix or '(无扩展名)'}。请选择 PDF、DOC 或 DOCX 文件",
        )
    with reading(source) as fh:
        head = fh.read(8)
    for magic in MAGIC_SIGNATURES[suffix]:
        if head.startswith(magic):
            return suffix
    if suffix == "pdf":
        raise ApiError(ErrorCode.CORRUPT_FILE, "文件头不是 PDF（%PDF-），疑似伪装或损坏文件")
    raise ApiError(ErrorCode.CORRUPT_FILE, "文件头不是 DOCX/OOXML（PK 容器），疑似伪装或损坏文件")


def _validate_source(path_text: str) -> Path:
    """数量（单文件）、存在性、可读性校验。多份与目录给明确错误（R01/R18）。"""
    if not isinstance(path_text, str) or not path_text.strip() or "\x00" in path_text:
        raise ApiError(ErrorCode.INVALID_REQUEST, "file 必须是非空的单一文件路径")
    # 文件和上级目录都可含逗号、分号。优先将现有路径作为一个整体处理。
    multiple = (path_text.lstrip().startswith("[") and path_text.rstrip().endswith("]")
                or re.search(r"\.(?:docx?|pdf)\s*[,;]\s*\S.*\.(?:docx?|pdf)$", path_text, re.I))
    try:
        source = local_path(path_text)
        if not WINDOWS:
            source = source.resolve(strict=True)
        if stat.S_ISDIR(source.lstat().st_mode):
            raise ApiError(ErrorCode.DIRECTORY_INPUT, "请选择单一稿件文件，当前选中的是目录。")
        # os.access 和 Unix 权限位无法判断 Windows 的 ACL 与共享锁。
        with reading(source):
            return source
    except (FileNotFoundError, NotADirectoryError, ApiError) as exc:
        if multiple and (not isinstance(exc, ApiError) or exc.code == ErrorCode.INVALID_REQUEST):
            raise ApiError(ErrorCode.MULTIPLE_FILES, "一次只受理一份稿件，请单独选取文件。") from None
        if isinstance(exc, ApiError):
            raise
        raise ApiError(ErrorCode.NOT_FOUND, "文件不存在，请重新选取稿件。") from None
    except OSError as exc:
        raise storage_error(exc) from None


def _check_size(source: Path) -> int:
    size = source.stat().st_size
    if size == 0:
        raise ApiError(ErrorCode.CORRUPT_FILE, "文件为空（0 字节），无法作为稿件")
    if size > MAX_FILE_BYTES:
        raise ApiError(
            ErrorCode.TOO_LARGE,
            f"文件超过资源上限 {MAX_FILE_BYTES // (1024 * 1024)} MiB：{size} 字节",
        )
    return size


def _copy_snapshot(source: Path, snapshot_path: Path) -> tuple[str, os.stat_result]:
    """分块复制并即时计算 SHA-256。目标权限置 0444（只读）。

    复制前记录源文件 stat（size、mtime_ns、ino），复制后复核，
    防范复制期间源文件被替换或修改（BE02 风险项）。
    """
    before = source.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ApiError(ErrorCode.INVALID_REQUEST, "原稿文件已发生变化，请重新选稿。")
    digest = hashlib.sha256()

    def write(dst):
        copied = 0
        with reading(source) as src:
            if not os.path.samestat(before, os.fstat(src.fileno())):
                raise ApiError(ErrorCode.INVALID_REQUEST, "复制期间原稿已被替换，请重新选稿。")
            for chunk in iter(lambda: src.read(COPY_CHUNK), b""):
                copied += len(chunk)
                if copied > MAX_FILE_BYTES:
                    raise ApiError(ErrorCode.TOO_LARGE, "原稿超过 200 MiB，请重新选稿。")
                dst.write(chunk)
                digest.update(chunk)
        after = source.lstat()
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns or copied != after.st_size):
            raise ApiError(ErrorCode.IO_ERROR, "复制期间原稿发生变化，请确认稿件已保存后重试。")

    identity = publish_file(snapshot_path, write, readonly=True)
    return digest.hexdigest(), identity


class SnapshotService:
    """BE02 核心：项目、任务与快照管理。线程安全由服务层的请求锁保证。"""

    def __init__(self, store: Store):
        self.store = store

    # ---- 项目 ------------------------------------------------------------

    def create_project(
        self,
        project_id: str | None = None,
        name: str = "",
        directory: str = "",
        *, bind_directory: bool = False,
    ) -> dict:
        """创建项目。directory 为用户指定的外部目录（BE12 GAP-FE01-03）。"""
        project_id = _check_id(project_id or _new_id("proj"), "projectId")
        with self.store.registering(project_id) as project_dir:
            identity = None
            if bind_directory and directory:
                from .workspace import prepare
                folder, identity = prepare(self.store,project_id,directory)
                directory = str(folder)
            from datetime import datetime
            created_at = datetime.now().astimezone().isoformat(timespec="microseconds")
            self._write_meta(project_id, name or project_id, directory=directory, created_at=created_at)
            self.store.register_project(project_id, name or project_id, project_dir, directory=directory,
                                        created_at=created_at,
                                        **({"workspace_identity":identity} if identity else {}))
        return {"projectId": project_id, "name": name or project_id, "directory": directory, "createdAt": created_at}

    def get_project(self, project_id: str) -> dict:
        project_dir = self.store.resolve_project_dir(project_id)
        if project_dir is None:
            raise ApiError(ErrorCode.PROJECT_NOT_FOUND, f"项目不存在：{project_id}", 404)
        meta_path = self.store.project_meta_path(project_id)
        meta = read_json(meta_path) if meta_path.exists() else {"name": project_id}
        meta["projectId"] = project_id
        meta["createdAt"] = self.store.load_registry()[project_id].get("createdAt",meta.get("createdAt",""))
        return meta

    def _write_meta(self, project_id: str, name: str, directory: str = "", *, created_at=None) -> None:
        atomic_write_json(
            self.store.project_meta_path(project_id),
            {"projectId": project_id, "name": name, "directory": directory, "createdAt": created_at or utc_now_iso()},
        )

    def ensure_project(self, project_id: str) -> None:
        if self.store.resolve_project_dir(project_id) is None:
            raise ApiError(ErrorCode.PROJECT_NOT_FOUND, f"项目不存在：{project_id}", 404)

    # ---- 任务历史 ---------------------------------------------------------

    def list_tasks(self, project_id: str) -> list[dict]:
        self.ensure_project(project_id)
        return self.store.load_tasks(project_id)

    def get_task(self, project_id: str, task_id: str) -> dict | None:
        for task in self.load_tasks(project_id):
            if task["taskId"] == task_id:
                return task
        return None

    def load_tasks(self, project_id: str) -> list[dict]:
        self.ensure_project(project_id)
        return self.store.load_tasks(project_id)

    # ---- 创建审查（BE02 主入口） ------------------------------------------

    def retry_review(self, project_id, task_id, request_id, model_config_id, model_call_limit=24,
                     *, pdf_vision: bool = False):
        """Start a new round from the exact failed snapshot. Preserve the old failure."""
        _check_id(project_id, "projectId")
        _check_id(task_id, "taskId")
        old = self.store.verify_task_ownership(project_id, task_id)
        if not old or old.get("status") != STATUS_FAILED:
            raise ApiError(ErrorCode.INVALID_REQUEST, "请从当前项目的失败任务发起重试。")
        version = _check_id(old["documentVersion"], "documentVersion")
        snapshot = Path(old["snapshotPath"])
        folder = self.store.snapshots_dir(project_id) / version
        if (snapshot.parent != folder or not snapshot.is_file() or snapshot.resolve() != snapshot
                or sha256_of_file(snapshot) != old.get("sourceSha256")):
            raise ApiError(ErrorCode.INVALID_REQUEST, "原稿快照缺失或已发生变化，请重新选稿。")
        record, created = self.create_review(
            project_id, request_id, str(snapshot), model_config_id, uploaded_name=old["originalName"],
            model_call_limit=model_call_limit, pdf_vision=pdf_vision,
            _retry_from=old if pdf_vision is True or old.get("materials") or old.get("archive") else None,
        )
        self.record_doc_history(record)
        return record, created

    def recheck_review(self, project_id: str, task_id: str, result_id: str, document_version: str,
                       request_id: str, model_config_id: str, model_call_limit: int = 24,
                       *, pdf_vision: bool = False) -> tuple[dict, bool]:
        """Create an independent round from an owned, finalized result and its original snapshot."""
        _check_id(project_id, "projectId")
        _check_id(request_id, "requestId")
        _check_id(model_config_id, "modelConfigId")
        origin = {"taskId": _check_id(task_id, "taskId"),
                  "resultId": _check_id(result_id, "resultId"),
                  "documentVersion": _check_id(document_version, "documentVersion")}
        self.ensure_project(project_id)
        parent = self.store.verify_task_ownership(project_id, task_id)
        if (not parent or parent.get("projectId") != project_id
                or any(parent.get(k) != v for k, v in origin.items())
                or parent.get("status") not in (STATUS_COMPLETED, STATUS_PARTIAL)):
            raise ApiError(ErrorCode.INVALID_REQUEST, "请从当前项目中已完成或部分完成的原稿清单发起复查。")
        try:
            record, created = self.create_review(
                project_id, request_id, parent.get("snapshotPath"), model_config_id,
                uploaded_name=parent.get("originalName"), model_call_limit=model_call_limit,
                pdf_vision=pdf_vision, _recheck_from=parent,
            )
        except OSError:
            raise ApiError(ErrorCode.IO_ERROR, "原稿快照读取或复制失败，请检查本机存储后重试。") from None
        self.record_doc_history(record)
        return record, created

    def _recheck_source(self, parent: dict) -> Path:
        """Verify both links before copying and again inside the task commit."""
        project_id, version = parent["projectId"], parent["documentVersion"]
        result_path = self.store.results_dir(project_id) / (parent["resultId"] + ".json")
        try:
            if not result_path.is_file() or result_path.resolve() != result_path:
                raise ValueError()
            result = read_json(result_path)
            if (not isinstance(result, dict) or any(parent[k] != result.get(k) for k in
                    ("projectId", "taskId", "documentVersion", "resultId", "status"))
                    or not isinstance(result.get("findings"), list)
                    or result.get("findingsCount") != len(result["findings"])):
                raise ValueError()
            source = Path(parent["snapshotPath"])
            if (source.parent != self.store.snapshots_dir(project_id) / version
                    or source.resolve() != source or not source.is_file()
                    or source.stat().st_size != parent.get("sizeBytes")
                    or source.suffix.lower()[1:] != parent.get("format")
                    or not parent.get("originalName")):
                raise ValueError()
            return source
        except (OSError, ValueError, KeyError, TypeError, RuntimeError):
            raise ApiError(ErrorCode.INVALID_REQUEST, "原稿快照或结果与本轮记录不符，请重新选稿。") from None

    def create_review(
        self,
        project_id: str,
        request_id: str,
        file_path: str,
        model_config_id: str = "",
        *,
        uploaded_name: str | None = None,
        model_call_limit: int = 24,
        pdf_vision: bool = False,
        _recheck_from: dict | None = None,
        _retry_from: dict | None = None,
        _retain_terms: bool = False,
    ) -> tuple[dict, bool]:
        """受理单文件审查请求。返回 (响应体, 是否新建)。

        幂等：同项目同 requestId 且指向同一稿件（按内容 SHA-256 比对）时，
        返回原任务，不重复建快照。同 requestId 改指另一份稿件时冲突。
        """
        _check_id(project_id, "projectId")
        _check_id(request_id, "requestId")
        if model_call_limit != "all" and (type(model_call_limit) is not int or model_call_limit not in (24,96,240)):
            raise ApiError(ErrorCode.INVALID_REQUEST,"请确认全量审查范围或原有次数选项。")
        if type(pdf_vision) is not bool:
            raise ApiError(ErrorCode.INVALID_REQUEST, "pdfVision 必须使用布尔值。")
        self.ensure_project(project_id)

        self.store.ensure_new_request(project_id,request_id)
        tasks = self.store.all_task_records(project_id)
        existing = next((t for t in tasks if t["requestId"] == request_id), None)
        if existing and "_trash" in existing:
            raise ApiError(ErrorCode.REQUEST_CONFLICT,"该审查已移入回收站，请恢复记录或重新选稿。",409)

        parent = _recheck_from
        is_ai = model_config_id == "server-env" or (
            isinstance(model_config_id, str) and model_config_id.startswith("session-"))
        if not is_ai:
            raise ApiError(ErrorCode.INVALID_REQUEST, "请先选用有效的 AI 模型再审查文件。")
        try:
            fields = model_task_fields(model_config_id,
                                       require_verified=model_config_id.startswith("session-") or pdf_vision,
                                       pdf_vision=pdf_vision, inherit=_retry_from if _retain_terms else None)
        except ValueError as exc:
            raise ApiError(ErrorCode.INVALID_REQUEST, str(exc)) from None
        if not fields.get("modelBinding"):
            raise ApiError(ErrorCode.INVALID_REQUEST, "AI 模型不可用，请在模型设置中重新选用。")
        fields.update(modelCallLimit=model_call_limit, reviewMode="ai-only")
        # A targeted repair reuses the exact reader and authorization of its
        # parent. A new review presents its own inventory, including inner tables.
        if parent is not None:
            fields["recheckOf"] = {k: parent[k] for k in ("taskId", "resultId", "documentVersion")}
        if _retry_from is not None:
            fields["retryOf"] = {k: _retry_from[k] for k in ("taskId", "documentVersion")}
        source = self._recheck_source(parent) if parent is not None else _validate_source(file_path)
        previous_round = parent or _retry_from
        if previous_round and previous_round.get("materials"):
            from .material_batches import reference_sources
            # A retry/recheck covers the exact assigned files, never the current
            # contents of a folder or the other reports in the original batch.
            list(reference_sources(self.store, previous_round))
            fields["materials"] = dict(previous_round["materials"])
        source_stamp = _file_stamp(source)
        if source.suffix.lower() == ".doc" and previous_round is None:
            from tempfile import TemporaryDirectory
            from .materials import stage_doc
            from .docxparse import DocxParseEngine
            _check_size(source)
            with TemporaryDirectory(prefix="papercheck-legacy-upload-") as stage:
                copy = stage_doc(source, uploaded_name or source.name, Path(stage).resolve())
                DocxParseEngine(self.store).validate_snapshot(copy["file"])
                if _file_stamp(source) != source_stamp:
                    raise ApiError(ErrorCode.IO_ERROR, "DOC 转换期间原文件发生变化，请重新选稿。")
                return self.create_review(
                    project_id, request_id, str(copy["file"]), model_config_id,
                    uploaded_name=copy["path"], model_call_limit=model_call_limit, pdf_vision=pdf_vision)
        fmt = detect_format(source)
        if pdf_vision and fmt != "pdf":
            raise ApiError(ErrorCode.INVALID_REQUEST, "仅 PDF 稿件可开启页面图像审查。")
        size = _check_size(source)
        source_sha = sha256_of_file(source)
        if previous_round is not None and (source_sha != previous_round.get("sourceSha256")
                or str(source) != previous_round.get("snapshotPath") or fmt != previous_round.get("format")):
            raise ApiError(ErrorCode.INVALID_REQUEST, "原稿快照内容已变化，请重新选稿。")

        def replay(previous):
            if "_trash" in previous:
                raise ApiError(ErrorCode.REQUEST_CONFLICT,"该审查已移入回收站，请从回收站恢复。",409)
            if previous.get("sourceSha256") != source_sha:
                raise ApiError(ErrorCode.REQUEST_CONFLICT, "requestId 已绑定另一份稿件，请另建请求号。", 409)
            if ((previous.get("modelCallLimit") == "all") != (fields.get("modelCallLimit") == "all")
                    or previous.get("pdfVision", False) is not pdf_vision
                    or previous.get("recheckOf") != fields.get("recheckOf")
                    or previous.get("retryOf") != fields.get("retryOf")
                    or previous.get("materials") != fields.get("materials")
                    or (
                        previous.get("modelConfigId") != model_config_id
                        or any(previous.get(k) != v for k, v in fields.items()))):
                raise ApiError(ErrorCode.REQUEST_CONFLICT, "requestId 已绑定另一轮审查或模型配置。", 409)
            return previous, False

        if existing is not None:
            return replay(existing)

        document_version = _new_id("dv")
        task_id = _new_id("task")
        snapshot_dir = self.store.snapshots_dir(project_id) / document_version
        snapshot_path = snapshot_dir / (f"report.{fmt}" if WINDOWS else source.name)

        record = TaskRecord(
            project_id=project_id,
            task_id=task_id,
            request_id=request_id,
            document_version=document_version,
            original_name=uploaded_name or source.name,
            source_path="" if uploaded_name else str(source),
            source_sha256=source_sha,
            snapshot_path=str(snapshot_path),
            size_bytes=size,
            format=fmt,
            status=STATUS_QUEUED,
            created_at=utc_now_iso(),
            model_config_id=model_config_id,
        )
        item = record.to_dict()
        item.update(fields)
        from .review_scope import prepare_readers
        prepare_readers(item,inherit=_retry_from if _retain_terms else None)
        snapshot_dir.mkdir(parents=True, exist_ok=False)
        committed = False
        created_file = None
        term_cleanup = ExitStack()
        try:
            copied_sha, created_file = _copy_snapshot(source, snapshot_path)
            copy_stamp = _file_stamp(snapshot_path)
            if (copied_sha != source_sha or not os.path.samestat(created_file, snapshot_path.lstat())
                    or copy_stamp[2] != size):
                raise ApiError(ErrorCode.IO_ERROR, "快照校验和与原件不一致，已丢弃快照。请重试")
            if previous_round is not None or WINDOWS:
                if snapshot_path.resolve() != snapshot_path or sha256_of_file(snapshot_path) != source_sha:
                    raise ApiError(ErrorCode.INVALID_REQUEST, "新快照与原稿内容不符，请重新选稿。")
            if not WINDOWS and (previous_round or self.store.get_project_directory(project_id)):
                from .project_outputs import attach_submission
                attach_submission(self.store,item,snapshot_path,previous_round)
            # The task list can change while the new file is being hashed and copied.
            from .review_terms import bind_terms
            bind_terms(self.store, project_id, [item], term_cleanup, inherit=_retry_from if _retain_terms else None)
            from .review_scope import bind_limited
            bind_limited(item)
            with self.store.edit_tasks(project_id) as current:
                self.store.ensure_new_request(project_id,request_id)
                other = next((t for t in current if t["requestId"] == request_id), None)
                if other is not None:
                    return replay(other)
                if _file_stamp(source) != source_stamp or _file_stamp(snapshot_path) != copy_stamp:
                    raise ApiError(ErrorCode.INVALID_REQUEST, "原稿或快照已发生变化，请重新选稿。")
                if previous_round is not None:
                    old = next((t for t in current if t["taskId"] == previous_round["taskId"]), None)
                    if old != previous_round or (parent is not None and self._recheck_source(old) != source):
                        raise ApiError(ErrorCode.INVALID_REQUEST, "原有审查记录已变更，请重开清单。")
                if (model_config_id.startswith("session-") or pdf_vision) and not verified_model_matches(item):
                    raise ApiError(ErrorCode.INVALID_REQUEST, "所选模型配置已变更，请重新验证。")
                item["progress"] = progress.initial()
                current.append(item)
            committed = True
        except OSError as exc:
            raise storage_error(exc) from None
        finally:
            if not committed:
                term_cleanup.close()
                with suppress(OSError):
                    if created_file is not None:
                        remove_owned(snapshot_path, created_file)
                    snapshot_dir.rmdir()
        return item, True

    # ---- 状态推进与解析触发（BE03 PDF / BE04 DOCX 分派） -------------------

    def start_indexing(self, project_id: str, task_id: str) -> dict:
        """queued→indexing 状态转换，按格式分派解析器。

        BE03：format=pdf → PDFParseEngine
        BE04：format=docx → DocxParseEngine

        解析完成后任务 status 仍为 indexing（后续由 BE06 推进到 reviewing）。
        若解析过程中全稿不可读，status 设为 failed。

        返回更新后的任务记录。
        """
        self.ensure_project(project_id)
        tasks = self.store.load_tasks(project_id)
        task = next((t for t in tasks if t["taskId"] == task_id), None)
        if task is None:
            raise ApiError(ErrorCode.NOT_FOUND, f"任务不存在：{task_id}", 404)
        if task["status"] != STATUS_QUEUED:
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                f"任务当前状态为 {task['status']}，无法从 queued 推进到 indexing",
            )
        if task["format"] not in ("pdf", "docx"):
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                f"不支持的格式：{task['format']}。仅支持 pdf 或 docx",
            )

        with progress.running(task):
            progress.transition(task, STATUS_INDEXING)
            task["status"] = STATUS_INDEXING
            task["sequence"] = task.get("sequence", 1) + 1
            task["progress"] = progress.snapshot(task)
            self.store.replace_task(project_id, task)
            try:
                if task["format"] == "pdf":
                    from .pdfparse import PDFParseEngine
                    engine = PDFParseEngine(self.store)
                else:
                    from .docxparse import DocxParseEngine
                    engine = DocxParseEngine(self.store)

                index = engine.parse_document(
                    snapshot_path=task["snapshotPath"],
                    project_id=project_id,
                    document_version=task["documentVersion"],
                    task_id=task_id,
                    **({"word_tables_version": task.get("wordTablesVersion", 1),
                        **({"full_review":True, "word_image_text":True}
                           if task.get("wordImageText") and task.get("fullReview") and task.get("scopeGrant")
                           else {})} if task["format"] == "docx" else {}),
                )
                task["coverage"] = index.coverage
                progress.update(task)
            except Exception as exc:
                progress.transition(task, STATUS_FAILED)
                task["status"] = STATUS_FAILED
                if isinstance(exc, ApiError):
                    raise
                raise ApiError(
                    ErrorCode.INTERNAL_ERROR,
                    f"解析失败（{task['format']}）：{exc}",
                ) from exc
            finally:
                task["sequence"] += 1
                task["progress"] = progress.snapshot(task)
                self.store.replace_task(project_id, task)
        return task

    def get_parse_index(self, project_id: str, task_id: str):
        """获取任务的解析索引（BE03 PDF / BE04 DOCX）。任务不存在或无索引时返回 None。"""
        self.ensure_project(project_id)
        tasks = self.store.load_tasks(project_id)
        task = next((t for t in tasks if t["taskId"] == task_id), None)
        if task is None:
            return None
        # 按格式选择引擎
        if task["format"] == "pdf":
            from .pdfparse import PDFParseEngine
            engine = PDFParseEngine(self.store)
        else:
            from .docxparse import DocxParseEngine
            engine = DocxParseEngine(self.store)
        return engine.load_index(project_id, task["documentVersion"])

    def get_restricted_areas(self, project_id: str, task_id: str) -> list[dict]:
        """获取任务的受限区域记录（BE03/BE04，R03 验收条件）。"""
        self.ensure_project(project_id)
        tasks = self.store.load_tasks(project_id)
        task = next((t for t in tasks if t["taskId"] == task_id), None)
        if task is None:
            return []
        if task["format"] == "pdf":
            from .pdfparse import PDFParseEngine
            engine = PDFParseEngine(self.store)
        else:
            from .docxparse import DocxParseEngine
            engine = DocxParseEngine(self.store)
        return engine.get_restricted_areas(project_id, task["documentVersion"])

    # ---- 版式变化：同名修订稿创建新 documentVersion -----------------------

    def create_revision(
        self,
        project_id: str,
        original_task_id: str,
        request_id: str,
        file_path: str,
        model_config_id: str = "",
        *,
        pdf_vision: bool = False,
    ) -> tuple[dict, bool]:
        """版式变化：同名修订稿创建新 documentVersion 和新 taskId。

        原任务的 documentVersion 和快照保留不变（历史版本隔离）。
        新任务使用新 requestId，新 documentVersion，新快照。

        返回 (新任务记录, 是否新建)。
        """
        self.ensure_project(project_id)
        tasks = self.store.load_tasks(project_id)
        original_task = next((t for t in tasks if t["taskId"] == original_task_id), None)
        if original_task is None:
            raise ApiError(ErrorCode.NOT_FOUND, f"原任务不存在：{original_task_id}", 404)

        # 使用新的 request_id 创建新任务
        return self.create_review(
            project_id=project_id,
            request_id=request_id,
            file_path=file_path,
            model_config_id=model_config_id,
            pdf_vision=pdf_vision,
        )

    # ---- 文档历史（BE12：同名修订稿另开 documentVersion 与任务） -----------

    def record_material_history(self, project_id, jobs):
        """Repair or index the entire batch with one history write."""
        try:
            with self.store._project_write_lock(project_id):
                history = self.store.load_doc_history(project_id)
                indexed = {entry["taskId"] for entry in history}
                missing = {row["taskId"] for row in jobs if row["taskId"] not in indexed}
                if not missing:
                    return
                stored = self.store.all_task_records(project_id)
                order = {r["taskId"]: i for i,r in enumerate(stored)}
                for row in stored:
                    if row["taskId"] in missing and row["projectId"] == project_id:
                        history.append({k:row.get(k) for k in ("documentVersion","taskId","originalName",
                                      "sourceSha256","format","status","createdAt","resultId")})
                history.sort(key=lambda r:order.get(r["taskId"],-1))
                self.store.save_doc_history(project_id, history)
        except OSError:
            raise ApiError(ErrorCode.IO_ERROR,"材料任务已保存，请重新打开项目恢复历史。",500) from None

    def record_doc_history(self, task_record: dict) -> None:
        """任务已落盘后补齐历史。重放同一请求时沿用已有任务和快照。"""
        project_id = task_record.get("projectId", "")
        if not project_id:
            return
        entry = {
            "documentVersion": task_record.get("documentVersion", ""),
            "taskId": task_record.get("taskId", ""),
            "originalName": task_record.get("originalName", ""),
            "sourceSha256": task_record.get("sourceSha256", ""),
            "format": task_record.get("format", ""),
            "status": task_record.get("status", ""),
            "createdAt": task_record.get("createdAt", ""),
            "resultId": task_record.get("resultId"),
            **review_model_fields(task_record),
        }
        try:
            self.store.append_doc_history(project_id, entry)
        except OSError:
            raise ApiError(ErrorCode.IO_ERROR, "审查任务已保存，历史索引写入失败，请重试本次请求。", 500) from None

    def get_doc_history(self, project_id: str) -> list[dict]:
        """获取项目文档历史。"""
        self.ensure_project(project_id)
        # 创建时的索引只描述初始状态。重开时以同一项目的当前任务为准。
        current = {t["taskId"]: t for t in self.store.load_tasks(project_id)}
        saved = self.store.load_doc_history(project_id)
        if WINDOWS or any(t.get("materials") for t in current.values()):
            # The process can die after tasks.json was committed but before
            # the matching history index update. Re-open never re-runs a review.
            indexed = {entry["taskId"] for entry in saved}
            missing = [task for tid, task in current.items()
                       if tid not in indexed and task.get("projectId") == project_id]
            if missing and any(t.get("materials") for t in missing):
                self.record_material_history(project_id, missing)
            else:
                for task in missing:
                    self.record_doc_history(task)
            if missing:
                saved = self.store.load_doc_history(project_id)
        history = []
        for entry in saved:
            task = current.get(entry["taskId"])
            if not task or task.get("documentVersion")!=entry.get("documentVersion"):
                continue
            if task:
                entry.pop("comparisonId",None)
                entry.pop("comparisonUnavailable",None)
                entry.update(status=task["status"], requestId=task.get("requestId"), resultId=task.get("resultId"),
                             modelConfigId=task.get("modelConfigId") or "",
                             progress=progress.snapshot(task), sequence=task.get("sequence", 1))
                entry.pop("pdfVision", None)
                entry.update(review_model_fields(task))
                if task.get("archive"):
                    from .project_outputs import public_archive
                    entry["archive"]=public_archive(self.store,task)
                if task.get("sourceSha256"):
                    entry["sourceSha256"] = task["sourceSha256"]
                if task.get("failureReason"):
                    entry["failureReason"] = task["failureReason"]
                if task.get("interruptReason"):
                    entry["interruptReason"] = task["interruptReason"]
                coverage = task.get("coverage", {})
                summary = {}
                if "materials" in coverage:
                    summary["materials"] = coverage["materials"]
                if task.get("status") == "interrupted":
                    summary.update({key: coverage[key] for key in ("completedUnits", "totalUnits") if key in coverage})
                    summary["chapterReview"] = {
                        role: {k: value.get(k,0) for k in ("total", "completed", "restricted", "reused", "skipped")}
                        for role, value in coverage.get("chapterReview",{}).items()
                    }
                # A history row needs page numbers and call counts, not page content.
                vision = coverage.get("pdfVision")
                if isinstance(vision, dict):
                    keys = ("enabled", "status", "totalPages", "plannedPages", "reviewedPages",
                            "unreviewedPages", "failedPages", "textBatches", "coveredTextBatches",
                            "transcribedPages", "plannedReadBatches", "readBatches",
                            "unreviewedTextPages", "estimatedCalls", "calls", "limit", "reason", "planAdjusted")
                    summary["pdfVision"] = {key: vision[key] for key in keys if key in vision}
                model = coverage.get("modelReview")
                if isinstance(model, dict) and type(model.get("calls")) is int:
                    summary["modelReview"] = {"calls": model["calls"]}
                    usage = model.get("usage")
                    if isinstance(usage, dict):
                        public = {k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
                                  if type(usage.get(k)) is int and 0 <= usage[k] < 2 ** 53}
                        if public:
                            summary["modelReview"]["usage"] = public
                    from . import review_summary
                    entry.update(review_summary.summary(task))
                    details = review_summary.progress_coverage(coverage)["modelReview"].get("diagnostic")
                    if details:
                        summary["modelReview"].update(status=model.get("status"), diagnostic=details)
                if summary:
                    entry["coverage"] = summary
            history.append(entry)
        return history
