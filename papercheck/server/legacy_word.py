"""Local .doc import. Preserve the original upstream; only return a checked DOCX snapshot."""

from __future__ import annotations

from io import BytesIO
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import tempfile
from time import monotonic
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

from docx import Document
from lxml import etree as ET

from .models import ApiError, ErrorCode


_MAX_BYTES = 200 * 1024**2
_MAX_XML = 128 * 1024**2
_TIMEOUT = 45
_OLE = bytes.fromhex("D0CF11E0A1B11AE1")
_END = 0xFFFFFFFE
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_OD = "{urn:oasis:names:tc:opendocument:xmlns:table:1.0}"
_OT = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
_CORRUPT = "旧版 Word 文件损坏或格式不符。请用 WPS 或 Word 打开后另存为 DOCX，再导入。"
_PROTECTED = "Word 文件受密码保护，请提供已获授权、可直接读取的 DOCX 副本。"
_COMPLEX = "本机转换无法可靠保留这份 DOC 的表格、图像或附加内容。请用 WPS 或 Word 另存为 DOCX 后导入。"
_MACRO = "检测到宏、嵌入对象或外部域。请用 WPS 或 Word 另存为不含活动内容的 DOCX 后导入。"


def _require(valid, message=_CORRUPT):
    if not valid:
        raise ApiError(ErrorCode.CORRUPT_FILE, message)


def _limit(valid):
    if not valid:
        raise ApiError(ErrorCode.TOO_LARGE, "Word 转换超出本机处理上限，请拆分后再导入。")


