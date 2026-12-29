"""本机文件的统一创建、发布与锁。Win32 API 仅在 Windows 上加载。"""
from __future__ import annotations

import ctypes as ct
import errno
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager, suppress
from functools import lru_cache
from pathlib import Path, PureWindowsPath

from .models import ApiError, ErrorCode

WINDOWS = os.name == "nt"
_EXTENDED = "\\\\?\\"
_DEVICE = re.compile(r"(?:CON|CONIN\$|CONOUT\$|PRN|AUX|NUL|CLOCK\$|(?:COM|LPT)[1-9¹²³])", re.I)
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
# Reparse point, offline, recall on open / data access. Avoid following
# junctions or hydrating files while walking an apparently local path.
_EXTERNAL = 0x400 | 0x1000 | 0x40000 | 0x400000


def valid_windows_name(name: str) -> bool:
    """按 UTF-16 文件名长度检查，包括扩展名前的设备名和数据流语法。"""
    try:
        return (bool(name) and not name.endswith((" ", "."))
                and len(name.encode("utf-16-le")) <= 510
                and not any(ord(c) < 32 or c in '<>:"/\\|?*' for c in name)
                and not _DEVICE.fullmatch(name.partition(".")[0].rstrip(" ")))
    except UnicodeEncodeError:
        return False


def check_id(value: str, what: str) -> str:
    if (not isinstance(value, str) or not _ID.fullmatch(value)
            or WINDOWS and not valid_windows_name(value)):
        raise ApiError(ErrorCode.INVALID_REQUEST, f"{what} 标识无效，请重新选择。")
    return value


def _bad_path():
    return ApiError(ErrorCode.INVALID_REQUEST, "请选择本地可用路径，避开设备名、链接、占位文件和共享目录。")


def windows_path(value: str | os.PathLike) -> PureWindowsPath:
    """仅接受盘符绝对路径。先检查原始分段，再使用支持长路径的 Win32 形式。"""
    raw = os.fspath(value).replace("/", "\\").removeprefix(_EXTENDED)
    if not re.match(r"^[A-Za-z]:\\", raw):
        raise _bad_path()
    if raw[3:] and not all(valid_windows_name(p) for p in raw[3:].split("\\")):
        raise _bad_path()
    if len(raw.encode("utf-16-le")) // 2 + len(_EXTENDED) >= 32767:
        raise _bad_path()
    return PureWindowsPath(_EXTENDED + raw)


@lru_cache(maxsize=1)
def _kernel():
    api = ct.WinDLL("kernel32.dll", use_last_error=True, winmode=0x800)  # SYSTEM32 only
    ptr, dw, wide = ct.c_void_p, ct.c_uint32, ct.c_wchar_p
    api.GetDriveTypeW.argtypes = [wide]
    api.GetDriveTypeW.restype = dw
    api.CreateFileW.argtypes = [wide, dw, dw, ptr, dw, dw, ptr]
    api.CreateFileW.restype = ptr
    api.GetFinalPathNameByHandleW.argtypes = [ptr, wide, dw, dw]
    api.GetFinalPathNameByHandleW.restype = dw
    api.CloseHandle.argtypes = [ptr]
    api.CloseHandle.restype = ct.c_int
    return api


def _local_volume(path: PureWindowsPath, *, fixed=False):
    kind = _kernel().GetDriveTypeW(path.anchor.removeprefix(_EXTENDED))
    if kind != 3 and (fixed or kind != 2):  # DRIVE_FIXED, DRIVE_REMOVABLE
        raise _bad_path()


def _plain(info: os.stat_result) -> bool:
    return not stat.S_ISLNK(info.st_mode) and not (getattr(info, "st_file_attributes", 0) & _EXTERNAL)


def local_path(value: str | os.PathLike, *, fixed=False) -> Path:
    """在任何解析、打开、新建之前逐层拦截联接点和离线文件。"""
    if not WINDOWS:
        return Path(value)
    path = Path(windows_path(value))
    _local_volume(path, fixed=fixed)
    for entry in (*reversed(path.parents), path):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            break
        if not _plain(info):
            raise _bad_path()
    return path


def _win_handle(path: Path, *, directory=False):
    """打开后核对实际路径。目录句柄拒绝删除共享，原稿句柄只共享读取。"""
    api = _kernel()
    access, share = (0x80, 3) if directory else (0x80000000, 1)
    # OPEN_EXISTING | FILE_FLAG_OPEN_REPARSE_POINT (+ BACKUP_SEMANTICS for directories)
    flags = 0x00200000 | (0x02000000 if directory else 0)
    handle = api.CreateFileW(str(path), access, share, None, 3, flags, None)
    if handle == ct.c_void_p(-1).value:
        raise ct.WinError(ct.get_last_error())
    try:
        actual = ct.create_unicode_buffer(32768)
        used = api.GetFinalPathNameByHandleW(handle, actual, len(actual), 0)
        if not 0 < used < len(actual) or PureWindowsPath(actual.value) != windows_path(path):
            raise _bad_path()
        if not _plain(path.lstat()):
            raise _bad_path()
        return handle
    except BaseException:
        api.CloseHandle(handle)
        raise


