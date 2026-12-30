"""Round-specific context. Synthetic documents only, no remote requests."""
from pathlib import Path
from hashlib import sha256
from io import BytesIO
import sys
from threading import RLock

from docx import Document
from openpyxl import Workbook
import pymupdf
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT/"papercheck"),str(ROOT/"tests")]
from test_3033_chat import local,synthetic
from test_3033_round_sources import rounds
from server import chat_evidence
from server.chat_evidence import Evidence,Unavailable
from server.finding_context import contexts_for
from server.locator import LocateUnit,save_locator_index,load_locator_index
from server.material_batches import _digest,_reference_name
from server.office_snapshot import resolve_snapshot
from server.review_chat import ChatService
from server.store import read_json,atomic_write_json
from server.models import ApiError

def _word(title="",*,extra=False):
    d=Document()
    d.add_heading("一　基本资料",1)
    d.add_paragraph("上段说明，所述范围为甲组。")
    d.add_paragraph("正文表目录：")
    p=d.add_paragraph("这里是后文。")
    p.add_run("HIDDEN_RUN").font.hidden=True
    d.add_paragraph("缩略语")
    d.add_heading("二　计算结果",1)
    d.add_paragraph("第二章第一段。")
    tab=d.add_table(rows=4,cols=3)
    rows=[("组别","人数","单位"),("甲","12","人"),("乙","14","人"),("丙","19","人")]
    for tr,row in zip(tab.rows,rows):
        for cell,text in zip(tr.cells,row):
            cell.text=text
    d.add_heading(title,2)
    if extra:
        d.add_paragraph("结尾新段落。")
    out=BytesIO()
    d.save(out)
    return out.getvalue()


def _task(store,ids):
    return store.verify_task_ownership(ids["projectId"],ids["taskId"])


def _source(uid,text,**fields):
    return {"excerpt":text,"locationId":uid,**fields}


def _item(ref,*others):
    return {"id":"01","source":ref,"related":list(others)}


def _contexts(store,task,ref,*others):
    return contexts_for(store,task,[_item(ref,*others)])["01"]


def _files(store):
    return {p:sha256(p.read_bytes()).digest() for p in store.root.rglob("*") if p.is_file()}


@pytest.mark.parametrize("blank",[""," \t ","\u2002"])
def test_generated_heading_is_not_source_and_does_not_block_other_quotes(tmp_path,blank,local):
    st,ids=synthetic(tmp_path,manuscript=_word(blank),legacy=True,sheet=False)
    t=_task(st,ids)
    first,bad=_source("loc-docx-para-3","正文表目录："),_source("loc-docx-sec-3","(未命名)")
    frozen=_files(st)
    a,b=_contexts(st,t,first,bad)
    assert a['found'] and "上段说明" in a["before"] and "这里是后文" in a["after"]
    assert not b["found"] and not b["focus"]
    reader=Evidence(st,t)
    assert not reader.invalid and reader.view(original=first)["found"]
    assert all(row.text!="(未命名)" for row in reader.rows[0])
    with pytest.raises(Unavailable):
        reader.view(original=bad)
    with pytest.raises(ApiError):
        resolve_snapshot(st,{k:ids[k] for k in ("projectId","taskId","documentVersion","resultId")} | {"locationId":bad["locationId"]})
    assert frozen==_files(st)
    chat=ChatService(st,RLock())
    proof=chat.handle("source",{**ids,"requestId":"","citationId":1})
    assert proof["source"]["found"] and "HIDDEN_RUN" not in str(proof) and not local.calls


def test_literal_heading_at_same_spelling_stays_real(tmp_path,local):
    st,ids=synthetic(tmp_path,manuscript=_word("(未命名)",extra=True),sheet=False)
    t=_task(st,ids)
    first=_source("loc-docx-sec-3","(未命名)")
    a,=_contexts(st,t,first)
    assert a["found"] and a["focus"]=="(未命名)" and "结尾新段落" in a["after"]
    assert Evidence(st,t).view(original=first)["excerpt"]=="(未命名)"


