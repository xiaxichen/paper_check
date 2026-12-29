"""Small read-only windows over verified XLSX bytes, without an office process.

Only consult local OOXML values. Do not evaluate formulas or dereference
hyperlinks, connections, remote workbooks, macros or embedded objects.
"""
from __future__ import annotations

from datetime import date,datetime,time
from decimal import Decimal,InvalidOperation,ROUND_HALF_UP,localcontext
import posixpath
import re

from openpyxl.styles.numbers import BUILTIN_FORMATS, is_date_format, is_timedelta_format
from openpyxl.utils.cell import column_index_from_string, get_column_letter
from openpyxl.utils.datetime import CALENDAR_MAC_1904, CALENDAR_WINDOWS_1900, from_excel

from .material_read import _xml,_S,_RID,_rich_text,_Limit
from .models import ApiError,ErrorCode

_ROWS, _COLUMNS = 40, 12
_MAX_ROW, _MAX_COL = 1048576, 16384
_ADDRESS = re.compile(r"\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})")
_INLINE_LIMIT = 2048


def _invalid(message):
    raise ApiError(ErrorCode.INVALID_REQUEST,message)


def _address(text):
    m = _ADDRESS.fullmatch(text) if isinstance(text,str) else None
    if not m:
        _invalid("请输入有效的工作表单元格，例如 B2。")
    col,row = column_index_from_string(m[1].upper()),int(m[2])
    if row>_MAX_ROW or col>_MAX_COL:
        _invalid("行列超出工作表范围，请核对目标位置。")
    return row,col


def _box(text):
    start,sep,end = text.partition(":")
    a,b = _address(start)
    c,d = _address(end) if sep else (a,b)
    if a>c or b>d:
        _invalid("单元格范围无效，请返回原文核对。")
    return a,b,c,d


def _truth(value):
    return value in ("true","1","on")


def _sheet_index(archive):
    paths = {}
    for rel in _xml(archive,"xl/_rels/workbook.xml.rels","{*}Relationship"):
        if rel.get("TargetMode","Internal")!="Internal":
            continue
        raw = rel.get("Target","")
        path = posixpath.normpath(posixpath.join("xl",raw)).lstrip("/")
        if path.startswith("xl/worksheets/") and path.endswith(".xml") and path in archive.NameToInfo:
            paths[rel.get("Id")] = path
    sheets = []
    epoch = CALENDAR_WINDOWS_1900
    for part in _xml(archive,"xl/workbook.xml",(_S+"workbookPr",_S+"sheet")):
        if part.tag==_S+"workbookPr":
            if _truth(part.get("date1904")):
                epoch = CALENDAR_MAC_1904
            continue
        if len(sheets)>=1024:
            raise _Limit("工作表过多，请在 WPS 中核对原文件。")
        name = part.get("name","")
        if not name or any(name.casefold()==s["name"].casefold() for s in sheets):
            _invalid("工作表名称缺失或重复，请返回原文核对。")
        sheets.append(dict(index=len(sheets),name=name,hidden=part.get("state","visible")!="visible",
                           part=paths.get(part.get(_RID),"")))
    if not sheets:
        _invalid("未找到可读的工作表。")
    return sheets,epoch


def _number_formats(archive):
    path = "xl/styles.xml"
    if path not in archive.NameToInfo:
        return []
    codes = dict(BUILTIN_FORMATS)
    records = []
    for item in _xml(archive,path,(_S+"numFmt",_S+"xf")):
        if item.tag==_S+"numFmt":
            codes[int(item.get("numFmtId","0"))] = item.get("formatCode","")[:256]
        elif item.getparent().tag==_S+"cellXfs":
            records.append(int(item.get("numFmtId","0")))
        if len(codes)+len(records)>150000:
            raise _Limit("工作簿格式过多，请在 WPS 中核对原文件。")
    return [codes.get(k,"") for k in records]