@contextmanager
def pin_directory(path: Path):
    """固定目录至本次读写结束，保留与父目录身份复核配套使用的句柄。"""
    if not WINDOWS:
        yield
        return
    directory = local_path(path)
    if not directory.is_dir():
        raise _bad_path()
    handle = _win_handle(directory, directory=True)
    try:
        yield
    finally:
        _kernel().CloseHandle(handle)


@contextmanager
def reading(path: Path):
    """用实际只读打开判断权限，比较路径和文件句柄，避开替换、链接和管道。"""
    path = local_path(path)
    before = path.lstat()
    if not _plain(before) or not stat.S_ISREG(before.st_mode):
        raise _bad_path()
    if WINDOWS:
        import msvcrt
        handle = _win_handle(path)
        try:
            fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except BaseException:
            _kernel().CloseHandle(handle)
            raise
    else:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not os.path.samestat(before, info):
            raise ApiError(ErrorCode.INVALID_REQUEST, "原稿已被替换，请重新选稿。")
        yield stream


def storage_error(exc: OSError) -> ApiError:
    code = getattr(exc, "winerror", None)
    if code in (32, 33) or exc.errno in (errno.EBUSY, errno.EAGAIN):
        return ApiError(ErrorCode.IO_ERROR, "文件正在使用中，请关闭占用它的程序后重试。", 409)
    if code in (39, 112) or exc.errno == errno.ENOSPC:
        return ApiError(ErrorCode.IO_ERROR, "磁盘空间不足，请释放空间后重试。", 507)
    if code == 206 or exc.errno == errno.ENAMETOOLONG:
        return ApiError(ErrorCode.IO_ERROR, "文件名或路径过长，请缩短后重试。")
    if isinstance(exc, PermissionError):
        return ApiError(ErrorCode.IO_ERROR, "文件访问权限不足，请确认读写权限后重试。", 403)
    return ApiError(ErrorCode.IO_ERROR, "文件读写失败，请检查文件和本机存储后重试。", 500)


def _same_file(path: Path, created: os.stat_result) -> bool:
    info = path.lstat()
    return (_plain(info) and stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            and os.path.samestat(created, info))


def remove_owned(path: Path, created: os.stat_result) -> None:
    """回滚只处理本次创建、身份未变、只有一个硬链接的普通文件。"""
    with suppress(FileNotFoundError):
        if not _same_file(path, created):
            return
        if WINDOWS and not path.lstat().st_mode & stat.S_IWRITE:
            path.chmod(stat.S_IREAD | stat.S_IWRITE)
            if not _same_file(path, created):
                return
        path.unlink()


def _replace(staged: Path, target: Path) -> None:
    # Windows readers and scanners may briefly deny delete sharing. Keep the
    # old JSON intact when retries expire, including a sustained Office lock.
    for delay in (0.01, 0.03, 0.08, 0.2, None):
        try:
            os.replace(staged, target)
            return
        except OSError as exc:
            if not WINDOWS or delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def publish_file(path: Path, writer, *, readonly=False, replace=False, text=False,
                 protected_root: Path | None = None) -> os.stat_result:
    """同目录独占暂存，刷新后再发布。仅可变的内部索引允许替换。"""
    path = local_path(path)
    if protected_root is not None and path.is_relative_to(protected_root):
        raise _bad_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with pin_directory(path.parent):
        parent = path.parent.stat()
        if protected_root is not None and any(p.samefile(protected_root) for p in path.parents):
            raise _bad_path()
        fd, name = tempfile.mkstemp(dir=path.parent, prefix=".papercheck-", suffix=".tmp")
        stage = Path(name)
        created = os.fstat(fd)
        try:
            with os.fdopen(fd, "w" if text else "wb", encoding="utf-8" if text else None) as stream:
                writer(stream)
                stream.flush()
                os.fsync(stream.fileno())
            if not os.path.samestat(parent, path.parent.stat()) or not _same_file(stage, created):
                raise _bad_path()
            if readonly:
                stage.chmod(0o444)
            if replace:
                _replace(stage, path)
            elif WINDOWS:
                # On Windows os.rename fails if another writer created the
                # destination. This also works on local volumes without hard links.
                os.rename(stage, path)
            else:
                os.link(stage, path)
                stage.unlink()
            return created
        finally:
            with suppress(OSError):
                remove_owned(stage, created)


@contextmanager
def file_lock(path: Path, *, wait=False):
    """持有首字节锁至句柄关闭。进程强退后由操作系统释放，保留锁文件。"""
    path = local_path(path)
    with path.open("a+b") as handle:
        info = os.fstat(handle.fileno())
        if not _same_file(path, info):
            raise _bad_path()
        if WINDOWS:
            import msvcrt
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK if wait else msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                # Some CRTs return errno=0 for a failed non-blocking lock.
                # Keep the lease denied even when no useful errno was set.
                if exc.errno in (0, errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise BlockingIOError(errno.EAGAIN, "本机数据正在使用中。") from None
                raise
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        yield
