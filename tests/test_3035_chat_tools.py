"""In-memory model tool calls over the original, isolated selected snapshots."""
from io import BytesIO
from pathlib import Path
import json
import sys
import time
from threading import RLock, Event

from openpyxl import Workbook
import pytest

sys.path[:0]=[str(Path(__file__).parent),str(Path(__file__).parents[1]/"papercheck")]
from server.chat_evidence import Evidence
from server.review_chat import ChatService
from server.store import Store
from server import adapters
from test_3033_chat import history, synthetic, ask, complete, local
from material_cases import word


def book():
    stream=BytesIO()
    wb=Workbook()
    tab=wb.active
    tab.title="工作表一"
    tab.append(["组别","人数","禁止读取"])
    tab.append(["已完成",7,"PRIVATE_COL"])
    tab.append(["可评价",8,"PRIVATE_COL"])
    tab.append(["PRIVATE_ROW",345,"PRIVATE_COL"])
    tab.append(["待查",7,"PRIVATE_COL"])
    tab.row_dimensions[4].hidden=True
    tab.column_dimensions['C'].hidden=True
    wb.create_sheet("第二表")["A1"]="另一个工作表 7"
    wb.create_sheet("未授权")["A1"]="PRIVATE_SHEET"
    wb["未授权"].sheet_state="hidden"
    wb.save(stream)
    return stream.getvalue()


def tools(tmp_path, *, extra=None, sheet=None, project="alpha"):
    doc=word("标题",["正文表目录：","缩略语",*(extra or [])])
    store,ids=synthetic(tmp_path,project,sheet=sheet or book(),manuscript=doc)
    t=store.verify_task_ownership(project,ids["taskId"])
    return Evidence(store,t)


def prompt(data):
    return "@tool "+json.dumps(data,ensure_ascii=False)


def operand(citation,value,**extra):
    return {"citationId":citation,"value":value,"quote":value,**extra}


def test_exact_current_turn_sources_and_persistence_after_retry(tmp_path,local):
    store,ids=synthetic(tmp_path,sheet=book())
    with store.edit_tasks("alpha") as tasks:
        tasks[0]["coverage"]["clinicalSkills"]=["ppk"]
    chat=ChatService(store,RLock())
    before=store.results_dir("alpha")/(ids["resultId"]+".json")
    original=before.read_bytes()
    local.replies.extend([
        prompt({"op":"read","file":1,"position":"工作表一!B2"}),
        prompt({"op":"read","file":1,"sheet":"工作表一","position":"B3"}),
        prompt({"op":"calculate","operation":"percent","digits":2,"operands":[operand(2,"7"),operand(3,"8")]}),
        "本次复算完成。",  # Missing AI-generated citations must not erase verified inputs.
    ])
    sent=ask(chat,ids,"turn1","请核算本次比例。")
    turn=complete(chat,sent)
    assert turn["status"]=="completed" and turn["calls"]==4
    assert turn["answer"]=="本次复算完成。"
    assert [p["citationId"] for p in turn["citations"]]==[2,3]
    calc,=turn["calculations"]
    assert calc["formula"]=="7 ÷ 8 × 100" and calc["unit"]=="%"
    assert calc["value"]=="87.50" and calc["rawValue"]=="87.5"
    assert calc["rounding"] and calc["digits"]==2
    assert [r["position"] for r in calc["operands"]]==["工作表一!B2","工作表一!B3"]
    assert "PRIVATE" not in str(local.calls)
    packet=json.loads(local.calls[-1]["messages"][1]["content"])
    assert packet["tools"][-1]["result"]==calc
    assert "ppk" in local.calls[0]["messages"][0]["content"].lower()
    assert "digest" not in str(turn)
    later=ChatService(Store(store.root),RLock())
    assert history(later,ids)["turns"]==[turn]
    assert complete(later,sent)==turn and len(local.calls)==4
    for cid,n in [(2,"7"),(3,"8")]:
        part=later.handle("source",{**ids,"requestId":"turn1","citationId":cid})["source"]
        assert part["found"] and part["excerpt"]==n and part["position"]==f"工作表一!B{cid}"
    # Prior-turn ids have no authority in the new turn.
    local.replies.extend([prompt({"op":"calculate","operation":"percent",
        "operands":[operand(2,"7"),operand(3,"8")]}),"请重新回看原文。"])
    second=complete(later,ask(later,ids,"turn2","再试算。"))
    assert second["status"]=="completed" and not second.get("calculations")
    assert not second["citations"] and "回查受限" in second["actions"][-1]["text"]
    assert before.read_bytes()==original


