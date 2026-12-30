"""只读材料快照。快照路径只用于打开文件，所有定位均使用材料内的相对名称。

预检只取样本，正式核对重新读取。表格行同时给出可读摘录和按原值定位的字段。
"""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path, PurePosixPath
import posixpath
import re
from sys import getsizeof
from zipfile import ZipFile

from lxml import etree
from openpyxl.utils.cell import column_index_from_string, get_column_letter
import pymupdf

from .local_files import reading
from .pdfvision import _RENDER_LOCK


_MIB = 1024 ** 2
MAX_FILE_BYTES = 200 * _MIB
MAX_PARTS = 3_000
MAX_EXPANDED_BYTES = 500 * _MIB
MAX_XML_BYTES = 128 * _MIB
# Full reads are bounded by the memory of retained rows, not a sample length.
# A four-byte character can have several live copies during cleaning/joining.
MAX_RESULT_BYTES = 128 * _MIB
MAX_CELL_CHARS = MAX_RESULT_BYTES // 32
MAX_ROW_CHARS = MAX_RESULT_BYTES // 16
MAX_COLUMNS = 16_384  # Excel XFD
MAX_ROWS = MAX_RESULT_BYTES // 256  # below the minimum cost of one row
MAX_ISSUES = 10_000


class _Limit(Exception):
    """A named reading limit. Never interpolate underlying parser exceptions."""

    def __init__(self, reason: str, position: str = ""):
        super().__init__(reason)
        self.position = position


def row_bytes(row: dict) -> int:
    """Approximate retained CPython bytes, excluding shared dict keys and allocator overhead."""
    fields = row["fields"] + row["cells"]
    return (8 + getsizeof(row) + getsizeof(row["text"]) + getsizeof(row["location"])
            + getsizeof(fields) + getsizeof(row["headers"])
            + sum(getsizeof(f) + sum(map(getsizeof, f.values())) for f in fields))


def _clean(value: str) -> str:
    return " ".join(value.split())


class _Reader:
    def __init__(self, preview: bool, legacy: bool, include_hidden: bool):
        self.legacy = legacy
        self.include_hidden = include_hidden is True and not preview and not legacy
        self.preview = preview
        self.rows = []
        self.sheets = []
        self.limited = []
        self.issues = []
        self._last_cell = {}
        self.position = "整份材料"
        self.remaining = MAX_RESULT_BYTES
        self.chars = self.fields = 0
        self.max_rows = 512 if preview else 16_000 if legacy else MAX_ROWS
        self.max_cell_chars = 1_024 if preview or legacy else MAX_CELL_CHARS
        self.max_columns = 128 if preview or legacy else MAX_COLUMNS

    def note(self, reason, position="", *, cell=None):
        """Keep the short compatibility summary separate from exact, value-free locations."""
        if not self.preview:
            position = position or self.position
            if cell:
                sheet, col, row = cell
                key = (sheet, col, reason)
                previous = self._last_cell.get(key)
                if previous and previous[0] + 1 == row:
                    _, start, item = previous
                    item["position"] = f"{start}:{get_column_letter(col)}{row}"
                    self._last_cell[key] = row, start, item
                    return
            if len(self.issues) >= MAX_ISSUES:
                raise _Limit("未读位置过多，已停止读取以保护内存。", f"从 {position} 起至材料末尾")
            item = {"position": position, "reason": reason}
            self.issues.append(item)
            if cell:
                self._last_cell[key] = row, position, item
        self.summary(reason, position)

    def summary(self, reason, position=""):
        message = f"{position} {reason}" if position else reason
        if message in self.limited:
            return
        if len(self.limited) < 12:
            self.limited.append(message)
        elif len(self.limited) == 12:
            self.limited.append("其余受限项请查看未读位置。" if not self.preview else "其余受限项已省略。")

    def stop(self, reason, position=""):
        """A final range is always retained, including when the issue budget is exhausted."""
        position = position or self.position
        if not self.preview:
            self.issues.append({"position": position, "reason": reason})
        self.summary(reason, position)

    def reserve(self, size, position):
        if size > self.remaining:
            raise _Limit("解析结果达到本机内存保护上限，后续内容待核。", f"从 {position} 起至材料末尾")
        self.remaining -= size

    def put(self, text: str, location: str, fields=None, *, cells=None, headers=None,
            header_location="", scan_page=0, confidence=None):
        if not text:
            return
        if len(self.rows) >= self.max_rows:
            raise _Limit(f"读取达到 {self.max_rows} 行，后续内容待核。", f"从 {location} 起至材料末尾")
        if self.preview or self.legacy:
            self.chars += len(text)
            self.fields += len(fields or ())
            chars, count = (60_000, 2_000) if self.preview else (2_000_000, 80_000)
            if self.chars > chars or self.fields > count:
                raise _Limit(f"摘录达到 {chars} 字符或 {count} 字段上限，后续内容待核。")
        row = {"text": text, "location": location, "fields": fields or [],
               "cells": cells or [], "headers": headers or {},
               "headerLocation": header_location if headers else ""}
        if scan_page:
            row.update(source="ocr", pageNo=scan_page, confidence=confidence, lineNumberReliable=False)
        self.reserve(row_bytes(row), location)
        self.rows.append(row)


