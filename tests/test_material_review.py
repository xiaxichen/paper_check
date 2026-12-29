"""End-to-end local reports with injected gateway replies. All files are synthetic."""
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import sys
from threading import Lock, Event
from time import monotonic, sleep
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
sys.path.insert(0,str(Path(__file__).resolve().parent))
from docx import Document
from openpyxl import load_workbook
from material_cases import examples, envelope, portable, word, workbook
from server import adapters, workspace
from server.activity import ReviewActivity
from server.browser import evidence
from server.exporter import export_to_docx, export_to_xlsx
from server.material_batches import MaterialBatches, ReportQueue, reference_sources
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


class Wire:
    def __init__(self,raw):
        self.rfile=BytesIO(raw)
        self.headers=Message()
        self.headers["Content-Type"]="application/octet-stream"
        self.headers["Content-Length"]=str(len(raw))


def intake(tmp_path, entries, plans=None, *, config="rules-only", kind="zip"):
    store=Store(tmp_path/"store")
    service=SnapshotService(store)
    service.create_project("pilot")
    batches=MaterialBatches(service)
    view=batches.preview(Wire(envelope(entries,kind)))
    if plans is None:
        plans=[{"main":r["path"],"references":[a["path"] for a in r["references"]]} for r in view["reports"]]
    try:
        data={"projectId":"pilot","requestId":"new","modelConfigId":config,
              "previewId":view["previewId"],"fingerprint":view["fingerprint"],"plans":plans}
        result, created = batches.submit(data)
        assert created
        repeated,created=batches.submit(data)
        assert not created and repeated==result
        return service, result["tasks"]
    finally:
        batches.close()


def queue(service):
    events=ReviewActivity(service.store)
    runner=Orchestrator(service.store,on_progress=events.observe)
    return ReportQueue(service,events,runner,Lock())


def await_idle(q):
    end=monotonic()+15
    while q.reserved and monotonic()<end:
        sleep(.01)
    assert not q.reserved


def citation(store,t,f):
    return evidence(store,ResultService(store),t["taskId"],
                    {"projectId":["pilot"],"resultId":[t["resultId"]],"documentVersion":[t["documentVersion"]],
                     "findingId":[f["id"]]})


def inject(monkeypatch, call):
    monkeypatch.setenv("PAPERCHECK_BASE_URL","http://127.0.0.1:51999/v1")
    monkeypatch.setenv("PAPERCHECK_MODEL","sample-model")
    def complete(gateway,key,payload):
        assert key=="server-env"
        system,user=payload["messages"]
        assert "佐证" in system["content"]
        data=json.loads(user["content"])
        assert "/Users/" not in user["content"] and "文件夹" not in user["content"]
        return {"content":json.dumps({"findings":call(data)},ensure_ascii=False)}
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",complete)


