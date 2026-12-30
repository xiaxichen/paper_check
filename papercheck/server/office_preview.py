"""Local, read-only windows onto a single authorized review snapshot.

The desktop and this handler use the existing authenticated loopback service.
No additional listener, external editor, office automation, public URL or
browser frame is needed. The response contains display data, never the file.
"""
from __future__ import annotations

from io import BytesIO
import re
import threading
from zipfile import BadZipFile, ZipFile

from lxml import etree

from .material_read import MAX_EXPANDED_BYTES, MAX_PARTS, _Limit, _W, _xml
from .models import ApiError, ErrorCode
from .office_snapshot import resolve_snapshot
from .office_workbook import workbook_view

_IDS = ("projectId","taskId","documentVersion","resultId")
_CONTROLS = {"sheetIndex","cell","paragraph","page"}
PREVIEW_FIELDS = {*_IDS,"locationId","fileIndex",*_CONTROLS}
_READERS = threading.BoundedSemaphore(2)
_MAX_BLOCKS = 28
_PAGE_CHARS = 4800
_LONG_TEXT = 65_536


def _invalid(message):
    raise ApiError(ErrorCode.INVALID_REQUEST,message)


def _word_content(item,main=False):
    if main:
        # Mirror python-docx Paragraph.text exactly for the indexed body:
        # a pending revision is not silently concatenated with a number.
        content = []
        for child in item:
            runs = [child] if child.tag==_W+"r" else (
                child.iterchildren(_W+"r") if child.tag==_W+"hyperlink" else ())
            for run in runs:
                for n in run:
                    if n.tag==_W+"t":
                        content.append(n.text or "")
                    elif n.tag in (_W+"ptab",_W+"tab"):
                        content.append("\t")
                    elif n.tag==_W+"cr" or (n.tag==_W+"br" and n.get(_W+"type","textWrapping")=="textWrapping"):
                        content.append("\n")
                    elif n.tag==_W+"noBreakHyphen":
                        content.append("-")
                    elif n.tag in (_W+"drawing",_W+"pict"):
                        content.append("〔插图〕")
        return "".join(content).strip()
    content = []
    for n in item.iter(_W+"t",_W+"tab",_W+"br",_W+"cr",_W+"drawing",_W+"pict"):
        if n.tag==_W+"t":
            content.append(n.text or "")
        elif n.tag==_W+"tab":
            content.append("\t")
        elif n.tag in (_W+"drawing",_W+"pict"):
            content.append("〔插图〕")
        else:
            content.append("\n")
    return "".join(content).strip()


def _split_row(element,previous,main):
    row = []
    for cell in element.iterchildren(_W+"tc"):
        props = _W+"tcPr/"
        span = cell.find(props+_W+"gridSpan")
        count = int(span.get(_W+"val",1)) if span is not None else 1
        if count<1 or count+len(row)>512:
            raise _Limit("表格列数过多，请在 WPS 中核对原表。")
        merge = cell.find(props+_W+"vMerge")
        if merge is not None and merge.get(_W+"val","continue")=="continue" and len(previous)>len(row):
            text = previous[len(row)]
        else:
            paragraphs = cell.iterchildren(_W+"p") if main else cell.iter(_W+"p")
            text = "\n".join(_word_content(p,main) for p in paragraphs).strip()
        if len(text)*count>_LONG_TEXT or sum(len(s) for s in row)+len(text)*count>_LONG_TEXT:
            raise _Limit("个别表行内容过长，请从原文摘录或 WPS 核对。")
        row.extend([text]*count)
    return row