_NUMBER = re.compile(r"^[<>=≤≥~约±+\-−（(\s]*(?:\d|\.\d)")
_UNIT = re.compile(r"(?:例|人|名|个|次|条|份|天|周|岁|%|％|小时|分钟|(?:[μµunmk]?g|[mμµu]?L|h|min)(?:/\w+)?)$", re.I)
_ID_COLUMN = re.compile(r"编号|编码|标识|序号|\b(?:id|usubjid|subjid)\b", re.I)


def rendered_cell_ranges(text, cells, headers):
    """Match one *whole* approved row, excluding generated labels from values.

    Both plain heading rows and labelled data rows occur in the reader.
    A text-only detail row can have headers and no numeric fields.
    """
    for labelled in (False, True):
        cursor, spans, pieces = 0, {}, []
        for address, value in cells:
            name = headers.get(address, "") if labelled else ""
            prefix = name + "=" if name else ""
            pieces.append(prefix + value)
            begin = cursor + len(prefix)
            spans[address] = (begin,begin+len(value))
            cursor = begin + len(value) + 3
        if " | ".join(pieces) == text:
            return spans
    return {}


class _Table:
    """Share row/column semantics across Word tables, PDF grids and spreadsheets."""

    def __init__(self, reader: _Reader, name: str, *, excel=False, paragraphs=False):
        self.reader = reader
        self.name = name
        self.excel = excel
        self.paragraphs = paragraphs
        self.header_location = ""
        self.headers = {}

    def add(self, row: int, cells: dict[int, str]):
        values = {}
        length = 0
        row_position = f"{self.name} 第 {row} 行"
        for col, value in cells.items():
            if not value:
                continue
            if col > self.reader.max_columns:
                self.reader.note(f"列号超出可读取范围（前 {self.reader.max_columns} 列），已跳过。",
                                 f"{row_position} 第 {col} 列")
                continue
            if len(value) > self.reader.max_cell_chars:
                address = (f"{self.name}!{get_column_letter(col)}{row}" if self.excel
                           else f"{row_position} 第 {col} 列")
                self.reader.note(f"单元格超过 {self.reader.max_cell_chars} 字符，已跳过。", address,
                                 cell=(self.name, col, row) if self.excel else None)
                continue
            # Repeated shared-string references may expand one tiny XML row by gigabytes.
            length += len(value) + 3
            if length > MAX_ROW_CHARS:
                self.reader.note("整行展开后超过本机内存保护上限，已跳过此行。", row_position)
                self.headers = {}
                return
            # For current Word tables each paragraph is cleaned separately;
            # keep its boundary in the quoted cell, including empty paragraphs.
            value = value.strip() if self.paragraphs else _clean(value)
            if value:
                values[col] = value
        if not values:
            self.headers = {}
            return
        first, last = min(values), max(values)
        if self.excel:
            loc = f"{self.name}!{get_column_letter(first)}{row}"
            if first != last:
                loc += f":{get_column_letter(last)}{row}"
        else:
            loc = f"{self.name} 第 {row} 行"
        raw_cells = [{"column": col, "value": value,
                      "location": (f"{self.name}!{get_column_letter(col)}{row}" if self.excel
                                   else f"{loc} 第 {col} 列")}
                     for col, value in values.items()]
        numeric = {col for col, v in values.items() if _NUMBER.match(v)}
        # A one-cell title can precede a whole header row. A key/value row
        # starting immediately with data needs no synthetic header.
        if not numeric and (not self.headers or len(self.headers) < len(values)):
            self.headers = values
            self.header_location = loc
            self.reader.put(" | ".join(values.values()), loc, cells=raw_cells,
                            headers=self.headers, header_location=loc)
            return
        if length + sum(len(self.headers.get(col, "")) + 1 for col in values) > MAX_ROW_CHARS:
            self.reader.note("整行连同表头超过本机内存保护上限，已跳过此行。", loc)
            return
        units = {col for col, v in values.items() if self.headers.get(col, "").lower()
                 in ("单位", "unit", "units") or _UNIT.fullmatch(v)}
        unit = next((values[col] for col in values if col in units), "")
        labels = []
        for col, value in values.items():
            header = self.headers.get(col, "")
            if col in units:
                continue
            if header in ("组", "组别", "分组", "队列", "阶段", "周期", "中心", "场景"):
                kind = "组" if "组" in header else header
                if kind not in value and value not in ("合计", "总计", "全部", "全体", "总体"):
                    value = value + kind if kind == "组" else kind + value
            elif col in numeric and not _ID_COLUMN.search(header):
                continue
            labels.append(value)
        fields = []
        text = []
        for col, value in values.items():
            header = self.headers.get(col, "")
            text.append(f"{header}={value}" if header else value)
            if (col not in numeric or _ID_COLUMN.search(header) or col in units
                    or header in ("组", "组别", "分组", "队列", "阶段", "周期", "中心", "场景")):
                continue
            # Only the derived lookup label is bounded. Keep the full original
            # cell in the row and numeric field, without copying a long label per column.
            label = " ".join(dict.fromkeys(s[:300] for s in [*labels[:3], header])).strip()
            if unit and len(label) < 300 and unit not in label:
                label += f"（{unit[:300]}）"
            address = (f"{self.name}!{get_column_letter(col)}{row}" if self.excel
                       else f"{loc} 第 {col} 列")
            fields.append({"label": label[:300], "value": value, "location": address})
        self.reader.put(" | ".join(text), loc, fields, cells=raw_cells,
                        headers=self.headers, header_location=self.header_location)