def _word_flags(data: bytes, *, formatting=None) -> bool:
    """Check the OLE directory and Word FIB before invoking a document reader.

    MS-CFB §§2.2–2.6. Small streams start in the root mini stream, not at a file
    sector. Never search the body for a magic signature or user-supplied string.
    """
    def uint(b, offset):
        return struct.unpack_from("<I", b, offset)[0]

    _require(len(data) >= 512 and data[28:30] == b"\xfe\xff" and data[32:34] == b"\x06\0")
    version, _, shift = struct.unpack_from("<HHH", data, 26)
    _require((version, shift) in ((3, 9), (4, 12)) and uint(data, 56) == 4096)
    size = 1 << shift
    available = len(data) // size - 1
    _require(available > 0 and len(data) % size == 0)

    def sector(index):
        _require(index < available)
        return data[(index + 1) * size:(index + 2) * size]

    # Read only the FAT index, then walk bounded, cycle-checked chains on demand.
    count = uint(data, 44)
    _require(0 < count <= available)
    _limit(count <= 4096)
    fat = list(struct.unpack_from("<109I", data, 76))
    nxt = uint(data, 68)
    while len(fat) < count:
        block = sector(nxt)
        fat.extend(struct.unpack_from(f"<{size // 4 - 1}I", block))
        nxt = uint(block, size - 4)
    fat = fat[:count]

    def chain(index):
        seen = set()
        while index != _END:
            _require(index not in seen and index < available)
            _limit(len(seen) < 32768)
            seen.add(index)
            yield sector(index)
            page, pos = divmod(index, size // 4)
            _require(page < count)
            index = uint(sector(fat[page]), 4 * pos)

    entries = {}
    for block in chain(uint(data, 48)):
        for i in range(0, size, 128):
            kind = block[i + 66]
            if not kind:
                continue
            length = struct.unpack_from("<H", block, i + 64)[0]
            _require(2 <= length <= 64 and length % 2 == 0)
            name = block[i:i + length - 2].decode("utf-16le").casefold()
            _require(name not in {"encryptedpackage", "encryptioninfo"}, _PROTECTED)
            _require(name not in {"vba", "_vba_project", "macros", "objectpool"}, _MACRO)
            if name in {"root entry", "worddocument", "0table", "1table"}:
                _require(name not in entries and kind == (5 if name == "root entry" else 2))
                entries[name] = uint(block, i + 116), uint(block, i + 120)
    _require("root entry" in entries and "worddocument" in entries)
    start, length = entries["worddocument"]
    _require(128 <= length <= len(data))
    if length >= 4096:
        fib = sector(start)
    else:
        root, total = entries["root entry"]
        _require(128 <= total <= len(data) and uint(data, 64) > 0)
        def at(first, offset, width):
            page, pos = divmod(offset, size)
            _require(page < available)
            return next(b[pos:pos + width] for j, b in enumerate(chain(first)) if j == page)
        second = uint(at(uint(data, 60), start * 4, 4), 0)
        _require(start != second and (max(start, second) + 1) * 64 <= total)
        fib = at(root, start * 64, 64) + at(root, second * 64, 64)
    # MS-DOC §§2.5.2, 2.5.4. Reject encrypted documents without requesting
    # passwords. The native text reader flattens secondary stories into the body.
    _require(fib[:2] == b"\xec\xa5" and struct.unpack_from("<H", fib, 2)[0] >= 0xC1)
    flags = struct.unpack_from("<H", fib, 10)[0]
    _require(not (flags & 0x100), _PROTECTED)
    _require(("1table" if flags & 0x200 else "0table") in entries)
    # ccpFtn, ccpHdd, ccpMcr, ccpAtn, ccpEdn, ccpTxbx and ccpHdrTxbx.
    complex_content = bool(flags & 8 or any(struct.unpack_from("<7I", fib, 80)))
    if formatting is not None and not complex_content:
        # Preserve the optional direct row styles for the native fallback only.
        # Never make an otherwise readable manuscript depend on style decoding.
        def stream(name):
            first, count = entries[name]
            _require(4096 <= count <= 16*1024**2)
            n = (count+size-1)//size
            return b"".join(block for j,block in zip(range(n),chain(first)))[:count]
        try:
            word = stream("worddocument")
            table = stream("1table" if flags & 0x200 else "0table")
            formatting.extend((word, _papx_rows(word,table)))
        except (ApiError, IndexError, struct.error, ValueError):
            pass
    return complex_content


def _office() -> Path | None:
    # No PATH lookup. A report directory or active shell can contain a program
    # called "soffice". A system-installed copy is optional on macOS.
    if sys.platform == "darwin":
        choices = [Path("/Applications/LibreOffice.app/Contents/MacOS/soffice")]
    elif os.name == "nt":
        choices = [Path(os.environ.get(env, fallback)) / "LibreOffice/program/soffice.com"
                   for env, fallback in (("ProgramFiles", r"C:\Program Files"),
                                        ("ProgramFiles(x86)", r"C:\Program Files (x86)"))]
    else:
        choices = [Path("/usr/bin/soffice"), Path("/usr/lib/libreoffice/program/soffice")]
    return next((p for p in choices if p.is_absolute() and p.is_file() and os.access(p, os.X_OK)), None)


# An independent, disposable profile with all scripting disabled. Do not update
# document fields, charts or links on open and never attach to an existing GUI.
_PROFILE = """<?xml version="1.0" encoding="UTF-8"?>
<oor:items xmlns:oor="http://openoffice.org/2001/registry">
<item oor:path="/org.openoffice.Office.Common/Security/Scripting">
<prop oor:name="DisableMacrosExecution" oor:op="fuse"><value>true</value></prop>
<prop oor:name="MacroSecurityLevel" oor:op="fuse"><value>3</value></prop>
<prop oor:name="BlockUntrustedRefererLinks" oor:op="fuse"><value>true</value></prop></item>
<item oor:path="/org.openoffice.Office.Writer/Content/Update">
<prop oor:name="Link" oor:op="fuse"><value>2</value></prop>
<prop oor:name="Field" oor:op="fuse"><value>false</value></prop>
<prop oor:name="Chart" oor:op="fuse"><value>false</value></prop></item>
</oor:items>"""
_SANDBOX = """(version 1)
(allow default)
(deny network*)
(deny file-read-data (subpath "/Users") (subpath "/Volumes") (subpath "/private/tmp")
 (subpath "/private/var/folders") (subpath "/private/var/root"))
(allow file-read-data (subpath (param "APP")) (subpath (param "WORK")))
(deny file-write*)
(allow file-write* (subpath (param "WORK")) (literal "/dev/null"))"""


def _run(work, cmd, *, output=None):
    env = {k:os.environ[k] for k in ("SystemRoot", "WINDIR") if k in os.environ}
    env.update(HOME=str(work), CFFIXED_USER_HOME=str(work), LANG="en_US.UTF-8",
               TMPDIR=str(work) + os.sep, TEMP=str(work), TMP=str(work),
               PATH=os.defpath, SAL_USE_VCLPLUGIN="svp")
    if sys.platform == "darwin":
        app = Path(cmd[0]).parents[2] if cmd[0] != "/usr/bin/textutil" else Path("/usr/bin")
        cmd = ["/usr/bin/sandbox-exec", "-D", "WORK=" + str(work), "-D", "APP=" + str(app),
               "-p", _SANDBOX, *cmd]
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    target = Path(output.name) if output else work / "report.docx"
    with subprocess.Popen(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          stdout=output or subprocess.DEVNULL, creationflags=flags,
                          start_new_session=os.name != "nt") as proc:
        deadline = monotonic() + _TIMEOUT
        try:
            while True:
                try:
                    code = proc.wait(timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    if monotonic() >= deadline:
                        raise ApiError(ErrorCode.IO_ERROR, "本机 DOC 转换超时，请另存为 DOCX 后再导入。") from None
                    if target.exists():
                        _limit(target.lstat().st_size <= _MAX_BYTES)
            _require(code == 0)
        finally:
            if proc.returncode is None:
                try:
                    if os.name == "nt":
                        proc.kill()
                    else:
                        os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def _read(path):
    _require(path.is_file() and not path.is_symlink())
    _limit(path.stat().st_size <= _MAX_BYTES)
    return path.read_bytes()


def _via_office(work, source, office):
    profile = work / "profile"
    (profile / "user").mkdir(parents=True)
    (profile / "user/registrymodifications.xcu").write_text(_PROFILE, encoding="utf-8")
    _run(work, [str(office), "-env:UserInstallation=" + profile.as_uri(), "--headless", "--norestore",
               "--nodefault", "--nologo", "--nofirststartwizard", "--convert-to", "docx:Office Open XML Text",
               "--outdir", str(work), str(source)])
    return _read(work / "report.docx")


def _xml(package, name):
    _limit(package.getinfo(name).file_size <= _MAX_XML)
    node = ET.fromstring(package.read(name), parser=ET.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
    _require(not node.getroottree().docinfo.doctype)
    return node


def _native_structure(work, source):
    odt = work / "structure.odt"
    with odt.open("xb") as stream:
        _run(work, ["/usr/bin/textutil", "-format", source.suffix[1:], "-convert", "odt", "-noload",
                   "-nostore", "-strip", "-stdout", str(source)], output=stream)
    with ZipFile(BytesIO(_read(odt))) as result:
        mirror = _xml(result, "content.xml")
    blocks = mirror.find(".//{*}body/{*}text")
    _require(blocks is not None, _COMPLEX)
    return blocks


def _papx_rows(word, table):
    """Read optional Word 97 table-row formatting from the PAPX page index.

    Only use bounded, indexed records (MS-DOC PlcfBtePapx/PapxFkp). Later we
    also check the expected cell separators and exact text of each row in the
    WordDocument stream. Richer stories and unsupported formats use the normal
    converter. No style record ever supplies text to a review.
    """
    _require(struct.unpack_from("<H",word,32)[0]==14 and struct.unpack_from("<H",word,62)[0]==22
             and struct.unpack_from("<H",word,152)[0]>=14)
    pos, length = struct.unpack_from("<II",word,154 + 8*13)
    pages, residual = divmod(length - 4, 8)
    _require(not residual and 0 < pages <= min(len(word)//512,8192) and pos + length <= len(table))
    rows = []
    previous = 0
    for idx in range(pages):
        page = struct.unpack_from("<I",table,pos + 4*(pages + 1 + idx))[0]
        data = word[512*page:512*(page+1)]
        _require(len(data)==512)
        n = data[-1]
        bx = 4*(n+1)
        _require(0 < n and bx+13*n <= 511)
        for k in range(n):
            start, end = struct.unpack_from("<II",data,4*k)
            _require(previous <= start < end <= len(word))
            previous = end
            offset = 2*data[bx+13*k]
            if not offset or word[start:end] not in (b"\x07", b"\x07\x00"):
                continue
            # Row end paragraph. Skip istd, then walk the size-delimited sprms.
            _require(offset >= bx+13*n and offset < 510)
            size = 2*data[offset]-1
            offset += 1
            if size < 0:
                size = 2*data[offset]
                offset += 1
            stop = offset + size
            _require(2 <= size and stop <= 511)
            offset += 2
            row_end, definition, colors, borders, height = False, b"", b"", [], 0
            while offset < stop:
                code = struct.unpack_from("<H",data,offset)[0]
                offset += 2
                amount = (1,1,2,4,2,2,0,3)[code>>13]
                if code == 0xD608:  # sprmTDefTable uses a two-byte length.
                    amount = struct.unpack_from("<H",data,offset)[0] - 1
                    offset += 2
                elif not amount:
                    amount = data[offset]
                    offset += 1
                _require(0 <= amount <= stop-offset)
                value = data[offset:offset+amount]
                offset += amount
                if code == 0x2417:
                    row_end = value == b"\x01"
                elif code == 0xD608:
                    definition = value
                elif code in (0xD612, 0xD670) and not colors:
                    colors = value  # array of SHD, with explicit RGB background
                elif code == 0xD62F and len(value)==11:
                    borders.append(value)  # range, edge mask, BRC
                elif code == 0x9407:
                    height = struct.unpack("<h",value)[0]
            if not row_end:
                continue
            _require(definition and 0 < definition[0] <= 63 and len(rows)<32768)
            width = definition[0]
            grid = struct.unpack_from(f"<{width+1}h",definition,1)
            widths = tuple(b-a for a,b in zip(grid,grid[1:]))
            _require(min(widths)>0 and sum(widths)<=31680)
            rows.append((start, widths, colors, borders, height))
    return rows


def _restore_row(word, row, cells, record):
    start, widths, shades, borders, height = record
    # Colors from another row could invert a cell's contrast. Check the complete
    # row in its original UTF-16 range, including its preceding cell/paragraph mark.
    if len(cells) != len(widths) or any(c.find(_W+"tcPr") is not None for c in cells):
        return
    parts = ["\r".join("".join(t.text or "" for t in p.iter(_W+"t"))
                       for p in c.findall(_W+"p")) for c in cells]
    encoded = ("\x07".join(parts)+"\x07").encode("utf-16le")
    begin = start - len(encoded)
    if not word.endswith(encoded, 0, start):
        return
    if begin != struct.unpack_from("<I", word, 24)[0] and word[begin-2:begin] not in (b"\x07\0", b"\r\0"):
        return
    table = row.getparent()
    if row is table.find(_W+"tr"):
        for col, width in zip(table.findall(f"{_W}tblGrid/{_W}gridCol"), widths):
            col.set(_W+"w", str(width))
    if 0 < height < 31680 and row.find(_W+"trPr") is None:
        props = ET.Element(_W+"trPr")
        ET.SubElement(props, _W+"trHeight", {_W+"val":str(height), _W+"hRule":"atLeast"})
        row.insert(0, props)
    for j, cell in enumerate(cells):
        props = ET.Element(_W+"tcPr")
        cell.insert(0, props)
        ET.SubElement(props, _W+"tcW", {_W+"type":"dxa", _W+"w":str(widths[j])})
        edges = ET.Element(_W+"tcBorders")
        for mask, name in ((1,"top"),(2,"left"),(4,"bottom"),(8,"right")):
            border = next((b for b in reversed(borders) if b[0] <= j < b[1] and b[2] & mask), None)
            if border and border[7] and border[8] in (1,2,3,6,7):
                kind = {1:"single",2:"thick",3:"double",6:"dotted",7:"dashed"}[border[8]]
                ET.SubElement(edges, _W+name, {
                    _W+"val":kind, _W+"sz":str(max(2,min(border[7],96))),
                    _W+"color":border[3:6].hex().upper() if not border[6] else "auto",
                })
        if len(edges):
            props.append(edges)
        shade = shades[j*10:(j+1)*10]
        if len(shade) == 10 and shade[7:] == b"\0\0\0":
            ET.SubElement(props, _W+"shd", {_W+"val":"clear", _W+"color":"auto",
                                          _W+"fill":shade[4:7].hex().upper()})


def _style_table_rows(document, binary):
    """Restore table styles. If a cell lost its backing, make pale letters readable."""
    rows = document.findall(f"{_W}body/{_W}tbl/{_W}tr")
    word, styles = binary or (b"", [])
    for i, row in enumerate(rows):
        cells = row.findall(_W+"tc")
        if len(rows) == len(styles):
            _restore_row(word, row, cells, styles[i])
        for cell in cells:
            if cell.find(f"{_W}tcPr/{_W}shd") is not None:
                continue
            for props in cell.iter(_W+"rPr"):
                ink = props.find(_W+"color")
                if ink is None or props.find(_W+"highlight") is not None or props.find(_W+"shd") is not None:
                    continue
                value = ink.get(_W+"val","")
                if len(value) == 6 and all(c in "0123456789abcdefABCDEF" for c in value):
                    r, g, b = bytes.fromhex(value)
                    if 299*r + 587*g + 114*b > 170000:
                        ink.attrib.clear()
                        ink.set(_W+"val","000000")


def _native_tables(work, source, document, blocks=None):
    """textutil's Word exporter emits cell paragraphs without row boundaries.
    Its ODT exporter keeps cells. Reuse the DOCX runs only after matching every
    paragraph in order. Reject ambiguous spans or missing content.
    """
    if blocks is None:
        blocks = _native_structure(work, source)
    body = document.find(_W + "body")
    _require(body is not None, _COMPLEX)
    if body.findall(_W + "tbl"):
        _require(len(body.findall(_W + "tbl")) == len(blocks.findall(_OD + "table")), _COMPLEX)
        return
    paragraphs = iter(body.findall(_W + "p"))

    def take(odt_paragraph):
        p = next(paragraphs, None)
        _require(odt_paragraph.tag in (_OT + "p", _OT + "h") and p is not None, _COMPLEX)
        left = "".join(odt_paragraph.itertext()).split()
        right = "".join(x.text or "" for x in p.iter(_W + "t")).split()
        _require("".join(left) == "".join(right), _COMPLEX)
        return p

    for block in blocks:
        if block.tag != _OD + "table":
            take(block)
            continue
        width = len(block.findall(_OD + "table-column"))
        rows = block.findall(_OD + "table-row")
        _require(rows and 0 < width <= 128 and len(rows) + width == len(block), _COMPLEX)
        table = ET.Element(_W + "tbl")
        grid = ET.SubElement(table, _W + "tblGrid")
        for _ in range(width):
            ET.SubElement(grid, _W + "gridCol", {_W + "w":str(9000 // width)})
        for row in rows:
            _require(len(row) == width, _COMPLEX)
            tr = ET.SubElement(table, _W + "tr")
            for cell in row:
                _require(cell.tag == _OD + "table-cell" and len(cell) and
                         not any("spanned" in k or "repeated" in k for k in cell.attrib), _COMPLEX)
                tc = ET.SubElement(tr, _W + "tc")
                for odt_p in cell:
                    p = take(odt_p)
                    if table.getparent() is None:
                        p.addprevious(table)
                    tc.append(p)
    _require(next(paragraphs, None) is None, _COMPLEX)


def _checked(raw, *, native=None, converted=True, formatting=None):
    # Normalize ZIP timestamps so repeated imports of a given source can dedupe.
    dest = BytesIO()
    with ZipFile(BytesIO(raw)) as package, ZipFile(dest, "w") as out:
        parts = package.infolist()
        _limit(len(parts) <= 20_000 and sum(i.file_size for i in parts) <= 1024**3
               and all(i.file_size <= _MAX_BYTES for i in parts))
        names = {i.filename.casefold() for i in parts}
        _require(len(names) == len(parts))
        _require(not any(p.flag_bits & 1 for p in parts), _PROTECTED)
        _require(not any("vbaproject" in name or name.startswith("word/activex/") for name in names), _MACRO)
        _require(not any("macroenabled" in part.get("ContentType", "").lower()
                         for part in _xml(package, "[Content_Types].xml")), _MACRO)
        doc = _xml(package, "word/document.xml")
        _require(doc.tag == _W + "document" and doc.find(_W + "body") is not None)
        if native is not None:
            _native_tables(native[0], native[1], doc, native[2])
            _style_table_rows(doc,formatting)
        for part in sorted(parts, key=lambda item:item.filename):
            name = part.filename
            _require(not name.startswith(("/", "\\")) and "\\" not in name and ".." not in name.split("/"))
            if name.endswith(".rels"):
                _require(all(rel.get("TargetMode") != "External" or rel.get("Type", "").endswith("/hyperlink")
                             for rel in _xml(package, name)), _COMPLEX)
            if converted:
                value = (ET.tostring(doc, encoding="UTF-8", xml_declaration=True, standalone=True)
                         if native and name == "word/document.xml" else package.read(part))
                out.writestr(ZipInfo(name), value, compress_type=ZIP_DEFLATED)
                _limit(dest.tell() <= _MAX_BYTES)
    data = dest.getvalue() if converted else raw
    _limit(len(data) <= _MAX_BYTES)
    checked = Document(BytesIO(data))
    _require(any(t.text and t.text.strip() for t in checked.element.body.iter(_W + "t")), _COMPLEX)
    return data


def _native_copy(work, source, blocks=None, formatting=None):
    target = work / "native.docx"
    with target.open("xb") as out:
        _run(work, ["/usr/bin/textutil", "-format", source.suffix[1:], "-convert", "docx", "-noload",
                   "-nostore", "-strip", "-stdout", str(source)], output=out)
    return _checked(_read(target), native=(work,source,blocks), formatting=formatting)


def _compare_tables(work, source, converted, formatting=None):
    """A Word 97 file ending in a table may import as one flat paragraph in Writer."""
    blocks = _native_structure(work,source)
    tables = blocks.findall(_OD + "table")
    if not tables:
        return converted
    with ZipFile(BytesIO(converted)) as package:
        body = _xml(package, "word/document.xml").find(_W + "body")
        counts = [len(t.findall(_W + "tr")) for t in body.findall(_W + "tbl")]
        if len(counts)>=len(tables) and sum(counts)>=sum(len(t.findall(_OD + "table-row")) for t in tables):
            return converted
        # Recover only an unambiguous rectangular table with the same full body.
        # Never substitute an image-free native rendition for a richer original.
        _require(not any(p.lower().startswith(("word/media/","word/embeddings/")) for p in package.namelist()), _COMPLEX)
        _require(not any(e.tag in {_W+"drawing",_W+"pict",_W+"ins",_W+"del",_W+"object",
                                   _W+"fldChar",_W+"hyperlink"} for e in body.iter()), _COMPLEX)
    result = _native_copy(work,source,blocks,formatting)
    with ZipFile(BytesIO(result)) as package:
        recovered = _xml(package, "word/document.xml").find(_W + "body")
    def letters(node):
        return "".join("".join(t.text or "" for t in node.iter(_W+"t")).split())
    _require(letters(recovered)==letters(body), _COMPLEX)
    return result


def convert_doc(data: bytes) -> bytes:
    """Return a validated DOCX or an ApiError with no path or document text."""
    _require(isinstance(data, bytes) and data)
    _limit(len(data) <= _MAX_BYTES)
    try:
        if data.startswith(b"PK\x03\x04"):
            return _checked(data, converted=False)
        rtf = data.startswith(b"{\\rtf1") and data.rstrip().endswith(b"}")
        _require(rtf or data.startswith(_OLE))
        formatting = [] if sys.platform=="darwin" else None
        complex_content = _word_flags(data,formatting=formatting) if not rtf else False
        if rtf:
            lower = data.lower()
            _require(not any(tag in lower for tag in (b"\\object", b"\\objdata", b"\\field", b"\\filetbl")), _MACRO)
            complex_content = any(tag in lower for tag in (b"\\pict", b"\\header", b"\\footer", b"\\footnote"))
        office = _office()
        if not office:
            if sys.platform != "darwin" or not Path("/usr/bin/textutil").is_file():
                raise ApiError(ErrorCode.UNSUPPORTED_FORMAT,
                               "本机缺少 DOC 转换组件。请安装 LibreOffice，或用 WPS、Word 另存为 DOCX 后导入。")
            _require(not complex_content, _COMPLEX)
        with tempfile.TemporaryDirectory(prefix="papercheck-word-") as directory:
            work = Path(directory).resolve()
            source = work / ("report.rtf" if rtf else "report.doc")
            source.write_bytes(data)
            if office:
                result = _checked(_via_office(work, source, office))
                if (sys.platform == "darwin" and not rtf and not complex_content
                        and Path("/usr/bin/textutil").is_file()):
                    return _compare_tables(work, source, result, formatting)
                return result
            return _native_copy(work,source,formatting=formatting)
    except ApiError:
        raise
    except (OSError, subprocess.SubprocessError):
        raise ApiError(ErrorCode.IO_ERROR, "本机 DOC 转换未成功，请用 WPS 或 Word 另存为 DOCX 后导入。") from None
    except Exception:
        raise ApiError(ErrorCode.CORRUPT_FILE, _CORRUPT) from None
