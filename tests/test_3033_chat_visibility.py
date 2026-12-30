"""Read-only legacy Word/PDF views and authorizable, visibly scoped rounds."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from threading import RLock
import sys

from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parent))
from test_3033_chat import (PROFILE, ApiError, ChatService, local, synthetic, history, ask, complete,
                            atomic_write_json, read_json)


def _docx(neighbor):
    doc=Document()
    doc.add_heading("合成可见正文",1)
    line=doc.add_paragraph("正文表目录：")
    target=doc.add_paragraph("仅回查段落") if neighbor else line
    target.add_run("PRIVATE_HIDE_3033").font.hidden=True
    doc.add_comment(line.runs[0],text="PRIVATE_COMMENT_3033",author="合成作者")
    edit=OxmlElement("w:ins")
    edit.set(qn("w:id"),"1")
    edit.set(qn("w:author"),"合成")
    edited=target.add_run("PRIVATE_CHANGE_3033")
    edit.append(edited._r)
    target._p.append(edit)
    for kind, text in (("begin",""),("instrText","PRIVATE_CODE_3033"),("separate",""),
                       ("t","PRIVATE_RESULT_3033"),("end","")):
        run=target.add_run()
        element=OxmlElement("w:"+("fldChar" if not text else kind))
        if text:
            element.text=text
        else:
            element.set(qn("w:fldCharType"),kind)
        run._r.append(element)
    doc.add_paragraph("缩略语")
    table=doc.add_table(rows=1,cols=2)
    table.cell(0,0).text="可见的列"
    table.cell(0,1).paragraphs[0].add_run("PRIVATE_CELL_3033").font.hidden=True
    out=BytesIO()
    doc.save(out)
    return out.getvalue()


def unchanged_files(store):
    return {p:sha256(p.read_bytes()).digest() for p in store.root.rglob("*")
            if p.is_file() and not p.name.startswith(".chat-")}


def assert_read_only(chat,ids,local):
    plan=history(chat,ids)["plan"]
    assert plan["readOnly"] and not plan["ready"] and not plan["confirm"]
    assert not plan.get("grant") and plan["maxCalls"]==0 and "另开" in plan["reason"]
    assert chat.handle("source",{**ids,"requestId":"","citationId":1})["source"]["excerpt"]
    forged=dict(**ids,requestId="forged",retryOf="",question="请再查一下。",grant="replayed",
                modelConfigId=PROFILE,confirmed=True)
    with pytest.raises(ApiError,match="另开"):
        chat.handle("send",forged)
    assert not history(chat,ids)["turns"] and not local.calls


@pytest.mark.parametrize("neighbor",[False,True])
@pytest.mark.parametrize("raw_index",[False,True])
def test_saved_word_scope_same_paragraph_neighbor_and_attachments(tmp_path, local, neighbor, raw_index):
    store,ids=synthetic(tmp_path,legacy=True,old_raw=raw_index,manuscript=_docx(neighbor),
                        sheet=_docx(True),attachment="已选佐证.docx")
    chat=ChatService(store,RLock())
    before=unchanged_files(store)
    if raw_index:
        assert_read_only(chat,ids,local)
    else:
        plan=history(chat,ids)["plan"]
        assert plan["ready"] and plan["confirm"] and not plan["includeHidden"]
        local.replies.extend(['@tool {"op":"near","citationId":1}',
                              '@tool {"op":"read","file":1}',"已核对可见内容 [1]。"])
        turn=complete(chat,ask(chat,ids,"allowed","再看相邻文字和佐证",confirm=True))
        assert turn["status"]=="completed" and turn["calls"]==3,turn
        assert "正文表目录" in str(local.calls[0]) and "仅回查段落" in str(local.calls[-1])
        assert "可见的列" in str(local.calls[-1]) and "PRIVATE_" not in str(local.calls)
    assert unchanged_files(store)==before


@pytest.mark.parametrize("name",["parse-index.json","locator-index.json"])
@pytest.mark.parametrize("mark",[None,False,"true",1])
def test_either_missing_word_marker_invalidates_an_earlier_grant(tmp_path,local,name,mark):
    store,ids=synthetic(tmp_path,legacy=True)
    chat=ChatService(store,RLock())
    earlier=ask(chat,ids,"stale",confirm=True)
    path=store.cache_dir("alpha")/ids["documentVersion"]/name
    index=read_json(path)
    if mark is None:
        index["coverage"].pop("visibleTextOnly")
    else:
        index["coverage"]["visibleTextOnly"]=mark
    atomic_write_json(path,index)
    with pytest.raises(ApiError,match="另开"):
        chat.handle("send",earlier)
    assert_read_only(chat,ids,local)


def test_old_scope_lost_after_first_packet_does_not_forward_tool_results(tmp_path,local):
    store,ids=synthetic(tmp_path,legacy=True)
    chat=ChatService(store,RLock())
    def changed(delta,stopped):
        path=store.cache_dir("alpha")/ids["documentVersion"]/"locator-index.json"
        data=read_json(path)
        data["coverage"].pop("visibleTextOnly")
        atomic_write_json(path,data)
        text='@tool {"op":"near","citationId":1}'
        delta(text)
        return {"content":text}
    local.replies.extend([changed,"应保持未发送"])
    outcome=complete(chat,ask(chat,ids,"changed",confirm=True))
    assert outcome["status"]=="failed" and outcome["calls"]==len(local.calls)==1
    assert history(chat,ids)["plan"]["readOnly"]


def _pdf(annotated):
    import pymupdf
    with pymupdf.open() as doc:
        first=doc.new_page(width=440,height=640)
        first.insert_text((48,60),"正文表目录：",fontname="china-s",fontsize=12)
        second=doc.new_page(width=440,height=640)
        second.insert_text((48,60),"缩略语",fontname="china-s",fontsize=12)
        if annotated:
            annotation=second.add_freetext_annot((48,100,410,170),"PRIVATE_ANNOT_3033",fontsize=18)
            annotation.update()
        return doc.tobytes()


@pytest.mark.parametrize("attachment",[False,True])
@pytest.mark.parametrize("annotated",[False,True])
def test_legacy_pdf_annotation_scope_checked_across_all_pages(tmp_path,local,attachment,annotated):
    raw=_pdf(annotated)
    store,ids=synthetic(tmp_path,legacy=True,pdf=not attachment,manuscript=None if attachment else raw,
                        sheet=raw if attachment else False,attachment="授权佐证.pdf")
    chat=ChatService(store,RLock())
    before=unchanged_files(store)
    if annotated:
        assert_read_only(chat,ids,local)
        assert "PDF" in history(chat,ids)["plan"]["reason"]
    else:
        assert history(chat,ids)["plan"]["ready"]
        command='@tool {"op":"read","file":1}' if attachment else '@tool {"op":"read","file":0,"page":2}'
        local.replies.extend([command,"已检查本轮可见正文。"])
        result=complete(chat,ask(chat,ids,"pdf-safe",confirm=True))
        assert result["status"]=="completed" and result["calls"]==2 and "缩略语" in str(local.calls[-1])
        assert "PRIVATE_ANNOT_3033" not in str(local.calls)
    assert unchanged_files(store)==before


def test_legacy_pdf_probe_failure_allows_local_evidence_only(tmp_path,local,monkeypatch):
    from server import pdf_visible
    store,ids=synthetic(tmp_path,legacy=True,pdf=True,sheet=False)
    chat=ChatService(store,RLock())
    def unavailable(path):
        raise ValueError("private parser message")
    monkeypatch.setattr(pdf_visible,"has_annotations",unavailable)
    assert_read_only(chat,ids,local)
    assert "private parser message" not in str(history(chat,ids))


def test_first_message_and_answer_jump_to_the_actual_end_of_a_long_paragraph(tmp_path,local,monkeypatch):
    from server import adapters
    from server.snapshot import SnapshotService
    from server.orchestrator import Orchestrator
    from server.store import Store
    from test_3033_chat import IDS
    from material_cases import word
    import chat_review_fixture as fixed
    import json
    store=Store(tmp_path/"data")
    service=SnapshotService(store)
    service.create_project("one")
    path=tmp_path/"长段落.docx"
    lead="长段文字作为多个合成句子。"*130
    target="UNIQUE_TAIL_TEXT_3033"
    path.write_bytes(word("报告",[lead+target+"。"]))
    draft,_=service.create_review("one","start",str(path),PROFILE)
    def scripted(gateway,identifier,payload):
        packet=fixed.read_packet(payload)
        if packet["targets"][0]["kind"]=="main":
            return fixed.scripted(packet,[fixed.issue("核实写法",target)])
        return fixed.reply(packet)
    with monkeypatch.context() as test:
        test.setattr(adapters.LocalModelGateway,"complete",scripted)
        task=Orchestrator(store).start_review("one",draft["taskId"])
    assert task["findings"][0]["source"]["offset"]==len(lead)>1200
    ids={**{k:task[k] for k in IDS[:-1]},"findingId":"01"}
    chat=ChatService(store,RLock())
    local.replies.append("已核对所选引文 [1]。")
    result=complete(chat,ask(chat,ids,"quote","请核实这句。"))
    assert result["status"]=="completed"
    source=json.loads(local.calls[0]["messages"][-1]["content"])["sources"][0]
    assert source["offset"]==len(lead) and source["excerpt"]==target
    for request in ("","quote"):
        detail=chat.handle("source",{**ids,"requestId":request,"citationId":1})["source"]
        assert detail["found"] and detail["excerpt"]==target


def _member(store,ids):
    from server.review_scope import bind_limited, comparison_grant
    with store.edit_tasks(ids["projectId"]) as records:
        task=next(t for t in records if t["taskId"]==ids["taskId"])
        task.update(comparisonMode="ai",comparisonId="cmp-demo",comparisonMembers=[{
            key:task[key] for key in ("taskId","documentVersion","sourceSha256")}])
        task["comparisonGrant"]=comparison_grant(task)
        bind_limited(task)
    return task


def test_24_calls_are_shared_with_comparison_and_no_reuse_after_other_issue(tmp_path,local):
    from server import comparison_budget, review_chat
    from types import SimpleNamespace
    store,ids=synthetic(tmp_path,used=20)
    task=_member(store,ids)
    group=SimpleNamespace(store=store,tasks=[task])
    before=store.tasks_path("alpha").read_bytes()
    chat=ChatService(store,RLock())
    stale=ask(chat,ids,"stale")
    with comparison_budget.reserve(group) as limits:
        assert limits[task["taskId"]]==4
        comparison_budget.record_send(store,task)
        comparison_budget.record_send(store,task)
        with pytest.raises(ApiError):
            chat.handle("send",ask(chat,ids,"race"))
    with pytest.raises(ApiError,match="用量"):
        chat.handle("send",stale)
    assert not local.calls and not history(chat,ids)["turns"]
    assert history(chat,ids)["plan"]["remaining"]==2
    local.replies.extend(["第一次 [1]。","第二次 [1]。"])
    assert complete(chat,ask(chat,ids,"once"))["calls"]==1
    other={**ids,"findingId":"02"}
    assert complete(chat,ask(chat,other,"twice"))["calls"]==1
    with comparison_budget.reserve(group) as limits:
        assert limits[task["taskId"]]==0
        assert review_chat.used_for_task(store,task)==2
    plan=history(chat,ids)["plan"]
    assert plan["reviewCalls"]==20 and plan["comparisonCalls"]==2 and plan["chatCalls"]==2
    assert plan["opinionCalls"]==1 and plan["remaining"]==plan["maxCalls"]==0
    assert complete(chat,ask(chat,ids,"exhausted"))["calls"]==0 and len(local.calls)==2
    assert store.tasks_path("alpha").read_bytes()==before


def test_catch_comparison_charge_between_plan_and_chat_lease(tmp_path,local,monkeypatch):
    from contextlib import contextmanager
    from server import comparison_budget, review_chat
    store,ids=synthetic(tmp_path,used=23)
    task=_member(store,ids)
    chat=ChatService(store,RLock())
    request=ask(chat,ids,"last")
    actual=review_chat.file_lock
    @contextmanager
    def competing(path):
        comparison_budget.record_send(store,task)
        with actual(path):
            yield
    monkeypatch.setattr(review_chat,"file_lock",competing)
    with pytest.raises(ApiError,match="用量"):
        chat.handle("send",request)
    assert history(chat,ids)["plan"]["remaining"]==0
    assert not local.calls and not chat.busy() and review_chat.used_for_task(store,task)==0