def test_context_in_same_paragraph_or_section_never_neighboring_heading(tmp_path,local):
    st,ids=synthetic(tmp_path,manuscript=_word(),sheet=False)
    t=_task(st,ids)
    a,b,c=_contexts(st,t,_source("loc-docx-para-2","所述范围"),_source("loc-docx-para-5","缩略语"),
                    _source("loc-docx-para-7","第二章第一段。"))
    assert all(r["found"] and r["kind"]=="text" for r in (a,b,c))
    assert "上段说明" in a["before"] and "为甲组" in a["after"]
    assert "这里是后文" in b["before"] and not b["after"]
    assert "二　计算结果" in c["before"] and "缩略语" not in c["before"]
    assert "HIDDEN_RUN" not in str((a,b,c))


def _legacy_row():
    return _source("loc-docx-cell-1-2-1","乙  14  人", locator="table_row",
                   unitId="loc-docx-cell-1-2-0",row=2,col=1,tableNo=1,sectionNo=2)


def test_legacy_row_with_dual_anchors_also_roundtrips_conversation(tmp_path,local):
    st,ids=synthetic(tmp_path,manuscript=_word(),legacy=True,sheet=False)
    t=_task(st,ids)
    table=_legacy_row()
    c,=_contexts(st,t,table)
    assert c["found"] and c["kind"]=="table" and "人数" in c["before"] and "乙" not in c["after"]
    reader=Evidence(st,t)
    assert reader.view(original=table)["excerpt"]==table["excerpt"]
    initial=reader.initial(_item(table))
    assert not initial["gaps"] and initial["sources"][0]["excerpt"]==table["excerpt"]
    assert Evidence(st,t).view(source=reader.sources[1])["excerpt"]==table["excerpt"]
    cell={k:v for k,v in table.items() if k!="unitId"}|{"excerpt":"14","locator":"table_cell"}
    row,=_contexts(st,t,cell)
    assert row["focus"]=="14" and "人数" in row["before"] and "乙" in row["after"] and "人" in row["after"]


@pytest.mark.parametrize("change",[
    {"row":1},{"tableNo":2},{"col":0},{"sectionNo":1},{"locator":"table_cell"},
    {"unitId":"loc-docx-cell-1-3-0"},{"unitId":"loc-docx-cell-1-2-2"},{"unitId":"loc-docx-cell-2-2-0"},
    {"excerpt":"乙  14  条"},{"excerpt":"甲  12  人"},{"excerpt":"乙  4  人"},
    {"documentVersion":"other"},{"taskId":"other"},{"projectId":"other"},{"resultId":"other"}])
def test_legacy_row_requires_correct_column_position_owner_and_every_character(tmp_path,local,change):
    st,ids=synthetic(tmp_path,manuscript=_word(),legacy=True,sheet=False)
    t=_task(st,ids)
    source=_legacy_row() | change
    result,=_contexts(st,t,source)
    assert not result["found"] and not any(result[k] for k in ("focus","before","after","position"))
    with pytest.raises(Unavailable):
        Evidence(st,t).view(original=source)
    with pytest.raises(Unavailable):
        Evidence(st,t).initial(_item(source))


def test_ai_only_rejects_old_row_scope(tmp_path,local):
    st,ids=synthetic(tmp_path,manuscript=_word(),sheet=False)
    for source in (_legacy_row(),{k:v for k,v in _legacy_row().items() if k!="unitId"}):
        assert not _contexts(st,_task(st,ids),source)[0]["found"]


