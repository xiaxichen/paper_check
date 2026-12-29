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


def test_qa30_paused_report_resumes_without_reprocessing_completed_model_jobs(api,monkeypatch):
    body,jobs,cid,calls = batch(api,monkeypatch)
    real = Orchestrator._execute_unit
    interrupted = Event()
    def pause_after_response(self,p,t,u):
        output = real(self,p,t,u)
        if t["taskId"]==jobs[1]["taskId"] and u["unitId"]=="semantic" and not interrupted.is_set():
            self.request_interrupt(p,t["taskId"])
            interrupted.set()
        return output
    monkeypatch.setattr(Orchestrator,"_execute_unit",pause_after_response)
    api.start(jobs[0])
    wait_until(lambda: api.store.load_tasks("alpha")[1]["status"]=="interrupted")
    assert interrupted.is_set() and len(calls)==2
    assert [r["status"] for r in api.store.load_tasks("alpha")]==["completed","interrupted","queued"]
    assert group(api,cid)["status"]=="waiting" and group(api,cid)["limitations"]
    api.restart()
    key = {"projectId":"alpha","taskId":jobs[1]["taskId"],"modelConfigId":body["modelConfigId"]}
    api.send("/api/reviews/resume",key)
    api.reject("/api/reviews/resume",key)
    done = result(api,cid)
    assert len(calls)==3 and len(done["findings"])==1
    assert len(contents(api.results))==8
    before = contents(api.results)
    old = {"taskId":jobs[0]["taskId"], "documentVersion":jobs[0]["documentVersion"], "foreign":"STALE"}
    record = Orchestrator(api.store).submit_receipt("alpha",jobs[1]["taskId"],"AI02",old)
    assert record["receiptType"]=="expired" and "STALE" not in str(api.store.load_tasks("alpha"))
    assert group(api,cid)==done and contents(api.results)==before and len(calls)==3


@pytest.mark.parametrize("damage",[False,"bad","null","array"])
def test_qa33_restart_reuses_only_intact_segments_and_latest_result(api,monkeypatch,damage):
    body,jobs,cid,calls = batch(api,monkeypatch)
    saved = Event()
    allow = Event()
    emitted = []
    real = comparisons._save
    def save(path,key,value,**kw):
        real(path,key,value,**kw)
        if path.name.startswith("m"):
            emitted.append(path.name)
            if not saved.is_set():
                saved.set()
                assert allow.wait(10)
    monkeypatch.setattr(comparisons,"_save",save)
    monkeypatch.setattr(comparisons,"_SEGMENT",2)
    api.start(jobs[0])
    assert saved.wait(10)
    try:
        assert len(calls)==3
        view = group(api,cid)
        assert view["status"]=="running"
        api.send(route(cid)+"/pause",{"projectId":"alpha"})
    finally:
        allow.set()
    wait_until(lambda: group(api,cid)["status"]=="interrupted")
    assert len(emitted)==1
    directory = api.store.results_dir("alpha")/cid
    first = directory/emitted[0]
    if damage:
        first.write_bytes({"bad":b'{"bad":"receipt"}',"null":b"null","array":b"[]"}[damage])
        (directory/"state.json").write_bytes(b"{")
    fingerprint = first.read_bytes()
    api.restart()
    def resume():
        return api.send(route(cid)+"/resume",{"projectId":"alpha"})
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(resume) for _ in range(2)]
        assert all(f.result(timeout=10)["comparisonId"]==cid for f in futures)
    done = result(api,cid)
    assert done["reused"]==(0 if damage else 1) and done["segments"]==len(list(directory.glob("m*.json")))
    assert len(emitted)==done["segments"]+int(bool(damage)) and (first.read_bytes()!=fingerprint)==bool(damage)
    assert done["status"]=="completed" and len(done["findings"])==1
    assert len(contents(api.results))==8 and len(calls)==3
    assert len(done["findings"][0]["related"])==2
    stable = contents(api.results)
    assert resume()==done
    assert api.send(wire.SUBMIT,body)["tasks"][0]["comparisonId"]==cid
    api.restart()
    assert group(api,cid)==done and contents(api.results)==stable and len(calls)==3


def test_qa32_read_limits_never_report_zero_as_an_all_clear(api,monkeypatch):
    body,jobs,cid,calls = batch(api,monkeypatch)
    monkeypatch.setattr(comparisons,"_FACT_LIMIT",1)
    api.start(jobs[0])
    done = result(api,cid)
    assert done["status"]=="unverified" and done["limitations"] and not done["findings"]
    assert "上限" in str(done["limitations"])
    assert len(calls)==3
    for _ in range(2):
        api.send(route(cid)+"/resume",{"projectId":"alpha"})
    assert len(calls)==3 and group(api,cid)==done