# OOXML 部件只在压缩包内按名称读取。跳过嵌入对象、超链接、外部关系和公式正文。
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_S = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _xml(package: ZipFile, name: str, tags):
    """Stream selected records and discard them before parsing the next block."""
    if package.getinfo(name).file_size > MAX_XML_BYTES:
        raise _Limit(f"Office 数据部件超过 {MAX_XML_BYTES // _MIB} MiB，已跳过。")
    with package.open(name) as source:
        for _, node in etree.iterparse(source, tag=tags, no_network=True,
                                       resolve_entities=False, load_dtd=False):
            # A Word cell owns its paragraphs until the row is emitted.
            if name == "word/document.xml":
                parent = node.getparent()
                if node.tag == _W + "tr":
                    if parent.tag != _W + "tbl" or parent.getparent().tag != _W + "body":
                        continue
                elif parent.tag != _W + "body":
                    continue
            yield node
            node.clear()
            parent = node.getparent()
            if node.tag == _W + "tr":
                # Visibility can be inherited from tblPr, retain it for every row.
                while node.getprevious() is not None and node.getprevious().tag == _W + "tr":
                    parent.remove(node.getprevious())
            else:
                while node.getprevious() is not None:
                    del parent[0]


def _word_text(paragraph):
    return _clean("".join(n.text if n.tag == _W + "t" else " "
                          for n in paragraph.iter(_W + "t", _W + "tab", _W + "br")
                          if n.text is not None or n.tag != _W + "t"))