@pytest.mark.parametrize("clip",["both","front","end"])
def test_legacy_ellipsis_is_a_display_mark_only_for_one_verifiable_slice(tmp_path,local,clip):
    d=Document()
    d.add_paragraph("正文表目录：")
    d.add_paragraph("缩略语")
    core="专用代码甲"+"文"*109+"专用代码乙尾"
    assert len(core)==120
    left="先"*52 if clip!="end" else ""
    right="后"*275 if clip!="front" else ""
    d.add_paragraph(left+core+right)
    d.add_paragraph("另一个位置。")
    blob=BytesIO()
    d.save(blob)
    st,ids=synthetic(tmp_path,manuscript=blob.getvalue(),legacy=True,sheet=False)
    t=_task(st,ids)
    ref=_source("loc-docx-para-3",("…" if left else "")+core+("…" if right else ""),offset=len(left)+50)
    good,bad=_contexts(st,t,ref,{**ref,"offset":len(left)+149})
    assert good["found"] and good["focus"]==core and not bad["found"]
    assert "省略号" in good["note"] and "…" not in good["focus"]
    reader=Evidence(st,t)
    assert reader.view(original=ref)["excerpt"]==core
    src,=reader.initial(_item(ref))["sources"]
    assert src["excerpt"]==core and src["offset"]==len(left)
    assert Evidence(st,t).view(source=reader.sources[1])["excerpt"]==core
    assert not _contexts(st,dict(t,reviewMode="ai-only"),ref)[0]["found"]


def test_legacy_hidden_body_or_unidentified_target_does_not_expand(tmp_path,local):
    st,ids=synthetic(tmp_path,manuscript=_word(),sheet=False,legacy=True,old_raw=True)
    t=_task(st,ids)
    record,=_contexts(st,t,_source("loc-docx-para-3","正文表目录："))
    assert not record["found"] and "HIDDEN_RUN" not in str(record) and not local.calls


def test_corrupt_single_anchor_never_affects_another_or_leaks_in_nearby_text(tmp_path,local):
    st,ids=synthetic(tmp_path,manuscript=_word(),sheet=False)
    t=_task(st,ids)
    file=st.cache_dir("alpha")/ids["documentVersion"]/"locator-index.json"
    data=read_json(file)
    other=next(u for u in data["units"] if u["locationId"]=="loc-docx-para-4")
    other["excerpt"]="WRONG_CONTEXT"
    atomic_write_json(file,data)
    first,second=_source("loc-docx-para-3","正文表目录："),_source("loc-docx-para-4","这里是后文。")
    orig=_files(st)
    a,b=_contexts(st,t,first,second)
    assert a["found"] and not b["found"] and "WRONG_CONTEXT" not in str((a,b))
    reader=Evidence(st,t)
    assert first["locationId"] in reader.main_locations
    assert reader.view(original=first)["found"]
    assert "WRONG_CONTEXT" not in str(reader.view(original=first))
    with pytest.raises(Unavailable):
        reader.initial(_item(second))
    assert _files(st)==orig


def test_excel_substring_and_one_read_per_workbook(rounds,monkeypatch):
    st,t,_,_=rounds(single=False,quote="108",repeat=True,column=3)
    issue=t["findings"][0]
    orig=chat_evidence.read_material
    called=[]
    def read(*args,**kw):
        called.append(args[1])
        return orig(*args,**kw)
    monkeypatch.setattr(chat_evidence,"read_material",read)
    old=_files(st)
    result=contexts_for(st,t,[dict(issue,id=str(n)) for n in range(240)])
    assert called==["数据表.xlsx"] and len(result)==240
    for row in result.values():
        a,b=row
        assert a["found"] and a["kind"]=="text" and a["focus"]=="入组 118 人"
        assert b["found"] and b["kind"]=="table" and b["position"]=="入组统计!C2" and b["focus"]=="108"
        assert "完成" in b["before"] and "全组" in b["after"]
    assert old==_files(st)


def test_damaged_header_never_appears_in_other_cell_label(tmp_path,local):
    st,ids=synthetic(tmp_path,manuscript=_word(),sheet=False)
    t=_task(st,ids)
    file=st.cache_dir("alpha")/ids["documentVersion"]/"locator-index.json"
    data=read_json(file)
    other=next(u for u in data["units"] if u["locationId"]=="loc-docx-cell-1-0-1")
    other["excerpt"]="MISMATCHED_HEADER"
    atomic_write_json(file,data)
    ref=_source("loc-docx-cell-1-2-1","14")
    views=_contexts(st,t,ref)
    reader=Evidence(st,t)
    assert views[0]["found"] and "MISMATCHED_HEADER" not in str(views)
    assert "MISMATCHED_HEADER" not in str(reader.view(original=ref))
    assert "MISMATCHED_HEADER" not in str(reader.initial(_item(ref)))


