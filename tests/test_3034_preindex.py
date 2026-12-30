"""Assertions are made from the transport itself, BEFORE returning any reply."""
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace

import pymupdf
import pytest
from openpyxl import Workbook, load_workbook
from docx import Document
sys.path[:0]=[str(Path(__file__).parents[1]/"papercheck"),str(Path(__file__).parent)]
from server import adapters
from server.ai.review_plan import _main_marker
from server.store import read_json
from server.results import query_results
from server.locator import load_locator_index
from server.review_scope import scope
from server.exporter import _build_xlsx, _build_docx
from test_full_review import model, MAIN, REF, prepare, answer, start
from test_material_review import intake
from material_cases import word

def _sheet():
    book=Workbook()
    s=book.active
    s.title="研究 A"
    s.append(["人群","样本数","其他可见字段","隐藏"])
    s.append(["合成甲",108,"备注","CELL_PROTECTED"])
    s.append(["UNSENT_HIDDEN",308,"补充","隐藏"])
    s.row_dimensions[3].hidden=True
    s.column_dimensions['D'].hidden=True
    out=BytesIO()
    book.save(out)
    book.close()
    return out.getvalue()

def _assert_bound_before_send(service,task,data):
    version,tid=task["documentVersion"],task["taskId"]
    index=load_locator_index(service.store,"pilot",version)
    path=service.store.cache_dir("pilot")/version/"full-receipts.json"
    record=read_json(path)
    assert record["owner"]==tid==index.taskId and index.documentVersion==version
    assert index.snapshotSha256==task["sourceSha256"]
    state=record["state"]
    attempt=state["history"][-1]
    assert not attempt["returned"]
    assert attempt["sourceParts"]==[u["id"] for u in data["units"]]
    assert attempt["contextParts"]==[u["id"] for u in data["context"]]
    for u in [*data["units"],*data["context"]]:
        part=u["id"]
        key=part.partition("P")[0]
        assert u["position"] and "loc-" not in u["position"]
        assert index.get_unit(state["anchors"][key+":0"]) is not None
        for col in u.get("columns",[]):
            ref=state["anchors"][f"{key}:{col}"]
            loc=index.get_unit(ref)
            assert loc is not None and loc.documentVersion==version
        if key!=part and not u.get("excerpt"):
            loc=index.get_unit(state["anchors"][key+":0"])
            a,b=state["partRanges"][part]
            assert a==u["offset"] and b-a==len(u["text"])
            assert f"第 {a+1}–{b} 字符" in u["position"]
            if not u.get("columns") and not key.startswith("M"):
                assert loc.excerpt[a:b]==u['text']
    return state

@pytest.mark.parametrize("fail",[False,True])
def test_local_paragraph_and_cell_addresses_already_exist_on_entry(tmp_path,model,fail):
    service, task, _ = prepare(tmp_path,{MAIN:word("合成方法",["这一段出现了 118 人。","同名文本。","同名文本。"],
            [["人群","样本数"],["合成甲","118"]]),REF:_sheet()})
    snapshots=Path(task["snapshotPath"])
    before=sha256(snapshots.read_bytes()).hexdigest()
    observed=[]
    def receive(data):
        state=_assert_bound_before_send(service,task,data)
        assert "UNSENT_HIDDEN" not in str(data) and "CELL_PROTECTED" not in str(data)
        assert "/Users/" not in str(data) and "/private/" not in str(data)
        if not observed:
            assert not state["replies"]
            # Even the first text call can recover the cells of the later worksheet.
            assert "M1R2:2" in state["anchors"]
        observed.extend(data["units"])
        if fail:
            raise adapters.ModelRequestError("模型鉴权失败（HTTP 401）。")
        return answer(data)
    model.respond=receive
    result=start(service,task)
    assert sha256(snapshots.read_bytes()).hexdigest()==before
    assert len(observed)>0
    assert any("第 2 段" in r["position"] and r["text"]=="这一段出现了 118 人。" for r in observed)
    assert len({r["position"]for r in observed if r["text"]=="同名文本。"})==2
    body=next(r for r in observed if r["text"]=="合成甲  118")
    assert body["cellAddresses"]=={"1":"R2C1","2":"R2C2"}
    if fail:
        assert result["status"]=="failed" and not result.get("resultId")
        return
    assert result["status"]=="completed"
    sheet=next(r for r in observed if r["id"]=="M1R2")
    assert sheet["file"]=="M1" and sheet["position"]=="研究 A!A2:C2"
    assert sheet["cellAddresses"]=={"1":"A2","2":"B2","3":"C2"}


