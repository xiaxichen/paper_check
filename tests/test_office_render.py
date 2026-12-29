"""Visible value, sheet identity and Word coordinates for local preview."""
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile
import datetime
import sys

import pytest
from docx import Document
from openpyxl import Workbook
from openpyxl.chart import BarChart, Reference
from openpyxl.utils.datetime import CALENDAR_MAC_1904

sys.path.insert(0,str(Path(__file__).resolve().parent))
from test_office_snapshot import service, submit, MAIN
from server.office_preview import preview, _word_view
from server.office_workbook import workbook_view
from server.models import ApiError


def render(book, *, address=None, **options):
    data = BytesIO()
    book.save(data)
    with ZipFile(data) as z:
        return workbook_view(z,{"detail":{"materialPosition":address or ""}},options)


@pytest.mark.parametrize("value,fmt,shown",[
    (0.125,"0%","13%"),(-.125,"0%","-13%"),(.0125,"0.0%","1.3%"),
    (9.125,"0.00","9.13"),(9012.125,"#,##0.00","9,012.13"),(7,"000","007"),
    (1.5,"[h]:mm:ss","36:00:00"),(1.5,"[m]:ss","2160:00"),
    (2.3,"hh:mm:ss","07:12:00"),(2.3,"hh:mm","07:12"),
    (0.5,"h:mm:ss","12:00:00"),(datetime.date(2025,1,3),"yyyy-mm-dd","2025-01-03"),
])
def test_saved_value_format_and_excel_date_system(value,fmt,shown):
    book = Workbook()
    book.epoch = CALENDAR_MAC_1904
    c=book.active["A1"]
    c.value=value
    c.number_format=fmt
    result=render(book)
    cell=result["workbook"]["rows"][0]["cells"][0]
    assert cell["text"]==shown and cell["raw"] and result["focusedText"].startswith(shown)


def test_nonnumeric_worksheet_preserves_different_tab_indices_and_exact_address():
    book = Workbook()
    book.active.title="首张"
    book.active.append([1])
    chart = BarChart()
    chart.add_data(Reference(book.active,min_col=1,min_row=1,max_row=1))
    book.create_chartsheet("图表页").add_chart(chart)
    sheet=book.create_sheet("附表!入组")
    sheet["B2"]=108
    sheet["O46"]="终点"
    sheet.merge_cells("A3:N45")
    sheet["A3"]="跨区域合并"
    view=render(book,address="附表!入组!B2")
    assert [s["index"] for s in view["workbook"]["sheets"]]==[0,2]
    assert view["focusLabel"]=="附表!入组!B2" and view["focusedText"]=="108"
    next_page=render(book,cell="$N$43",sheetIndex=2)
    assert "跨区域合并" in next_page["focusedText"] and "A3:N45" in next_page["focusedText"]
    with pytest.raises(ApiError):
        render(book,sheetIndex=1)


def test_repeated_word_headings_jump_to_the_declared_section(service):
    doc = Document()
    doc.add_heading("研究结果",level=1)
    for n in range(41):
        doc.add_paragraph(f"首章合成段落 {n}。")
    doc.add_heading("研究结果",level=1)
    doc.add_paragraph("第二章主题。")
    content=BytesIO()
    doc.save(content)
    body, = submit(service,"sec",{MAIN:content.getvalue()},[{"main":MAIN,"references":[]}])
    selected=preview(service.store,dict(body,locationId="loc-docx-sec-2"))
    assert selected["focusLabel"]=="第 43 段"
    assert selected["document"]["page"]>1 and selected["focusedText"]=="研究结果"
    assert any(b.get("paragraphNo")==43 and b["focus"] for b in selected["document"]["blocks"])


def test_image_only_footnote_does_not_shift_later_indices():
    data=BytesIO()
    namespace='xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    with ZipFile(data,"w") as z:
        z.writestr("word/document.xml",f'<w:document {namespace}><w:body><w:p/></w:body></w:document>')
        z.writestr("word/footnotes.xml",f'<w:footnotes {namespace}>'
            '<w:footnote w:id="2"><w:p><w:r><w:drawing/></w:r></w:p></w:footnote>'
            '<w:footnote w:id="3"><w:p><w:r><w:t>甲</w:t></w:r></w:p></w:footnote>'
            '<w:footnote w:id="4"><w:p><w:r><w:t>乙</w:t></w:r></w:p></w:footnote></w:footnotes>')
    with ZipFile(data) as z:
        result=_word_view(z,dict(detail={"footnoteNo":2},fileIndex=0,locationId="footnote"),{})
    assert result["focusedText"].endswith("乙") and result["focusLabel"]=="脚注 2"


def test_pending_revision_cannot_change_the_indexed_number(service):
    from docx.oxml import OxmlElement
    doc=Document()
    p=doc.add_paragraph("共计10")
    insert=OxmlElement("w:ins")
    run=OxmlElement("w:r")
    text=OxmlElement("w:t")
    text.text="8"
    run.append(text)
    insert.append(run)
    p._p.append(insert)
    p.add_run("名。")
    data=BytesIO()
    doc.save(data)
    body,=submit(service,"revised",{MAIN:data.getvalue()},[{"main":MAIN,"references":[]}])
    result=preview(service.store,dict(body,locationId="loc-docx-para-1"))
    assert result["focusedText"]=="共计10名。"
    assert "修订标记" in result["notice"]


def test_zero_row_table_preserves_following_source_number(service):
    doc=Document()
    doc.add_paragraph("研究结果。")
    doc.add_table(rows=0,cols=1)
    doc.add_table(rows=1,cols=1).cell(0,0).text="表格二"
    doc.add_table(rows=1,cols=1).cell(0,0).text="表格三"
    data=BytesIO()
    doc.save(data)
    body,=submit(service,"emptyrow",{MAIN:data.getvalue()},[{"main":MAIN,"references":[]}])
    result=preview(service.store,dict(body,locationId="loc-docx-cell-2-0-0"))
    assert result["focusedText"]=="表格二"
