"""Stateless local CSV/XLSX import. The caller owns the unsaved draft and selected bytes."""
from __future__ import annotations

import base64
import binascii
import csv
from io import BytesIO, StringIO
from xml.parsers import expat

from lxml import etree
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils.cell import get_column_letter

from .material_read import _Limit, _S, _rich_text, _xml
from .materials import _BAD_ZIP, _check_xml, _package
from .office_workbook import _address, _sheet_index
from .review_terms import MAX_LENGTH, MAX_TERMS, _invalid, term_error

_LIMIT = 4 * 1024 * 1024
_ROWS = 20_000
_HEADER_NAMES = {"词条", "术语", "术语名称", "关键词", "词汇", "term", "terms"}
_INPUT_SHEET = "词条"
_HELP_SHEET = "填写说明"
_HELP_TITLE = "审查词表填写说明"


def template(fmt):
    if fmt == "csv":
        content = "词条\r\n".encode("utf-8-sig")
        mime = "text/csv"
    elif fmt == "xlsx":
        mime = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        book = Workbook()
        sheet = book.active
        sheet.title = _INPUT_SHEET
        sheet.freeze_panes = "A2"
        sheet.column_dimensions["A"].number_format = "@"
        sheet.column_dimensions["A"].width = 48
        sheet["A2"].number_format = "@"
        sheet["A1"] = "词条"
        help_sheet = book.create_sheet(_HELP_SHEET)
        help_sheet.sheet_view.showGridLines = False
        help_sheet.column_dimensions["A"].width = 84
        help_sheet.column_dimensions["B"].width = 1
        instructions = (
            _HELP_TITLE, "在「词条」工作表 A2 起填写，每行一个词条，保留第一行表头。",
            "请使用文本格式，公式请先粘贴为值。每个词条最多 100 个字符，至少含一个汉字或字母。",
            "保留大小写、词内空格和符号，自动去掉首尾空白。每份词表最多 2,000 条。",
            "示例仅供参考", "IPRED", "THETA(1)", "CL/F", "基线 体重",
            "填写后在「审查词表」里选择当前项目或个人通用，导入预览后加入草稿，再保存词表。")
        for i, line in enumerate(instructions, 1):
            cell = help_sheet.cell(i, 1, line)
            cell.font = Font(name="等线", size=12, color="24385B", bold=i == 5)
            cell.fill = PatternFill("solid", fgColor="EDF3FF" if 5 <= i <= 9 else "F6F8FB")
            cell.alignment = Alignment(vertical="center", indent=1, wrap_text=True)
            help_sheet.row_dimensions[i].height = 29 if 5 <= i <= 9 else 40
        for page in (sheet, help_sheet):
            page.sheet_properties.pageSetUpPr.fitToPage = True
            page.sheet_properties.tabColor = "305BD5" if page is sheet else "9AA6BA"
            page.row_dimensions[1].height = 32
            page["A1"].alignment = Alignment(vertical="center", indent=1)
            page["A1"].font = Font(name="等线", size=13, bold=True, color="FFFFFF")
            page["A1"].fill = PatternFill("solid", fgColor="305BD5")
        out = BytesIO()
        book.save(out)
        content = out.getvalue()
    else:
        raise _invalid("请选择 CSV 或 XLSX 词表模板。")
    return {"format": fmt, "name": "审查词表模板." + fmt, "mime": mime,
            "content": base64.b64encode(content).decode("ascii")}


def _decode(raw, encoding):
    if encoding not in ("auto", "utf-8", "gb18030", "utf-16"):
        raise _invalid("请重新选择 CSV 编码。")
    candidates = [encoding]
    if encoding == "auto":
        candidates = ["utf-16"] if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else ["utf-8", "gb18030"]
    for codec in candidates:
        try:
            text = raw.decode("utf-8-sig" if codec == "utf-8" else codec)
            if "\0" not in text:
                return text, codec
        except UnicodeError:
            pass
    raise _invalid("CSV 读取失败，请切换字符编码，或在 WPS 中另存为 UTF-8 CSV 后重试。")


def _column(headers, requested):
    if requested is not None:
        return requested
    return next((i for i, value in headers.items() if value.strip().lower() in _HEADER_NAMES), 1)