def test_stop_during_followup_retains_only_completed_computations(tmp_path,local):
    store,ids=synthetic(tmp_path,sheet=book())
    chat=ChatService(store,RLock())
    partial=Event()
    def blocked(delta,stopped):
        delta("已收到进度")
        partial.set()
        for _ in range(200):
            if stopped():
                raise adapters.ModelRequestError("已停止生成。")
            time.sleep(.01)
        raise AssertionError("stop missing")
    local.replies.extend([prompt({"op":"read","file":1,"position":"工作表一!B2"}),
                          prompt({"op":"calculate","operation":"sum","operands":[operand(2,"7")]}),blocked])
    sent=ask(chat,ids,"first")
    chat.handle("send",sent)
    assert partial.wait(3)
    end=chat.handle("stop",{**ids,"requestId":"first"})["turn"]
    assert end["status"]=="stopped" and end["calculations"][0]["result"]=="7"
    assert end["citations"][0]["position"]=="工作表一!B2"
    local.replies.append("只使用新一轮已展示的原文。")
    again=complete(chat,ask(chat,ids,"again",retry="first"))
    assert again["calls"]==1 and not again.get("calculations") and not again["citations"]
    assert history(ChatService(Store(store.root),RLock()),ids)["turns"]==[end,again]


def test_repeated_terms_across_long_text_and_exact_paging(tmp_path,local):
    text="术语X=6，"+"背景"*700+"，术语X=7。"
    ev=tools(tmp_path,extra=[text,"术语X=8。"])
    hits=[]
    for page in range(3):
        response,_=ev.tool({"op":"search","query":"术语X","limit":1,"offset":page,"file":0})
        assert response["total"]==3
        source,=response["sources"]
        match,=response["matches"]
        assert match["citationId"]==source["citationId"]
        pos=match["offset"]
        hits.append(source["excerpt"][pos:pos+5])
        assert response.get("nextOffset")== (page+1 if page<2 else None)
    assert hits==["术语X=6","术语X=7","术语X=8"]


def test_chapter_selection_and_same_tab_neighbours(tmp_path,local):
    ev=tools(tmp_path)
    result,_=ev.tool({"op":"read","file":0,"section":1})
    assert result["sources"] and all(p["section"]==1 for p in result["sources"])
    data,_=ev.tool({"op":"search","file":1,"query":"7","sheet":"工作表一"})
    assert data["total"]==2 and "另一个工作表" not in str(data)
    last=data["sources"][-1]["citationId"]
    near,_=ev.tool({"op":"near","citationId":last})
    assert near["sources"] and all(r["position"].startswith("工作表一!") for r in near["sources"])
    for command in ({"op":"near","citationId":last,"file":0},
                    {"op":"near","citationId":last,"sheet":"第二表"},
                    {"op":"read","file":1,"position":"工作表一!B4"},
                    {"op":"read","file":1,"position":"工作表一!C2"},
                    {"op":"read","file":1,"position":"未授权!A1"}):
        assert "gap" in ev.tool(command)[0]
    assert "PRIVATE" not in str([ev.sources,data,near])


@pytest.mark.parametrize("sheet,cell,expected",[
    ("工作表一","B5",["工作表一!A1:B1","工作表一!A2:B2","工作表一!A3:B3","工作表一!A5:B5"]),
    ("第二表","A1",["第二表!A1"]),
])
def test_reopened_chat_cell_keeps_context_in_original_sheet(tmp_path,local,sheet,cell,expected):
    ev=tools(tmp_path)
    response,_=ev.tool({"op":"read","file":1,"sheet":sheet,"position":cell})
    citation,=response["sources"]
    record=Evidence(ev.store,ev.task).view(source=ev.sources[citation["citationId"]])
    assert record["found"] and record["position"]==sheet+"!"+cell
    assert [r["position"] for r in record["context"]]==expected
    assert [c["position"] for r in record["context"] for c in r["cells"] if c["focused"]]==[record["position"]]
    assert "PRIVATE" not in str(record)


