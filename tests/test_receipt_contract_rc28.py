"""Release regression for per-target proof, independent work and local human dispositions."""
from copy import deepcopy
import json
from pathlib import Path
import sys

import pytest
sys.path[:0]=[str(Path(__file__).parent),str(Path(__file__).resolve().parents[1]/"papercheck")]

from test_full_review import MAIN, REF, answer, model, prepare, start, command
from material_cases import word,workbook
from server.ai.units import TextUnit
from server.ai.review_plan import Target
from server.ai.receipt_contract import assign_rechecks,prepare as normalize,validate_receipts
from server.review_scope import disposition
from server.review_diagnostics import parse_review,ReviewFormatError
from server.models import ApiError
from server.results import query_results
from server.store import Store,read_json
from server.exporter import _review_rows,_review_note


def fragments():
    a=TextUnit("loc-a",1,5,5,"paragraph","摘要纳入 118 人。")
    b=TextUnit("loc-b",2,8,8,"paragraph","结果纳入 108 人。")
    return {"U5":(a,a.text),"U16":(b,b.text)}


def receipt(ident="U5",**kw):
    return dict({"id":ident,"verdict":"issue","quotes":{"U5":"纳入 118 人"}},**kw)


def parse(rows,refs=("U5",),ident="U5",batch="check"):
    raw=dict(batch=batch,receipts=rows,findings=[])
    doc=parse_review(json.dumps(raw,ensure_ascii=False),full=True)
    normalize(doc)
    return validate_receipts(doc,"check",[Target(ident,"synthesis" if ident=="S1" else "main",refs)],fragments())


@pytest.mark.parametrize("sample,expected",[
    ([],"missing"),([receipt(),receipt()],"duplicate"),([receipt("U8")],"unexpected"),
    ([receipt(extra="outside schema")],"schema"),([receipt(verdict="yes")],"verdict"),
    ([receipt(quotes={"U16":"108 人"})],"extraSource"),
    ([receipt(quotes={"U5":"18 人"})],"number"),
    ([receipt(quotes={"U5":"与原文不符"})],"quote"),
    ([receipt(quotes={"U5":"。" })],"weak"),([receipt(quotes={"U5":""})],"empty"),
    ([dict(id="U5",verdict="issue",evidence=[{"id":"U5","quote":"纳入 118 人"}]*2)],"duplicateSource")])
def test_format_never_substitutes_for_target_proof(sample,expected):
    assert parse(sample)==({},{"U5":expected})


def test_synthesis_requires_each_independent_reference_and_no_duplicate_json_key():
    sample=receipt("S1",quotes={"U16":"纳入 108 人","U5":"纳入 118 人"})
    good,errors=parse([sample],("U5","U16"),"S1")
    assert not errors and [x["id"] for x in good["S1"]["evidence"]]==["U5","U16"]
    del sample["quotes"]["U5"]
    assert parse([sample],("U5","U16"),"S1")==({},{"S1":"source"})
    assert parse([receipt()],batch="other")==({},{"U5":"batch"})
    with pytest.raises(ReviewFormatError):
        parse_review('{"receipts":[{"id":"U5","quotes":{"U5":"原","U5":"伪"}}],"findings":[]}',full=True)


def test_prior_failed_attempts_never_hide_other_missing_parts(tmp_path,model):
    svc,t,_=prepare(tmp_path,{MAIN:word("分析集",["纳入矩阵报告。","摘要纳入 118 人。","正文纳入 108 人。"])})
    def faulty(body):
        doc=answer(body)
        for row in doc["receipts"]:
            if row["id"]=="U2":
                row["evidence"][0]["quote"]="不存在的逐字片段"
            if row["id"]=="S1":
                row["evidence"]=[]
        return doc
    model.respond=faulty
    before=start(svc,t)
    full=before["coverage"]["fullReview"]
    assert full["status"]=="partial"
    bad={r["id"]:r for r in full["items"] if r["status"]=="pending"}
    assert set(bad)=={"U2","S1"}
    assert "不匹配" in bad["U2"]["reason"] and "引证列表" in bad["S1"]["reason"]
    assert all(i["currentSent"]==3 and i["retries"]==2 for i in bad.values())
    assert "validationFeedback" in model.requests[1]
    original=deepcopy(svc.store.verify_task_ownership("pilot",t["taskId"]))
    model.requests.clear();model.respond=answer
    repaired=start(svc,disposition(svc,command(before,"repair")))
    f=repaired["coverage"]["fullReview"]
    assert {row["id"] for b in model.requests for row in b["targets"]}=={"U2","S1"}
    assert f["reusedConfirmed"]==len(full["items"])-2
    assert f["status"]=="complete"
    assert all(row["retries"]==0 and row["priorAttempts"]==3 for row in f["items"] if row["id"] in bad)
    assert original==svc.store.verify_task_ownership("pilot",t["taskId"])


