"""本机工作目录的原件与结果归档。全程使用绑定身份、目录描述符和独占发布。

索引中的逻辑路径在第一次入库时确定。每次修订仅增加另一份原件，保留原始
层级与文件名。重新扫描目录或重传历史稿时，已收录的文件仍归于原逻辑路径。
"""
from __future__ import annotations

from contextlib import ExitStack, contextmanager, suppress
import ctypes
from datetime import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import unicodedata

from . import materials
from .local_files import check_id, storage_error
from .materials import _PACKAGES, _Paths, _local_reason, _path, _stamp
from .models import ApiError, ErrorCode, unique_json_fields
from .store import utc_now_iso


MATERIALS = "项目资料"
RESULTS = "审查结果"
INTERNAL = ".papercheck"
_INDEX = "index.json"
_SCHEMA = "papercheck.workspace.v1"
_LIMIT = 16 * 1024 * 1024
_ROLES = ("report", "support", "uncertain")
_TRASH_ID = re.compile(r"trash-[0-9a-f]{32}")
_STALE = "项目资料已更新，请重新打开最新清单后再提交。"
_TRASH_CHANGED = "回收站内容已变化，请刷新后重新选择。"
_CHANGED = "工作目录或资料在操作期间发生了变化，请检查目录后重新导入。"
_INVALID = "工作目录索引损坏或与归档冲突，请保留原件并另选一个项目子目录。"
_UNSAFE = "归档路径存在链接、占位项或同名占用，请检查工作目录后重试。"


def _require(ok, message=_CHANGED, status=409):
    if not ok:
        raise ApiError(ErrorCode.REQUEST_CONFLICT if status == 409 else ErrorCode.INVALID_REQUEST,
                       message, status)


def _relative(value, *, single=False):
    """同预检的路径规则。索引及映射也须在打开任何分段前验证。"""
    name = _path(value)
    parts = name.split("/")
    _require("\\" not in value and (not single or len(parts) == 1)
             and all(not p.startswith(".") and p.casefold() not in ("__macosx", "$recycle.bin")
                     and not p.casefold().endswith(_PACKAGES) for p in parts),
             "请检查归档文件名和相对目录，避开隐藏目录、应用包和路径跳转。", 400)
    return name


def _material_path(value):
    name = _relative(value)
    _require(name.split("/")[0] != RESULTS, "请从项目原件中选择资料，避开审查结果目录。", 400)
    return name


def _rename_new(src, name, dst, target):
    """同卷排他重命名。普通 rename 可覆盖用户文件，亦可替换已存在的空目录。"""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flag = libc.renameatx_np, 4  # RENAME_EXCL
    elif hasattr(libc, "renameat2"):
        rename, flag = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise ApiError(ErrorCode.IO_ERROR, "当前系统缺少安全的独占发布功能，请选择本机工作目录。")
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    if rename(src, os.fsencode(name), dst, os.fsencode(target), flag):
        code = ctypes.get_errno()
        raise OSError(code, os.strerror(code))


def _stat(fd, name):
    try:
        return os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return None


def _regular(info, device):
    return (info and info.st_dev == device and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and not getattr(info, "st_flags", 0) & (getattr(stat, "SF_DATALESS", 0x40000000)
                                                   | getattr(stat, "UF_HIDDEN", 0x8000)))


def _same(info, current):
    return current is not None and os.path.samestat(info, current)


def _open_directory(path):
    """打开规范绝对路径。Darwin 可由内核一次拒绝任意层次的链接。"""
    _require(isinstance(path, Path) and path.is_absolute() and ".." not in path.parts, _UNSAFE)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NONBLOCK
    if hasattr(os, "O_NOFOLLOW_ANY"):
        return os.open(path, flags | os.O_NOFOLLOW_ANY)
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