def _word_blocks(archive,is_reference,flags):
    """Use the same one-based body and table numbering as the review index."""
    from .word_tables import WordTables
    from .word_scope import WordScope
    version = flags.get("wordTablesVersion", 1)
    visible = WordScope(archive,word_tables_version=version)
    walker = WordTables(visible) if version == 2 else None
    para = table_no = row_number = 0
    previous = []
    for item in _xml(archive,"word/document.xml",(_W+"p",_W+"tr",_W+"tbl")):
        parent = item.getparent()
        if not is_reference:
            if item.tag in (_W+"p",_W+"tbl") and parent.tag!=_W+"body":
                continue
            if item.tag==_W+"tr" and (parent.tag!=_W+"tbl" or parent.getparent().tag!=_W+"body"):
                continue
        if not flags["revision"] and next(item.iter(_W+"ins",_W+"del",_W+"moveFrom",_W+"moveTo"),None) is not None:
            flags["revision"] = True
        if item.tag==_W+"p":
            para += 1
            visible.filter(item)
            style = item.find(_W+"pPr/"+_W+"pStyle")
            label = style.get(_W+"val","") if style is not None else ""
            kind = "heading" if re.match(r"(?:title|heading|标题|[1-9]$)",label,re.I) else "paragraph"
            text = _word_content(item,not is_reference)
            if len(text)>_LONG_TEXT:
                raise _Limit("原稿含超长段落，请先按已保存的文字位置核对。")
            yield {"paragraphNo":para,"kind":kind,"text":text}
        elif item.tag==_W+"tbl":
            if (not is_reference or visible) and not row_number:
                table_no += 1
            previous,row_number = [],0
        else:
            if not row_number:
                table_no += 1
            row_number += 1
            if walker:
                for entry in walker.rows(item,table_no,row_number):
                    if entry.width>512:
                        raise _Limit("表格列数过多，请在 WPS 中核对原表。")
                    if entry.gaps:
                        flags["limited"]=True
                    cells=[""]*entry.width
                    for c,tc in entry.cells:
                        cells[c-1]="\n".join(_word_content(p,not is_reference)
                                            for p in tc.iterchildren(_W+"p")).strip()
                    if sum(len(s) for s in cells)>_LONG_TEXT:
                        raise _Limit("个别表行内容过长，请从原文摘录或 WPS 核对。")
                    yield {"kind":"table","tableNo": entry.address.token,
                           **({"tablePath":entry.address.path} if entry.address.parent else {}),
                           "row":entry.number,"cells":cells,"text":"  ".join(cells)}
                continue
            # Historical grants retain their old geometry and exclusions.
            # A nested table must never leak through a parent cell's preview.
            visible.filter(item)
            previous = _split_row(item,previous,not is_reference)
            yield {"kind":"table","tableNo":table_no,"row":row_number,
                   "cells":previous,"text":"  ".join(previous)}
    flags["bodyTableCount"] = table_no
    if not is_reference and "word/footnotes.xml" in archive.NameToInfo:
        count = 0
        for note in _xml(archive,"word/footnotes.xml",_W+"footnote"):
            if note.get(_W+"type","normal") in ("separator","continuationSeparator"):
                continue
            # Match DocxParseEngine's numbering. Standalone drawings in a
            # note do not consume text footnote numbers.
            visible.filter(note)
            if not "".join(t.text or "" for t in note.iter(_W+"t")).strip():
                continue
            text = _word_content(note)
            count+=1
            yield {"kind":"paragraph","footnoteNo":count,"text":f"脚注 {count}　"+text[:_LONG_TEXT]}


def _word_target(snapshot,options):
    if options.keys()-{"page","paragraph"} or len(options)>1:
        _invalid("请选择 Word 的阅读页或段落。")
    if options:
        key,val = next(iter(options.items()))
        if type(val) is not int or val<1:
            _invalid("页码或段号需要填写正整数。")
        return (key,val,0,0)
    detail = snapshot["detail"]
    where = detail.get("materialPosition","")
    if where:
        if m:=re.fullmatch(r"第 (\d+) 段",where):
            return ("paragraph",int(m[1]),0,0)
        if m:=re.fullmatch(r"表 (\d+) 第 (\d+) 行(?: 第 (\d+) 列)?",where):
            return ("table",int(m[1]),int(m[2]),int(m[3] or 0))
        if m:=re.fullmatch(r"(表 \d+(?: 第 \d+ 行第 \d+ 列内表 \d+)+) 第 (\d+) 行(?: 第 (\d+) 列)?",where):
            return ("table",m[1],int(m[2]),int(m[3] or 0))
        _invalid("无法确认附件原位置，请先回看原文。")
    if detail.get("footnoteNo"):
        return ("footnote",detail["footnoteNo"],0,0)
    if detail.get("tableNo"):
        r,c = detail.get("row"),detail.get("col")
        return ("table",detail.get("tablePath") or detail["tableNo"],1 if r is None else r+1,0 if c is None else c+1)
    if detail.get("paragraphNo"):
        return ("paragraph",detail["paragraphNo"],0,0)
    if detail.get("sectionHeading"):
        return ("heading",detail["sectionHeading"],0,0)
    if snapshot["locationId"]:
        _invalid("此处缺少可核实的正文位置，请使用原文回看。")
    return ("page",1,0,0)


