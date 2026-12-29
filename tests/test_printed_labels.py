"""Treat the printed label as an identifier, not only its first integer."""
from pathlib import Path
import json
import sys

import pytest
from docx import Document
import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"papercheck"))
from server import adapters
from server.ai import StructureChecker, build_units, load_plain_text, semantic
from server.ai.ai05_figure import _extract_trend_claims
from server.ai.ai12_guideline import GuidelineGapChecker
from server.ai.units import _classify_block
from server.caption_role import display_number, TABLE_CITATION, FIGURE_CITATION
from server.ocr_layout import caption_label,TABLE_CAPTION,FIGURE_CAPTION
from server.snapshot import SnapshotService
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.store import Store
from server.locator import LocatorQuery, load_locator_index


def issues(*texts):
    return StructureChecker().check(load_plain_text("\n\n".join(texts))).findings


@pytest.mark.parametrize("kind",["图","表"])
@pytest.mark.parametrize("code",["A2","B-3","C.4","4a","5.1","11-3","6.1.4","10-1-12","10–1","4．3","1","12","130"])
def test_preserve_full_label_in_titles_and_references(kind,code):
    text=f"{kind} {code}  个体浓度结果"
    expected="table_caption" if kind=="表" else "figure_caption"
    assert _classify_block([text],is_header=False,is_footer=False)==expected
    m=(TABLE_CITATION if kind=="表" else FIGURE_CITATION).search("结果见"+text)
    assert display_number(m[1])==display_number(code)
    assert caption_label(text,TABLE_CAPTION if kind=="表" else FIGURE_CAPTION)==code.upper()
    assert not issues("参见"+kind+code+"。",text)


@pytest.mark.parametrize("kind",["表","图"])
@pytest.mark.parametrize("left,right",[("6-1","6-3"),("4.2","4.22"),("1","1.2"),("2","2a"),("C.4","C.5"),("4.1","4-1")])
def test_different_display_labels_with_common_prefix(kind,left,right):
    a,b=kind+left+"  第一阶段基线结果",kind+right+"  第二阶段基线结果"
    assert not issues("结果见"+kind+left+"和"+kind+right+"。",a,b)
    rest=issues("主要结果见"+kind+left+"。",a,b)
    assert [(r["ruleId"],r["severity"]) for r in rest]==[("AI03-CAPTION-UNCITED","Warning")]
    assert str(display_number(right)) in rest[0]["reason"]
    missing=issues("结果见"+kind+right+"。",a)
    assert sum(r["ruleId"]=="AI03-REF-MISSING" and str(display_number(right)) in r["reason"] for r in missing)==1


@pytest.mark.parametrize("code",["C.7","4-1","4.8.1","2a"])
def test_real_duplicate_is_still_an_error(code):
    f=issues("见表"+code+"。","表 "+code+"  基线年龄","表 "+code+"  观察时间")
    assert [r["ruleId"] for r in f]==["AI03-CAPTION-DUP"]
    assert str(display_number(code)) in f[0]["reason"]


def test_an_appendix_heading_and_named_form_are_not_missing_targets():
    d=build_units([{"text":"附表 5  追加观察索引","kind":"heading","section":"附表 5"},
                   {"text":"登记表 5a  受试者资料","kind":"paragraph","section":"附表 5"}])
    assert not StructureChecker().check(d).findings
    assert not issues("附加信息见附表 C.5。","附表 C.5  观测明细")


@pytest.mark.parametrize("text",["按中心列示的结果如下。","下表采用未四舍五入的记录。","统计表按组列示各中心数据。","以下按中心呈现应答人数。"])
def test_direct_lead_in_is_applied_only_to_the_immediate_table(text):
    a="表 2.4  各中心应答人数"
    if text.startswith("按"):
        # Keep the uncovered case explicit, the phrase does not name a table.
        assert any(r["ruleId"]=="AI03-CAPTION-UNCITED" for r in issues(text,a))
        return
    assert not issues(text,a)
    assert any(r["ruleId"]=="AI03-CAPTION-UNCITED" for r in issues(text,"这里讨论另一项研究。",a))