def _csv(raw, options):
    if "sheet" in options:
        raise _invalid("CSV 文件无需选择工作表。")
    text, encoding = _decode(raw, options.get("encoding", "auto"))
    rows, headers, width, col = [], {}, 1, 1
    reader = csv.reader(StringIO(text, newline=""), strict=True)
    try:
        while True:
            number = reader.line_num + 1
            fields = next(reader, None)
            if fields is None:
                break
            if len(rows) > _ROWS or len(fields) > 16384:
                raise _invalid("请将 CSV 拆为每份最多 20,000 行、16,384 列后再导入。")
            if not rows:
                headers = {i: value[:120] for i, value in enumerate(fields, 1)}
                col = _column(headers, options.get("column"))
            width = max(width, len(fields))
            text = fields[col - 1] if col <= len(fields) else ""
            rows.append((number, text, "疑似公式，请改为文本" if text.lstrip().startswith("=") else ""))
    except csv.Error:
        raise _invalid(f"CSV 第 {number} 行的引号、分隔符或长度有误，请核对后重试。") from None
    return rows, headers, width, col, {"encoding": encoding}


def _cell_text(cell, strings):
    if cell.find(_S + "f") is not None:
        return "", "公式单元格，请先粘贴为文本值"
    kind = cell.get("t", "n")
    value = cell.findtext(_S + "v", "")
    if kind == "inlineStr":
        return _rich_text(cell), ""
    if kind == "s":
        if not value.isdecimal() or len(value) > 8 or int(value) >= len(strings):
            return "", "共享文本缺失，请核对原表"
        return strings[int(value)], ""
    if kind == "e":
        return value, "单元格含错误值"
    if kind != "str" and value:
        return value, "请填写含文字或字母的文本"
    return value, ""


def _read_sheet(archive, path, strings, requested):
    rows, headers = {}, {}
    col, width, previous, last = requested or 1, 1, 0, 0
    for row in _xml(archive, path, _S + "row"):
        n = int(row.get("r", str(previous + 1)))
        if n <= previous or n > 1048576:
            raise _invalid("工作表存在重复或无效行号，请核对后重试。")
        previous = n
        current = 0
        for cell in row.iterchildren(_S + "c"):
            r, c = _address(cell.get("r")) if cell.get("r") else (n, current + 1)
            if r != n or c <= current or c > 16384:
                raise _invalid(f"第 {n} 行单元格位置异常，请核对原表。")
            current = c
            # Formatting alone (e.g. the blank template's A2) is not a data row.
            if not any(cell.find(_S + tag) is not None for tag in ("f", "v", "is")):
                continue
            if n > _ROWS + 1:
                raise _invalid("工作表超过 20,000 行或末行位置过远，请整理后分批导入。")
            width, last = max(width, c), n
            if n == 1:
                value, reason = _cell_text(cell, strings)
                headers[c] = value[:120] if not reason else "（" + reason + "）"
            elif c == col:
                rows[n] = _cell_text(cell, strings)
        if n == 1:
            col = _column(headers, requested)
            for cell in row.iterchildren(_S + "c"):
                # The selected heading can itself be a formula or invalid cell.
                if cell.get("r") and _address(cell.get("r"))[1] == col:
                    rows[1] = _cell_text(cell, strings)
                    break
            rows.setdefault(1, (headers.get(col, ""), ""))
    return [(n, *rows.get(n, ("", ""))) for n in range(1, last + 1)], headers, width, col