@pytest.mark.parametrize("pdf,uid,quote,omitted",[
    (True,"loc-pdf-line-1-4","Following text.",["正文表目录：","PAGE_TWO_ONLY"]),
    (False,"loc-docx-para-5","缩略语",["计算结果","第二章第一段"]),
    (False,"loc-docx-para-7","第二章第一段。",["缩略语","组别","人数"]),
    (False,"loc-docx-cell-1-0-0","组别",["缩略语","第二章第一段"]),
])
def test_original_reference_view_uses_physical_context_area(tmp_path,local,pdf,uid,quote,omitted):
    from test_context_anchor34 import _word,_pdf
    store,ids=synthetic(tmp_path,pdf=pdf,manuscript=_pdf() if pdf else _word(),sheet=False)
    ev=Evidence(store,store.verify_task_ownership(ids["projectId"],ids["taskId"]))
    record=ev.view(original={"locationId":uid,"excerpt":quote})
    assert record["found"] and record["excerpt"]==quote
    assert sum(row["focused"] for row in record["context"])==1
    assert all(x not in str(record["context"]) for x in omitted)


def test_appendix_heading_aliases_share_one_physical_paragraph(tmp_path,local):
    from docx import Document
    doc=Document()
    doc.add_heading("摘要",level=1)
    doc.add_paragraph("正文表目录：")
    doc.add_heading("附录",level=1)
    doc.add_paragraph("缩略语")
    doc.add_paragraph("缩略语")
    out=BytesIO()
    doc.save(out)
    store,ids=synthetic(tmp_path,manuscript=out.getvalue(),sheet=False)
    ev=Evidence(store,store.verify_task_ownership(ids["projectId"],ids["taskId"]))
    aliases=[row for row in ev.rows[0] if row.text=="附录"]
    assert len(aliases)==2
    for row in aliases:
        view=ev.view(original={"locationId":row.location,"excerpt":"附录"})
        assert view["locationId"]==row.location
        assert [r["position"] for r in view["context"] if r["focused"]]==[row.position]
        assert [r["excerpt"] for r in view["context"]]==["附录","缩略语","缩略语"]
    body=ev.view(original={"locationId":"loc-docx-para-4","excerpt":"缩略语"})
    assert [r["excerpt"] for r in body["context"]]==["附录","缩略语","缩略语"]
    assert ev.tool({"op":"search","query":"附录"})[0]["total"]==1
    assert ev.tool({"op":"search","query":"缩略语"})[0]["total"]==2


def test_single_populated_cell_and_synthetic_labels_are_distinct(tmp_path,local):
    b=Workbook()
    tab=b.active;tab.title="工作表"
    tab["A1"]="第 41 项"
    tab["A2"]="128"
    file=BytesIO();b.save(file)
    ev=tools(tmp_path,sheet=file.getvalue())
    lines,_=ev.tool({"op":"read","file":1,"sheet":"工作表"})
    tagged=lines["sources"][-1]
    assert "128" in tagged["excerpt"]
    result,_=ev.tool({"op":"calculate","operation":"sum","operands":[operand(tagged["citationId"],"41")]})
    assert "gap" in result
    raw,_=ev.tool({"op":"read","file":1,"position":"工作表!A2"})
    val,=raw["sources"]
    assert val["excerpt"]=="128" and val["position"]=="工作表!A2"
    record=ev.view(source=ev.sources[val["citationId"]])
    assert record["found"] and record["excerpt"]=="128"