def test_long_passage_split_before_first_model_answer(tmp_path,model,monkeypatch):
    monkeypatch.setenv("PAPERCHECK_CONTEXT_TOKENS","15000")
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS","2000")
    para=("药代段落使用原稿位置定位，检查长文片段。"*277)
    service,task,_=prepare(tmp_path,{MAIN:word("方法",[para])})
    pieces=[]
    def on_send(body):
        _assert_bound_before_send(service,task,body)
        if body["targets"][0]["kind"]=="main":
            pieces.extend((r["offset"],r["text"]) for r in body["units"] if "offset" in r)
        return answer(body)
    model.respond=on_send
    result=start(service,task)
    assert len(pieces)>1 and "".join(val for _,val in sorted(pieces))==para
    assert result["status"]=="completed"

def test_native_pdf_page_line_before_response(tmp_path,model):
    with pymupdf.open() as pdf:
        for number in [1,2]:
            page=pdf.new_page()
            page.insert_text((80,201),f"Study number {number} had a reproducible observation.")
            page.insert_text((80,263),"The second paragraph is another row of page text.")
        raw=pdf.tobytes()
    service,(task,)=intake(tmp_path,{"study.pdf":raw},[{"main":"study.pdf","modelCallLimit":"all"}])
    meta={"projectId":"pilot","taskId":task["taskId"],"includeHidden":False}
    grant=scope(service,meta)
    scope(service,dict(meta,fingerprint=grant["fingerprint"]),authorize=True)
    rows=[]
    def on_send(body):
        _assert_bound_before_send(service,task,body)
        rows.extend(body["units"])
        return answer(body)
    model.respond=on_send
    result=start(service,task)
    assert result["status"]=="completed"
    assert {r["page"] for r in rows}=={1,2}
    for r in rows:
        assert re.fullmatch(f"第 {r['page']} 页第 [0-9–]+ 行", r["position"])

def test_scan_with_uncertain_text_has_page_and_no_invented_line():
    loc=SimpleNamespace(lineNumberReliable=False,source="ocr",lineNo=99,zone="body")
    index=SimpleNamespace(get_unit=lambda _:loc,format="pdf")
    pipe=SimpleNamespace(query=SimpleNamespace(index=index))
    u=SimpleNamespace(unit_id="loc-pdf-line-2-99",page=2,line_start=99,line_end=100,table_key=None)
    assert _main_marker(pipe,u,"第 2 页")=="第 2 页"

def test_contexts_only_for_filtered_issues_and_immutable_exports(tmp_path,model):
    near="=SUM(29,41)"
    end="该数为阶段值。"
    service,task,_=prepare(tmp_path,{MAIN:word("结论",[near,"本次有 108 人。",end])})
    def deliver(packet):
        data=answer(packet)
        if packet["targets"][0]["kind"]=="main":
            for r in data['receipts']:
                if r["id"]=="U3":
                    r["verdict"]="issue"
                    data["findings"]=[dict(targetId="U3",category="人数",severity="Warning",
                        minTier="strict",source={"id":"U3","quote":"本次有 108 人。"},related=[],reason="核对样本量。")]
        return data
    model.respond=deliver
    done=start(service,task)
    assert done['status']=='completed'
    store=service.store
    args=(store,"pilot",task["taskId"],done["resultId"])
    original=store.results_dir("pilot")/(done["resultId"]+".json")
    old=original.read_bytes()
    calls=len(model.requests)
    assert "contexts" not in json.loads(old)
    normal=query_results(*args,"standard")
    assert not normal["contexts"] and not normal["findings"]
    assert "原文上下文" not in _build_xlsx(normal).sheetnames
    strict=query_results(*args,"strict")
    row,=strict["findings"]
    ctx,=strict["contexts"][row["id"]]
    assert ctx["found"] and ctx["before"].endswith(near) and ctx["after"]==end
    book=_build_xlsx(strict)
    out=BytesIO()
    book.save(out)
    sheet=load_workbook(out,data_only=False)["原文上下文"]
    assert sheet["D2"].value==ctx["before"] and sheet["D2"].data_type=="s"
    assert sheet["E2"].value==ctx["focus"] and sheet["F2"].value==end
    doc=_build_docx(strict)
    body="\n".join(p.text for p in doc.paragraphs)
    assert near in body and end in body and "原文上下文" in body
    assert old==original.read_bytes() and len(model.requests)==calls