def _pdf():
    with pymupdf.open() as pdf:
        one=pdf.new_page()
        for n,line in enumerate(["Earlier visible.", "A total of 118", "participants included.", "Following text."]):
            one.insert_text((36,50+n*22),line)
        two=pdf.new_page()
        two.insert_text((36,50),"正文表目录：",fontname="china-s")
        two.insert_text((36,100),"缩略语",fontname="china-s")
        two.insert_text((36,150),"PAGE_TWO_ONLY")
        return pdf.tobytes()


def test_pdf_context_same_page_continuous_lines(tmp_path,local):
    st,ids=synthetic(tmp_path,pdf=True,manuscript=_pdf(),sheet=False)
    t=_task(st,ids)
    focus=_source("loc-pdf-line-1-2","118 participants")
    valid,invalid=_contexts(st,t,focus,_source("loc-pdf-line-1-4","Following text. 正文表目录："))
    assert valid["found"] and valid["kind"]=="pdf" and "A total of" in valid["before"]
    assert "included." in valid["after"] and not invalid["found"]
    assert "PAGE_TWO_ONLY" not in str(valid)
    assert Evidence(st,t).view(original=focus)["excerpt"]=="118 participants"


@pytest.mark.parametrize("text,quote,offset,ok",[
    ("样本量 118 人，对照 18 人。","18",5,False),
    ("样本量 118 人，对照 18 人。","18",13,True),
    ("样本量 118%，对照 118。","118",4,False),
    ("样本量 118.9，对照 118。","118",4,False),
    ("样本量 118 人。","118",12,False),
    ("样本量 118 人。","118",4,True),
    ("样本量 1180 人。","…样本量 118…",4,False),
    ("浓度 -1.5，另组1.5。","1.5",4,False),
    ("浓度 1.5，另组1.5。","1.5",3,True)])
def test_only_an_intact_value_at_the_selected_offset_is_accepted(tmp_path,local,text,quote,offset,ok):
    from server.store import Store
    d=Document()
    d.add_paragraph("正文表目录：")
    d.add_paragraph("缩略语")
    d.add_paragraph(text)
    blob=BytesIO()
    d.save(blob)
    st,ids=synthetic(tmp_path,manuscript=blob.getvalue(),legacy=True,sheet=False)
    ref=_source("loc-docx-para-3",quote,offset=offset)
    t=_task(st,ids)
    status,=_contexts(st,t,ref)
    assert status["found"]==ok
    if not ok:
        with pytest.raises(Unavailable):
            Evidence(st,t).initial(_item(ref))
        with pytest.raises(Unavailable):
            Evidence(st,t).view(original=ref)
    else:
        snapshot=Evidence(Store(st.root),t)
        assert snapshot.initial(_item(ref))["sources"][0]["offset"]==offset
        assert snapshot.view(original=ref)["found"]


def test_legacy_punctuation_reproduced_clipping_expands_tokens_but_never_changes_archive(tmp_path,local):
    from server.store import Store
    d=Document()
    d.add_paragraph("正文表目录：")
    d.add_paragraph("缩略语")
    # Starts and ends midway through two different identifiers.
    paragraph=("前段："+"文"*45+" CLX4312 "+"甲"*45+"，，"+ "乙"*63+" ATT4810870 "+"尾"*180)
    offset=paragraph.index("，，")
    snippet=paragraph[offset-50:offset+70]
    assert len(snippet)==120
    d.add_paragraph(paragraph)
    buf=BytesIO()
    d.save(buf)
    st,ids=synthetic(tmp_path,manuscript=buf.getvalue(),legacy=True,sheet=False)
    ref=_source("loc-docx-para-3","…"+snippet+"…",offset=offset)
    t=_task(st,ids)
    old=_files(st)
    view,=_contexts(st,t,ref)
    assert view["found"] and "CLX4312" in view["focus"] and "ATT4810870" in view["focus"]
    original=Evidence(st,t)
    quote,=original.initial(_item(ref))["sources"]
    assert quote["excerpt"]==view["focus"]
    reopened=Store(st.root)
    assert Evidence(reopened,_task(reopened,ids)).view(source=original.sources[1])["excerpt"]==quote["excerpt"]
    assert old==_files(st)
    for forged in [{**ref,"offset":offset+1},{**ref,"excerpt":"…"+snippet[:-1]+"…"},
                   {**ref,"excerpt":ref["excerpt"].replace("，，","。，")}]:
        failed,=_contexts(st,t,forged)
        assert not failed["found"] and not failed["focus"]
    assert not _contexts(st,dict(t,reviewMode="ai-only"),ref)[0]["found"]