def _xlsx(raw, options):
    if "encoding" in options:
        raise _invalid("XLSX 文件无需选择字符编码。")
    try:
        with _package(BytesIO(raw)) as (archive, files, total):
            if total > 32 * 1024 * 1024:
                raise _invalid("工作簿展开后超过 32 MiB，请仅保留需要的词条再导入。")
            required = {"[Content_Types].xml": "Types", "_rels/.rels": "Relationships",
                        "xl/workbook.xml": "workbook", "xl/_rels/workbook.xml.rels": "Relationships"}
            if not required.keys() <= set(archive.namelist()):
                raise _invalid("请使用标准 XLSX 工作簿。")
            for path, info in files:
                if path.lower().endswith("vbaproject.bin"):
                    raise _invalid("请将带宏的工作簿另存为普通 XLSX。")
                if path in required or path == "xl/sharedStrings.xml" or path.startswith("xl/worksheets/"):
                    if path.endswith((".xml", ".rels")):
                        with archive.open(info) as stream:
                            _check_xml(stream, info.file_size, required.get(path))
            sheets, _ = _sheet_index(archive)
            available = {s["name"]: s["part"] for s in sheets if s["part"] and not s["hidden"]}
            if not available:
                raise _invalid("工作簿缺少可读的可见工作表。")
            strings = []
            if "xl/sharedStrings.xml" in archive.NameToInfo:
                for item in _xml(archive, "xl/sharedStrings.xml", _S + "si"):
                    if len(strings) >= 200_000:
                        raise _invalid("工作簿文本过多，请单独保存需要的工作表再导入。")
                    strings.append(_rich_text(item))
            if _INPUT_SHEET in available and _HELP_SHEET in available:
                for cell in _xml(archive, available[_HELP_SHEET], _S + "c"):
                    if _cell_text(cell, strings)[0] == _HELP_TITLE:
                        del available[_HELP_SHEET]
                    break
            chosen = options.get("sheet", _INPUT_SHEET if _INPUT_SHEET in available else next(iter(available)))
            if not isinstance(chosen, str) or chosen not in available:
                raise _invalid("请选择当前文件中可见的词条工作表。")
            data = _read_sheet(archive, available[chosen], strings, options.get("column"))
            return (*data, {"sheet": chosen, "sheets": list(available)})
    except _BAD_ZIP + (etree.LxmlError, expat.ExpatError, _Limit, LookupError, OSError, TypeError):
        raise _invalid("XLSX 文件损坏、加密或格式异常，请在 WPS 中另存为普通 XLSX。") from None


def preview(body, draft):
    fmt, encoded = body.get("format"), body.get("content")
    if fmt not in ("xlsx", "csv") or not isinstance(encoded, str):
        raise _invalid("请选择 CSV 或 XLSX 词表文件。")
    if len(encoded) > ((_LIMIT + 2) // 3) * 4:
        raise _invalid("词表文件超过 4 MiB，请拆分后再导入。")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        raise _invalid("词表文件读取失败，请重新选择。") from None
    if not 0 < len(raw) <= _LIMIT:
        raise _invalid("请选择有内容且不超过 4 MiB 的词表文件。")
    if "column" in body and (type(body["column"]) is not int or not 1 <= body["column"] <= 16384):
        raise _invalid("请选择有效的词条列。")
    if "hasHeader" in body and type(body["hasHeader"]) is not bool:
        raise _invalid("请确认第一行是否为表头。")
    entries, headers, width, col, info = (_csv if fmt == "csv" else _xlsx)(raw, body)
    if col > width:
        raise _invalid("所选列超出文件范围，请重新选择。")
    columns = [{"index": i, "letter": get_column_letter(i), "title": headers.get(i, "")[:60]}
               for i in range(1, width + 1)]
    header = body.get("hasHeader", headers.get(col, "").strip().lower() in _HEADER_NAMES)
    selected = entries[int(header):]
    if len(selected) > _ROWS:
        raise _invalid("请将词表拆为每份最多 20,000 行后再导入。")
    rows, seen, existing = [], {}, set(draft)
    counts = dict(new=0, existing=0, duplicate=0, invalid=0)
    for number, text, reason in selected:
        value = text.strip()
        reason = reason or term_error(text)
        if reason:
            status = "invalid"
        elif value in seen:
            status, reason = "duplicate", f"与第 {seen[value]} 行重复"
        else:
            seen[value] = number
            status = "existing" if value in existing else "new"
        counts[status] += 1
        rows.append({"row": number, "value": value[:MAX_LENGTH + 1], "status": status, "reason": reason})
    return {**info, "format": fmt, "columns": columns, "column": col, "hasHeader": header,
            "counts": counts, "total": len(rows), "rows": rows,
            "capacity": MAX_TERMS - len(draft), "over": max(0, len(draft) + counts["new"] - MAX_TERMS)}