def _word_view(archive,snapshot,options):
    kind,no,tr,tc = _word_target(snapshot,options)
    page,paragraphs,used,total_blocks = 1,0,0,0
    window,selected = [],None
    target_no = no if kind=="page" else None
    label,focused = "",""
    flags = {"revision":False,"wordTablesVersion":snapshot.get("wordTablesVersion",1)}
    for block in _word_blocks(archive,bool(snapshot["fileIndex"]),flags):
        cost = max(80,len(block["text"])+24)
        total_blocks += 1
        if total_blocks>500_000:
            raise _Limit("正文段落与表行过多，请使用已有原文定位。")
        if window and (len(window)>=_MAX_BLOCKS or used+cost>_PAGE_CHARS):
            window,used,page = [],0,page+1
        paragraphs = max(paragraphs,block.get("paragraphNo",0))
        hit = (kind=="paragraph" and block.get("paragraphNo")==no
               or kind=="table" and (block.get("tablePath") or block.get("tableNo"))==no and block.get("row")==tr
               or kind=="footnote" and block.get("footnoteNo")==no
               or kind=="heading" and block["text"]==no)
        if hit:
            if label:
                _invalid("正文存在多个相同标题，请从原文摘录核对。")
            target_no = page
            focused = block["text"]
            if kind=="table":
                label = (no if isinstance(no,str) else f"表 {no}") + f" 第 {tr} 行"
                if tc:
                    if tc<1 or tc>len(block["cells"]):
                        _invalid("表格列号与已保存证据不一致。")
                    block["focusColumn"] = tc
                    label += f" 第 {tc} 列"
                    focused = block["cells"][tc-1]
            elif kind=="footnote":
                label = f"脚注 {no}"
            else:
                label = f"第 {block['paragraphNo']} 段"
        window.append({**block,"focus":bool(hit)})
        used += cost
        if target_no==page:
            selected = window
    if not selected:
        if kind=="page":
            _invalid(f"请填写有效的阅读页码，当前共 {page} 页。")
        if kind=="paragraph":
            _invalid(f"未找到原段落，本稿共 {paragraphs} 个正文段落。")
        _invalid("已保存的表格或标题未能对应原文，请返回证据回看。")
    # Nested tokens are private negative offsets while streaming. Physical
    # numbers become final once the last top-level table is known.
    for block in selected:
        if block.get("tablePath"):
            block["tableNo"] = flags["bodyTableCount"] - block["tableNo"]
            if (block.get("focus") and not snapshot["fileIndex"]
                    and block["tableNo"] != snapshot["detail"].get("tableNo")):
                _invalid("内表位置与本轮索引不一致，请回看原文摘录。")
    notice = "阅读页按正文顺序编排，段号包含空段。表格合并区域显示原值，插图仅标记位置。"
    if flags["wordTablesVersion"] == 2:
        notice = "阅读页按正文顺序编排。合并值只在起始格显示，内表按所在单元格标注，插图仅标记位置。"
        if flags.get("limited"):
            notice += "部分表格内容未展开，请核对原件。"
    if flags["revision"]:
        notice = "文件包含修订标记。此处沿用审查提取口径，请用 WPS 核对增删内容。" + notice
    if not options and snapshot.get("locationId") and not snapshot.get("fileIndex") and snapshot.get("excerpt"):
        if (kind=="paragraph" and snapshot["locationId"].startswith("loc-docx-para-")) or (kind=="table" and tc):
            normalized = lambda s:" ".join(s.replace("〔插图〕","").split())
            if normalized(snapshot["excerpt"])!=normalized(focused):
                _invalid("该处原文与本轮索引有差异。请回看已保存摘录，用 WPS 核实原文件。")
    return {"document":{"page":target_no,"pageCount":page,"paragraphCount":paragraphs,"blocks":selected},
            "focusApplied":bool(label),"focusLabel":label or f"阅读页 {target_no}",
            "focusedText":focused or ("空白段落或单元格" if label else ""),
            "notice":notice}


def preview(store,body):
    """No document bytes survive the request or get written to a preview cache."""
    if not isinstance(body,dict) or body.keys()-PREVIEW_FIELDS:
        _invalid("请从本轮清单或证据位置打开预览。")
    if not _READERS.acquire(blocking=False):
        raise ApiError(ErrorCode.REQUEST_CONFLICT,"当前有其他预览正在读取，请稍后重试。",409)
    try:
        identity = {k:v for k,v in body.items() if k not in _CONTROLS}
        options = {k:v for k,v in body.items() if k in _CONTROLS}
        item = resolve_snapshot(store,identity,include_layout=True)
        with ZipFile(BytesIO(item["content"])) as archive:
            parts = archive.infolist()
            if (len(parts)>MAX_PARTS or len(archive.NameToInfo)!=len(parts)
                    or sum(p.file_size for p in parts)>MAX_EXPANDED_BYTES):
                raise _Limit("文件内部数据较大或存在重名部件，请使用原文回看。")
            page = (_word_view if item["fileType"]=="docx" else workbook_view)(archive,item,options)
        result = {k:identity[k] for k in _IDS}
        result.update({k:item[k] for k in ("fileName","fileType","fileIndex","positionText","locationId")})
        return {**result,**page}
    except _Limit as e:
        raise ApiError(ErrorCode.TOO_LARGE,str(e),413) from None
    except (BadZipFile,etree.LxmlError,ValueError,TypeError,IndexError,KeyError,
            AttributeError,ArithmeticError,RuntimeError,OSError,EOFError):
        raise ApiError(ErrorCode.CORRUPT_FILE,"本轮文件暂时无法完整预览，已保留原文摘录。",422) from None
    finally:
        _READERS.release()