def test_two_reports_assigned_to_right_sheets_and_actual_export(tmp_path,monkeypatch):
    requests=[]
    def reply(data):
        requests.append(data)
        lines=data["units"]
        main=next(u for u in lines if "本研究共纳入" in u["text"])
        ref=next(r for r in data["context"] if "纳入人数（例）=" in r["text"])
        if "72" in main["text"]:
            return []
        return [{"category":"前后矛盾","source":{"id":main["id"],"quote":main["text"]},
                 "related":[{"id":ref["id"],"quote":ref["text"]}],"reason":"请核对报告与附表的人数差异。"}]
    inject(monkeypatch,reply)
    service,tasks=intake(tmp_path,examples(),config="server-env")
    assert not requests and len(tasks)==2
    for i,task in enumerate(tasks,1):
        m=task["materials"]
        assert m["count"]==2 and m["index"]==i and m["main"].startswith(f"0{i}")
        assert len(m["files"])==3 and task["sourcePath"]==""
        paths=[p for f,p in reference_sources(service.store,task)]
        assert any("共用说明" in p for p in paths)
        assert all(p.startswith((f"0{i}","共用")) for p in paths)
    dispatcher=queue(service)
    dispatcher.invoke("pilot",tasks[0]["taskId"])
    await_idle(dispatcher)
    assert len(requests)==2
    assert "108" in str(requests[0]["context"]) and "PK-202" not in str(requests[0])
    assert "CL-101" not in str(requests[1]) and "72" in str(requests[1]["context"])
    reopened=Store(tmp_path/"store")
    first,second=reopened.load_tasks("pilot")
    assert all(t["status"]=="completed" and t["coverage"]["materials"]["checked"]==2 for t in [first,second])
    hit,=first["findings"]
    assert hit["ruleId"]=="MATERIAL-VALUE"
    assert second["findings"]==[]
    proof=citation(reopened, first, hit)
    assert proof["source"]["found"] and "118" in proof["source"]["excerpt"]
    other,=proof["related"]
    assert other["found"] and other["detail"]["materialPosition"]=="入组统计!B2"
    assert other["displayText"]=="01-临床/附表.xlsx · 入组统计!B2"
    assert "108" in other["excerpt"]
    for t in (first,second):
        dest=tmp_path/t["taskId"]
        args=(reopened,"pilot",t["taskId"],t["resultId"],"strict")
        a=export_to_xlsx(*args,str(dest.with_suffix(".xlsx")))
        b=export_to_docx(*args,str(dest.with_suffix(".docx")))
        assert a["findingsCount"]==b["findingsCount"]==len(t["findings"])
        if t is first:
            xl=load_workbook(dest.with_suffix(".xlsx"),read_only=True)
            excel=" ".join(str(c) for row in xl.active.values for c in row)
            xl.close()
            doc=Document(dest.with_suffix(".docx"))
            msword=" ".join(c.text for table in doc.tables for row in table.rows for c in row.cells)
            for text in [excel,msword]:
                for token in ["118","108","01-临床/附表.xlsx","入组统计!B2"]:
                    assert token in text
    assert len(requests)==2
    assert len(SnapshotService(reopened).get_doc_history("pilot"))==2


@pytest.mark.parametrize("kind",["files","folder","zip"])
def test_assigned_references_stay_local_without_model(tmp_path,kind):
    items={"报告.docx":word("临床研究报告",["本研究共纳入118例受试者。"]),
           "计数.xlsx":workbook([["指标","人数"],["纳入",108]]),
           "忽略.xlsx":workbook([["指标","人数"],["纳入",509]])}
    service, jobs=intake(tmp_path,items,[{"main":"报告.docx","references":["计数.xlsx"]}],kind=kind)
    task=queue(service).invoke("pilot",jobs[0]["taskId"])
    assert task["status"]=="completed"
    hits=[f for f in task["findings"] if f["ruleId"]=="MATERIAL-VALUE"]
    assert len(hits)==1
    assert hits[0]["related"][0]["materialPath"]=="计数.xlsx"
    assert "509" not in str(hits)
    assert task["coverage"]["materials"]["modelExcerpts"]==0


def test_model_only_pair_and_unverifiable_quote(tmp_path,monkeypatch):
    def reply(data):
        main=next(s for s in data["units"] if "双盲" in s["text"])
        ref=next(s for s in data["context"] if "开放" in s["text"])
        def f(quote):
            return {"category":"前后矛盾","source":{"id":main["id"],"quote":main["text"]},
                    "related":[{"id":ref["id"],"quote":quote}],"reason":"请核对试验设计和盲态描述。"}
        return [f(ref["text"]),f("没有来源的虚构文字")]
    inject(monkeypatch,reply)
    entries={"报告.docx":word("临床研究报告",["本研究试验设计采用双盲方式。"]),
             "附件.docx":word("研究方案",["本研究试验设计采用开放方式。"])}
    service,tasks=intake(tmp_path,entries,[{"main":"报告.docx","references":["附件.docx"]}],config="server-env")
    task=queue(service).invoke("pilot",tasks[0]["taskId"])
    hits=[f for f in task["findings"] if f.get("ruleId")=="MODEL-MATERIAL"]
    assert len(hits)==1 and hits[0]["severity"]=="Warning",task.get("coverage")
    proof=citation(service.store,task,hits[0])
    assert "附件.docx" in proof["related"][0]["displayText"]
    assert "开放" in proof["related"][0]["excerpt"]
    assert "虚构文字" not in str(task["findings"])