def _docx(package: ZipFile, reader: _Reader, *, word_tables_version=2):
    from .word_scope import WordScope, word_extras
    from .word_tables import WordTables

    visibility = WordScope(package, word_tables_version=word_tables_version)
    nested = WordTables(visibility) if word_tables_version == 2 else None
    parts = {}

    # Count empty paragraphs as well so the location follows Word's body order.
    para = table_no = 0
    row = 0
    reader.position = "Word 正文"
    for node in _xml(package, "word/document.xml", (_W + "p", _W + "tr", _W + "tbl")):
        if node.tag == _W + "tbl":
            parts.clear()
            row = 0
            table_no += 1
            continue
        if node.tag == _W + "p":
            para += 1
            reader.position = f"第 {para} 段"
        else:
            if nested is not None:
                row += 1
                for entry in nested.rows(node, table_no+1, row):
                    reader.position = entry.location
                    if not reader.preview:
                        for reason in entry.gaps:
                            reader.note(reason, reader.position)
                    part = entry.address
                    if entry.number == 1:
                        parts[part.token] = _Table(reader, part.path, paragraphs=True)
                    cells = {col:"\n".join(_word_text(p) for p in cell.iterchildren(_W+"p"))
                             for col,cell in entry.cells}
                    parts[part.token].add(entry.number, cells)
                continue
            if not row:
                table = _Table(reader, f"表 {table_no+1}")
            row += 1
            reader.position = f"表 {table_no+1} 第 {row} 行"
        gaps, _ = visibility.filter(node)
        if not reader.preview:
            for reason in gaps:
                reader.note(reason, reader.position)
        if node.tag == _W + "p":
            reader.put(_word_text(node), reader.position)
            continue
        cells = {}
        for col, tc in visibility.columns(node):
            cells[col] = " ".join(_word_text(p) for p in tc.iterchildren(_W + "p"))
        table.add(row, cells)
    if not reader.preview:
        for position, reason, excluded in word_extras(package, material=True):
            if not excluded:
                reader.note(reason, position)


def _rich_text(node):
    return "".join(t.text or "" for t in node.iter(_S + "t")
                   if t.getparent().tag != _S + "rPh")


_CELL_REF = re.compile(r"([A-Za-z]{1,3})([1-9][0-9]{0,6})")


def _hidden(node, size, default=False):
    # Treat malformed visibility flags conservatively. Reading extra cells requires
    # an explicit, snapshot-bound selection, including zero-width/height dimensions.
    return (node.get("hidden", "1" if default else "0").lower() not in ("0", "false", "off")
            or float(node.get(size, "1")) <= 0)


def _sheet_visibility(package, target, note=None):
    """Read dimensions separately, including metadata following sheetData."""
    hidden, default = set(), False
    for node in _xml(package, target, tuple(_S + name for name in
                     ("sheetFormatPr", "col", "row", "hyperlink", "drawing", "legacyDrawing"))):
        if node.tag == _S + "sheetFormatPr":
            default = node.get("zeroHeight", "0").lower() not in ("0", "false", "off")
        elif node.tag == _S + "col" and _hidden(node, "width"):
            start, end = int(node.get("min")), int(node.get("max"))
            if not 1 <= start <= end <= MAX_COLUMNS:
                raise ValueError("隐藏列位置异常")
            hidden.update(range(start, end + 1))
            if note:
                note(f"{get_column_letter(start)}:{get_column_letter(end)}", "隐藏列")
        elif note and node.tag == _S + "hyperlink":
            address = node.get("ref", "")
            note(address if re.fullmatch("[A-Z0-9:]{1,30}", address) else "链接",
                 "仅核对单元格显示值，链接目标已排除。")
        elif note and node.tag in (_S + "drawing", _S + "legacyDrawing"):
            note("图形对象", "图片、图表或批注对象未纳入单元格核查。")
    return hidden, default


