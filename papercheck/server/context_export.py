"""Read-only appendix shared by regular, archived, expert and comparison exports.

The original evidence remains verbatim in the main list. Context comes only
from the validated projection for the requested list and its selected tier.
"""
from __future__ import annotations

from unicodedata import east_asian_width
from docx.shared import Pt, RGBColor
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

TITLE = "原文上下文"
_COLS = ("意见序号", "引用", "原文位置", "前文或表头", "对应原文", "后文或同行信息", "核对说明")
_WIDTHS = (13, 12, 37, 41, 50, 41, 30)
_NOTICE = "按清单序号查找。上下文用于理解引文，意见、原始摘录和判断依据请以清单为准。"


def _display_id(key):
    value = str(key)
    if value.startswith("candidate-"):
        return value.removeprefix("candidate-").replace("-", " / ")
    return value


def _rows(data):
    from .exporter import _format_source_location
    index = data.get("contexts") or {}
    for finding in data.get("findings", ()):
        fid = finding.get("id")
        group = index.get(fid)
        refs = [finding["source"], *(finding.get("related") or [])]
        if not isinstance(group,list) or len(group) != len(refs):
            continue
        for i,(ref,ctx) in enumerate(zip(refs,group)):
            label = "主引" if i == 0 else f"对照 {i}"
            where = ref.get("positionText") or _format_source_location(ref) or ctx.get("position") or ""
            name = ref.get("reportPath") or ref.get("materialPath")
            if name and name not in where:
                where = name + " · " + where
            if ctx.get("found") is not True:
                yield (_display_id(fid),label,where,"","","",
                       ctx.get("note") or "找不到本轮上下文，请回看清单中的原始摘录。")
                continue
            yield (_display_id(fid), label, where, ctx.get("before",""), ctx.get("focus",""),
                   ctx.get("after",""), ctx.get("note",""))


def _lines(text, width):
    return sum(max(1,(sum(2 if east_asian_width(c) in "WFA" else 1 for c in line)+width-1)//width)
               for line in str(text or "").split("\n"))


def add_sheet(book, data):
    if not data.get("contexts"):
        return
    from .exporter import _write_cell
    sheet = book.create_sheet(TITLE)
    sheet.sheet_view.showGridLines = False
    sheet.sheet_properties.tabColor = "187165"
    sheet.sheet_properties.pageSetUpPr.fitToPage = True
    sheet.page_setup.orientation = "landscape"
    sheet.page_setup.paperSize = sheet.PAPERSIZE_A3
    sheet.page_setup.fitToWidth, sheet.page_setup.fitToHeight = 1, 0
    for col,(name,width) in enumerate(zip(_COLS,_WIDTHS),1):
        sheet.column_dimensions[get_column_letter(col)].width=width
        _write_cell(sheet,1,col,name,bold=True)
        cell=sheet.cell(1,col)
        cell.font=Font(bold=True,color="FFFFFF",size=11)
        cell.fill=PatternFill("solid",fgColor="16655D" if col==5 else "24445D")
        cell.alignment=Alignment(vertical="center",horizontal="center")
    sheet.row_dimensions[1].height=27
    sheet.freeze_panes="C2"
    sheet.print_title_rows="1:1"
    sheet.oddFooter.center.text = "&P / &N"
    parity,previous=0,None
    for r,row in enumerate(_rows(data),2):
        if row[0]!=previous:
            parity=1-parity
            previous=row[0]
        height=1
        for c,(value,width) in enumerate(zip(row,_WIDTHS),1):
            _write_cell(sheet,r,c,value)
            cell=sheet.cell(r,c)
            cell.font=Font(size=10,bold=(c in (1,5)),color=(
                "1B574D" if c==5 else "88421A" if c==7 else "233F58" if c<=3 else "506579"))
            cell.fill=PatternFill('solid',fgColor=(
                ("E1F3ED" if parity else "ECF7F3") if c==5 else ("F2F6F9" if parity else "FFFFFF")))
            cell.alignment=Alignment(wrap_text=True,vertical="top",horizontal="center" if c<3 else "left")
            height=max(height,_lines(value,width-4))
        sheet.row_dimensions[r].height=min(405, max(35, 12+height*16))
    if sheet.max_row>1:
        sheet.auto_filter.ref=f"A1:G{sheet.max_row}"


def add_appendix(doc,data):
    if not data.get("contexts"):
        return
    from .exporter import _set_run_font

    def paragraph(label, content, *, color="475F73", bold=False, size=10.5, before=0, after=4, keep=False):
        p=doc.add_paragraph()
        fmt=p.paragraph_format
        fmt.keep_with_next=keep
        fmt.space_before=Pt(before)
        fmt.space_after=Pt(after)
        fmt.line_spacing=1.19
        if label:
            run=p.add_run(label+"　")
            _set_run_font(run,size=Pt(9.5),bold=True)
            run.font.color.rgb=RGBColor.from_string(color)
        run=p.add_run(content)
        _set_run_font(run,size=Pt(size),bold=bold)
        run.font.color.rgb=RGBColor.from_string(color)
        return p

    title=paragraph("",TITLE,color="173B55",size=15,bold=True,keep=True)
    title.paragraph_format.page_break_before=True
    paragraph("",_NOTICE,size=9.5,after=6,keep=True)
    for key,role,where,left,focus,right,note in _rows(data):
        paragraph("",f"意见 {key} · {role}　{where}",color="173B55",size=11.5,bold=True,before=10,keep=True)
        if left:
            paragraph("前文或表头",left,keep=True)
        if focus:
            paragraph("对应原文",focus,color="115A50",bold=True,keep=bool(right or note))
        if right:
            paragraph("后文或同行",right)
        if note:
            paragraph("核对说明",note,color="814515",size=9.5)
