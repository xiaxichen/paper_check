"""Optional expert worksheet. Never included in the issued findings or automatic archive."""
from io import BytesIO
from unicodedata import east_asian_width

from docx import Document
from docx.shared import Cm, Pt, RGBColor
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .exporter import _format_source_location, _set_run_font, _write_cell
from .triage import DECISIONS

_TITLE = "待人工核实 · 专家复核记录"
_NOTE = "本表单独记录候选意见与专家判断。采纳、忽略或标记误判均保留原审查清单。"
_COLUMNS = ("批次 / 序号","专家判断","类别","模型理由","待核原因","原文位置","原文摘录","对照位置与摘录")


def _text(row):
    primary = row["source"]
    def position(source):
        return source.get("positionText") or _format_source_location(source)
    related = "\n".join(f"{i}. {position(item)}\n{item['excerpt']}"
                        for i, item in enumerate(row["related"], 1))
    return (row["id"].removeprefix("candidate-").replace("-", " / "),
            DECISIONS[row["decision"]], row["category"], row["reason"], row["checkReason"],
            position(primary), primary["excerpt"], related)


def _spreadsheet(meta, rows):
    book = Workbook()
    sheet = book.active
    sheet.title = "专家复核"
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    widths = (16,15,18,46,43,38,45,55)
    for i, size in enumerate(widths,1):
        sheet.column_dimensions[get_column_letter(i)].width = size
    for i, line in enumerate([_TITLE,*meta,_NOTE],1):
        sheet.merge_cells(start_row=i, start_column=1, end_row=i, end_column=len(widths))
        _write_cell(sheet, i, 1, line)
        cell = sheet.cell(i,1)
        cell.font = Font(name="Microsoft YaHei", size=15 if i==1 else 10,
                         bold=i==1, color="FFFFFF" if i==1 else "254166")
        cell.alignment = Alignment(vertical="center", indent=1, wrap_text=True)
        cell.fill = PatternFill("solid", fgColor="20448F" if i==1 else "EFF5FD")
        sheet.row_dimensions[i].height = 31 if i==1 else 23
    header = len(meta)+3
    for i, val in enumerate(_COLUMNS,1):
        _write_cell(sheet,header,i,val,bold=True)
        cell = sheet.cell(header, i)
        cell.fill = PatternFill("solid",fgColor="345D9C")
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = Alignment(vertical="center",indent=1)
    sheet.row_dimensions[header].height = 26
    for n, item in enumerate(rows,header+1):
        lines = 1
        for i, value in enumerate(_text(item),1):
            _write_cell(sheet, n, i, value)
            need = sum(1 + sum(2 if east_asian_width(c) in "WF" else 1 for c in text)//(widths[i-1]-4)
                       for text in value.split("\n"))
            lines = max(lines, need)
            cell = sheet.cell(n,i)
            cell.font = Font(name="Microsoft YaHei", size=10, bold=i==2,color="203950")
            cell.fill = PatternFill("solid",fgColor=("FDF2D4" if i==2 and item["decision"]=="pending"
                                                     else "F1F6FC" if n%2==0 else "FFFFFF"))
        sheet.row_dimensions[n].height = min(402,max(42,lines*17+10))
    sheet.freeze_panes = "D" + str(header+1)
    sheet.auto_filter.ref = f"A{header}:H{header+len(rows)}"
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0
    sheet.print_title_rows = f"{header}:{header}"
    sheet.oddFooter.center.text = "&P / &N"
    return book


def _word(meta, rows):
    doc = Document()
    section = doc.sections[0]
    section.page_width,section.page_height = Cm(21),Cm(29.7)
    section.left_margin=section.right_margin=Cm(2.2)
    section.top_margin=section.bottom_margin=Cm(2.0)
    doc.core_properties.title = _TITLE
    doc.core_properties.author = "文档自查"
    def para(value, *, size=10.5, ink="243753", bold=False, space=4, before=0, keep=False):
        p = doc.add_paragraph()
        fmt = p.paragraph_format
        fmt.keep_with_next,fmt.space_after,fmt.space_before = keep,Pt(space),Pt(before)
        fmt.line_spacing = 1.18
        run = p.add_run(value)
        _set_run_font(run, size=Pt(size),bold=bold)
        run.font.color.rgb=RGBColor.from_string(ink)
        return p
    para(_TITLE, size=18, bold=True, ink="1E438D",keep=True,space=9)
    for line in meta:
        para(line, size=10, keep=True)
    para(_NOTE,size=9,ink="4D6684",space=10)
    for row in rows:
        number,decision,category,reason,why,position,excerpt,_ = _text(row)
        para(f"{number}    {category}   ·   {decision}", size=13, ink="1E438D", bold=True, before=10,keep=True)
        para("模型理由　"+reason,keep=True)
        para("待核原因　"+why,ink="78530F",keep=True)
        para("原文　"+position,size=9,ink="4D6684",bold=True,keep=True)
        para(excerpt)
        for i,item in enumerate(row["related"],1):
            label = item.get("positionText") or _format_source_location(item)
            para(f"对照 {i}　{label}",size=9,ink="4D6684",bold=True,keep=True)
            para(item["excerpt"])
    return doc


def render(fmt, task, rows, group, revision, *, contexts=None):
    meta = [task["originalName"],
            f"稿件版本 {task['documentVersion']}    ·    复核修订 {revision}",
            f"原清单 {task['resultId']}    ·    {DECISIONS.get(group,'全部状态')}    ·    {len(rows)} 条"]
    doc=(_spreadsheet if fmt=="xlsx" else _word)(meta,rows)
    from .context_export import add_sheet, add_appendix
    (add_sheet if fmt=="xlsx" else add_appendix)(doc, {"findings":rows, "contexts":contexts})
    with BytesIO() as stream:
        doc.save(stream)
        return stream.getvalue()