def test_figure_trend_cites_the_precise_identifier():
    unit=build_units([{"text":"图 7.1 的指标逐月下降。"}]).units[0]
    claims=_extract_trend_claims(unit)
    assert claims and {f.figure_ref for f in claims}=={"7.1"}


@pytest.mark.parametrize("explanation,flag",[
    ("若测定值低于定量下限，该段药量以零计。",False),
    ("低于定量下限的受试者记录按0计入。",False),
    ("本次对 BLQ 结果记为0处理。",False),
    ("对低于定量下限的值不以零计，尚待核实处理方法。",True),
    ("BLQ 结果是否按零处理，待确认。",True),
    ("检验员没有处理这些数据。",True),
    ("第3小时的剂量以零计。",True),
])
def test_blq_zero_conventions(explanation,flag):
    doc=build_units([{"text":explanation,"section":"方法"},
                     {"text":"样本中有 5 份低于定量下限。","section":"结果"}])
    rows=GuidelineGapChecker(report_types=("ppk",)).check(doc).findings
    assert any(r["ruleId"]=="AI12-GAP-GAP-BLQ-HANDLING" for r in rows)==flag


def test_protocol_id_and_scoped_description():
    texts=["方案编号是 AZ-481。","附录 C　方案 AZ-841 的第八周数据","下表为分中心数据。"]
    doc=build_units([{"text":texts[0]},{"text":texts[1],"kind":"heading"},
                     {"text":texts[2],"section":texts[1]}])
    b=next(semantic._batches(doc))
    item={"category":"前后矛盾","reason":"附录的方案编号与正文不同，需核对。",
          "source":{"id":"U2","quote":texts[1]},"related":[{"id":"U1","quote":texts[0]},{"id":"U3","quote":texts[2]}]}
    assert semantic._candidate(item,b,"test")["severity"]=="Warning"
    doc.units[-1].section="附录 D"
    with pytest.raises(ValueError):
        semantic._candidate(item,b,"test")


@pytest.mark.parametrize("format",["docx","pdf"])
def test_printed_label_returned_through_full_cell_lookup(tmp_path,format):
    filename=tmp_path/("sample."+format)
    data=[["分组","样本","完成"],["甲组","18","14"],["乙组","23","15"]]
    text="附表 C.4  随访记录"
    if format=="docx":
        doc=Document()
        doc.add_heading("附录 C",1)
        doc.add_paragraph("随访记录见附表 C.4。")
        doc.add_paragraph(text,"Caption")
        table=doc.add_table(rows=3,cols=3)
        for i,row in enumerate(data):
            for j,value in enumerate(row):table.cell(i,j).text=value
        doc.save(filename)
    else:
        with pymupdf.open() as pdf:
            page=pdf.new_page(width=500,height=690)
            for y,phrase in [(78,"随访记录见附表 C.4。"),(122,text)]:
                page.insert_text((48,y),phrase,fontname="china-s",fontsize=12)
            for i in range(4):
                page.draw_line((43,136+28*i),(343,136+28*i))
                page.draw_line((43+100*i,136),(43+100*i,220))
            for i,row in enumerate(data):
                for j,value in enumerate(row):
                    page.insert_text((48+100*j,154+28*i),value,fontname="china-s",fontsize=10)
            pdf.save(filename)
    store=Store(tmp_path/"storage");svc=SnapshotService(store);svc.create_project("x")
    req,_=svc.create_review("x","first",str(filename))
    t=Orchestrator(store,ResultService(store)).start_review("x",req["taskId"])
    assert t["status"] in {"partial","completed"}
    index=load_locator_index(store,"x",t["documentVersion"])
    cells=[cell for cell in index.units if cell.kind=="table_cell"]
    assert cells and {c.tableLabel for c in cells}=={"C.4"}
    for cell in cells:
        assert LocatorQuery(index).locate(cell.locationId).found
    assert not any(f["ruleId"]=="AI03-REF-MISSING" for f in t["findings"])