def test_arithmetic_must_reference_the_displayed_substring_and_single_value(tmp_path,local):
    ev=tools(tmp_path,extra=["共有 118 人，另一组 18 人。","两个观测为 7 和 7。"])
    body,_=ev.tool({"op":"search","query":"共有"})
    src,=body["sources"]
    cid=src["citationId"]
    def calc(operand):
        return ev.tool({"op":"calculate","operation":"sum","operands":[operand]})[0]
    assert "gap" in calc(operand(cid,"18"))
    assert "gap" in calc(operand(cid,"18",occurrence=1))
    assert "gap" in calc(operand(cid,"18",occurrence=1,offset=src["excerpt"].rfind("18")))
    assert calc(operand(cid,"18",occurrence=2))["result"]=="18"
    vals,_=ev.tool({"op":"search","query":"两个观测"})
    other,=vals["sources"]
    # Plain legacy numbers are permitted only for exact, unambiguous visible inputs.
    assert "gap" in ev.tool({"op":"calculate","operation":"mean","numbers":[7]})[0]
    assert "gap" in ev.tool({"op":"calculate","operation":"sum","numbers":[99999]})[0]
    assert "gap" in calc(operand(other["citationId"],"8"))
    visible=calc(operand(other["citationId"],"7",occurrence=2))
    assert visible["result"]=="7"
    assert visible["operands"][0]["offset"]==other["excerpt"].rfind("7")


@pytest.mark.parametrize("invalid",[
    {"op":"read","file":False},{"op":"read","file":1,"position":"../secret"},
    {"op":"read","file":0,"limit":0},{"op":"search","query":""},
    {"op":"search","query":"http://example.invalid/path","offset":0},
    {"op":"near","citationId":8},{"op":"calculate","operation":"sum","formula":"1+2"},
    {"op":"calculate","operation":"sum","numbers":[8],"digits":None},
    {"op":"clinical","skills":["unknown"]},{"op":"clinical","skills":[{}]},
])
def test_invalid_command_is_not_echoed_as_an_authorized_tool_response(tmp_path,local,invalid):
    store,ids=synthetic(tmp_path)
    chat=ChatService(store,RLock())
    local.replies.extend([prompt(invalid),"请检查原始位置。"])
    end=complete(chat,ask(chat,ids,"test-command"))
    assert end["status"]=="completed" and "回查受限" in end["actions"][-1]["text"]
    packet=json.loads(local.calls[-1]["messages"][1]["content"])
    action,=packet["tools"]
    assert "gap" in action["result"] and action["request"]=={}
    assert not end["citations"] and not end.get("calculations")


def test_clinical_instructions_are_scoped_to_the_requested_cards(tmp_path,local):
    ev=tools(tmp_path)
    result,note=ev.tool({"op":"clinical","skills":["pbpk"]})
    assert len(result["cards"])==1 and result["cards"][0]["id"]=="pbpk"
    assert "1 份" in note and "fileName" not in str(result)


@pytest.mark.parametrize("skills,method", [([],None), (["ppk"],"ppk"), (["pbpk"],"pbpk"), (["er"],"er")])
def test_prior_skill_selection_is_distinct_from_card_access(tmp_path,local,skills,method):
    from server.ai.clinical_review import prompt_for
    store,ids=synthetic(tmp_path)
    with store.edit_tasks("alpha") as rows:
        rows[0]["coverage"]["clinicalSkills"]=skills
    chat=ChatService(store,RLock())
    local.replies.extend([prompt({"op":"clinical","skills":["ppk"]}),"请对照方法说明。"])
    run=complete(chat,ask(chat,ids,"cards"))
    assert run["status"]=="completed" and run["calls"]==2 and not run["citations"]
    first=local.calls[0]["messages"]
    assert prompt_for("chat",budget=1500,selected=skills) in first[0]["content"]
    record=json.loads(first[1]["content"])
    assert record.get("applicableSkills",[])==skills
    if not skills:
        assert "skillScope" not in record
    else:
        assert record["skillScope"]=="本轮报告"
    result=json.loads(local.calls[1]["messages"][1]["content"])["tools"][-1]["result"]
    assert result["usedInReview"]==(["ppk"] if method=="ppk" else [])
    assert result["supplementarySkills"]==([] if method=="ppk" else ["ppk"])
    assert store.verify_task_ownership("alpha",ids["taskId"])["coverage"]["clinicalSkills"]==skills
