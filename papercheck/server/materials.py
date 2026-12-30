"""本机材料预检。请求中的路径只作材料标识，落盘时使用独立的平铺文件名。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import struct
import tempfile
import unicodedata
import zipfile
import zlib
from contextlib import contextmanager
from pathlib import Path
from xml.parsers import expat

from .local_files import (
    local_path, pin_directory, publish_file, reading, remove_owned, storage_error, valid_windows_name,
)
from .models import ApiError, ErrorCode, unique_json_fields

MAX_FILE_BYTES = 200 * 1024 * 1024
MAX_TOTAL_BYTES = 500 * 1024 * 1024
MAX_HEADER_BYTES = 2 * 1024 * 1024
MAX_BODY_BYTES = 4 + MAX_HEADER_BYTES + MAX_TOTAL_BYTES
MAX_FILES = 200
MAX_ENTRIES = 3000
MAX_DEPTH = 64
_CHUNK = 1024 * 1024
_FORMATS = (".pdf", ".doc", ".docx", ".xlsx")
DOC_COPY_SUFFIX = "（转换）.docx"
_ARCHIVES = (".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz")
_ENCRYPTED = 0x0001 | 0x0040 | 0x2000
_PACKAGES = (".app", ".bundle", ".framework", ".plugin", ".pkg", ".mpkg", ".appex", ".kext",
             ".prefpane", ".photoslibrary", ".photolibrary", ".imovielibrary", ".sparsebundle",
             ".pages", ".numbers", ".key", ".rtfd", ".xcodeproj", ".xcworkspace", ".workflow")


def _invalid(reason: str) -> ApiError:
    return ApiError(ErrorCode.INVALID_REQUEST, reason)


def _limit(reason: str) -> ApiError:
    return ApiError(ErrorCode.TOO_LARGE, reason, 413)


def _path(name: str) -> str:
    if not isinstance(name, str) or not 1 <= len(name) <= 1024:
        raise _invalid("材料路径为空或过长，请检查文件名和目录层级。")
    value = unicodedata.normalize("NFC", name.replace("\\", "/"))
    parts = value.split("/")
    if (len(parts) > MAX_DEPTH or not all(valid_windows_name(part) for part in parts)
            or any(unicodedata.category(c) in ("Cf", "Cc", "Cs", "Zl", "Zp") for c in value)):
        raise _invalid("材料路径无效，请使用安全的相对路径，检查目录跳转、盘符和特殊字符。")
    return value


def doc_copy_name(path: str) -> str:
    """Keep e.g. report.doc and report.docx distinct without trusting any client-supplied alias."""
    value = path + DOC_COPY_SUFFIX
    if len(value) > 1024 or len(Path(value).name.encode("utf-8")) > 255:
        raise _invalid("DOC 转换副本的文件名过长，请缩短原文件名后重试。")
    return _path(value)


class _Paths:
    """在文件系统大小写、Unicode 和目录分隔符规则不同的机器上保持唯一。"""

    def __init__(self):
        self.tree = {}

    def add(self, name: str, directory: bool = False) -> str:
        value = _path(name)
        # 每个目录分段只保留一次，防止长路径的每个前缀都被展开保存。
        # 空串标记已出现的显式条目，值标明它是否为目录。
        node = self.tree
        for part in value.casefold().split("/"):
            if node.get("") is False:
                raise _invalid("材料中的文件与目录重名，请改名后重新导入。")
            node = node.setdefault(part, {})
        if "" in node or node and not directory:
            raise _invalid("材料路径重复或文件与目录重名，请改名后重新导入。")
        node[""] = directory
        return value


def _skip_reason(path: str, size: int) -> str:
    parts = path.casefold().split("/")
    if (any(part.startswith(".") or part in ("__macosx", "$recycle.bin") for part in parts)
            or parts[-1].startswith("~$") or parts[-1] in ("thumbs.db", "desktop.ini")):
        return "系统文件、隐藏文件或临时文件"
    if not size:
        return "空文件（0 字节）"
    if path.lower().endswith(_ARCHIVES):
        return "压缩包内的材料请单独解压后导入"
    if Path(path).suffix.lower() not in _FORMATS:
        return "仅支持 PDF、DOC、DOCX 和 XLSX"
    return ""


def _check_size(size: int, total: int):
    if size > MAX_FILE_BYTES:
        raise _limit("单份材料或压缩包超过 200 MiB，请缩小后重新导入。")
    if total > MAX_TOTAL_BYTES:
        raise _limit("材料合计超过 500 MiB，请分批导入。")


def _chunks(stream, size: int):
    while size:
        data = stream.read(min(size, _CHUNK))
        if not data:
            raise ApiError(ErrorCode.CORRUPT_FILE, "材料数据不完整，请重新导入。")
        size -= len(data)
        yield data


def _zip_name(info: zipfile.ZipInfo) -> str:
    # orig_filename 保留被 ZipInfo.filename 在 NUL 处截掉的后缀。
    name = info.orig_filename
    if not info.flag_bits & 0x800 and not name.isascii():
        raw = name.encode("cp437")
        for encoding in ("utf-8", "gb18030"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                pass
    return name


def _check_index(stream, start: int) -> int:
    """在 ZipFile 整体读入中央目录、分配 ZipInfo 对象之前限制大小和真实条目数。"""
    end = stream.seek(0, os.SEEK_END)
    stream.seek(max(start, end - 65535 - 22))
    tail = stream.read(65535 + 22)
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0:
        raise zipfile.BadZipFile()
    disk, other, count, total, size, offset, comment = struct.unpack_from("<4H2IH", tail, pos + 4)
    if disk or other or count != total:
        raise _invalid("请合并分卷压缩包后重新导入。")
    if count > MAX_ENTRIES or size > 8 * 1024 * 1024:
        raise _limit("ZIP 条目超过 3000 个或目录信息过大，请精简后重试。")
    eocd = end - len(tail) + pos
    if pos + 22 + comment != len(tail) or start + offset + size != eocd:
        raise zipfile.BadZipFile()
    # 资源上限以内的单卷包只使用普通中央目录。拦截额外的 ZIP64 目录定位器，
    # 防止标准库改用另一组偏移和长度。单个条目的 ZIP64 扩展仍可读取。
    if eocd >= 20:
        stream.seek(eocd - 20)
        if stream.read(4) == b"PK\x06\x07":
            raise _invalid("请使用普通单卷 ZIP 重新压缩后导入。")
    stream.seek(start + offset)
    index = stream.read(size)
    cursor = 0
    for _ in range(count):
        if index[cursor:cursor + 4] != b"PK\x01\x02":
            raise zipfile.BadZipFile()
        cursor += 46 + sum(struct.unpack_from("<3H", index, cursor + 28))
    if cursor != size:
        raise zipfile.BadZipFile()
    return start + offset


def _check_member(stream, info: zipfile.ZipInfo, start: int, end: int, directory: bool):
    mode = stat.S_IFMT(info.external_attr >> 16)
    if (mode not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
            or info.external_attr & (0x400 | 0x08)
            or (not directory and info.external_attr & 0x10)
            or (directory and info.file_size)):
        raise _invalid("ZIP 含链接、设备或其他特殊条目，请仅保留普通文件和目录。")
    if not start <= info.header_offset <= end - 30:
        raise zipfile.BadZipFile()
    stream.seek(info.header_offset)
    signature, _, flags, method, _, _, crc, packed, raw, n, extra = struct.unpack(
        "<4s5H3I2H", stream.read(30))
    if (flags | info.flag_bits) & _ENCRYPTED:
        raise _invalid("ZIP 含加密条目，请先解密后重新导入。")
    if method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise _invalid("请使用标准 ZIP 存储或 Deflate 压缩方式。")
    if (signature != b"PK\x03\x04" or flags != info.flag_bits or method != info.compress_type
            or stream.tell() + n + extra + info.compress_size > end
            or method == zipfile.ZIP_STORED and info.compress_size != info.file_size
            or not flags & 8 and (crc != info.CRC or packed not in (info.compress_size, 0xffffffff)
                                   or raw not in (info.file_size, 0xffffffff))):
        raise zipfile.BadZipFile()
    if info.file_size > max(_CHUNK, 250 * info.compress_size):
        raise _limit("ZIP 条目压缩比异常，请核对文件后重新导入。")


@contextmanager
def _package(stream, start: int = 0):
    """校验全包，包括系统文件、未勾选条目及 Office 容器内的各个部件。"""
    end = _check_index(stream, start)
    with zipfile.ZipFile(stream) as package:
        names = _Paths()
        entries = []
        total = 0
        for info in package.infolist():
            name = _zip_name(info)
            directory = name.endswith(("/", "\\"))
            path = names.add(name[:-1] if directory else name, directory)
            total += info.file_size
            _check_size(info.file_size, total)
            _check_member(stream, info, start, end, directory)
            if directory:
                with package.open(info) as member:
                    member.read(1)
            else:
                entries.append((path, info))
        yield package, entries, total


_BAD_ZIP = (zipfile.BadZipFile, EOFError, ValueError, RuntimeError, struct.error, zlib.error,
            OverflowError)


def _check_xml(member, size: int, expected: str | None):
    """流式检验 XML，不建立整份文档树，拒绝 DTD 和外部实体。"""
    parser = expat.ParserCreate(namespace_separator=" ")

    def reject_dtd(*_):
        raise _invalid("Office 文档含 DTD 声明，请另存为标准 DOCX 或 XLSX 后导入。")

    def root(tag, _):
        if expected and tag.rsplit(" ", 1)[-1] != expected:
            raise ValueError()
        parser.StartElementHandler = None

    parser.StartDoctypeDeclHandler = reject_dtd
    parser.StartElementHandler = root
    for chunk in _chunks(member, size):
        parser.Parse(chunk, False)
    parser.Parse(b"", True)


class _Batch:
    def __init__(self, folder: Path, selected: set[str] | None = None):
        self.folder = folder
        self.selected = selected
        self.items = []
        self.skipped = []
        self.office_bytes = 0
        self.conversions = 0
        self.total_bytes = 0

    def _document_error(self, file: Path) -> str:
        with reading(file) as stream:
            signature = stream.read(5)
            if file.suffix.lower() == ".pdf":
                return "" if signature == b"%PDF-" else "PDF 文件头无效，请检查格式"
            label = file.suffix[1:].upper()
            if not signature.startswith(b"PK\x03\x04"):
                return f"{label} 格式无效或文档已加密"
            required = {"[Content_Types].xml": "Types", "_rels/.rels": "Relationships"}
            if file.suffix.lower() == ".docx":
                required["word/document.xml"] = "document"
            else:
                required["xl/workbook.xml"] = "workbook"
            try:
                with _package(stream) as (package, entries, total):
                    if self.office_bytes + total > MAX_TOTAL_BYTES:
                        raise _limit("Office 文档内部展开后合计超过 500 MiB，请分批导入。")
                    self.office_bytes += total
                    if not required.keys() <= {path for path, _ in entries}:
                        return f"{label} 文档缺少必要部件，请检查格式"
                    for path, info in entries:
                        with package.open(info) as member:
                            if path.lower().endswith((".xml", ".rels")):
                                _check_xml(member, info.file_size, required.get(path))
                            else:
                                for _ in _chunks(member, info.file_size):
                                    pass
            except _BAD_ZIP + (expat.ExpatError, LookupError):
                return f"{label} 文档损坏或格式无效"
        return ""

    def skip(self, path: str, reason: str):
        label = path if len(path) <= 320 else path[:159] + "…" + path[-160:]
        label = "".join(c if c.isprintable() else "�" for c in label)
        self.skipped.append({"path": label, "reason": reason[:160]})

    def add(self, stream, path: str, size: int, *, verify=None, strict=False):
        reason = _skip_reason(path, size)
        origin = None
        legacy = Path(path).suffix.lower() == ".doc"
        selected = self.selected is None or path in self.selected or (
            legacy and path + DOC_COPY_SUFFIX in self.selected)
        if reason or not selected:
            for _ in _chunks(stream, size):
                pass
        else:
            if legacy:
                # The parser, read-only previews and repeat reviews all use the
                # same converted file. Never write beside the user's original.
                from .legacy_word import convert_doc
                self.conversions += 1
                if self.conversions > MAX_FILES:
                    raise _limit("单批最多转换 200 份 DOC，请分批导入。")
                raw = b"".join(_chunks(stream, size))
                if verify is not None:
                    verify()
                try:
                    alias = doc_copy_name(path)
                    converted = convert_doc(raw)
                except ApiError as exc:
                    if strict or exc.code == ErrorCode.TOO_LARGE:
                        raise
                    self.skip(path, exc.message)
                    return
                origin = {"path": path, "size": size, "sha256": hashlib.sha256(raw).hexdigest()}
                del raw
                path, size, stream = alias, len(converted), io.BytesIO(converted)
            _check_size(size, self.total_bytes + size)
            target = self.folder / f"material-{len(self.items) + 1:03d}{Path(path).suffix.lower()}"
            digest = hashlib.sha256()

            def write(output):
                for chunk in _chunks(stream, size):
                    output.write(chunk)
                    digest.update(chunk)
                if verify is not None:
                    verify()

            identity = publish_file(target, write)
            prior_office_bytes = self.office_bytes
            try:
                reason = self._document_error(target)
                if not reason and len(self.items) >= MAX_FILES:
                    raise _limit("有效材料超过 200 份，请分批导入。")
            except BaseException:
                remove_owned(target, identity)
                raise
            if reason:
                remove_owned(target, identity)
            else:
                self.total_bytes += size
                self.items.append({"path": path, "size": size, "sha256": digest.hexdigest(),
                                   "file": target,"expandedSize":self.office_bytes-prior_office_bytes})
                if origin:
                    self.items[-1]["convertedFrom"] = origin
        if reason:
            self.skip(origin["path"] if origin else path, reason)

    def read_zip(self, stream):
        start = stream.tell()
        try:
            if stream.read(4) not in (b"PK\x03\x04", b"PK\x05\x06"):
                raise zipfile.BadZipFile()
            with _package(stream, start) as (package, entries, _):
                for path, info in entries:
                    with package.open(info) as member:
                        self.add(member, path, info.file_size)
                        if member.read(1):
                            raise zipfile.BadZipFile()
        except _BAD_ZIP:
            raise ApiError(ErrorCode.CORRUPT_FILE, "ZIP 损坏或数据不完整，请重新压缩后导入。") from None

    def result(self, kind: str, main: str = "") -> dict:
        if self.conversions:
            # User-provided DOCX files can already have an auto-generated name.
            # Check converted and original paths together before building a map.
            outputs = _Paths()
            for entry in self.items:
                try:
                    outputs.add(entry["path"])
                except ApiError:
                    raise _invalid("DOC 转换副本与现有材料重名，请改名后重新导入。") from None
        result = {"kind": kind, "items": self.items, "fingerprint":batch_fingerprint(self.items,main)}
        if self.selected is None:
            result["skipped"] = self.skipped
        else:
            if self.selected != {item["path"] for item in self.items}:
                raise _invalid("勾选的材料缺失或格式无效，请重新预检。")
            result["main"] = main
        return result


def batch_fingerprint(items,main=""):
    contents=sorted((i["path"], i["size"], i["sha256"]) for i in items)
    key=json.dumps([main,contents],ensure_ascii=False,separators=(",",":"))
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def stage_doc(source: Path, path: str, folder: Path) -> dict:
    """Apply the same conversion and OOXML validation for single-file APIs."""
    batch = _Batch(folder)
    with reading(source) as stream:
        size = os.fstat(stream.fileno()).st_size
        _check_size(size, size)
        batch.add(stream, _path(path), size, strict=True)
    if not batch.items:
        raise ApiError(ErrorCode.CORRUPT_FILE, batch.skipped[0]["reason"])
    return batch.items[0]


def _archive_hash(stream, size: int) -> str:
    start = stream.tell()
    digest = hashlib.sha256()
    for chunk in _chunks(stream, size):
        digest.update(chunk)
    stream.seek(start)
    return digest.hexdigest()


def preview_zip(archive: Path) -> dict:
    """直接预检原始 ZIP。此指纹绑定原包字节，供稍后的勾选提交核对。"""
    try:
        with reading(archive) as stream, tempfile.TemporaryDirectory() as folder:
            size = os.fstat(stream.fileno()).st_size
            _check_size(size, size)
            fingerprint = _archive_hash(stream, size)
            batch = _Batch(Path(folder))
            batch.read_zip(stream)
            batch.result("zip")
            return {"files": [{"path": item["path"], "size": item["size"]} for item in batch.items],
                    "skipped": batch.skipped, "fingerprint": fingerprint}
    except OSError as exc:
        raise storage_error(exc) from None


def _header(stream) -> tuple[dict, list[tuple[str, int]]]:
    size = os.fstat(stream.fileno()).st_size
    n = int.from_bytes(stream.read(4), "big")
    if n > MAX_HEADER_BYTES or size > MAX_BODY_BYTES:
        raise _limit("材料清单超过 2 MiB 或材料超过 500 MiB，请分批导入。")
    if not n or 4 + n > size:
        raise _invalid("材料清单不完整，请重新导入。")
    try:
        data = json.loads(stream.read(n).decode("utf-8"), object_pairs_hook=unique_json_fields)
    except (ValueError, RecursionError):
        raise ApiError(ErrorCode.INVALID_JSON, "材料清单 JSON 无效，请重新导入。") from None
    if not isinstance(data, dict) or data.get("kind") not in ("zip", "folder", "files"):
        raise _invalid("请选择 ZIP、文件夹或多份文件导入。")
    files = data.get("files")
    if not isinstance(files, list):
        raise _invalid("材料清单缺少文件列表。")
    if len(files) > MAX_ENTRIES:
        raise _limit("材料清单超过 3000 个条目，请分批导入。")
    names = _Paths()
    entries = []
    total = 0
    for item in files:
        if not isinstance(item, dict) or type(item.get("size")) is not int or item["size"] < 0:
            raise _invalid("材料大小无效，请重新导入。")
        total += item["size"]
        _check_size(item["size"], total)
        entries.append((names.add(item.get("path")), item["size"]))
    if data["kind"] == "zip" and (len(entries) != 1 or not entries[0][0].lower().endswith(".zip")):
        raise _invalid("压缩包导入请仅选择一份 ZIP。")
    if stream.tell() + total != size:
        raise _invalid("材料清单与上传数据长度不符，请重新导入。")
    return data, entries


def _empty_folder(folder: Path) -> Path:
    folder = local_path(folder)
    folder.mkdir(mode=0o700, exist_ok=True)
    if not stat.S_ISDIR(folder.lstat().st_mode) or any(folder.iterdir()):
        raise _invalid("请为本次材料导入使用独立的空目录。")
    return folder


def _unpack(source: Path, folder: Path, *, preview: bool) -> dict:
    try:
        folder = _empty_folder(folder)
        with reading(source) as stream, pin_directory(folder):
            data, entries = _header(stream)
            kind = data["kind"]
            main, selected = "", None
            if not preview:
                main = _path(data.get("main"))
                included = data.get("included")
                if not isinstance(included, list) or not 1 <= len(included) <= MAX_FILES:
                    raise _invalid("请勾选 1 至 200 份材料，并指定主稿。")
                names = _Paths()
                selected = {names.add(path) for path in included}
                if main not in selected or Path(main).suffix.lower() not in (".pdf", ".doc", ".docx"):
                    raise _invalid("请选择一份已勾选的 PDF、DOC 或 DOCX 作为主稿。")
                def alias(path):
                    return doc_copy_name(path) if Path(path).suffix.lower() == ".doc" else path
                outputs = _Paths()
                selected = {outputs.add(alias(path)) for path in selected}
                main = alias(main)
                if kind == "zip":
                    if data.get("fingerprint") != _archive_hash(stream, entries[0][1]):
                        raise _invalid("ZIP 和预检时的文件不一致，请重新预检。")
                elif data.get("fingerprint", "") != "" or selected != {alias(path) for path, _ in entries}:
                    raise _invalid("上传文件与勾选清单不一致，请重新选择。")
            batch = _Batch(folder, selected)
            if kind == "zip":
                batch.read_zip(stream)
            else:
                for path, size in entries:
                    batch.add(stream, path, size)
            result = batch.result(kind, main)
            if preview and kind == "zip":
                result["container"] = entries[0][0].rsplit("/",1)[-1]
            return result
    except OSError as exc:
        raise storage_error(exc) from None


def unpack_preview(source: Path, folder: Path) -> dict:
    """预检全部材料，允许零份有效文件及仅有 XLSX。调用方负责清理独立目录。"""
    return _unpack(source, folder, preview=True)


def unpack_submission(source: Path, folder: Path) -> dict:
    """核对已勾选清单和主稿，只保留入选文件。调用方负责清理独立目录。"""
    return _unpack(source, folder, preview=False)


def _local_reason(name: str, info: os.stat_result) -> str:
    flags = getattr(info, "st_flags", 0)
    name = name.casefold()
    if stat.S_ISLNK(info.st_mode):
        return "符号链接"
    # Darwin 的 SF_DATALESS 在部分 Python 版本未导出。在 open 前排除云端占位。
    if name.endswith(".icloud") or flags & getattr(stat, "SF_DATALESS", 0x40000000):
        return "云端占位项，请先下载到本机"
    if (flags & getattr(stat, "UF_HIDDEN", 0x8000) or name.startswith(".")
            or name in ("__macosx", "$recycle.bin")):
        return "隐藏文件或系统目录"
    if stat.S_ISDIR(info.st_mode):
        return "应用或文档包目录" if name.endswith(_PACKAGES) else ""
    if not stat.S_ISREG(info.st_mode):
        return "设备、管道或其他特殊文件"
    if info.st_nlink != 1:
        return "硬链接文件"
    return _skip_reason(name, info.st_size)


def _stamp(info: os.stat_result) -> tuple:
    return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size,
            info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_flags", 0))


class _Directory:
    """仅用已打开父目录的描述符访问单个子项，展示路径始终与实际读取路径分开。"""

    def __init__(self, directory: Path, root: os.stat_result, folder: Path, *, excluded=None, only=None):
        self.batch = _Batch(folder)
        self.output = folder.lstat()
        self.chain = [(None, directory, root)]
        self.paths = _Paths()
        self.count = self.total = 0
        self.truncated = False
        self.excluded = {unicodedata.normalize("NFC", p).casefold() for p in excluded or ()}
        self.selected = None
        if only is not None:
            # Traverse a trie of indexed paths. A project reopen never enumerates
            # other documents that happen to live beside the submitted materials.
            if len(only)>MAX_FILES:
                raise _limit("已提交清单超过本轮文件上限。请缩小核对范围。")
            self.selected = {}
            for text in only:
                prefix = ""
                for token in _path(text).split("/"):
                    self.selected.setdefault(prefix, set()).add(token)
                    prefix = f"{prefix}/{token}" if prefix else token

    def current(self) -> bool:
        try:
            return all(os.path.samestat(info, os.stat(name, dir_fd=fd, follow_symlinks=False))
                       for fd, name, info in self.chain)
        except OSError:
            return False

    def walk(self, parent: int, prefix: str):
        names = []
        try:
            if self.selected is not None:
                names = sorted(self.selected.get(prefix, ()))
                # The index above is separately bounded by MAX_FILES and the
                # validated depth, even when assembled across multiple imports.
                self.count += len(names)
            else:
                with os.scandir(parent) as entries:
                    for entry in entries:
                        key = (prefix+"/" if prefix else "") + unicodedata.normalize("NFC",entry.name)
                        if key.casefold() in self.excluded:
                            continue
                        if self.count >= MAX_ENTRIES:
                            self.truncated = True
                            break
                        self.count += 1
                        names.append(entry.name)
        except OSError:
            if not prefix:
                raise
            self.batch.skip(prefix, "目录读取失败，请检查权限")
            return
        for name in sorted(names):
            path = prefix + "/" + name if prefix else name
            try:
                self.visit(parent, name, path)
            except ApiError as exc:
                self.batch.skip(path, exc.message)

    def visit(self, parent: int, name: str, path: str):
        if unicodedata.normalize("NFC",path).casefold() in self.excluded:
            return
        try:
            before = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except OSError:
            self.batch.skip(path, "条目已移动或访问受限")
            return
        reason = _local_reason(name, before)
        if reason:
            self.batch.skip(path, reason)
            return
        if before.st_dev != self.chain[0][2].st_dev:
            self.batch.skip(path, "其他存储卷的挂载项")
            return
        if os.path.samestat(self.output, before):
            self.batch.skip(path, "本次导入的临时目录")
            return
        directory = stat.S_ISDIR(before.st_mode)
        if self.selected is not None and directory != (path in self.selected):
            self.batch.skip(path,"已提交的文件或目录类型发生变化，请重新选择")
            return
        if directory and self.truncated:
            return
        if directory and len(self.chain) >= MAX_DEPTH:
            self.batch.skip(path, f"子目录内容超出 {MAX_DEPTH} 层路径限制")
            return
        path = self.paths.add(path, directory)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        if directory:
            flags |= os.O_DIRECTORY
        else:
            if len(self.batch.items) >= MAX_FILES:
                self.batch.skip(path, f"已达到 {MAX_FILES} 份材料上限，请分批导入")
                return
            _check_size(before.st_size, self.total + before.st_size)
        if not self.current():
            raise _invalid("工作目录已变更，请重新选择。")
        try:
            fd = os.open(name, flags, dir_fd=parent)
        except OSError:
            self.batch.skip(path, "条目已变更或无读取权限")
            return

        def verify():
            try:
                unchanged = (_stamp(before) == _stamp(os.fstat(fd))
                             == _stamp(os.stat(name, dir_fd=parent, follow_symlinks=False)))
            except OSError:
                unchanged = False
            if not unchanged or not self.current():
                raise _invalid("读取期间文件或目录已变更，请重新导入。")

        try:
            verify()
            if directory:
                self.chain.append((parent, name, before))
                try:
                    self.walk(fd, path)
                finally:
                    self.chain.pop()
            else:
                self.total += before.st_size
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    self.batch.add(stream, path, before.st_size, verify=verify)
        finally:
            os.close(fd)


def unpack_directory(directory: Path, folder: Path, *, excluded=None, only=None, identity=None) -> dict:
    """读取桌面端已确认身份的本地工作目录。返回的路径相对于所选根目录。"""
    if os.name != "posix":
        raise _invalid("此平台请通过浏览器选择文件夹导入。")
    try:
        root = directory.lstat()
        if identity is not None and [root.st_dev,root.st_ino,getattr(root,"st_birthtime_ns",0)] != identity:
            raise _invalid("工作目录已被替换，请重新选择。")
        if not stat.S_ISDIR(root.st_mode) or _local_reason(directory.name, root):
            raise _invalid("请选择本地普通工作目录，避开链接、隐藏目录、占位项和应用包。")
        folder = _empty_folder(folder)
        if os.path.samestat(root, folder.lstat()):
            raise _invalid("导入暂存目录与工作目录需分开。")
        runner = _Directory(directory, root, folder, excluded=excluded, only=only)
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not os.path.samestat(root, os.fstat(fd)) or not runner.current():
                raise _invalid("工作目录已变更，请重新选择。")
            runner.walk(fd, "")
            if not runner.current():
                raise _invalid("工作目录已变更，请重新选择。")
            if runner.truncated:
                runner.batch.skip("工作目录", f"已达到 {MAX_ENTRIES} 个条目的扫描上限，其余内容请分批导入")
            return runner.batch.result("folder")
        finally:
            os.close(fd)
    except OSError as exc:
        raise storage_error(exc) from None
