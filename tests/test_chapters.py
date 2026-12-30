"""R13/R19: chapter receipts, bounded repair and final single-document delivery."""
from collections import Counter
import json
from pathlib import Path
import sys
import threading

from docx import Document
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters
sys.path.insert(0,str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.ai.chapters import Assignment, ChapterReview, fingerprint
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def coordinator(tmp_path, name="run1"):
    task = {"projectId":"proj", "taskId":name, "documentVersion":"v1", "coverage":{}}
    events = []
    return ChapterReview(task, tmp_path, lambda kind, row: events.append((kind, dict(row)))), events


def jobs(n=3):
    return [Assignment(i,i,i,{"unit": i},fingerprint(["brief",i])) for i in range(1,n+1)]


def test_parallel_fan_out_bounded_repair_and_order(tmp_path,monkeypatch):
    monkeypatch.setenv("PAPERCHECK_PARALLELISM","3")
    dispatch, events=coordinator(tmp_path)
    latch = threading.Barrier(3,timeout=6)
    repaired = threading.Event()
    attempts = Counter()
    threads = set()
    guard = threading.Lock()

    def check(job):
        with guard:
            attempts[job.number] += 1
            first = attempts[job.number] == 1
            threads.add(threading.get_ident())
        if first:
            latch.wait()
        if job.number == 2 and first:
            raise TimeoutError("must not reach journal")
        if job.number == 2:
            repaired.set()
        if job.number == 1 and not repaired.wait(6):
            raise RuntimeError("late group released too early")
        return {"findings":[job.number]}

    answers = dispatch.execute("semantic",jobs(),check,call_limit=6)
    summary = dispatch.task["coverage"]["chapterReview"]["semantic"]
    assert attempts == {1:1, 2:2, 3:1}
    assert len(threads) == 3
    assert [a["findings"] for a in answers] == [[1],[2],[3]]
    assert [a["calls"] for a in answers] == [1,2,1]
    assert summary["workers"] == summary["completed"] == 3
    assert summary["attempts"] == 4 and summary["restricted"] == 0
    assert [k for k, _ in events].count("chapter_retry") == 1
    assert "must not" not in str((summary,events))
    running = [r["attempts"][0] for r in summary["receipts"]]
    assert max(r["startedNs"] for r in running) < min(r["finishedNs"] for r in running)


def test_only_matching_receipts_reused_and_wrong_versions_rejected(tmp_path):
    dispatch, _ = coordinator(tmp_path)
    completed = []
    def worker(job):
        completed.append(job.number)
        return {"findings":[]}
    dispatch.execute("text",jobs(),worker)
    (dispatch.path/"text-00002.json").write_text("{incomplete")
    resumed, _ = coordinator(tmp_path)
    resumed.execute("text",jobs(),worker)
    assert completed == [1,2,3,2] or (sorted(completed)==[1,2,2,3] and completed[-1]==2)
    assert resumed.task["coverage"]["chapterReview"]["text"]["reused"] == 2
    changed=jobs()
    changed[1]=Assignment(2,2,2,None,fingerprint("new input"))
    resumed.execute("text",changed,worker)
    assert completed[-1]==2 and len(completed)==5
    resumed.task["documentVersion"]="v2"
    resumed.execute("text",changed,worker)
    assert len(completed) == 8
    coordinator(tmp_path,"another")[0].execute("text",changed,worker)
    assert len(completed) == 11


def test_ceiling_and_failed_group_are_visible(tmp_path,monkeypatch):
    dispatch,_=coordinator(tmp_path)
    monkeypatch.setenv("PAPERCHECK_PARALLELISM","1")
    def check(job):
        if job.number==2:
            raise TimeoutError()
        return {"findings":[]}
    rows=dispatch.execute("semantic",jobs(),check,call_limit=4)
    assert [r["status"] for r in rows] == ["completed","failed","completed"]
    assert sum(r["calls"] for r in rows)==4
    assert dispatch.task["coverage"]["chapterReview"]["semantic"]["restricted"]==1
    assert not (dispatch.path/"semantic-00002.json").exists()
    with pytest.raises(ValueError):
        dispatch.execute("semantic",[jobs()[0],jobs()[0]],check)
    with pytest.raises(ValueError):
        dispatch.execute("other",jobs(),check)


def test_stop_on_authentication_does_not_duplicate_chapters(tmp_path,monkeypatch):
    monkeypatch.setenv("PAPERCHECK_PARALLELISM","1")
    dispatch,events=coordinator(tmp_path)
    def reject(job):
        return {"status":"failed","stop":True,"reason":"HTTP 401"}
    rows=dispatch.execute("semantic",jobs(),reject)
    assert [r["status"] for r in rows]==["failed","skipped","skipped"]
    assert sum(r["calls"] for r in rows)==1
    assert len([e for e in events if e[0]=="chapter_complete"])==1


def workspace(tmp_path,model_id,count=0):
    word=Document()
    word.add_heading("一、研究摘要",1)
    word.add_paragraph("本次研究最终纳入 118 台设备。")
    for i in range(count):
        if i==129:
            word.add_paragraph("数据采集频律为每周一次。")
        else:
            word.add_paragraph(f"第 {i+1} 号巡查站根据其编号分区记录。")
    word.add_heading("二、研究结论",1)
    word.add_paragraph("最终纳入 108 台设备。")
    p=tmp_path/"device.docx"
    word.save(p)
    store=Store(tmp_path/"local")
    service=SnapshotService(store)
    service.create_project("local", "分章与恢复")
    orch=Orchestrator(store,ResultService(store))
    t,_=service.create_review("local","once",str(p),model_id)
    service.record_doc_history(t)
    return t,orch,service


def test_long_model_review_fan_in_and_repair(tmp_path,monkeypatch):
    model=fixed.profile()
    task, orch,service = workspace(tmp_path,model,230)
    counts=Counter()
    def complete(self, config, payload):
        assert model==config
        data=fixed.read_packet(payload)
        first=data["targets"][0]
        key=first["id"]
        counts[key]+=1
        if key=="U65" and counts[key]==1:
            raise adapters.ModelRequestError("模型服务返回 HTTP 503。")
        if key=="U129":
            return fixed.scripted(data,[fixed.issue("错字","数据采集频律","第 131 号巡查站")])
        if first["kind"]=="synthesis" and sum(v for k,v in counts.items() if k.startswith("S"))==1:
            return fixed.scripted(data,[fixed.issue("前后矛盾","最终纳入 118 台设备","最终纳入 108 台设备",
                                                   reason="两处分别写为 118 台、108 台。")])
        return fixed.reply(data)
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",complete)
    t=orch.start_review("local",task["taskId"])
    assert t["status"]=="completed",t.get("failureReason")
    assert {k:v for k,v in counts.items() if k.startswith("U")}=={"U1":1,"U65":2,"U129":1,"U193":1}
    assert t["coverage"]["modelReview"]["calls"]==sum(counts.values())
    assert t["coverage"]["chapterReview"]["semantic"]["completed"]==sum(counts.values())-1
    assert set(t["coverage"]["chapterReview"])=={"semantic"}
    assert t["coverage"]["fullReview"]["groups"]["main"]["confirmed"]==234
    assert any("频律" in r["source"]["excerpt"] for r in t["findings"])
    assert sum("108" in r["reason"] and "118" in r["reason"] for r in t["findings"])==1
    assert len(list(service.store.results_dir("local").glob("*.json")))==1
    assert sum(e["eventType"]=="results_finalized" for e in t["events"])==1


def test_all_requests_failed_retry_preserves_snapshot_and_old_task(tmp_path,monkeypatch):
    model=fixed.profile()
    task,orch,service=workspace(tmp_path,model)
    calls=[]
    def offline(self, config, payload):
        calls.append(1)
        raise adapters.ModelRequestError("模型服务返回 HTTP 503。")
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",offline)
    failed=orch.start_review("local",task["taskId"])
    assert failed["status"]=="failed" and not failed.get("resultId")
    assert len(calls)==3 and "503" in failed["failureReason"]
    summary = orch.get_progress("local",task["taskId"])["executionSummary"]
    assert summary == {"completed":0,"total":1,"failed":1,"pending":0}
    assert service.get_doc_history("local")[0]["failureReason"]==failed["failureReason"]
    with pytest.raises(ApiError):
        service.retry_review("local",task["taskId"],"unapproved","rules-only")
    retry,created=service.retry_review("local",task["taskId"],"second",model)
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",fixed.clear)
    assert created and retry["sourceSha256"]==task["sourceSha256"]
    assert retry["documentVersion"]!=task["documentVersion"]
    done=orch.start_review("local",retry["taskId"])
    assert done["status"]=="completed" and len(calls)==3
    assert [r["status"] for r in service.get_doc_history("local")]==["failed","completed"]
    with pytest.raises(ApiError):
        service.retry_review("local",retry["taskId"],"third",model)
    with pytest.raises(ApiError):
        service.retry_review("local","unknown","third",model)


def test_resume_requires_same_destination_after_credentials_change(tmp_path,monkeypatch):
    model=fixed.profile()
    task,orch,service=workspace(tmp_path,model)
    task["status"]="interrupted"
    task["interruptedAtPhase"]="indexing"
    service.store.replace_task("local",task)
    adapters._profiles.pop(model)
    other=fixed.profile("http://localhost:45112/v1")
    calls=[]
    def complete(self, config, payload):
        calls.append(config)
        return fixed.reply(fixed.read_packet(payload))
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",complete)
    for bad in (None,other,"rules-only"):
        with pytest.raises(ApiError,match="原有"):
            orch.resume_review("local",task["taskId"],bad)
    assert not calls
    restored=fixed.profile()
    t=orch.resume_review("local",task["taskId"],restored)
    assert t["taskId"]==task["taskId"] and t["documentVersion"]==task["documentVersion"]
    assert t["status"]=="completed" and calls==[restored,restored]


def test_pause_while_model_running_waits_for_receipt_then_resumes_once(tmp_path,monkeypatch):
    monkeypatch.setenv("PAPERCHECK_PARALLELISM","1")
    model=fixed.profile(name="pause-test")
    task,orch,service=workspace(tmp_path,model,211)
    entered=threading.Event()
    released=threading.Event()
    calls=[]
    def complete(self,config,payload):
        data=fixed.read_packet(payload)
        calls.append(data["targets"][0]["id"])
        if len(calls)==1:
            entered.set()
            assert released.wait(8)
        return fixed.reply(data)
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",complete)
    result=[]
    t=threading.Thread(target=lambda: result.append(orch.start_review("local",task["taskId"])))
    t.start()
    try:
        assert entered.wait(8)
        with pytest.raises(ApiError) as rejected:
            orch.request_interrupt("unrelated",task["taskId"])
        assert rejected.value.http_status==409
        for _ in range(2):
            reply=orch.request_interrupt("local",task["taskId"])
            assert reply["accepted"] and reply["status"]=="reviewing"
    finally:
        released.set()
        t.join(8)
    assert not t.is_alive()
    assert result[0]["status"]=="interrupted" and calls==["U1"]
    assert result[0]["coverage"]["chapterReview"]["semantic"]["completed"]==1
    assert not result[0].get("resultId")
    assert not list(service.store.results_dir("local").glob("*.json"))
    history=service.get_doc_history("local")[0]
    assert history["coverage"]["completedUnits"]==0 and history["requestId"]=="once"
    with pytest.raises(ApiError):
        orch.request_interrupt("local",task["taskId"])
    again=Orchestrator(Store(service.store.root))
    done=again.resume_review("local",task["taskId"])
    assert done["status"]=="completed"
    assert [c for c in calls if c.startswith("U")]==["U1","U65","U129","U193"]
    assert len(set(calls))==len(calls) and any(c.startswith("S") for c in calls)
    assert done["coverage"]["fullReview"]["items"][0]["attempts"]==1
    assert sum(e["eventType"]=="results_finalized" for e in done["events"])==1
    assert len(list(service.store.results_dir("local").glob("*.json")))==1
