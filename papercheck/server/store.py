"""本机存储布局与原子落盘。按项目隔离（R22）。

根目录（--root，默认 <项目根>/papercheck/data）：

    <root>/
      projects.json                       # projectId -> 项目元数据 的注册表
      projects/<projectId>/
        project.json                      # 项目元数据（名称、目录绑定、创建时间）
        snapshots/<documentVersion>/      # 只读快照区，文件权限 0444
        tasks.json                        # 任务历史（含 requestId 幂等索引）
        results/                          # 结果固化区（BE07 写入）
        cache/                            # 解析与缓存隔离（BE03+ 使用）
        doc-history.json                  # 文档历史索引（同名修订稿跨版本可回看）

可变索引使用同目录临时文件原子替换。新清单按结果标识排他发布。

注：TL02 §4.1 登记 BE06 持久化选型为 SQLite；BE02 阶段任务量小、
以 JSON 文件承载，BE06 实现时统一迁移，tasks.json 结构即其字段雏形。
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from contextlib import contextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path

from .local_files import WINDOWS, check_id, file_lock, local_path, publish_file
from .models import ApiError, ErrorCode

REGISTRY_NAME = "projects.json"
PROJECTS_DIR = "projects"
TASKS_FILE = "tasks.json"
PROJECT_META_FILE = "project.json"
SNAPSHOTS_DIR = "snapshots"
RESULTS_DIR = "results"
CACHE_DIR = "cache"
DOC_HISTORY_FILE = "doc-history.json"
_TASK_WRITES = threading.RLock()


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def atomic_write_json(path: Path, payload: dict | list, *, exclusive=False) -> None:
    def write(stream):
        json.dump(payload, stream, ensure_ascii=False, indent=2)
    publish_file(path, write, replace=not exclusive, text=True)


def read_json(path: Path) -> dict | list:
    with open(local_path(path), "r", encoding="utf-8") as fh:
        if WINDOWS and os.fstat(fh.fileno()).st_nlink != 1:
            raise OSError("数据文件有额外硬链接，请核对存储目录。")
        return json.load(fh)


class Store:
    """项目存储布局的唯一入口。所有路径都限定在 root 内，防路径越界。"""

    def __init__(self, root: str | os.PathLike[str]):
        self.root = local_path(root, fixed=True).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        local_path(self.root / PROJECTS_DIR).mkdir(parents=True, exist_ok=True)

    # ---- 注册表 ----------------------------------------------------------

    def _registry_path(self) -> Path:
        return self.root / REGISTRY_NAME

    def load_registry(self) -> dict:
        path = self._registry_path()
        if not path.exists():
            return {}
        return read_json(path)

    def save_registry(self, registry: dict) -> None:
        atomic_write_json(self._registry_path(), registry)

    @property
    def retired_file(self) -> Path:
        return local_path(self.root/".retired-projects.json")

    def retired_projects(self) -> set[str]:
        """Permanently retired *identities*, never names, paths or project data."""
        path=self.retired_file
        if path.is_symlink():
            raise ApiError(ErrorCode.IO_ERROR,"本机项目索引需要核对。",409)
        ids=read_json(path) if path.exists() else []
        if not isinstance(ids,list) or not all(isinstance(s,str) and len(s)==64 for s in ids):
            raise ApiError(ErrorCode.IO_ERROR,"本机项目索引需要核对。",409)
        return set(ids)

    @staticmethod
    def project_identity(pid):
        return hashlib.sha256(check_id(pid,"projectId").casefold().encode()).hexdigest()

    def retired_requests(self, project_id):
        """Only request IDs are fingerprinted; old uploads must not recreate a purged review."""
        path = self.project_root(project_id)/".retired-requests.json"
        if path.is_symlink():
            raise ApiError(ErrorCode.IO_ERROR,"请检查本机项目的审查索引。",409)
        ids = read_json(path) if path.exists() else []
        if not isinstance(ids,list) or not all(isinstance(k,str) and len(k)==64 for k in ids):
            raise ApiError(ErrorCode.IO_ERROR,"本机审查索引读取失败。",409)
        return set(ids)

    @staticmethod
    def request_identity(request):
        return hashlib.sha256(check_id(request,"requestId").encode()).hexdigest()

    def ensure_new_request(self, project_id, request):
        if self.request_identity(request) in self.retired_requests(project_id):
            raise ApiError(ErrorCode.REQUEST_CONFLICT,"该次请求对应的审查已清除，请重新选稿。",409)

    @contextmanager
    def registering(self, project_id: str):
        """注册表最后提交。即使在大小写敏感卷上也避免 Windows 项目别名。"""
        check_id(project_id, "projectId")
        with _TASK_WRITES, file_lock(self.root / ".projects.lock", wait=True):
            registry = self.load_registry()
            if self.project_identity(project_id) in self.retired_projects():
                raise ApiError(ErrorCode.PROJECT_EXISTS,"此项目标识已停用，请为新项目使用新标识。",409)
            path = local_path(self.root / PROJECTS_DIR / project_id)
            existed = path.exists()
            if (project_id in registry or (existed and (path.is_symlink() or any(
                    (self.root/PROJECTS_DIR/pid).exists() and path.samefile(self.root/PROJECTS_DIR/pid)
                    for pid in registry))) or WINDOWS and (
                    existed or any(pid.casefold() == project_id.casefold() for pid in registry))):
                raise ApiError(ErrorCode.PROJECT_EXISTS, f"项目已存在：{project_id}", 409)
            path.mkdir(exist_ok=existed)
            try:
                yield path
            except BaseException:
                if not existed:
                    with suppress(OSError):
                        (path / PROJECT_META_FILE).unlink(missing_ok=True)
                        path.rmdir()
                raise

    def register_project(
        self,
        project_id: str,
        name: str,
        project_dir: Path,
        directory: str = "",
        workspace_identity: list | None = None,
        created_at: str | None = None,
    ) -> None:
        """注册项目。directory 为用户指定的外部目录（BE12 GAP-FE01-03）。"""
        registry = self.load_registry()
        registry[project_id] = {
            "name": name,
            "dir": str(project_dir),
            "directory": directory,
            **({"workspaceIdentity":workspace_identity} if workspace_identity else {}),
            "createdAt": created_at or utc_now_iso(),
        }
        self.save_registry(registry)

    def resolve_project_dir(self, project_id: str) -> Path | None:
        check_id(project_id, "projectId")
        entry = self.load_registry().get(project_id)
        if entry is None or "_trash" in entry:
            return None
        path = self.root / PROJECTS_DIR / project_id
        # 先核对注册表原文，避免解析篡改后的共享盘或另一个项目的路径。
        if (entry.get("dir") != str(path) or local_path(path).resolve() != path
                or not path.is_dir()):
            return None
        return path

    def project_token(self, project_id: str) -> tuple[str, str]:
        """Identity of a live registration. A stale upload cannot cross a removal."""
        entry = self.load_registry().get(check_id(project_id,"projectId"))
        if not entry or "_trash" in entry:
            raise ApiError(ErrorCode.PROJECT_NOT_FOUND,"该项目已变化，请重新选择。",404)
        return entry["createdAt"], entry.get("generation","")

    def get_project_directory(self, project_id: str) -> str:
        """获取项目绑定的外部目录（用户指定的目录）。空串表示未绑定。"""
        entry = self.load_registry().get(project_id)
        if entry is None:
            return ""
        return entry.get("directory", "")

    def set_project_directory(self, project_id: str, directory: str) -> None:
        """Legacy display preference. Only bind_workspace grants a directory scan."""
        self.bind_workspace(project_id, directory, None)

    def bind_workspace(self, project_id: str, directory: str, identity: list | None) -> None:
        check_id(project_id, "projectId")
        with _TASK_WRITES, file_lock(self.root / ".projects.lock", wait=True):
            registry = self.load_registry()
            if project_id not in registry or not self.resolve_project_dir(project_id):
                raise ApiError(ErrorCode.PROJECT_NOT_FOUND, "请先选择当前项目。", 404)
            path = self.project_meta_path(project_id)
            prior = read_json(path)
            entry = registry[project_id]
            entry["directory"] = directory
            if identity is None:
                entry.pop("workspaceIdentity", None)
            else:
                entry["workspaceIdentity"] = identity
            atomic_write_json(path, {**prior, "directory": directory})
            try:
                self.save_registry(registry)
            except Exception:
                atomic_write_json(path, prior)
                raise

    @contextmanager
    def registry_change(self):
        """Serialize trash operations with project creation and rebinding."""
        with _TASK_WRITES, file_lock(self.root/".projects.lock",wait=True):
            yield self.load_registry()

    def list_projects(self) -> list[dict]:
        """列出所有已注册项目。"""
        registry = self.load_registry()
        result = []
        for pid, entry in registry.items():
            if "_trash" in entry:
                continue
            result.append({
                "projectId": pid,
                "name": entry.get("name", pid),
                "directory": entry.get("directory", ""),
                "createdAt": entry.get("createdAt", ""),
            })
        return result

    # ---- 项目内布局 ------------------------------------------------------

    def project_root(self, project_id: str) -> Path:
        check_id(project_id, "projectId")
        path = local_path(self.root / PROJECTS_DIR / project_id)
        registry = self.load_registry()
        if "_trash" in registry.get(project_id,{}):
            raise ApiError(ErrorCode.PROJECT_NOT_FOUND, "该项目已移入回收站。",404)
        if project_id not in registry and self.project_identity(project_id) in self.retired_projects():
            raise ApiError(ErrorCode.PROJECT_NOT_FOUND, "该项目已清空。",404)
        if WINDOWS:
            if any(pid != project_id and pid.casefold() == project_id.casefold() for pid in registry):
                raise ApiError(ErrorCode.PROJECT_NOT_FOUND, "请选择原项目。", 404)
            if project_id in registry and registry[project_id].get("dir") != str(path):
                raise ApiError(ErrorCode.PROJECT_NOT_FOUND, "项目目录与原记录不符。", 404)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def snapshots_dir(self, project_id: str) -> Path:
        path = local_path(self.project_root(project_id) / SNAPSHOTS_DIR)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def results_dir(self, project_id: str) -> Path:
        path = local_path(self.project_root(project_id) / RESULTS_DIR)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def cache_dir(self, project_id: str) -> Path:
        path = local_path(self.project_root(project_id) / CACHE_DIR)
        path.mkdir(parents=True, exist_ok=True)
        return path

    def tasks_path(self, project_id: str) -> Path:
        return self.project_root(project_id) / TASKS_FILE

    def load_tasks(self, project_id: str) -> list[dict]:
        """Visible reviews. A partial member set must not expose a stale comparison."""
        rows = [r for r in self.all_task_records(project_id) if "_trash" not in r]
        visible = {r.get("taskId") for r in rows}
        for row in rows:
            if row.get("comparisonId") and any(m.get("taskId") not in visible
                                               for m in row.get("comparisonMembers",[])):
                row.pop("comparisonId",None)
                row.pop("comparisonMembers",None)
                row["comparisonUnavailable"] = True
        return rows

    def all_task_records(self, project_id: str) -> list[dict]:
        """Internal read for index updates. Preserve hidden rows and relative order."""
        path = self.tasks_path(project_id)
        if not path.exists():
            return []
        return read_json(path)

    def save_tasks(self, project_id: str, tasks: list[dict]) -> None:
        atomic_write_json(self.tasks_path(project_id), tasks)

    @contextmanager
    def _project_write_lock(self, project_id: str):
        """Serialize short updates of a project's task list and history index."""
        with _TASK_WRITES, file_lock(self.project_root(project_id) / ".tasks.lock", wait=True):
            yield

    @contextmanager
    def edit_tasks(self, project_id: str):
        """Serialize short read/modify/write transactions, not file parsing or inference."""
        with self._project_write_lock(project_id):
            tasks = self.all_task_records(project_id)
            yield tasks
            self.save_tasks(project_id, tasks)

    def replace_task(self, project_id: str, task: dict) -> None:
        with self.edit_tasks(project_id) as tasks:
            for i, old in enumerate(tasks):
                if (old["taskId"] == task["taskId"]
                        and task["projectId"] == old["projectId"] == project_id
                        and old["documentVersion"] == task["documentVersion"] and "_trash" not in old):
                    if old.get("comparisonId") and task.get("comparisonUnavailable"):
                        task = {**task,"comparisonId":old["comparisonId"],
                                "comparisonMembers":old["comparisonMembers"]}
                        task.pop("comparisonUnavailable",None)
                    tasks[i] = task
                    return
            raise ValueError("任务或版本已变更，请重新选择稿件。")

    def project_meta_path(self, project_id: str) -> Path:
        return self.project_root(project_id) / PROJECT_META_FILE

    # ---- 文档历史索引（BE12：同名修订稿另开 documentVersion 与任务） -----

    def doc_history_path(self, project_id: str) -> Path:
        return self.project_root(project_id) / DOC_HISTORY_FILE

    def load_doc_history(self, project_id: str) -> list[dict]:
        """加载项目文档历史索引。

        每条记录：{documentVersion, taskId, originalName, sourceSha256,
                   format, status, createdAt, resultId}
        同名修订稿各自独立条目，原任务与结果保留可回看。
        """
        path = self.doc_history_path(project_id)
        if not path.exists():
            return []
        return read_json(path)

    def save_doc_history(self, project_id: str, history: list[dict]) -> None:
        atomic_write_json(self.doc_history_path(project_id), history)

    def append_doc_history(self, project_id: str, entry: dict) -> None:
        """Repair a missing index entry at its original position in the committed task list."""
        with self._project_write_lock(project_id):
            history = self.load_doc_history(project_id)
            if any(row["taskId"] == entry["taskId"] for row in history):
                return
            # Creation timestamps have second precision. A later task can already
            # be indexed when an earlier interrupted request is replayed.
            tasks = self.all_task_records(project_id)
            order = {row["taskId"]: i for i, row in enumerate(tasks)}
            index = order.get(entry["taskId"])
            if (index is None or tasks[index].get("projectId") != project_id
                    or tasks[index].get("documentVersion") != entry["documentVersion"]):
                raise ValueError("历史记录与已保存的审查任务不匹配。")
            position = next((i for i, row in enumerate(history) if order.get(row["taskId"], -1) > index),
                            len(history))
            history.insert(position, entry)
            self.save_doc_history(project_id, history)

    # ---- 任务快照索引（BE12：按项目隔离、跨项目读取拒绝） ----------------

    def verify_task_ownership(self, project_id: str, task_id: str) -> dict | None:
        """核对任务归属。返回任务记录或 None（跨项目读取拒绝）。"""
        if not self.resolve_project_dir(project_id):
            return None
        tasks = self.load_tasks(project_id)
        for task in tasks:
            if task.get("taskId") == task_id and task.get("projectId") == project_id:
                return task
        return None

    def get_task_by_id_global(self, task_id: str) -> tuple[str, dict] | None:
        """跨项目查找任务（用于恢复等场景，需校验归属后使用）。

        返回 (project_id, task_dict) 或 None。
        """
        registry = self.load_registry()
        for pid in registry:
            if not self.resolve_project_dir(pid):
                continue
            tasks = self.load_tasks(pid)
            for task in tasks:
                if task.get("taskId") == task_id:
                    return pid, task
        return None
