"""Local, revision-checked vocabulary. Neither settings nor unrelated terms go to a model."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import secrets
import threading
import unicodedata

from .local_files import check_id, file_lock, local_path, reading, remove_owned, storage_error
from .models import ApiError, ErrorCode, unique_json_fields
from .store import atomic_write_json

MAX_TERMS = 2000
MAX_LENGTH = 100
_MUTEX = threading.RLock()
_NAME = "review-terms.json"


def _invalid(message):
    return ApiError(ErrorCode.INVALID_REQUEST, message)


def term_error(value):
    if not isinstance(value, str) or any(unicodedata.category(c) in
            {"Cc", "Cf", "Cs", "Zl", "Zp"} for c in value):
        return "含换行、控制字符或无效文本"
    term = value.strip()
    if not term:
        return "词条为空"
    if len(term) > MAX_LENGTH:
        return f"共 {len(term)} 个字符，超过 {MAX_LENGTH} 个字符"
    if not any(c.isalpha() for c in term):
        return "需包含文字或字母"
    return ""


def normalize_terms(values: list, *, limit=MAX_TERMS) -> list[str]:
    if not isinstance(values, list):
        raise _invalid("请以列表提交词条。")
    unique = {}
    for i, value in enumerate(values, 1):
        if error := term_error(value):
            raise _invalid(f"第 {i} 条{error}，请检查。")
        term = value.strip()
        unique[term] = None
        if len(unique) > limit:
            raise _invalid(f"每份词表最多 {limit} 条，请分组整理后保存。")
    return list(unique)


def preview_import(store, body):
    """An import only previews bytes against the exact draft in its originating dialog."""
    from .term_import import preview
    if not isinstance(body, dict) or body.keys() - {
            "scope", "projectId", "terms", "revision", "format", "content", "encoding",
            "sheet", "column", "hasHeader"}:
        raise _invalid("请从当前词表重新选择导入文件。")
    project, scope = body.get("projectId", ""), body.get("scope")
    saved = load_terms(store, project, scope)
    if body.get("revision") != saved["revision"]:
        raise ApiError(ErrorCode.REQUEST_CONFLICT, "词表已在其他窗口更新，请保留草稿并重新读取词表。", 409)
    draft = normalize_terms(body.get("terms", saved["terms"]))
    return {"scope": scope, "projectId": project, "revision": saved["revision"], **preview(body, draft)}


def term_template(fmt):
    from .term_import import template
    return template(fmt)


def _folder(store, project_id, scope):
    if scope == "personal" and project_id == "":
        folder = store.root
    elif scope == "project":
        folder = store.resolve_project_dir(check_id(project_id, "projectId"))
        if folder is None:
            raise ApiError(ErrorCode.PROJECT_NOT_FOUND, "请重新选择项目后再打开词表。", 404)
    else:
        raise _invalid("请指定当前项目或个人通用词表。")
    if folder.resolve() != folder:
        raise _invalid("请检查词表所在目录。")
    return folder


def _read(path, *, limit=MAX_TERMS):
    try:
        with reading(path) as stream:
            if os.fstat(stream.fileno()).st_nlink != 1:
                raise _invalid("词表文件存在额外链接，请核对存储目录。")
            raw = stream.read(2_000_001)
        if len(raw) > 2_000_000:
            raise ValueError
        data = json.loads(raw.decode("utf-8"),object_pairs_hook=unique_json_fields)
        if (not isinstance(data,dict) or not isinstance(data.get("revision"),str)
                or len(data["revision"]) not in (32,64) or data["revision"].strip("0123456789abcdef")
                or normalize_terms(data.get("terms"),limit=limit) != data["terms"]):
            raise ValueError
        return data
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise storage_error(exc) from None
    except (TypeError,ValueError,RecursionError,ApiError):
        raise ApiError(ErrorCode.IO_ERROR,"词表文件读取失败，请核对本机存储或恢复备份。",409) from None


def load_terms(store, project_id, scope):
    with _MUTEX:
        path = _folder(store, project_id, scope) / _NAME
        data = _read(path) or {"revision":"0", "terms":[]}
        return {"scope":scope,"terms":data["terms"],"revision":data["revision"]}


def save_terms(store, project_id, scope, terms, revision):
    normalized = normalize_terms(terms)
    with _MUTEX:
        folder = _folder(store, project_id, scope)
        try:
            lock = local_path(folder / ".review-terms.lock")
            if lock.is_symlink() or (lock.exists() and not lock.is_file()):
                raise _invalid("词表存储位置异常。")
            with file_lock(lock, wait=True):
                previous = load_terms(store, project_id, scope)
                if previous["revision"] != revision:
                    raise ApiError(ErrorCode.REQUEST_CONFLICT,
                                   "词表已在其他窗口更新，请重新打开后再保存。",409)
                if previous["terms"] == normalized:
                    return previous
                record = {"terms": normalized, "revision": secrets.token_hex(16)}
                atomic_write_json(folder / _NAME, record)
                return {"scope":scope,**record}
        except OSError as exc:
            raise storage_error(exc) from None


def _digest(words):
    return hashlib.sha256(json.dumps(words,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()


def _review_file(store, task):
    version = check_id(task["documentVersion"], "documentVersion")
    base = store.cache_dir(task["projectId"])
    folder = local_path(base / version)
    if base != base.resolve() or folder.is_symlink() or folder.resolve() != folder:
        raise _invalid("词表快照目录异常。")
    return folder / _NAME


def _rollback(path, info):
    try:
        remove_owned(path, info)
        path.parent.rmdir()
    except OSError:
        pass


def bind_terms(store, project_id, tasks, cleanup, *, inherit=None):
    """Bind all reports in one submission to the same local settings, including during resume."""
    if any(task.get("projectId") != project_id for task in tasks):
        raise _invalid("本轮词表与目标项目不同，请核对项目。")
    if inherit is not None:
        if inherit.get("projectId") != project_id:
            raise _invalid("补查项目与原任务不同。")
        words = list(review_vocabulary(store, inherit))
    else:
        with _MUTEX:
            personal = load_terms(store,"","personal")["terms"]
            project = load_terms(store,project_id,"project")["terms"]
        words = list(dict.fromkeys(personal + project))
    if not words:
        return
    revision = _digest(words)
    for task in tasks:
        path = _review_file(store,task)
        path.parent.mkdir(parents=True,exist_ok=True)
        atomic_write_json(path,{"terms":words,"revision":revision},exclusive=True)
        cleanup.callback(_rollback,path,path.lstat())
        # Only a fingerprint and count travel with the task, never the dictionary.
        task["termRevision"] = revision
        task["termCount"] = len(words)


def review_vocabulary(store, task):
    if "termRevision" not in task:
        return ()
    record = _read(_review_file(store,task),limit=2*MAX_TERMS)
    if (not record or _digest(record["terms"]) != task["termRevision"]
            or record["revision"] != task["termRevision"] or len(record["terms"]) != task.get("termCount")):
        raise ApiError(ErrorCode.IO_ERROR,"本轮审查词表快照已变化，请重新选稿审查。",409)
    return tuple(record["terms"])
