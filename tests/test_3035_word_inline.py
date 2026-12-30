"""Word content projections must agree across scope, review, evidence and reopening."""
from pathlib import Path
from hashlib import sha256
from io import BytesIO
import sys

from docx import Document
from lxml import etree as ET
import pytest

sys.path[:0]=[str(Path(__file__).resolve().parents[1]/"papercheck"),str(Path(__file__).resolve().parent)]
from test_full_review import MAIN, answer, model, prepare, start
from server.source_coverage import preflight
from server.store import Store
from server.office_preview import preview
from server.docxparse import DocxParseEngine
from server.results import query_results
from server.material_read import read_material
from server.word_inline import _M, _V, _W, _WPS, _MC

def math(parent, text):
    r=ET.SubElement(parent,_M+"r")
    ET.SubElement(r,_M+"t").text=text
    return r

def box(r, value, wps=False):
    holder=ET.SubElement(r,_W+("drawing" if wps else "pict"))
    if wps:
        outer=ET.SubElement(holder,_WPS+"wsp")
        inner=ET.SubElement(outer,_WPS+"txbx")
    else:
        outer=ET.SubElement(holder,_V+"shape")
        inner=ET.SubElement(outer,_V+"textbox")
    p=ET.SubElement(ET.SubElement(inner,_W+"txbxContent"),_W+"p")
    ET.SubElement(ET.SubElement(p,_W+"r"),_W+"t").text=value
    return p,outer

def content(d):
    stream=BytesIO()
    d.save(stream)
    return stream.getvalue()

def document():
    d=Document()
    d.add_paragraph("标题")
    p=d.add_paragraph("记录比值 ")
    eq=ET.SubElement(p._p,_M+"oMath")
    name=ET.SubElement(eq,_M+"func")
    math(ET.SubElement(name,_M+"fName"),"log")
    par=ET.SubElement(ET.SubElement(name,_M+"e"),_M+"d")
    f=ET.SubElement(ET.SubElement(par,_M+"e"),_M+"f")
    term=ET.SubElement(ET.SubElement(f,_M+"num"),_M+"sSubSup")
    for suffix,t in [("e","x"),("sub","i"),("sup","2")]:
        math(ET.SubElement(term,_M+suffix),t)
    math(ET.SubElement(f,_M+"den"),"45")
    p.add_run("。")
    par=d.add_paragraph("备注")
    alt=ET.SubElement(par.add_run()._r,_MC+"AlternateContent")
    for choice in ["Choice","Fallback"]:
        box(ET.SubElement(alt,_MC+choice),"随访期 30 天",choice=="Choice")
    table=d.add_table(rows=2,cols=2)
    table.cell(0,0).text="名称"
    table.cell(0,1).text="明细"
    box(table.cell(1,0).paragraphs[0].add_run()._r,"取值")
    p=table.cell(1,1).paragraphs[0]
    rad=ET.SubElement(ET.SubElement(p._p,_M+"oMath"),_M+"rad")
    math(ET.SubElement(rad,_M+"e"),"16")
    return d


def test_legacy_and_current_visibility_are_independent(tmp_path):
    source=tmp_path/"sample.docx"
    source.write_bytes(content(document()))
    old=sha256(source.read_bytes()).hexdigest()
    reader=DocxParseEngine(Store(tmp_path/"store"))
    for version in [1,2,1,2]:
        view=preflight([(source,MAIN)],word_tables_version=version)
        parsed=reader.parse_document(source,"pilot","version","test",full_review=True,word_tables_version=version)
        support=read_material(source,MAIN,word_tables_version=version)
        assert (not view["gaps"])==(version==2)
        assert view["files"][0].get("linearized",[])==(["公式","文本框"] if version==2 else [])
        for marker in ("〔公式 log((x_(i)^(2))/(45))〕","〔文本框 随访期 30 天〕","〔文本框 取值〕","〔公式 √(16)〕"):
            assert (marker in str(parsed.to_dict()))==(version==2)
            assert sum(row["text"].count(marker) for row in support["rows"])==(1 if version==2 else 0)
        assert "随访期" not in str(view)
    assert old==sha256(source.read_bytes()).hexdigest()