class _Directory:
    def __init__(self, parent, name, fd):
        self.parent, self.name, self.fd = parent, name, fd
        self.info = os.fstat(fd)

    def check(self):
        if self.parent:
            self.parent.check()
        _require(_same(self.info, _stat(self.parent.fd if self.parent else None, self.name)))

    @contextmanager
    def read(self, name):
        self.check()
        before = _stat(self.fd, name)
        if before is None:
            raise FileNotFoundError(errno.ENOENT, "归档文件已移动")
        _require(_regular(before, self.info.st_dev), _UNSAFE)
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        with os.fdopen(fd, "rb") as source:
            _require(_stamp(before) == _stamp(os.fstat(fd)))
            yield source, before
            self.check()
            after = _stat(self.fd, name)
            _require(after and _stamp(before) == _stamp(os.fstat(fd)) == _stamp(after))

    @contextmanager
    def stage(self, name, *, keep=False):
        """独占创建私有文件。调用方负责在上下文内完成发布。"""
        self.check()
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600,
                     dir_fd=self.fd)
        created = os.fstat(fd)
        finished = False
        try:
            with os.fdopen(fd, "wb") as output:
                _require(_same(created, _stat(self.fd, name)) and created.st_nlink == 1)
                yield output
            finished = keep
        finally:
            with suppress(OSError):
                info = _stat(self.fd, name)
                if not finished and _same(created, info) and info.st_nlink == 1:
                    os.unlink(name, dir_fd=self.fd)

    def ready(self, name, output):
        output.flush()
        os.fsync(output.fileno())
        self.check()
        info = os.fstat(output.fileno())
        _require(_same(info, _stat(self.fd, name)) and _regular(info, self.info.st_dev))
        return info


class _Archive:
    def __init__(self, root, undo):
        self.root, self.undo = root, undo
        self.index_info = None
        self.pending = {}

    @contextmanager
    def folder(self, path, *, create=False, exclusive=False):
        parent = self.root
        with ExitStack() as opened:
            path_so_far = []
            for part in path.split("/") if path else []:
                parent.check()
                before = _stat(parent.fd, part)
                if before and exclusive and part == path.split("/")[-1]:
                    raise FileExistsError(errno.EEXIST, "文件夹已存在")
                if before is None and create:
                    os.mkdir(part, 0o700, dir_fd=parent.fd)
                    before = _stat(parent.fd, part)
                    _require(before)
                    self.undo.callback(self.discard, "/".join(path_so_far), part, before)
                if before is None:
                    raise FileNotFoundError(errno.ENOENT, "归档目录已移动")
                _require(stat.S_ISDIR(before.st_mode) and before.st_dev == self.root.info.st_dev
                         and not _local_reason("内部目录" if part.startswith(".") else part, before),
                         _UNSAFE)
                fd = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY | os.O_NONBLOCK,
                             dir_fd=parent.fd)
                opened.callback(os.close, fd)
                parent = _Directory(parent, part, fd)
                _require(_same(before, parent.info))
                path_so_far.append(part)
            parent.check()
            yield parent

    def discard(self, path, name, created):
        """回滚只清理本次新建、身份相同且未被编辑的条目，目录只尝试空删。"""
        with suppress(OSError, ApiError), self.folder(path) as parent:
            info = _stat(parent.fd, name)
            if _same(created, info):
                if stat.S_ISDIR(created.st_mode):
                    os.rmdir(name, dir_fd=parent.fd)
                elif info.st_nlink == 1 and _stamp(created) == _stamp(info):
                    os.unlink(name, dir_fd=parent.fd)

    def verify_files(self):
        """写入一批大文件期间，之前校验过的原件也可能被原作者编辑或替换。"""
        for path, stamp in self.pending.items():
            parent, _, name = path.rpartition("/")
            with self.folder(parent) as directory:
                info = _stat(directory.fd, name)
                _require(info and _stamp(info) == stamp)

    def load(self, project, *, readonly=False):
        info = _stat(self.meta.fd, _INDEX) if self.meta else None
        if info is None:
            if not readonly:
                with os.scandir(self.meta.fd) as entries:
                    _require(next(entries, None) is None, _INVALID)
            self.data = {"schema": _SCHEMA, "projectId": project, "revision": 0,
                         "materials": {}, "results": {}}
            return
        with self.meta.read(_INDEX) as (source, self.index_info):
            _require(self.index_info.st_size <= _LIMIT, _INVALID)
            try:
                data = json.loads(source.read(_LIMIT + 1), object_pairs_hook=unique_json_fields)
                _require(isinstance(data, dict) and data.get("schema") == _SCHEMA, _INVALID)
                _require(data["projectId"] == project,
                         "该工作目录已归属其他项目，请为当前项目另选一个独立子目录。")
                _validate_index(data)
                self.data = data
            except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                raise ApiError(ErrorCode.REQUEST_CONFLICT, _INVALID, 409) from None

    def save(self):
        payload = json.dumps(self.data, ensure_ascii=False, separators=(",", ":"),
                             allow_nan=False).encode()
        _require(len(payload) <= _LIMIT, "归档索引已满，请为新资料另选项目目录。")
        tmp = ".index-" + secrets.token_hex(16)
        with self.meta.stage(tmp) as stream:
            stream.write(payload)
            original = self.meta.ready(tmp, stream)
            stream.close()
            self.verify_files()
            self.meta.check()
            fd = self.meta.fd
            current = _stat(fd, tmp)
            _require(current and _stamp(current) == _stamp(original))
            if self.index_info is None:
                _rename_new(fd, tmp, fd, _INDEX)
            else:
                current = _stat(fd, _INDEX)
                _require(current and _stamp(self.index_info) == _stamp(current), _INVALID)
                # 工作目录中唯一允许原子替换的是先前已读取、同项目、未变化的索引。
                os.replace(tmp, _INDEX, src_dir_fd=fd, dst_dir_fd=fd)