def _format(raw,fmt,epoch):
    """Render common dates and percentages. Keep the exact saved value too."""
    if not raw or not fmt or len(raw)>60:
        return raw
    try:
        number = Decimal(raw)
        if not number.is_finite() or abs(number.adjusted())>300:
            return raw
        if is_timedelta_format(fmt):
            # Elapsed times can exceed one day. Unsupported masks retain
            # the saved scalar, without inventing a calendar date.
            duration = fmt.split(";")[0].lower()
            if abs(number)>1_000_000 or duration not in ("[h]:mm:ss","[hh]:mm:ss","[h]:mm","[m]:ss","[s]"):
                return raw
            seconds = int((abs(number)*86400).to_integral_value(rounding=ROUND_HALF_UP))
            hours,rem = divmod(seconds,3600)
            minutes,seconds_part = divmod(rem,60)
            prefix = "-" if number<0 else ""
            if duration=="[s]":
                return prefix+str(seconds)
            if duration=="[m]:ss":
                return prefix+f"{seconds//60}:{seconds_part:02d}"
            if duration=="[h]:mm":
                h,m = divmod((seconds+30)//60,60)
                return prefix+f"{h}:{m:02d}"
            return prefix+f"{str(hours).zfill(2 if duration.startswith('[hh]') else 1)}:{minutes:02d}:{seconds_part:02d}"
        if is_date_format(fmt) and -1 <= number < 2958466:
            stamp = from_excel(float(number),epoch)
            pattern = fmt.split(";")[0].lower()
            if isinstance(stamp,(datetime,time)) and re.fullmatch(r"h{1,2}:mm(?::ss)?",pattern):
                return stamp.strftime("%H:%M:%S" if pattern.endswith("ss") else "%H:%M")
            if isinstance(stamp,datetime) and not re.search(r"[hs]",pattern):
                return stamp.date().isoformat()
            if isinstance(stamp,(date,time)):
                return stamp.isoformat(" ") if isinstance(stamp,datetime) else stamp.isoformat()
        pattern = fmt.split(";")[0]
        percent = re.fullmatch(r"0(?:\.(0{1,12}))?%",pattern)
        if percent:
            with localcontext() as ctx:
                ctx.rounding = ROUND_HALF_UP
                return f"{number*100:.{len(percent[1] or '')}f}%"
        if re.fullmatch(r"0{2,20}",pattern) and raw.isdigit():
            return raw.zfill(len(pattern))
        decimal = re.fullmatch(r"(#,##)?0\.(0{1,12})",pattern)
        if decimal:
            with localcontext() as ctx:
                ctx.rounding = ROUND_HALF_UP
                return format(number,("," if decimal[1] else "")+"."+str(len(decimal[2]))+"f")
    except (InvalidOperation,OverflowError,TypeError,ValueError):
        pass
    return raw


def _cell(node,formats,epoch):
    formula = node.find(_S+"f")
    raw = node.findtext(_S+"v","")
    kind = node.get("t","n")
    info = {}
    if formula is not None:
        info["formula"] = "="+(formula.text or "共享公式")[:_INLINE_LIMIT]
        if not raw:
            return {**info,"text":"未保存计算值","uncached":True}
    if kind=="inlineStr":
        raw = _rich_text(node)
    elif kind=="s":
        if not raw.isdecimal() or len(raw)>9:
            _invalid("单元格引用的共享文本缺失。")
        info["shared"] = int(raw)
        raw = ""
    elif kind=="b":
        raw = {"1":"TRUE","0":"FALSE"}.get(raw,"")
    elif kind=="e":
        info["error"] = True
    elif kind=="n" and raw:
        info["number"] = True
        idx = int(node.get("s","0"))
        shown = _format(raw,formats[idx] if 0<=idx<len(formats) else "",epoch)
        if shown!=raw:
            info["raw"] = raw
            raw = shown
    return {**info,"text":raw[:32767]}


def _coordinates(row):
    col = 0
    for node in row.iterchildren(_S+"c"):
        ref = node.get("r","")
        col = _address(ref)[1] if ref else col+1
        if col>_MAX_COL:
            raise ValueError
        yield col,node


def _read_window(archive,part,formats,epoch,r0,c0):
    """Stream once for actual extents and the requested window, not the entire grid."""
    last_row = min(r0+_ROWS-1,_MAX_ROW)
    last_col = min(c0+_COLUMNS-1,_MAX_COL)
    hidden_cols,hidden_rows = set(),set()
    cells,merges,masters = {},{},set()
    max_row,max_col,prior = 1,1,0
    kinds = tuple(_S+n for n in ("col","row","mergeCell"))
    for node in _xml(archive,part,kinds):
        if node.tag==_S+"col":
            if _truth(node.get("hidden")):
                lo,hi = int(node.get("min","1")),int(node.get("max","1"))
                hidden_cols.update(range(max(c0,lo),min(last_col,hi)+1))
        elif node.tag==_S+"mergeCell":
            ref = node.get("ref","")
            a,b,c,d = _box(ref)
            max_row,max_col = max(max_row,c),max(max_col,d)
            if c<r0 or a>last_row or d<c0 or b>last_col:
                continue
            masters.add((a,b))
            for y in range(max(a,r0),min(c,last_row)+1):
                for x in range(max(b,c0),min(d,last_col)+1):
                    if (y,x) in merges:
                        _invalid("工作表含重叠合并区域，请在 WPS 中核对原表。")
                    merges[y,x] = (a,b,ref)
        else:
            r = int(node.get("r",prior+1))
            if r<=prior or r>_MAX_ROW:
                _invalid("工作表行号异常，预览已停止。")
            prior = r
            max_row = max(max_row,r)
            inside = r0<=r<=last_row
            if inside and _truth(node.get("hidden")):
                hidden_rows.add(r)
            for col,cell in _coordinates(node):
                max_col = max(max_col,col)
                if inside and c0<=col<=last_col:
                    if (r,col) in cells or (cell.get("r") and _address(cell.get("r"))[0]!=r):
                        _invalid("单元格地址与行号不符，请核对原表。")
                    cells[r,col] = _cell(cell,formats,epoch)
    # Only a merge crossing the window boundary needs an outside origin.
    missing = {(y,x) for y,x in masters if y<r0 or x<c0}
    if missing:
        prior = 0
        wanted = {r for r,c in missing}
        for node in _xml(archive,part,_S+"row"):
            prior = int(node.get("r",prior+1))
            if prior not in wanted:
                continue
            for col,cell in _coordinates(node):
                if (prior,col) in missing:
                    cells[prior,col] = _cell(cell,formats,epoch)
            wanted.remove(prior)
            if not wanted:
                break
    shared = {item["shared"] for item in cells.values() if "shared" in item}
    if shared:
        strings = {}
        for i,node in enumerate(_xml(archive,"xl/sharedStrings.xml",_S+"si")):
            if i in shared:
                strings[i] = _rich_text(node)[:32767]
                if len(strings)==len(shared):
                    break
        if len(strings)!=len(shared):
            _invalid("部分共享文本缺失，未能确认原始内容。")
        for item in cells.values():
            if "shared" in item:
                item["text"] = strings[item.pop("shared")]
    return cells,merges,hidden_rows,hidden_cols,max_row,max_col


def workbook_view(archive,snapshot,options):
    if options.keys()-{"sheetIndex","cell"}:
        _invalid("Excel 预览请选择工作表或单元格。")
    sheets,epoch = _sheet_index(archive)
    position = snapshot["detail"].get("materialPosition","")
    available = [s for s in sheets if s["part"]]
    if not available:
        _invalid("未找到可读的数据工作表，请在 WPS 核对图表。")
    active = next((s["index"] for s in available if not s["hidden"]),available[0]["index"])
    target = "A1"
    if position:
        sheet,sep,target = position.rpartition("!")
        matches = [s["index"] for s in sheets if s["name"]==sheet]
        if not sep or len(matches)!=1:
            _invalid("未找到本轮证据对应的工作表，请返回原文回看。")
        active = matches[0]
    index = options.get("sheetIndex",active)
    if type(index) is not int or not 0<=index<len(sheets) or not sheets[index]["part"]:
        _invalid("请从本轮文件中选择有效的工作表。")
    if "cell" in options:
        raw = options["cell"]
        if not isinstance(raw,str) or len(raw)>17:
            _invalid("请输入单元格地址，例如 B2。")
        r,c = _address(raw.strip())
        end_r,end_c = r,c
    elif index!=active:
        r,c,end_r,end_c = 1,1,1,1
    else:
        r,c,end_r,end_c = _box(target)
    r0 = (r-1)//_ROWS*_ROWS+1
    c0 = (c-1)//_COLUMNS*_COLUMNS+1
    cells,merges,hr,hc,height,width = _read_window(
        archive,sheets[index]["part"],_number_formats(archive),epoch,r0,c0)
    if r>height or c>width or end_r>height or end_c>width:
        _invalid(f"位置超出本表已记录范围 A1:{get_column_letter(width)}{height}，请重新输入。")
    r1,c1 = min(height,r0+_ROWS-1),min(width,c0+_COLUMNS-1)
    columns = [dict(index=x,label=get_column_letter(x),hidden=x in hc) for x in range(c0,c1+1)]
    rows = []
    details = []
    if len(available)!=len(sheets):
        details.append("此处仅列出可读的数据工作表。")
    if sheets[index]["hidden"] or hr or hc:
        details.append("已标明原表隐藏的工作表或行列。")
    if merges:
        details.append("合并区域按原格址标明，值取左上角。")
    if any(item.get("formula") for item in cells.values()):
        details.append("公式显示文件内已保存的值，本机未重算。")
    if any(item.get("uncached") for item in cells.values()):
        details.append("缺少缓存的公式标记为未保存计算值。")
    if end_c>c1 or end_r>r1:
        details.append("原证据跨越当前区域，可继续翻看。")
    focused = ""
    for y in range(r0,r1+1):
        values = []
        for x in range(c0,c1+1):
            addr = f"{get_column_letter(x)}{y}"
            m = merges.get((y,x))
            ref = m[:2] if m else (y,x)
            item = dict(cells.get(ref,{"text":""}))
            if m:
                item["merged"] = m[2]
            if (y,x)==(r,c):
                focused = item["text"]
                if item.get("raw"):
                    focused += "　原值 "+item["raw"]
                if item.get("formula"):
                    focused += "　公式 "+item["formula"]
                if m:
                    focused += "　合并区域 "+m[2]
            if len(item["text"])>_INLINE_LIMIT:
                item["text"] = item["text"][:_INLINE_LIMIT]+"…"
                item["truncated"] = True
            if m and ref!=(y,x) and (y,x)!=(r,c):
                item["text"] = ""
            values.append({**item,"address":addr,"focus":r<=y<=end_r and c<=x<=end_c})
        rows.append(dict(index=y,hidden=y in hr,cells=values))
    address = get_column_letter(c)+str(r)
    label = sheets[index]["name"]+"!"+address
    if end_r!=r or end_c!=c:
        label += ":"+get_column_letter(end_c)+str(end_r)
    return {"workbook":{"sheets":[{k:v for k,v in s.items() if k!="part"} for s in available],
             "sheetIndex":index,"cell":address,"firstRow":r0,"lastRow":r1,"firstColumn":c0,
             "lastColumn":c1,"maxRow":height,"maxColumn":width,"columns":columns,"rows":rows},
            "focusApplied":True,"focusLabel":label,"focusedText":focused or "空白单元格",
            "notice":"".join(details)}