def test_shared_reference_is_pinned_and_rechecked(tmp_path,monkeypatch):
    service,jobs=intake(tmp_path,examples())
    q=queue(service)
    q.invoke("pilot",jobs[0]["taskId"])
    await_idle(q)
    first,other=service.store.load_tasks("pilot")
    assert first["materials"]["groupId"]==other["materials"]["groupId"]
    config = "session-"+"d"*32
    monkeypatch.setitem(adapters._profiles,config,adapters._Profile(
        "http://127.0.0.1:51999/v1","sample-model","",False,verified=True))
    fresh,created=service.recheck_review("pilot",first["taskId"],first["resultId"],first["documentVersion"],
                                         "recheck-1",config)
    assert created and fresh["materials"]==first["materials"] and not fresh.get("batchRequest")
    assert fresh["taskId"]!=first["taskId"] and fresh["documentVersion"]!=first["documentVersion"]
    f,path=next(reference_sources(service.store,first))
    f.chmod(0o600)
    f.write_bytes(b"changed")
    with pytest.raises(ApiError,match="材料快照"):
        service.recheck_review("pilot",first["taskId"],first["resultId"],first["documentVersion"],
                                 "check-again",config)


def test_workspace_package_folder_rejected(tmp_path):
    service=SnapshotService(Store(tmp_path/"private"))
    service.create_project("pilot")
    for lead in ("演示.pages",".隐藏","示例.app","资料.numbers"):
        d=tmp_path/lead/"明细"
        d.mkdir(parents=True)
        with pytest.raises(ApiError):
            workspace.bind(service,"pilot",str(d))


def test_model_envelope_allows_only_assigned_text_and_never_leaks():
    from server.ai.units import TextUnit
    from server.adapters import LocalToolPermissionBroker as Guard, ModelRequestError
    def body(context, units=None):
        return {"messages":[{"role":"system","content":"check"},{"role":"user","content":
                 json.dumps({"units":units or [{"id":"U1","text":"入组 118"}],"context":context})}]}
    item={"id":"M1R2","file":"M1","text":"人数=108"}
    unit=TextUnit("mat-"+"4"*32,0,0,0,"material",item["text"])
    with pytest.raises(ModelRequestError):
        Guard.check_inference(body([item]))
    with Guard.selected_rows({"M1R2":(unit,unit.text)}):
        Guard.check_inference(body([item]))
        for forgery in [dict(item,text="其他项目"),dict(item,file="M9"),dict(item,path="/fake")]:
            with pytest.raises(ModelRequestError):
                Guard.check_inference(body([forgery]))
        with pytest.raises(ModelRequestError):
            Guard.check_inference(body([item],units=[item]))
        with pytest.raises(ModelRequestError):
            Guard.check_inference(body([item,item]))
    with pytest.raises(ModelRequestError):
        Guard.check_inference(body([item]))


def test_file_preview_from_existing_project_stays_in_project(tmp_path):
    service=SnapshotService(Store(tmp_path/"data"))
    service.create_project("alpha")
    service.create_project("beta")
    batches=MaterialBatches(service)
    request=Wire(envelope(examples()))
    request.headers["X-Papercheck-Project"]="alpha"
    view=batches.preview(request)
    try:
        with pytest.raises(ApiError,match="项目已变更"):
            batches.submit(dict(previewId=view["previewId"],fingerprint=view["fingerprint"],projectId="beta",
                                requestId="qid",modelConfigId="rules-only",plans=[{"main":view["reports"][0]["path"]}]))
        assert service.load_tasks("beta")==[]
    finally:
        batches.close()