def _validate_index(data):
    _require(type(data["revision"]) is int and data["revision"] >= 0
             and isinstance(data["materials"], dict) and isinstance(data["results"], dict), _INVALID)
    claimed = set()
    trash_ids = set()
    for logical, row in data["materials"].items():
        _material_path(logical)
        _relative(row["path"])
        _material_path(row["target"])
        origin = row.get("legacySource")
        if origin is not None:
            _require(_material_path(origin).lower().endswith(".doc") and
                     row["target"].casefold() == f"{MATERIALS}/{materials.doc_copy_name(origin)}".casefold(),
                     _INVALID)
        _require(row.get("role", "uncertain") in _ROLES and row["active"] in row["copies"], _INVALID)
        for path, copy in row["copies"].items():
            _material_path(path)
            _require(path.casefold() not in claimed and _digest_valid(copy)
                     and isinstance(copy["stamp"], list), _INVALID)
            if "legacyName" in copy:
                old_name = _relative(copy["legacyName"], single=True)
                _require(old_name.lower().endswith(".doc") and
                         materials.doc_copy_name(old_name).casefold() == Path(path).name.casefold(), _INVALID)
            claimed.add(path.casefold())
        removed = row.get("removed")
        if removed is not None:
            active = row["copies"][row["active"]]
            _require(isinstance(removed, dict) and _TRASH_ID.fullmatch(removed["id"])
                     and removed["id"] not in trash_ids
                     and datetime.fromisoformat(removed["deletedAt"]).tzinfo is not None
                     and isinstance(removed["workspaceIdentity"], list)
                     and len(removed["workspaceIdentity"]) == 3
                     and all(type(n) is int for n in removed["workspaceIdentity"])
                     and removed["logicalPath"] == logical and removed["archivedPath"] == row["active"]
                     and type(removed["size"]) is int and removed["size"] == active["size"]
                     and removed["sha256"] == active["sha256"], _INVALID)
            trash_ids.add(removed["id"])
    for record in data["results"].values():
        for pair in [*record.get("history", []), record]:
            _relative(pair["folder"], single=True)
            for name, item in pair["files"].items():
                _relative(name, single=True)
                _require(_digest_valid(item), _INVALID)


def _digest_valid(row):
    return (isinstance(row, dict) and type(row.get("size")) is int and row["size"] >= 0
            and type(row.get("expandedSize", 0)) is int and row.get("expandedSize", 0) >= 0
            and isinstance(row.get("sha256"), str) and re.fullmatch("[a-f0-9]{64}", row["sha256"]))


@contextmanager
def _workspace(root, identity, project, *, readonly=False, index_only=False):
    _require(os.name == "posix" and isinstance(root, Path) and root.is_absolute() and root != Path(root.anchor),
             "请为项目选择本机工作目录。", 400)
    check_id(project, "projectId")
    import fcntl
    try:
        with ExitStack() as resources, ExitStack() as undo:
            fd = _open_directory(root)
            resources.callback(os.close, fd)
            directory = _Directory(None, root, fd)
            info = directory.info
            _require(identity == [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)]
                     and not _local_reason(root.name, info))
            fcntl.flock(fd, fcntl.LOCK_SH if readonly else fcntl.LOCK_EX)
            directory.check()
            ws = _Archive(directory, undo)
            ws.meta = None
            if not readonly or _stat(fd, INTERNAL):
                ws.meta = resources.enter_context(ws.folder(INTERNAL, create=not (readonly or index_only)))
            ws.load(project, readonly=readonly or index_only)
            if readonly or index_only:
                # 回收站操作只更新既有索引，原件或结果目录缺失时也保留其现状。
                _require(not index_only or ws.index_info is not None)
                yield ws
                return
            for name in (MATERIALS, RESULTS):
                with ws.folder(name, create=True):
                    pass
            if ws.index_info is None:
                ws.save()
                ws.index_info = _stat(ws.meta.fd, _INDEX)
                _require(ws.index_info)
                undo.pop_all()  # 已建立的布局独立于本次材料或结果事务。
            yield ws
            undo.pop_all()
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EEXIST, errno.ENOENT):
            raise ApiError(ErrorCode.REQUEST_CONFLICT, _CHANGED, 409) from None
        raise storage_error(exc) from None