def test_unsent_due_to_auth_is_not_json_failure(tmp_path,model):
    from server.adapters import ModelRequestError
    svc,t,_=prepare(tmp_path,{MAIN:word("结果",["摘要纳入 118 人。"])})
    def denied(_):
        raise ModelRequestError("模型服务返回 HTTP 401。")
    model.respond=denied
    report=start(svc,t)["coverage"]["fullReview"]
    assert len(model.requests)==1
    s=next(i for i in report["items"] if i["group"]=="synthesis")
    assert s["status"]=="pending" and s["currentSent"]==0 and s["attempts"]==0 and "尚未发送" in s["reason"]
    assert "401" not in s["reason"] and "JSON" not in s["reason"]


def test_overlapping_recheck_references_do_not_share_a_verdict():
    a=Target("C1_1","recheck",("U2","U3"))
    b=Target("C2_2","recheck",("U2","U3","M1R2"))
    rows=[{"index":1,"refs":list(b.refs),"status":"manual"},
          {"index":2,"refs":list(a.refs),"status":"accepted"}]
    assign_rechecks(rows,[{},{}],[a,b],{a.key,b.key})
    assert [r["reviewTarget"] for r in rows]==[b.key,a.key]
    extra=dict(index=1,refs=["M1R2"])
    assign_rechecks([extra],[{"targetId":a.key}],[a,b],{a.key,b.key})
    assert "reviewTarget" not in extra


def test_all_windows_count_once_and_partial_window_stays_pending(tmp_path,model):
    text=[f"访视{i}的总体分析集包含 {50+i} 人。" for i in range(34)]
    svc,t,_=prepare(tmp_path,{MAIN:word("汇总范围",text)})
    def drop(body):
        reply=answer(body)
        for row in reply["receipts"]:
            if row["id"].endswith("10002") and row["id"].startswith("S1P"):
                row["evidence"].pop()
        return reply
    model.respond=drop
    before=start(svc,t)
    full=before["coverage"]["fullReview"]
    item=next(i for i in full["items"] if i["id"]=="S1")
    assert item["status"]=="pending" and item["parts"]>=3
    assert item["confirmedParts"]==item["parts"]-1 and full["groups"]["synthesis"]["confirmed"]==0
    assert item["retries"]==2 and all(len(j["refs"])<=12 for req in model.requests for j in req["targets"] if j["kind"]=="synthesis")
    model.requests.clear();model.respond=answer
    new=start(svc,disposition(svc,command(before,"repair")))
    asked=[t["id"] for body in model.requests for t in body["targets"]]
    assert asked==["S1P10002"]
    assert new["coverage"]["fullReview"]["groups"]["synthesis"]["confirmed"]==1


def test_expert_mark_is_local_reversible_and_never_credits_ai(tmp_path,model):
    svc,t,_=prepare(tmp_path,{MAIN:word("观察",["患者情况已登记。"]),REF:workbook([["另一个指标"],["未关联的来源"]])})
    def unresolved(body):
        reply = answer(body)
        for row in reply["receipts"]:
            if row["id"] == "R1_2":
                row.update(verdict="uncertain", reason="材料与主稿是否相关，需专家核实。")
        return reply
    model.respond = unresolved
    current=start(svc,t)
    full=current["coverage"]["fullReview"]
    manual=next(q for q in full["items"] if q["group"]=="relation" and q["status"]=="manual")
    calls=len(model.requests)
    ai=deepcopy(full["groups"])
    result_file=svc.store.results_dir("pilot")/(current["resultId"]+".json")
    original=result_file.read_bytes()
    assert manual["attempts"] == 1 and "专家核实" in manual["reason"]
    body={**command(current,"confirm",[manual["id"]]),"mainId":"","manualRevision":"","decision":"reviewed"}
    for update in ({"ids":["U2"]},{"ids":[]},{"projectId":"other"},{"mainId":"Z99"},{"decision":"different"},
                   {"manualRevision":"stale"},{"resultId":"wrong"}):
        with pytest.raises(ApiError):
            disposition(svc,{**body,**update})
    marked=disposition(svc,body)
    saved=next(i["manualReview"] for i in marked["items"] if i["id"]==manual["id"])
    with pytest.raises(ApiError):
        disposition(svc,body)
    assert marked["status"]=="partial" and marked["groups"]==ai
    assert "人工已核对" in _review_note(marked)
    assert any("人工已核对" in str(row) for row in _review_rows(marked))
    reread=query_results(Store(svc.store.root),"pilot",t["taskId"],current["resultId"],"strict")
    assert next(i for i in reread["header"]["checkedScope"]["fullReview"]["items"] if i["id"]==manual["id"])["manualReview"]==saved
    reverse=disposition(svc,{**body,"action":"undo","manualRevision":saved["revision"]})
    assert reverse==full and result_file.read_bytes()==original and len(model.requests)==calls