def _sheet_rows(package, reader, name, target, shared):
    table = _Table(reader, name, excel=True)
    previous = 0
    reader.position = f"工作表“{name}”"
    hidden, default = (set(), False) if reader.include_hidden else _sheet_visibility(package, target)
    for ordinal, row in enumerate(_xml(package, target, _S + "row"), 1):
        if reader.preview and ordinal > 20:
            reader.note("每张工作表预检前 20 行。")
            break
        # OOXML permits omitted row numbers. Prefer an explicit cell address over
        # a physical ordinal, especially after a stretch of empty rows.
        first = row.find(_S + "c")
        ref = _CELL_REF.fullmatch(first.get("r", "")) if first is not None else None
        raw = row.get("r", ref[2] if ref else str(previous + 1))
        if not re.fullmatch(r"[1-9][0-9]{0,6}", raw) or int(raw) > 1_048_576:
            reader.note("原始行号无效，已跳过此行。", f"工作表“{name}”第 {ordinal} 条行记录")
            table.headers = {}
            continue
        number = int(raw)
        if number != previous + 1:
            table.headers = {}
        previous = number
        if not reader.include_hidden and _hidden(row, "ht", default):
            continue
        position = reader.position = f"{name} 第 {number} 行"
        cells = {}
        col = 0
        for order, cell in enumerate(row.iterchildren(_S + "c"), 1):
            coord = cell.get("r", "")
            if coord:
                match = _CELL_REF.fullmatch(coord)
                if not match or int(match[2]) != number:
                    reader.note("单元格地址无效或与原始行号不符，已跳过。",
                                f"{position} 第 {order} 个单元格")
                    continue
                col = column_index_from_string(match[1])
            else:
                col += 1
            if col > reader.max_columns:
                if reader.preview:
                    reader.note(f"仅提取前 {reader.max_columns} 列。")
                    break
                reader.note("列号超出 Excel 工作表范围，已跳过。", f"{position} 第 {col} 列")
                continue
            if col in hidden:
                continue
            address = f"{name}!{get_column_letter(col)}{number}"
            reader.position = address
            kind = cell.get("t", "n")
            value = cell.findtext(_S + "v", "")
            reason = ""
            if col in cells:
                reason = "单元格地址重复，已跳过重复记录。"
            elif kind == "e":
                reason = "含 Excel 错误值，已跳过。"
            elif cell.find(_S + "f") is not None and not value.strip():
                reason = "公式缺少缓存值，已跳过。"
            elif kind == "inlineStr":
                value = _rich_text(cell)
            elif kind == "s":
                if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) >= len(shared):
                    reason = "缺少共享文本，已跳过。"
                else:
                    value = shared[int(value)]
                    if value is None:
                        reason = f"共享文本超过 {reader.max_cell_chars} 字符，已跳过。"
            elif kind == "b":
                value = {"1": "TRUE", "0": "FALSE", "true": "TRUE", "false": "FALSE"}.get(value)
                if value is None:
                    reason = "布尔值无法识别，已跳过。"
            if reason:
                reader.note(reason, address, cell=(name, col, number))
                continue
            if value:
                cells[col] = value
        table.add(number, cells)
        reader.position = f"工作表“{name}”第 {number} 行之后"


def _spreadsheet(package: ZipFile, reader: _Reader):
    reader.position = "工作簿目录"
    links = {}
    for rel in _xml(package, "xl/_rels/workbook.xml.rels", "{*}Relationship"):
        if rel.get("TargetMode", "Internal") != "Internal":
            continue
        target = posixpath.normpath(posixpath.join("xl", rel.get("Target", ""))).lstrip("/")
        if target.startswith("xl/worksheets/") and target.endswith(".xml"):
            links[rel.get("Id")] = target
    sheets = []
    maximum = 24 if reader.preview else 64 if reader.legacy else MAX_PARTS
    for sheet in _xml(package, "xl/workbook.xml", _S + "sheet"):
        if len(reader.sheets) >= maximum:
            reader.note(f"仅读取前 {maximum} 张工作表。", f"第 {maximum + 1} 张工作表起至末尾")
            break
        name = sheet.get("name", "")
        if not name or len(name) > 255:
            reader.note("工作表名称缺失或过长，已跳过。", f"第 {len(reader.sheets) + 1} 张工作表")
            continue
        if not reader.include_hidden and sheet.get("state", "visible") != "visible":
            continue
        reader.sheets.append(name)
        target = links.get(sheet.get(_RID))
        if target and target in package.NameToInfo:
            sheets.append((name, target))
        else:
            reader.note("缺少内部数据，已跳过。", f"工作表“{name}”")
    shared = []
    if "xl/sharedStrings.xml" in package.namelist():
        reader.position = "工作簿共享文本"
        try:
            for item in _xml(package, "xl/sharedStrings.xml", _S + "si"):
                if reader.preview and len(shared) >= 12_000:
                    reader.note("仅读取前 12000 条共享字符串。")
                    break
                if reader.legacy and len(shared) >= 150_000:
                    reader.note("本轮沿用原范围，仅提取前 150000 条共享字符串。")
                    break
                value = _rich_text(item)
                # Preserve indices even for oversized strings. Report the actual
                # affected cells when they are referenced, not unused strings.
                if len(value) > reader.max_cell_chars:
                    value = None
                size = 8 + getsizeof(value)
                if reader.remaining - size < MAX_RESULT_BYTES // 2:
                    reader.note("共享文本达到本机内存保护上限，后续引用将逐格标记。",
                                f"第 {len(shared) + 1} 条共享文本起至末尾")
                    break
                reader.remaining -= size
                shared.append(value)
        except (_Limit, etree.XMLSyntaxError, KeyError):
            reader.note("共享文本部件过大或损坏，未读引用将逐格标记。",
                        f"第 {len(shared) + 1} 条共享文本起至末尾")
    for name, target in sheets:
        try:
            _sheet_rows(package, reader, name, target, shared)
        except _Limit as exc:
            if exc.position:
                raise
            reader.note(str(exc), reader.position)
        except (etree.XMLSyntaxError, KeyError, ValueError):
            reader.note("工作表数据损坏，后续行未提取。", reader.position)