@pytest.mark.parametrize("attachment",[False,True])
def test_review_reopens_at_projected_visible_text(tmp_path,model,attachment):
    docs={MAIN:content(document())}
    if attachment:
        simple=Document()
        simple.add_paragraph("主报告，通过附件交叉核对。")
        docs={MAIN:content(simple),"依据/核对.docx":content(document())}
    service,task,scope=prepare(tmp_path,docs)
    assert not model.requests and not scope["gaps"]
    stage="material" if attachment else "main"
    def respond(body):
        receipt=answer(body)
        if body["targets"][0]["kind"]==stage:
            for target in body["units"]:
                if "随访期" not in target["text"]:
                    continue
                assert target["text"].count("随访期")==1
                rid=target["id"]
                receipt["findings"].append(dict(targetId=rid,category="核实时间",severity="Warning",
                    minTier="standard",reason="核对记录中的时间窗。",source=dict(id=rid,quote="随访期 30 天"),
                    related=[]))
                next(r for r in receipt["receipts"] if r["id"]==rid)["verdict"]="issue"
        return receipt
    model.respond=respond
    actual=start(service,task)
    assert actual["status"]=="completed"
    store=Store(service.store.root)
    result=query_results(store,"pilot",actual["taskId"],actual["resultId"],"strict")
    issue,=result["findings"]
    excerpt,=result["contexts"][issue["id"]]
    assert excerpt["found"] and "随访期" in excerpt["focus"]
    args={k:actual[k] for k in ("projectId","taskId","documentVersion","resultId")}
    opened=preview(store,dict(args,locationId=issue["source"]["locationId"]))
    assert opened["focusApplied"] and opened["fileIndex"]==int(attachment)
    assert "随访期" in opened["focusedText"]


@pytest.mark.parametrize("kind",["hidden","stylesheet","revision","field","link","multibox","matrix",
                                "fake","different","other","degree","no-bar","comment","chart","object"])
def test_do_not_disclose_hidden_alternatives_or_misproject_unsupported_markup(tmp_path,kind):
    d=Document()
    p=d.add_paragraph("本段应保留。")
    token="DO_NOT_SEND"
    if kind in ("matrix","degree","no-bar"):
        m=ET.SubElement(p._p,_M+"oMath")
        if kind=="matrix":
            math(ET.SubElement(m,_M+"m"),token)
        elif kind=="no-bar":
            f=ET.SubElement(m,_M+"f")
            ET.SubElement(ET.SubElement(f,_M+"fPr"),_M+"type",{_M+"val":"noBar"})
            math(ET.SubElement(f,_M+"num"),token)
            math(ET.SubElement(f,_M+"den"),"123")
        else:
            rad=ET.SubElement(m,_M+"rad")
            math(ET.SubElement(rad,_M+"deg"),"3")
            math(ET.SubElement(rad,_M+"e"),token)
    else:
        parent=ET.SubElement(p._p,_W+{"revision":"ins","link":"hyperlink","field":"fldSimple"}[kind]) \
            if kind in ("revision","link","field") else p._p
        run=ET.SubElement(parent,_W+"r")
        if kind=="different":
            alt=ET.SubElement(run,_MC+"AlternateContent")
            box(ET.SubElement(alt,_MC+"Choice"),"可见的另一版本",True)
            box(ET.SubElement(alt,_MC+"Fallback"),token)
        else:
            txt,shape=box(run,token)
            if kind=="hidden": ET.SubElement(ET.SubElement(txt[0],_W+"rPr"),_W+"vanish")
            if kind=="stylesheet": shape.set("style","position:absolute; opacity: 0")
            if kind=="multibox": box(run,"第二个")
            if kind=="fake": txt.getparent().getparent().tag=_W+"object"
            if kind=="other": ET.SubElement(run,_W+"t").text="另一段"
            if kind=="comment": ET.SubElement(txt,_W+"commentReference")
            if kind=="chart": ET.SubElement(shape,"{http://schemas.openxmlformats.org/drawingml/2006/chart}chart")
            if kind=="object": ET.SubElement(shape,_W+"object")
    src=tmp_path/"input.docx"
    src.write_bytes(content(d))
    plan=preflight([(src,MAIN)])
    assert not plan["files"][0].get("linearized") and (plan["gaps"] or plan["excluded"])
    parsing=DocxParseEngine(Store(tmp_path/"store")).parse_document(src,"pilot","v","test",full_review=True)
    assert token not in str(parsing.to_dict()) and token not in str(read_material(src,MAIN))
    assert "本段应保留" in str(parsing.to_dict())