def _book(name):
    book=Workbook()
    sh=book.active
    sh.title="访视"
    sh.append(["组别","人数","隐藏列","时间"])
    sh.append([name,"实收 108 人。","HIDDEN_CELL","第 8 周"])
    sh.column_dimensions['C'].hidden=True
    sh.append(["HIDDEN_ROW","200",None,None])
    sh.row_dimensions[3].hidden=True
    second=book.create_sheet("第二张表")
    second.append(["OTHER_SHEET","另有人数"])
    payload=BytesIO()
    book.save(payload)
    return payload.getvalue()


def test_multiple_workbooks_with_identical_sheet_addresses_and_mixed_roles(tmp_path,local,monkeypatch):
    st,ids=synthetic(tmp_path,sheet=_book("主动组"),attachment="01/汇总.xlsx")
    t=_task(st,ids)
    meta=t["materials"]
    other=_book("对照组")
    file={"path":"02/汇总.xlsx","size":len(other),"sha256":sha256(other).hexdigest()}
    folder=st.snapshots_dir("alpha")/meta["groupId"]
    (folder/_reference_name(file)).write_bytes(other)
    meta["files"].append(file)
    meta["fingerprint"]=_digest(meta["files"])
    t["includeHidden"]=True
    idx=load_locator_index(st,"alpha",t["documentVersion"])
    def add(index,cell,content):
        label=meta["files"][index]["path"]
        key="\0".join([t["documentVersion"],meta["fingerprint"],label,cell,content])
        uid="mat-"+sha256(key.encode()).hexdigest()[:32]
        idx.units.append(LocateUnit(uid,"material",content,t["documentVersion"],
                                    materialPath=label,materialPosition=cell))
        return _source(uid,content,unitId=uid,locator="material",materialPath=label,materialPosition=cell)
    left=add(1,"访视!B2","实收 108 人。")
    right=add(2,"访视!B2","实收 108 人。")
    hidden=add(1,"访视!C2","HIDDEN_CELL")
    save_locator_index(st,"alpha",idx)
    called=[]
    orig=chat_evidence.read_material
    def capture(*args,**kwargs):
        called.append(args[1])
        return orig(*args,**kwargs)
    monkeypatch.setattr(chat_evidence,"read_material",capture)
    views=_contexts(st,t,left,right,left,hidden,dict(left,materialPath=right["materialPath"]))
    assert len(called)==2 and "HIDDEN" not in str(views) and "OTHER_SHEET" not in str(views)
    assert all(p["found"] and "人数" in p["before"] for p in views[:3])
    assert all(not p["found"] for p in views[3:])
    assert views[0]==views[2] and "主动组" in views[0]["after"] and "主动组" not in views[1]["after"]
    assert "对照组" in views[1]["after"] and "对照组" not in views[0]["after"]
    ev=Evidence(st,t)
    for index in (1,2,1):
        _,row=ev._match(index,"访视!A2")
        assert row.text==("主动组" if index==1 else "对照组")
    (folder/_reference_name(file)).unlink()
    a,b=_contexts(st,t,left,right)
    assert a["found"] and not b["found"] and "对照组" not in str((a,b))