def _pdf(source, reader: _Reader, path="", pdf_ocr=None):
    from .ai.chapters import ReviewPaused
    from .material_ocr import eligible_image
    from .ocr import document_session
    from .pdfparse import PDFParseEngine, PageIndex

    # Suggestions, previews and older scopes use only the native text layer.
    data = source.read()
    if pdf_ocr is not None:
        pdf_ocr.verify(path, data)
    engine = PDFParseEngine(None)
    session = document_session() if pdf_ocr is not None else nullcontext()
    with _RENDER_LOCK, session, pymupdf.open(stream=data, filetype="pdf") as doc:
        if not doc.is_pdf or doc.needs_pass:
            raise _Limit("PDF 加密或格式异常，无法提取。")
        pages = range(doc.page_count)
        if reader.legacy and doc.page_count > 400:
            pages = range(400)
            reader.note("本轮沿用原范围，仅提取前 400 页。", "第 401 页起至末尾")
        if reader.preview and doc.page_count > 12:
            pages = [*range(9), *range(doc.page_count - 3, doc.page_count)]
            reader.note("PDF 预检前 9 页和末 3 页。")
        for i in pages:
            prefix = reader.position = f"第 {i + 1} 页"
            try:
                from .pdf_visible import content_page
                page = content_page(doc, i)
                index = PageIndex(pageNo=i + 1, width=page.rect.width, height=page.rect.height)
                index.textLines = engine._extract_page_text(page, i + 1)
                if not index.textLines:
                    if pdf_ocr is not None and eligible_image(page):
                        blocks, issue = pdf_ocr.scan(engine, page, index)
                        if issue:
                            reader.note(issue, prefix)
                        for number, (text, confidence) in enumerate(blocks, 1):
                            reader.put(text, f"{prefix} OCR 文字块 {number}",
                                       scan_page=i + 1, confidence=confidence)
                        continue
                    reader.note("未提取到可读文本层，需核对空白页或扫描页。", prefix)
                    continue
                if not reader.preview:
                    index.tables = engine._extract_tables(page)
                    engine._layout(page, index)
                for line in index.textLines:
                    if line.zone != "table":
                        reader.put(line.text, f"{prefix} 第 {line.lineNo} 行")
                for tab in index.tables:
                    table = _Table(reader, f"{prefix} 表 {tab.tableNo}")
                    for n, values in enumerate(tab.data, 1):
                        table.add(n, dict(enumerate(values, 1)))
            except (_Limit, ReviewPaused):
                raise
            except Exception:
                reader.note("页面提取异常，需核对原页。", prefix)


