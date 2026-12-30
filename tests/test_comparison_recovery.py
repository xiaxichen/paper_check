"""QA-30/32/33. Real task ownership, atomic segment checkpoints, no network."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
from threading import Event
from time import monotonic, sleep

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parent))
from test_archive_integration import api, contents, fake_profile, wire, word
from test_comparison_contract import MAIN, request, report, group, route
from server import comparisons
from server.ai import semantic
from server.orchestrator import Orchestrator
from server.models import ApiError, ErrorCode


def wait_until(check):
    end = monotonic()+15
    while monotonic()<end:
        val = check()
        if val:
            return val
        sleep(.02)
    pytest.fail("未在预期时间内进入下一阶段")


def batch(api,monkeypatch):
    api.bind()
    model,calls = fake_profile(api,monkeypatch)
    preview = api.upload({p:report(n,str(i)) for i,(p,n) in enumerate(zip(MAIN,(118,108,108)))})
    body = request(preview,MAIN,MAIN,model=model)
    jobs = api.send(wire.SUBMIT,body,status=201)["tasks"]
    return body, jobs, jobs[0]["comparisonId"], calls


def result(api,cid):
    def check():
        state = group(api,cid)
        return state if state["resultId"] and state["archive"]["status"]=="saved" else None
    return wait_until(check)


def test_pause_and_resume_only_remaining_documents(api,monkeypatch):
    body,jobs,cid,calls=batch(api,monkeypatch)
    real=Orchestrator._execute_model
    pause=Event()
    def once(self,t,p):
        item=real(self,t,p)
        if t["taskId"]==jobs[1]["taskId"] and not pause.is_set():
            self.request_interrupt("alpha",t["taskId"])
            pause.set()
        return item
    monkeypatch.setattr(Orchestrator,"_execute_model",once)
    api.start(jobs[0])
    wait_until(lambda: api.store.load_tasks("alpha")[1]["status"]=="interrupted")
    assert pause.is_set() and len(calls)==4
    assert [r["status"] for r in api.store.load_tasks("alpha")]==["completed","interrupted","queued"]
    assert group(api,cid)["status"]=="waiting"
    api.restart()
    key={"projectId":"alpha","taskId":jobs[1]["taskId"],"modelConfigId":body["modelConfigId"]}
    api.send("/api/reviews/resume",key)
    api.reject("/api/reviews/resume",key)
    done=result(api,cid)
    assert len(calls)==7 and done["modelCalls"]==1 and len(done["findings"])==1
    assert len(contents(api.results))==8


@pytest.mark.parametrize("damage",[None,b"not json",b"null",b"[]"])
def test_reuse_only_valid_authorized_segments_after_pause(api,monkeypatch,damage):
    body,jobs,cid,calls=batch(api,monkeypatch)
    saved,release=Event(),Event()
    real=comparisons._save
    emitted=[]
    def checkpoint(path,key,value,**kw):
        real(path,key,value,**kw)
        if path.name.startswith("compare-"):
            emitted.append(path)
            if len(emitted)==1:
                saved.set()
                assert release.wait(10)
    monkeypatch.setattr(comparisons,"_save",checkpoint)
    api.start(jobs[0])
    assert saved.wait(12)
    try:
        assert len(calls)==7 and group(api,cid)["status"]=="running"
        api.send(route(cid)+"/pause",{"projectId":"alpha"})
    finally:
        release.set()
    wait_until(lambda:group(api,cid)["status"]=="interrupted")
    if damage:
        emitted[0].write_bytes(damage)
    api.restart()
    api.send(route(cid)+"/resume",{"projectId":"alpha","modelConfigId":body["modelConfigId"]})
    done=result(api,cid)
    assert done["reused"]==int(not damage)
    assert len(calls)==7+int(bool(damage))
    assert done["modelCalls"]==1+int(bool(damage)) and len(done["findings"])==1
    published=contents(api.results)
    api.send(route(cid)+"/resume",{"projectId":"alpha"})
    assert group(api,cid)==done and contents(api.results)==published


def test_recheck_is_separate_and_never_reruns_the_group(api,monkeypatch):
    body,jobs,cid,calls=batch(api,monkeypatch)
    api.start(jobs[0])
    done=result(api,cid)
    source=api.store.load_tasks("alpha")[0]
    args={k:source[k] for k in ("projectId","taskId","resultId","documentVersion")}
    again=api.send("/api/reviews/recheck",dict(args,requestId="repeat",modelConfigId=body["modelConfigId"]),status=201)
    assert "comparisonId" not in again
    prior=len(calls)
    api.start(again)
    assert len(calls)==prior+2 and group(api,cid)==done
    assert "comparisonId" not in api.store.load_tasks("alpha")[-1]


@pytest.mark.parametrize("active",[1,2])
def test_missing_members_and_failure_never_imply_success(api,monkeypatch,active):
    body,jobs,cid,calls=batch(api,monkeypatch)
    run=Orchestrator.start_review
    def reject_first(self,p,t):
        if t in {j["taskId"] for j in jobs[:-active]}:
            row=self.store.verify_task_ownership(p,t)
            row.update(status="failed",failureReason="合成索引失败")
            self.store.replace_task(p,row)
            raise ApiError(ErrorCode.INVALID_REQUEST,"合成索引失败")
        return run(self,p,t)
    monkeypatch.setattr(Orchestrator,"start_review",reject_first)
    assert api.start(jobs[0])["status"]=="failed"
    done=result(api,cid)
    assert done["status"]==("partial" if active==2 else "unverified")
    assert not done["findings"] and done["limitations"]
    assert len(calls)==2*active+int(active==2)
    assert len(contents(api.results))==2*(1+active)


@pytest.mark.parametrize("invalid",["unknown","short","wrong","no-side","broken","extra"])
def test_missing_pair_evidence_keeps_group_unconfirmed(api,monkeypatch,invalid):
    from server import adapters
    from chat_review_fixture import read_packet
    from records_3033 import result as fixed
    import json
    body,jobs,cid,calls=batch(api,monkeypatch)
    def fake(self,config,envelope):
        packet=read_packet(envelope)
        response=fixed(packet)
        if packet.get("task")!="compare_reports":
            return response
        record=json.loads(response["content"])
        if invalid=="unknown":
            record["checked"][0]["id"]="foreign"
        if invalid=="short":
            record["checked"].pop()
        if invalid=="wrong":
            record["batch"]="wrong"
        if invalid=="no-side":
            record["items"][0]["evidence"]=[record["checked"][0]]*2
        if invalid=="broken":
            return {"content":"{"}
        if invalid=="extra":
            record["items"][0]["evidence"][0]["quote"]="虚构出处"
        return {"content":json.dumps(record)}
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",fake)
    api.start(jobs[0])
    done=result(api,cid)
    assert done["status"]=="unverified" and not done["findings"]
    assert done["confirmedSegments"]==0 and done["modelCalls"]==2 and done["limitations"]


def test_crosscheck_respects_remaining_budget(api,monkeypatch):
    body,jobs,cid,calls=batch(api,monkeypatch)
    real=comparisons.Comparisons.after_review
    with monkeypatch.context() as frozen:
        frozen.setattr(comparisons.Comparisons,"after_review",lambda *a:None)
        api.start(jobs[0])
        wait_until(lambda: all(t["status"]=="completed" for t in api.store.load_tasks("alpha")))
        wait_until(lambda: not api.http.handler.report_queue.reserved) if hasattr(api.http.handler,"report_queue") else None
    with api.store.edit_tasks("alpha") as rows:
        rows[0]["coverage"]["modelReview"]["calls"]=rows[0]["modelCallLimit"]
    previous=len(calls)
    api.send(route(cid)+"/resume",{"projectId":"alpha"})
    done=result(api,cid)
    assert done["status"]=="unverified" and "上限" in str(done["limitations"])
    assert not done["modelCalls"] and len(calls)==previous


def test_mixed_word_pdf_proofs_and_study_cells(api,monkeypatch):
    from material_cases import portable
    from server import adapters
    from chat_review_fixture import read_packet
    from records_3033 import result as fixed
    import json
    def fake(self,config,envelope):
        data=read_packet(envelope)
        if data.get("task")!="compare_reports":
            return fixed(data)
        refs=[]
        for side, n in (("L","118"),("R","108")):
            row=next(x for x in data[side] if n in x["text"])
            refs.append(dict(id=row["id"],quote=n))
        return {"content":json.dumps(dict(batch=data["batch"],outcome="checked",checked=refs,items=[
            dict(kind="findings",category="口径",evidence=refs,severity="Warning",minTier="strict",reason="请核对差异。")]))}
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",fake)
    a,b="临床报告.docx","试验报告.pdf"
    files={a:word("临床试验报告",["研究编号 CL-101。"],[["研究编号","入组人数（例）"],["CL-101",118]]),
           b:portable(["CL-101", "CL-101 入组108例。"])}
    api.bind()
    jobs=api.send(wire.SUBMIT,request(api.upload(files),[a,b],[a,b]),status=201)["tasks"]
    cid=jobs[0]["comparisonId"]
    api.start(jobs[0])
    done=result(api,cid)
    item,=done["findings"]
    assert item["severity"]=="Warning" and item["minTier"]=="strict"
    refs=[item["source"],*item["related"]]
    assert any(s.get("row")==1 and s.get("col")==1 for s in refs)
    assert any(s.get("pageNo")==1 and "108" in s["excerpt"] for s in refs)
    for i,source in enumerate(refs):
        proof=api.send(route(cid)+"/evidence?projectId=alpha&resultId="+done["resultId"]+
                        "&findingId="+item["id"]+f"&index={i}")
        assert proof["found"] and proof["reportPath"]==source["reportPath"]