def ensure_layout(root: Path, identity: list[int], project_id: str) -> None:
    """仅初始化归属与三个目录，保留用户原有内容。"""
    with _workspace(root, identity, project_id):
        pass


def _active(data):
    rows = []
    for logical, row in data["materials"].items():
        # removed 有凭据时可恢复，清空后以 null 继续隐藏该路径及其副本。
        if "removed" in row:
            continue
        path = row["active"]
        item = row["copies"][path]
        rows.append({"path": row["path"], "logicalPath": logical, "archivedPath": path,
                     **({"legacySource":row["legacySource"]} if row.get("legacySource") else {}),
                     **({"legacyName":item["legacyName"]} if item.get("legacyName") else {}),
                     "size": item["size"], "sha256": item["sha256"],
                     "expandedSize": item.get("expandedSize", 0),
                     "role": row.get("role", "uncertain"), "roleExplicit": "role" in row})
    return rows


def _check_limits(rows):
    if (len(rows) > materials.MAX_FILES
            or sum(entry["size"] for entry in rows) > materials.MAX_TOTAL_BYTES
            or sum(entry["expandedSize"] for entry in rows) > materials.MAX_TOTAL_BYTES):
        raise ApiError(ErrorCode.TOO_LARGE,
                       "项目已提交的当前版本共限 200 份、500 MiB。请另建项目或缩小本批范围，"
                       "旧版与重复材料不重复计入。", 413)


def active_inventory(root, identity, project_id) -> tuple[int, list[dict]]:
    """同一把目录锁下读取已提交清单。读取原件时调用方还应核对大小和摘要。"""
    with _workspace(root, identity, project_id, readonly=True) as ws:
        return ws.data["revision"], _active(ws.data)


def active_items(root, identity, project_id) -> list[dict]:
    return active_inventory(root, identity, project_id)[1]


def inactive_paths(root, identity, project_id) -> set[str]:
    """扫描跳过已移除材料的所有路径，以及在用材料原样保留的历史稿。"""
    excluded = set()
    with _workspace(root, identity, project_id, readonly=True) as ws:
        for row in ws.data["materials"].values():
            if "removed" in row:
                excluded.update(row["copies"])
                if row.get("legacySource"):
                    excluded.add(row["legacySource"])
                continue
            for path, copy in row["copies"].items():
                if path == row["active"]:
                    continue
                parent, _, name = path.rpartition("/")
                with suppress(FileNotFoundError), ws.folder(parent) as directory:
                    info = _stat(directory.fd, name)
                    if info and list(_stamp(info)) == copy["stamp"]:
                        excluded.add(path)
    return excluded


def excluded_copies(root, identity, project_id) -> dict[str, str]:
    """手选整目录时按相对路径与摘要双重匹配，保留用户编辑后的同名文件。"""
    with _workspace(root, identity, project_id, readonly=True) as ws:
        excluded = {path: copy["sha256"] for row in ws.data["materials"].values()
                    for path, copy in row["copies"].items()
                    if "removed" in row or path != row["active"]}
        for record in ws.data["results"].values():
            for pair in [*record.get("history", []), record]:
                for name, item in pair["files"].items():
                    excluded[f"{RESULTS}/{pair['folder']}/{name}"] = item["sha256"]
        return excluded


