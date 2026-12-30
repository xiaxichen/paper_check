"""Nested Word table visibility, physical addressing and replay on synthetic inputs."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sys
from zipfile import ZipFile

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
import pytest

sys.path[:0]=[str(Path(__file__).parents[1]/"papercheck"),str(Path(__file__).parent)]
from material_cases import word
from test_full_review import MAIN, model, start, answer, prepare
from test_material_review import intake
from server.chat_evidence import Evidence
from server.docxparse import DocxParseEngine
from server.material_read import read_material
from server.models import ApiError
from server.locator import load_locator_index
from server.office_preview import preview, _word_view
from server.results import query_results
from server.review_scope import scope
from server.source_coverage import preflight
from server.store import Store, read_json, atomic_write_json
from server import word_tables

SIDE="说明/明细.docx"
INNER="表 1 第 4 行第 3 列内表 1"
VALUE="276.85"

def as_bytes(doc):
    stream=BytesIO()
    doc.save(stream)
    return stream.getvalue()

def specimen():
    d=Document()
    d.add_heading("复杂版式演练",1)
    p=d.add_paragraph("可见文段。")
    p.add_run("PRIVATE_HIDDEN").font.hidden=True
    d.add_paragraph("资料和目录。")
    d.sections[0].header.paragraphs[0].text="PRIVATE_HEADER"
    t=d.add_table(4,3)
    t.style='Table Grid'
    t.cell(0,0).merge(t.cell(0,1)).text="合并标签"
    t.cell(0,2).text="数量"
    t.cell(1,0).merge(t.cell(2,0)).text="分组一"
    t.cell(1,1).text="入组"
    t.cell(1,2).text="108"
    t.cell(2,1).text="随访"
    t.cell(2,2).text="104"
    t.cell(3,0).text="说明"
    t.cell(3,1).text="明细"
    t.cell(3,2).text="以下为内表"
    u=t.cell(3,2).add_table(rows=2,cols=2)
    u.cell(0,0).text="嵌套指标"
    u.cell(0,1).text="值"
    u.cell(1,0).text="NESTED_OK"
    u.cell(1,1).text=VALUE
    d.add_paragraph("合成结尾段。")
    return d

def extraction(path, d, *, version=2):
    path.write_bytes(as_bytes(d))
    prior=sha256(path.read_bytes()).digest()
    store=Store(path.parent/"db")
    meta=preflight([(path,MAIN)],word_tables_version=version)
    parse=DocxParseEngine(store)
    idx=parse.parse_document(path,"pilot","v","test",full_review=True,word_tables_version=version)
    nested=read_material(path,MAIN,word_tables_version=version)
    assert sha256(path.read_bytes()).digest()==prior
    assert idx.to_dict()["tables"]==parse.load_index("pilot","v").to_dict()["tables"]
    return idx, meta, nested

def test_physical_column_counts_and_nested_ancestry(tmp_path):
    path=tmp_path/"sample.docx"
    info,scope,other=extraction(path,specimen())
    outer,inner=info.tables
    assert outer.data[0]==["合并标签","","数量"]
    assert outer.data[1][0]=="分组一" and not outer.data[2][0]
    assert outer.data[3][2]=="以下为内表" and "PRIVATE" not in str(info.to_dict())
    assert inner.tablePath==INNER and inner.parentCell==dict(tableNo=1,row=4,col=3,innerTable=1)
    assert inner.data==[["嵌套指标","值"],["NESTED_OK",VALUE]]
    f,=scope["files"]
    assert f["tables"]==["表 1",INNER] and f["cells"]==14 and f["rows"]==10
    assert not scope["gaps"] and "PRIVATE" not in str(scope)
    assert f["items"][-2]["cells"][-1]==INNER+" 第 2 行 第 2 列"
    assert len(other["rows"])==10 and not other["issues"] and "PRIVATE" not in str(other)
    assert other["rows"][-2]["cells"][-1]["location"]==INNER+" 第 2 行 第 2 列"
    # The same document under a legacy binding retains its original scope.
    old=DocxParseEngine(Store(tmp_path/"db")).parse_document(
        path,"pilot","v","test",full_review=True,word_tables_version=1)
    assert len(old.tables)==1 and "NESTED_OK" not in str(old.to_dict())
    assert "嵌套表格" in str(preflight([(path,MAIN)],word_tables_version=1)["gaps"])
    assert "NESTED_OK" not in str(read_material(path,MAIN,word_tables_version=1))
    assert "NESTED_OK" not in str(read_material(path,MAIN,preview=True))
    # Conversely an old index must not suppress the new review's child rows.
    new=DocxParseEngine(Store(tmp_path/"db")).parse_document(path,"pilot","v","test",full_review=True)
    assert new.to_dict()["tables"]==info.to_dict()["tables"]

@pytest.mark.parametrize("reference",[False,True])
def test_actual_review_anchors_and_reopening(tmp_path,model,reference):
    files={MAIN:word("报告",["项目中的值需要核对。"]),SIDE:as_bytes(specimen())} if reference else {MAIN:as_bytes(specimen())}
    service, draft, inventory=prepare(tmp_path,files)
    assert not model.requests and not inventory["gaps"]
    assert inventory["files"][int(reference)]["cells"]==14
    stage="material" if reference else "main"
    def review(packet):
        result=answer(packet)
        if packet["targets"][0]["kind"]!=stage:
            return result
        for row in packet["units"]:
            if VALUE not in row["text"]:
                continue
            rid=row["id"]
            assert row["position"]==INNER+" 第 2 行"
            assert row["cellQuotes"]=={"1":"NESTED_OK","2":VALUE}
            result["findings"].append(dict(targetId=rid,category="复核数值",severity="Warning",
                minTier="strict",reason="请核对内表的原始数据。",related=[],
                source={"id":rid,"column":2,"quote":VALUE}))
            next(r for r in result["receipts"] if r["id"]==rid)["verdict"]="issue"
        return result
    model.respond=review
    task=start(service,draft)
    assert task["status"]=="completed" and not task["coverage"]["fullReview"]["gaps"]
    payload=[r for p in model.requests if p["targets"][0]["kind"]==stage for r in p["units"]]
    assert len(payload)==10 and sum(VALUE in r["text"] for r in payload)==1
    assert all("PRIVATE" not in str(p) for p in model.requests)
    if not reference:
        assert sum(r["text"].count("合并标签") for r in payload)==1
        assert sum(r["text"].count("分组一") for r in payload)==1
    row,=task["findings"]
    src=row["source"]
    assert INNER in src["positionText"] and src["excerpt"]==VALUE
    if reference:
        assert src["materialPosition"]==INNER+" 第 2 行 第 2 列"
    else:
        assert src["tablePath"]==INNER and src["locationId"]=="loc-docx-cell-2-1-1"
        assert src["preview"]["page"]==1
    count=len(model.requests)
    store=Store(service.store.root)
    reopened=query_results(store,"pilot",task["taskId"],task["resultId"],"strict")
    context,=reopened["contexts"][row['id']]
    assert context["found"] and context["focus"]==VALUE and context["kind"]=="table"
    assert "NESTED_OK" in context["after"] and "值" in context["before"]
    model_source=Evidence(store,task).view(original=src)
    assert model_source["found"] and model_source["excerpt"]==VALUE
    assert INNER in model_source["position"]
    args={k:task[k]for k in ("projectId","taskId","documentVersion","resultId")}
    view=preview(store,dict(args,locationId=src["locationId"]))
    assert view["focusApplied"] and view["focusedText"]==VALUE
    assert INNER in view["focusLabel"] and view["fileIndex"]==int(reference)
    block,=[r for r in view["document"]["blocks"] if r["focus"]]
    assert block["tableNo"]==2 and block["row"]==block["focusColumn"]==2
    assert block["tablePath"]==INNER and "PRIVATE" not in str(view)
    assert len(model.requests)==count

def test_many_body_tables_keep_ids_child_order_and_multi_paragraph(tmp_path,model):
    d=Document()
    d.add_heading("说明",1)
    t=d.add_table(rows=2,cols=2)
    target=t.cell(0,0)
    target.text="父格首段"
    one=target.add_table(rows=1,cols=1)
    one.cell(0,0).text="第一内表"
    one.cell(0,0).add_table(rows=1,cols=1).cell(0,0).text="第二层"
    target.add_paragraph("父格尾段")
    target.add_table(rows=1,cols=1).cell(0,0).text="又一个内表"
    t.cell(1,0).text="外表末行"
    d.add_table(rows=1,cols=1).cell(0,0).text="原来第二张表"
    d.add_paragraph("结论。")
    service,draft,scope=prepare(tmp_path,{MAIN:as_bytes(d)})
    task=start(service,draft)
    assert task["status"]=="completed"
    raw=read_json(service.store.cache_dir("pilot")/task["documentVersion"]/"parse-index.json")
    a,b,c,d,e=raw["tables"]
    assert b["tableNo"]==2 and b["data"]==[["原来第二张表"]]
    assert c["tablePath"]=="表 1 第 1 行第 1 列内表 1"
    assert d["tablePath"]==c["tablePath"]+" 第 1 行第 1 列内表 1"
    assert e["tablePath"]=="表 1 第 1 行第 1 列内表 2"
    rows=[r["text"].strip() for q in model.requests if q["targets"][0]["kind"]=="main" for r in q["units"]]
    assert rows==["说明","父格首段\n\n父格尾段","第一内表","第二层","又一个内表","外表末行","原来第二张表","结论。"]
    ids={k:task[k] for k in ("projectId","taskId","documentVersion","resultId")}
    for number,name in enumerate(("原来第二张表","第一内表","第二层","又一个内表"),2):
        view=preview(service.store,dict(ids,locationId=f"loc-docx-cell-{number}-0-0"))
        assert view["focusedText"]==name
        block,=[row for row in view["document"]["blocks"] if row["focus"]]
        assert block["tableNo"]==number
    assert preview(service.store,dict(ids,locationId="loc-docx-cell-1-0-0"))["focusedText"]==a["data"][0][0]

@pytest.mark.parametrize("reference", [False, True])
def test_3034_grant_preserves_evidence_and_does_not_expose_nested_rows(tmp_path, model, reference):
    raw = as_bytes(specimen())
    entries = {MAIN: word("报告", ["结果可核对。"]), SIDE: raw} if reference else {MAIN: raw}
    service, (draft,) = intake(tmp_path, entries,
        [{"main": MAIN, "references": [SIDE] if reference else [], "modelCallLimit": "all"}])
    with service.store.edit_tasks("pilot") as tasks:
        tasks[0].pop("wordTablesVersion")
        tasks[0].pop("wordImageText", None)
    args = {"projectId": "pilot", "taskId": draft["taskId"], "includeHidden": False}
    inventory = scope(service, args)
    assert "嵌套表格" in str(inventory["gaps"])
    scope(service, dict(args, fingerprint=inventory["fingerprint"]), authorize=True)
    task = start(service, draft)
    assert "wordTablesVersion" not in task and task["status"] == "partial"
    store = Store(service.store.root)
    key = "loc-docx-cell-1-1-2"
    if reference:
        idx = load_locator_index(store, "pilot", task["documentVersion"])
        key, = [u.locationId for u in idx.units if u.materialPosition == "表 1 第 2 行 第 3 列"]
    ids = {k:task[k] for k in ("projectId", "taskId", "documentVersion", "resultId")}
    view = preview(store, dict(ids, locationId=key))
    assert view["focusApplied"] and view["focusedText"] == "108" and view["fileIndex"] == int(reference)
    rows = Evidence(store, task)._material(int(reference))
    # A lone changed version field carries no permission to reparse a snapshot.
    with store.edit_tasks("pilot") as records:
        records[0]["wordTablesVersion"] = 2
    altered = store.verify_task_ownership("pilot", task["taskId"])
    after_damage = preview(store, dict(ids, locationId=key))
    assert after_damage["focusedText"] == "108"
    for out in (view, rows, model.requests, after_damage,
                Evidence(store, altered)._material(int(reference))):
        assert "NESTED_OK" not in str(out) and "PRIVATE" not in str(out)


def test_attachment_preserves_cell_paragraphs_when_read_and_reopened(tmp_path, model):
    doc = specimen()
    inner = doc.tables[0].cell(3, 2).tables[0]
    cell = inner.cell(1, 1)
    cell.add_paragraph()
    cell.add_paragraph("该数值来自第二阶段。")
    exact = "276.85\n\n该数值来自第二阶段。"
    service, draft, _ = prepare(tmp_path, {MAIN: word("报告", ["复核结果。"]), SIDE: as_bytes(doc)})
    task = start(service, draft)
    assert task["status"] == "completed"
    payload = [r for p in model.requests if p["targets"][0]["kind"] == "material" for r in p["units"]]
    row, = [r for r in payload if "NESTED_OK" in r["text"]]
    assert row["cellQuotes"]["2"] == exact
    store = Store(service.store.root)
    idx = load_locator_index(store, "pilot", task["documentVersion"])
    key, = [u.locationId for u in idx.units if u.materialPosition == INNER + " 第 2 行 第 2 列"]
    ids = {k:task[k] for k in ("projectId", "taskId", "documentVersion", "resultId")}
    assert preview(store, dict(ids, locationId=key))["focusedText"] == exact
    assert any(v == exact for row in Evidence(store, task)._material(1) for _, v in row.cells)


def _append_field(p,kind):
    r=OxmlElement("w:r")
    field=OxmlElement("w:fldChar")
    field.set(qn("w:fldCharType"),kind)
    r.append(field)
    p._p.append(r)

@pytest.mark.parametrize("mode",["hidden-row","hidden-table","hidden-child","field","revision","deep","hidden-font"])
def test_nonvisible_and_unread_nesting_cannot_escape_into_parent_text(tmp_path,mode):
    d=Document()
    d.add_paragraph("可核对。")
    table=d.add_table(rows=2,cols=1)
    target=table.cell(0,0)
    target.text="上层文字"
    child=target.add_table(rows=1,cols=1)
    p=child.cell(0,0).paragraphs[0]
    p.add_run("PRIVATE_3035")
    if mode=="hidden-row":
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:hidden"))
    elif mode=="hidden-table":
        style=d.styles.add_style("Secret",WD_STYLE_TYPE.TABLE)
        style.font.hidden=True
        table.style=style
    elif mode=="hidden-child":
        child.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:hidden"))
    elif mode=="field":
        _append_field(target.paragraphs[0],"begin")
        _append_field(target.paragraphs[-1],"end")
    elif mode=="revision":
        table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:del"))
    elif mode=="deep":
        p.clear()
        for i in range(word_tables.MAX_DEPTH):
            cell=child.cell(0,0)
            cell.paragraphs[0].add_run(f"可读{i}")
            child=cell.add_table(rows=1,cols=1)
        child.cell(0,0).text="PRIVATE_3035"
    else:
        p.runs[0].font.hidden=True
    d.add_paragraph("尾段可见。")
    f=tmp_path/"S.docx"
    idx,scope,read=extraction(f,d)
    assert scope["known"] and "PRIVATE_3035" not in str(scope)
    if mode=="deep":
        assert "内表超过层级" in str(scope["gaps"]) and "内表超过层级" in str(read["issues"])
    else:
        assert scope["excluded"]
    with ZipFile(f) as z:
        doc=_word_view(z,dict(fileIndex=0,wordTablesVersion=2,detail={},locationId=""),{})
    for reading in (idx.to_dict(),read,doc,read_material(f,MAIN,preview=True)):
        assert "PRIVATE_3035" not in str(reading) and "尾段可见" in str(reading)

@pytest.mark.parametrize("property_,value",[("gridSpan","999999999"),("gridSpan","-2"),("vMerge","bad")])
def test_broken_grid_does_not_invent_an_address_or_suppress_next_row(tmp_path,property_,value):
    d=specimen()
    node=d.tables[0].cell(2,2)._tc.get_or_add_tcPr()
    attr=OxmlElement("w:"+property_)
    attr.set(qn("w:val"),value)
    node.append(attr)
    idx,scope,read=extraction(tmp_path/"broken.docx",d)
    assert "网格" in str(scope["gaps"]) and "网格" in str(read["issues"])
    assert not idx.tables[0].data[2] and idx.tables[1].data[1][1]==VALUE
    assert sum(VALUE in row["text"] for row in read["rows"])==1

def test_corrupt_parent_path_keeps_other_cells_and_blocks_wrong_attachment(tmp_path,model):
    service,draft,_=prepare(tmp_path,{MAIN:as_bytes(specimen())})
    task=start(service,draft)
    store=service.store
    args={k:task[k] for k in ("projectId","taskId","documentVersion","resultId")}
    uid="loc-docx-cell-2-1-1"
    src=dict(locationId=uid,locator="table_cell",excerpt=VALUE)
    assert Evidence(store,task).view(original=src)["found"]
    file=store.cache_dir("pilot")/task["documentVersion"]/"parse-index.json"
    data=read_json(file)
    data["tables"][1]["parentCell"]["col"]=1
    atomic_write_json(file,data)
    with pytest.raises(ApiError):
        preview(store,dict(args,locationId=uid))
    ev=Evidence(store,task)
    assert uid in ev.invalid and "loc-docx-cell-1-1-2" in ev.main_locations