def test_pinned_recheck_does_not_reopen_group(api,monkeypatch):
    body,jobs,cid,calls = batch(api,monkeypatch)
    api.start(jobs[0])
    done = result(api,cid)
    source = api.store.load_tasks("alpha")[0]
    request_body = {name:source[name] for name in ("projectId","taskId","resultId","documentVersion")}
    request_body.update(requestId="repeat",modelConfigId=body["modelConfigId"])
    again = api.send("/api/reviews/recheck",request_body,status=201)
    assert "comparisonId" not in again and again["materials"]["groupId"]==source["materials"]["groupId"]
    api.start(again)
    assert len(calls)==4 and group(api,cid)==done
    assert "comparisonId" not in api.store.load_tasks("alpha")[-1]


@pytest.mark.parametrize("active",[1,2])
def test_first_persisted_failure_continues_and_marks_unchecked_members(api,monkeypatch,active):
    body,jobs,cid,calls = batch(api,monkeypatch)
    real = Orchestrator.start_review
    def reject_first(self, p, task_id):
        if task_id in {j["taskId"] for j in jobs[:-active]}:
            row = self.store.verify_task_ownership(p,task_id)
            row.update(status="failed",failureReason="合成索引失败")
            self.store.replace_task(p,row)
            raise ApiError(ErrorCode.INVALID_REQUEST,"合成索引失败")
        return real(self,p,task_id)
    monkeypatch.setattr(Orchestrator,"start_review",reject_first)
    assert api.start(jobs[0])["status"]=="failed"
    output = result(api,cid)
    assert output["status"]==("partial" if active==2 else "unverified")
    assert not output["findings"] and output["limitations"] and len(calls)==active
    assert output["members"] and len(contents(api.results))==2*(1+active)


def test_qa32_semantic_model_limit_and_no_extra_calls(api,monkeypatch):
    api.bind()
    model,calls = fake_profile(api,monkeypatch)
    monkeypatch.setattr(semantic,"_MAX_BATCH_UNITS",1)
    text = ["研究编号 CL-101。","同一批最终入组人数为118例。",*[
        f"访视编号 {n} 日程说明见下文。" for n in range(30)]]
    view = api.upload({MAIN[0]:word("临床试验报告",text),MAIN[1]:report(108,"second")})
    body = request(view,MAIN[:2],MAIN[:2],model=model)
    tasks = api.send(wire.SUBMIT,body,status=201)["tasks"]
    cid = tasks[0]["comparisonId"]
    api.start(tasks[0])
    done = result(api,cid)
    assert done["status"]=="partial" and "上限" in str(done["limitations"])
    t,u = api.store.load_tasks("alpha")
    assert t["coverage"]["modelReview"]["calls"]==24
    used = len(calls)
    assert used==24 + u["coverage"]["modelReview"]["calls"]
    api.restart()
    assert group(api,cid)==done
    for tier in ("relaxed","standard","strict"):
        api.result(t,tier)
    assert len(calls)==used


def test_mixed_word_pdf_proofs_and_study_cells(api,monkeypatch):
    from material_cases import portable
    a,b = "临床报告.docx","试验报告.pdf"
    files = {a:word("临床试验报告",["研究编号 CL-101。"],[["研究编号","入组人数（例）"],["CL-101",118]]),
             b:portable(["CL-101", "CL-101 入组108例。"])}
    api.bind()
    body = request(api.upload(files),[a,b],[a,b])
    tasks = api.send(wire.SUBMIT,body,status=201)["tasks"]
    cid = tasks[0]["comparisonId"]
    api.start(tasks[0])
    done = result(api,cid)
    row, = done["findings"]
    assert "118" in row["reason"] and "108" in row["reason"]
    refs = [row["source"],*row["related"]]
    assert any(s.get("row")==1 and s.get("col")==1 for s in refs)
    assert any(s.get("pageNo")==1 and "108" in s["excerpt"] for s in refs)
    for n,source in enumerate(refs):
        item = api.send(route(cid)+"/evidence?projectId=alpha&resultId="+done["resultId"]+
                        "&findingId="+row["id"]+f"&index={n}")
        assert item["found"] and item["reportPath"]==source["reportPath"]