def _hash(source, output=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(1024 * 1024):
        digest.update(chunk)
        size += len(chunk)
        if output is not None:
            output.write(chunk)
    return {"size": size, "sha256": digest.hexdigest()}


def _transfer(path, output=None, expected=None):
    """从预检/导出服务私有暂存文件流式复制，并复核源文件身份和内容。"""
    _require(isinstance(path, Path) and path.is_absolute(), _UNSAFE)
    if sys.platform == "darwin" and path.parts[1:2] in (("var",), ("tmp",)):
        # tempfile 在 macOS 上常返回 /var/folders 或 /tmp，直接访问它们的物理根。
        path = Path("/private").joinpath(*path.parts[1:])
    fd = _open_directory(path.parent)
    try:
        with _Directory(None, path.parent, fd).read(path.name) as (source, before):
            if expected:
                _require(before.st_size == expected["size"])
            actual = _hash(source, output)
            if expected:
                _require(all(actual[key] == expected[key] for key in actual))
            return actual
    finally:
        os.close(fd)


def _matches(ws, path, item):
    parent, _, name = path.rpartition("/")
    try:
        with ws.folder(parent) as folder, folder.read(name) as (source, info):
            if info.st_size == item["size"] and _hash(source)["sha256"] == item["sha256"]:
                return info
    except FileNotFoundError:
        pass
    return None


def _pin_material(ws, row):
    """按索引核对原件内容，提交索引前再复核整批文件身份。"""
    path = row["active"]
    copy = row["copies"][path]
    info = _matches(ws, path, copy)
    _require(info, "工作目录中的材料已移动或内容已改变，请重新选择文件提交。")
    ws.pending[path] = _stamp(info)
    copy["stamp"] = list(ws.pending[path])


def _trash_item(data, logical, removed, restorable):
    return {"kind": "material", "id": removed["id"], "projectId": data["projectId"],
            "name": logical, "deletedAt": removed["deletedAt"], "restorable": restorable,
            "description": ("工作目录中的原件、各版副本和历史审查结果均已保留。"
                            if restorable else "原件或工作目录已变化，请重新选择文件提交。")}


def _can_restore(ws, identity, row):
    """列表优先核对文件标记，实际恢复时始终重新计算摘要。"""
    if row["removed"]["workspaceIdentity"] != identity:
        return False
    path = row["active"]
    copy = row["copies"][path]
    parent, _, name = path.rpartition("/")
    try:
        with ws.folder(parent) as directory:
            info = _stat(directory.fd, name)
            if not _regular(info, directory.info.st_dev) or info.st_size != copy["size"]:
                return False
            if list(_stamp(info)) == copy["stamp"]:
                return True
        return _matches(ws, path, copy) is not None
    except (ApiError, OSError):
        return False


def trash_materials(root, identity, project_id, *, revision: int, selected: list[dict]) -> list[dict]:
    """仅移出指定清单中的当前稿。副本、用途和历史导出仍留在原位。"""
    _require(type(revision) is int and revision >= 0 and isinstance(selected, list)
             and 1 <= len(selected) <= materials.MAX_FILES, "请选择当前清单中的材料。", 400)
    with _workspace(root, identity, project_id, index_only=True) as ws:
        _require(ws.data["revision"] == revision, _STALE)
        chosen = {}
        for item in selected:
            logical = item.get("path") if isinstance(item, dict) else None
            _require(isinstance(logical, str) and logical and logical not in chosen,
                     "请选择有效的材料并去掉重复条目。", 400)
            row = ws.data["materials"].get(logical)
            _require(row and "removed" not in row and row["active"] == item.get("archivedPath"), _STALE)
            copy = row["copies"][row["active"]]
            _require(type(item.get("size")) is int and copy["size"] == item["size"]
                     and copy["sha256"] == item.get("sha256"), _STALE)
            chosen[logical] = row, copy

        # 先验证整批选择，再读原件。任何冲突都保留原索引。
        entries = []
        deleted_at = utc_now_iso()
        for logical, (row, copy) in chosen.items():
            _pin_material(ws, row)
            removed = row["removed"] = {"id": "trash-" + secrets.token_hex(16), "deletedAt": deleted_at,
                                        "workspaceIdentity": identity, "logicalPath": logical,
                                        "archivedPath": row["active"], "size": copy["size"],
                                        "sha256": copy["sha256"]}
            entries.append(_trash_item(ws.data, logical, removed, True))
        ws.data["revision"] += 1
        ws.save()
        return entries


def list_trashed_materials(root, identity, project_id) -> list[dict]:
    with _workspace(root, identity, project_id, readonly=True) as ws:
        return [_trash_item(ws.data, logical, row["removed"], _can_restore(ws, identity, row))
                for logical, row in ws.data["materials"].items() if row.get("removed")]


def change_trashed_materials(root, identity, project_id, *, ids: list[str], purge: bool) -> list[dict]:
    """一次索引替换完成整批恢复或清空。清空仅去除恢复凭据。"""
    _require(type(purge) is bool and isinstance(ids, list) and ids
             and all(isinstance(key, str) and _TRASH_ID.fullmatch(key) for key in ids)
             and len(set(ids)) == len(ids), "请选择有效的回收站条目并去掉重复项。", 400)
    with _workspace(root, identity, project_id, index_only=True) as ws:
        by_id = {row["removed"]["id"]: (logical, row)
                 for logical, row in ws.data["materials"].items() if row.get("removed")}
        _require(all(key in by_id for key in ids), _TRASH_CHANGED)
        changed = []
        for key in ids:
            logical, row = by_id[key]
            removed = row["removed"]
            _require(removed["workspaceIdentity"] == identity, _TRASH_CHANGED)
            restorable = _can_restore(ws, identity, row) if purge else True
            changed.append(_trash_item(ws.data, logical, removed, restorable))
            if purge:
                row["removed"] = None
            else:
                del row["removed"]
        if not purge:
            _check_limits(_active(ws.data))
            for key in ids:
                _pin_material(ws, by_id[key][1])
        ws.data["revision"] += 1
        ws.save()
        return changed


def _publish_material(ws, path, item):
    parent, _, name = path.rpartition("/")
    tmp = ".material-" + secrets.token_hex(16)
    with ws.meta.stage(tmp) as output:
        _transfer(item["file"], output, item)
        original = ws.meta.ready(tmp, output)
        with ws.folder(parent, create=True) as folder:
            ws.meta.check()
            _rename_new(ws.meta.fd, tmp, folder.fd, name)
            info = _stat(folder.fd, name)
            _require(_same(original, info) and info.st_nlink == 1)
            ws.undo.callback(ws.discard, parent, name, info)
            folder.check()
            return info


def _choose_copy(ws, target, row, owners, item):
    # 每份逻辑文件独立查重。不同子目录下同内容的附件各自保留。
    if row:
        for path, copy in row["copies"].items():
            if copy["sha256"] == item["sha256"]:
                current = _matches(ws, path, item)
                if current:
                    return path, current, "reused"
    elif target.casefold() not in owners:
        current = _matches(ws, target, item)
        if current:
            return target, current, "reused"

    tail = target.split("/", 1)[1]
    for version in range(2 if row else 1, 10001):
        path = target if version == 1 else _material_path(f"{MATERIALS}/修订版 {version}/{tail}")
        if path.casefold() in owners:
            continue
        parent, _, name = path.rpartition("/")
        with suppress(FileNotFoundError), ws.folder(parent) as folder:
            info = _stat(folder.fd, name)
            if info:
                _require(_regular(info, folder.info.st_dev), _UNSAFE)
                continue
        return path, _publish_material(ws, path, item), "copied" if version == 1 else "versioned"
    raise ApiError(ErrorCode.REQUEST_CONFLICT, "同名修订稿过多，请另选项目子目录。", 409)


def _directory_spelling(spellings, path):
    """跨批次归档同一层级时沿用已有目录的写法，避免 Apple 卷重复展示目录。"""
    parts = path.split("/")
    node = spellings
    for i, part in enumerate(parts[:-1]):
        parts[i], node = node.setdefault(part.casefold(), (part, {}))
    return "/".join(parts)


def archive_materials(root, identity, project_id, items, *, kind: str, container: str = "",
                      in_place: bool = False, existing: dict[str, str] | None = None,
                      roles: dict[str, str] | None = None, expected_revision: int | None = None) -> dict:
    """提交一批已确认材料。失败时保留旧索引，清理本批创建的文件及空目录。"""
    existing = existing or {}
    roles = roles or {}
    prefix = MATERIALS + "/"
    if kind == "zip":
        package = _relative(container or "导入资料.zip", single=True)
        _require(package.lower().endswith(".zip"), "请提供原 ZIP 文件名。", 400)
        prefix += _relative(package[:-4], single=True) + "/"
    result = {"copied": 0, "reused": 0, "versioned": 0, "files": []}
    names = _Paths()
    with _workspace(root, identity, project_id) as ws:
        _require(expected_revision is None or (type(expected_revision) is int
                 and expected_revision == ws.data["revision"]), _STALE)
        records = ws.data["materials"]
        before = _active(ws.data)
        # 与材料预检的 _Paths 一致。跨批次使用不同大小写也只登记一个物理条目。
        owners = {path.casefold(): (key, path) for key, row in records.items() for path in row["copies"]}
        spellings = {}
        for key, path in owners.values():
            _directory_spelling(spellings, path)
        targets = {key.casefold(): key for key, row in records.items() if row["target"] == key}
        targets.update({row["target"].casefold(): key for key, row in records.items()
                        if row["target"] != key})
        changed = False
        for item in items:
            _require(_digest_valid(item) and isinstance(item.get("file"), Path),
                     "材料清单缺少有效的临时文件或内容摘要，请重新导入。", 400)
            name = names.add(_relative(item.get("path")))
            _require(name not in roles or roles[name] in _ROLES, "请重新选择材料用途。", 400)
            # Old Word originals stay untouched, even when selected inside the
            # workspace. Pin the source, then publish the separate DOCX copy.
            origin = item.get("convertedFrom") if in_place or name in existing else None
            if origin:
                source = _material_path(origin["path"] if in_place else existing[name])
                _require(source.lower().endswith(".doc") and materials.doc_copy_name(origin["path"]) == name)
                original = _matches(ws, source, origin)
                _require(original, "工作目录内的 DOC 原件已移动或被修改，请重新导入。")
                ws.pending[source] = _stamp(original)
            if (in_place or name in existing) and not origin:
                target = _material_path(name if in_place else existing[name])
                canonical = _directory_spelling(spellings, target)
                logical, path = owners.get(target.casefold(), (canonical, canonical))
                row = records.get(logical)
                _transfer(item["file"], expected=item)
                info = _matches(ws, target, item)
                _require(info, "工作目录内的原件已移动或被修改，请重新导入。")
                if target != path:
                    _require(_same(info, _matches(ws, path, item)), "存在仅大小写不同的多份材料，请先改名。")
                target = path
                disposition = "existing"
            else:
                copy_name = materials.doc_copy_name(source) if origin else name
                target = _directory_spelling(spellings, _material_path(prefix + copy_name))
                logical = targets.get(target.casefold())
                row = records.get(logical)
                if row:
                    target = row["target"]
                path, info, disposition = _choose_copy(ws, target, row, owners, item)
                if disposition == "reused":
                    _transfer(item["file"], expected=item)
                logical = logical or path

            ws.pending[path] = _stamp(info)
            if row is None:
                row = records[logical] = {"path": name, "target": target, "active": path, "copies": {}}
                targets.setdefault(target.casefold(), logical)
            elif "removed" in row:
                # 旧的整目录预览可能在移除之后才被确认。单独选取文件时以本次选中的
                # 版本重新提交，同时使旧回收站凭据失效。
                _require(not in_place and not (kind == "folder" and name in existing),
                         "该材料已从项目移除，请在回收站恢复或单独选择文件重新提交。")
                del row["removed"]
                row["active"] = path
            if origin and row.get("legacySource") != source:
                row["legacySource"] = source
                changed = True
            previous = row["copies"].get(path)
            prior_size = (previous.get("expandedSize", 0)
                          if previous and previous["sha256"] == item["sha256"] else 0)
            copy = {"size": item["size"], "sha256": item["sha256"], "stamp": list(_stamp(info)),
                    "expandedSize": item.get("expandedSize", prior_size)}
            if item.get("convertedFrom"):
                copy["legacyName"] = Path(item["convertedFrom"]["path"]).name
            elif previous and previous["sha256"] == item["sha256"] and previous.get("legacyName"):
                copy["legacyName"] = previous["legacyName"]
            if previous != copy:
                changed = True
                historical = any(old["sha256"] == copy["sha256"] and key != row["active"]
                                 for key, old in row["copies"].items())
                row["copies"][path] = copy
                owners[path.casefold()] = (logical, path)
                # 已登记历史稿再次出现时，当前版保持不变。
                if not historical and (not previous or previous["sha256"] != copy["sha256"]):
                    row["active"] = path
            if name in roles and path == row["active"]:
                row["role"] = roles[name]
            result["reused" if disposition == "existing" else disposition] += 1
            result["files"].append({"path": name, "archivedPath": path, "size": item["size"],
                                    "sha256": item["sha256"], "disposition": disposition})
        after = _active(ws.data)
        _check_limits(after)
        if after != before:
            ws.data["revision"] += 1
            changed = True
        if changed:
            ws.save()
        else:
            ws.verify_files()
        result["revision"] = ws.data["revision"]
        return result


def _metadata(value):
    """结果索引仅接收业务侧准备的相对路径与轮次摘要。"""
    def valid(obj):
        if isinstance(obj, dict):
            return all(isinstance(k, str) and valid(k)
                       and k.casefold() not in {"apikey", "api_key", "token", "secret",
                                                "authorization", "password", "text", "content"}
                       and valid(v) for k, v in obj.items())
        if isinstance(obj, list):
            return all(valid(v) for v in obj)
        if isinstance(obj, str):
            return (len(obj) <= 1024 and not obj.startswith(("/", "\\"))
                    and not re.match(r"^[A-Za-z]:[/\\\\]", obj) and "://" not in obj
                    and ".." not in obj.split("/") and all(ord(ch) >= 32 for ch in obj))
        return obj is None or type(obj) in (int, float, bool)

    try:
        if isinstance(value, dict) and valid(value) and len(json.dumps(value, allow_nan=False)) <= 1024**2:
            return value
    except (ValueError, RecursionError):
        pass
    raise ApiError(ErrorCode.INVALID_REQUEST, "结果归档仅接受相对资料路径和本轮统计信息。")


def write_result_pair(root, identity, project_id, *, folder: str, files: dict[str, Path],
                      task_id: str, result_id: str, metadata: dict | None = None) -> dict[str, str]:
    """同轮结果内容完整时复用。文件缺失或用户已编辑时，在新目录整体发布。"""
    check_id(task_id, "taskId")
    check_id(result_id, "resultId")
    key = task_id + "/" + result_id
    folder = _relative(folder, single=True)
    names = _Paths()
    _require(isinstance(files, dict) and files, "请提供本轮导出文件。", 400)
    outputs = {names.add(_relative(name, single=True)): path for name, path in files.items()}
    if metadata is not None:
        metadata = _metadata(metadata)
    with _workspace(root, identity, project_id) as ws:
        results = ws.data["results"]
        previous = results.get(key)
        if previous and set(previous["files"]) == outputs.keys():
            paths = {name: f"{RESULTS}/{previous['folder']}/{name}" for name in outputs}
            if all(_matches(ws, path, previous["files"][name]) for name, path in paths.items()):
                if metadata is not None and previous.get("metadata") != metadata:
                    previous["metadata"] = metadata
                    ws.save()
                return paths

        stage = ".papercheck-" + secrets.token_hex(16)
        staging = RESULTS + "/" + stage
        with ws.folder(staging, create=True, exclusive=True) as temp:
            entries, created = {}, {}
            for name, path in outputs.items():
                with temp.stage(name, keep=True) as output:
                    entries[name] = _transfer(path, output)
                    created[name] = temp.ready(name, output)
                    ws.undo.callback(ws.discard, staging, name, created[name])
            target = temp.parent
            temp.check()
            _require({unicodedata.normalize("NFC", n) for n in os.listdir(temp.fd)} == set(outputs))
            for name, info in created.items():
                current = _stat(temp.fd, name)
                _require(current and _stamp(current) == _stamp(info))
            reserved = {pair["folder"].casefold() for record in results.values()
                        for pair in [*record.get("history", []), record]}
            for number in range(1, 10001):
                final = folder if number == 1 else _relative(f"{folder}（{number}）", single=True)
                if final.casefold() in reserved:
                    continue
                try:
                    _rename_new(target.fd, stage, target.fd, final)
                    break
                except FileExistsError:
                    continue
            else:
                raise ApiError(ErrorCode.REQUEST_CONFLICT, "同名结果目录过多，请另选项目子目录。", 409)
            temp.name = final
            ws.undo.callback(ws.discard, RESULTS, final, temp.info)
            for name, info in created.items():
                ws.undo.callback(ws.discard, f"{RESULTS}/{final}", name, info)
                ws.pending[f"{RESULTS}/{final}/{name}"] = _stamp(info)
            temp.check()
            results[key] = {"folder": final, "files": entries}
            if previous:
                results[key]["history"] = [*previous.get("history", []),
                                           {"folder": previous["folder"], "files": previous["files"]}]
                if metadata is None:
                    metadata = previous.get("metadata")
            if metadata is not None:
                results[key]["metadata"] = metadata
            ws.save()
            return {name: f"{RESULTS}/{final}/{name}" for name in outputs}