def read_material(file: Path, path: str, *, preview: bool = False,
                  include_hidden: bool = False, legacy: bool = False,
                  word_tables_version: int = 2, pdf_ocr=None) -> dict:
    """Extract from the supplied snapshot, even when its name has no extension."""
    from .ai.chapters import ReviewPaused
    reader = _Reader(preview, legacy, include_hidden)
    suffix = PurePosixPath(path).suffix.lower()
    try:
        if file.lstat().st_size > MAX_FILE_BYTES:
            raise _Limit(f"材料超过 {MAX_FILE_BYTES // _MIB} MiB，已跳过。")
        with reading(file) as source:
            if suffix == ".pdf":
                _pdf(source, reader, path, None if preview or legacy or word_tables_version != 2 else pdf_ocr)
            elif suffix in (".xlsx", ".docx"):
                with ZipFile(source) as package:
                    parts = package.infolist()
                    if len(parts) > MAX_PARTS or sum(p.file_size for p in parts) > MAX_EXPANDED_BYTES:
                        raise _Limit("Office 包超过 3000 个部件或解压后超过 500 MiB，已跳过。")
                    if len(parts) != len(package.NameToInfo):
                        raise _Limit("Office 文件含重复部件，已跳过。")
                    if any(p.flag_bits & 1 for p in parts):
                        raise _Limit("Office 文件已加密，已跳过。")
                    if suffix == ".docx":
                        # The optional file-role suggestion uses a short sample
                        # before review consent. Keep its pre-3035 scope.
                        _docx(package, reader, word_tables_version=1 if legacy or preview else word_tables_version)
                    else:
                        _spreadsheet(package, reader)
            else:
                raise _Limit("仅提取 DOCX、PDF、XLSX 材料。")
    except ReviewPaused:
        raise
    except _Limit as exc:
        reader.stop(str(exc), exc.position)
    except etree.XMLSyntaxError:
        reader.stop("文档 XML 数据损坏，后续内容未提取。")
    except MemoryError:
        reader.stop("本机可用内存不足，后续内容未提取。", f"从 {reader.position} 起至材料末尾")
    except Exception:
        reader.stop("读取受限，请检查快照是否可读、已加密或损坏。")
    if not reader.rows and not reader.limited:
        reader.stop("未提取到可核对的文字或表格数据。", "整份材料")
    return {"path": path, "rows": reader.rows, "limited": reader.limited,
            "sheets": reader.sheets, "issues": reader.issues}


def plan_materials(items: list[dict], *, roles=None, excerpts=None) -> dict:
    """Offer format-based choices only. A submitted role is a separate, explicit decision.

    Only technical gaps and file types enter the local plan. Keep a separate
    short preview for an optional, explicitly authorized request.
    """
    explicit = roles or {}
    files, reports, spreadsheets = [], [], []
    for item in items:
        path = item["path"]
        suffix = PurePosixPath(path).suffix.lower()
        locked = path in explicit
        if locked:
            role, reason = explicit[path], "沿用已手动确认的文件用途。"
        elif suffix == ".xlsx":
            role, reason = "support", "按 Excel 格式列为佐证，待确认对应报告。"
        elif suffix in (".docx", ".pdf"):
            role, reason = "report", "按文件格式列为报告候选，待确认用途，可调整为佐证。"
        else:
            role, reason = "uncertain", "请确认文件格式及用途。"
        preview = read_material(Path(item["file"]), path, preview=True)
        if excerpts is not None:
            excerpts[path] = "\n".join(row["text"] for row in preview["rows"])[:600]
        row = {"path": path, "size": item["size"], "role": role, "roleLocked": locked,
               "reason": reason, "limited": preview["limited"], "studyIds": []}
        if origin := item.get("convertedFrom"):
            row["convertedFrom"] = {k: origin[k] for k in ("path", "size")}
        elif item.get("legacyName"):
            row["legacyName"] = item["legacyName"]
        files.append(row)
        if role == "report":
            reports.append({"path": path, "references": []})
        elif role == "support" and suffix == ".xlsx":
            spreadsheets.append(path)
    if len(reports) == 1:
        reports[0]["references"] = [
            {"path": path, "reason": "本批只有一份报告候选，按 Excel 格式预选，待确认是否随稿核查。"}
            for path in spreadsheets
        ]
    return {"files": files, "reports": reports}
