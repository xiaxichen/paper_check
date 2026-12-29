"""Explicit project folder preferences. No API to enumerate arbitrary paths."""
from __future__ import annotations

import os
import hashlib
import threading
from pathlib import Path
import stat

from .local_files import WINDOWS, check_id
from .models import ApiError, ErrorCode
from .materials import _PACKAGES, _local_reason

BINDINGS = threading.RLock()


def _folder(store, text):
    if (WINDOWS or not isinstance(text, str) or not text.startswith("/") or text.startswith("//")
            or any(ord(ch) < 32 for ch in text)):
        raise ApiError(ErrorCode.INVALID_REQUEST, "请选择本机项目文件夹。")
    try:
        original = Path(text)
        if original.is_symlink() or not stat.S_ISDIR(original.lstat().st_mode):
            raise ValueError()
        folder = original.resolve(strict=True)
        if (folder == Path(folder.anchor) or folder == Path.home().resolve()
                or folder == store.root or store.root in folder.parents or folder in store.root.parents
                or not os.access(folder, os.R_OK | os.X_OK)
                or any(p.suffix.lower() in _PACKAGES or p.name.startswith(".")
                       for p in (folder, *folder.parents))):
            raise ValueError()
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or _local_reason(folder.name, info):
            raise ValueError()
        return folder, [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)]
    except (OSError, RuntimeError, ValueError):
        raise ApiError(ErrorCode.INVALID_REQUEST, "工作目录不可用。请选择可读取的本机资料文件夹，避开系统和应用数据目录。") from None


def prepare(store, project_id, directory):
    check_id(project_id, "projectId")
    folder, identity = _folder(store, directory) if directory != "" else ("", None)
    if identity:
        from .workspace_archive import ensure_layout
        for pid, record in store.load_registry().items():
            if pid==project_id or not record.get("workspaceIdentity"):
                continue
            other=Path(record["directory"])
            if (other==folder or other in folder.parents or folder in other.parents
                    or identity==record["workspaceIdentity"]):
                raise ApiError(ErrorCode.REQUEST_CONFLICT,
                               "该目录与另一个项目的工作目录重叠，请选择独立的文件夹。",409)
        ensure_layout(folder,identity,project_id)
    return folder, identity


def bind(service, project_id, directory):
    check_id(project_id, "projectId")
    service.ensure_project(project_id)
    with BINDINGS:
        folder, identity = prepare(service.store, project_id, directory)
        service.store.bind_workspace(project_id, str(folder), identity)
    return describe(service.store,service.get_project(project_id))


def bound_folder(service, project_id):
    service.ensure_project(project_id)
    return target(service.store,project_id,required=True)


def target(store, project_id, *, required=False):
    """Resolve the user-authorized directory by identity on every read/write."""
    record = store.load_registry().get(project_id, {})
    if "_trash" in record:
        raise ApiError(ErrorCode.PROJECT_NOT_FOUND,"请恢复项目后再使用工作目录。",404)
    if not record.get("workspaceIdentity"):
        if not required:
            return None
        raise ApiError(ErrorCode.INVALID_REQUEST, "请先为当前项目选择工作目录。")
    folder, identity = _folder(store, record["directory"])
    if str(folder) != record["directory"] or identity != record["workspaceIdentity"]:
        raise ApiError(ErrorCode.INVALID_REQUEST, "工作目录已移动或被替换，请重新选择后再导入。", 409)
    return folder, identity


def pin(bound):
    if not bound:
        return ""
    directory, identity = bound
    return hashlib.sha256(os.fsencode(directory) + b"\0" + str(identity).encode()).hexdigest()


def describe(store, project):
    """Return counts and capabilities. A read-only visit never initializes folders."""
    if WINDOWS or not project.get("directory"):
        return project
    project = {**project,"archiveEnabled":False,"materialCount":0,"revision":0}
    pid=project["projectId"]
    try:
        bound=target(store,pid)
        if not bound:
            return project
        project.update(archiveEnabled=True)
        from .workspace_archive import active_inventory
        revision, inventory = active_inventory(*bound,pid)
        project.update(materialCount=len(inventory),revision=revision)
    except FileNotFoundError:
        pass
    except (OSError, ApiError):
        project.update(archiveUnavailable=True)
    return project
