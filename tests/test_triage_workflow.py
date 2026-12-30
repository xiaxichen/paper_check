"""From synthetic DOCX to a local expert decision and two independent download paths."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlencode
from zipfile import ZipFile

from docx import Document
from openpyxl import load_workbook
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
sys.path.insert(0,str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from test_archive_integration import Client
from test_trash_contract import apply, chosen, move, reviews, RESTORE, PURGE
import test_workspace_intake as wire
from server import adapters, review_summary, triage
from server.results import ResultService
from server.snapshot import SnapshotService
from server.orchestrator import Orchestrator
from server.store import Store, read_json, atomic_write_json
from server.models import ApiError

LIST, DECIDE, DOWNLOAD = ("/api/triage/"+action for action in ("list","decide","download"))
METHOD = "分析采用 PBPK 模型。"
QUESTION = "请核实所用模型的版本说明。"
HIDDEN = "原始响应中已拒绝的标记"

def identity(task):
    return {key:task[key] for key in triage.IDS}

def details(api, task, tier="strict"):
    return api.send(f"/api/reviews/{task['taskId']}/results/{task['resultId']}?projectId=alpha&tier={tier}")

def start(api, name, model):
    path=api.root/(name+".docx")
    doc=Document()
    doc.add_heading("生理模型的应用",level=1)
    doc.add_paragraph(METHOD)
    doc.add_paragraph("收集药物浓度度。")
    doc.save(path)
    service=SnapshotService(api.store)
    task,_=service.create_review("alpha",name,str(path),model)
    service.record_doc_history(task)
    return Orchestrator(api.store,ResultService(api.store)).start_review("alpha",task["taskId"])

def make_model():
    return fixed.profile()

def gateway(self, model, payload):
    packet = fixed.read_packet(payload)
    if packet["targets"][0]["kind"] != "main":
        return fixed.reply(packet)
    def ref(text):
        return {"id":next(u["id"] for u in packet["units"] if text in u["text"]),"quote":text}
    def candidate(category, text, reason):
        source = ref(text)
        return {"targetId":source["id"],"category":category,"source":source,"reason":reason,
                "severity":"Warning","minTier":"standard","related":[]}
    rows = [candidate("报告遗漏",METHOD,QUESTION),
            candidate("错字","度度","连续两个度字，请核对。"),
            candidate("引文","生理模型的应用",HIDDEN+" https://synthetic.invalid")]
    return fixed.reply(packet, findings=rows, issues=[r["targetId"] for r in rows[1:]],
                       uncertain=[rows[0]["targetId"]])

@pytest.fixture
def review(tmp_path, monkeypatch):
    client=Client(tmp_path)
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",gateway)
    task=start(client, "first", make_model())
    assert task["status"] in ("completed","partial"), task.get("failureReason")
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",lambda *a:pytest.fail("new request"))
    try:
        yield client,task
    finally:
        client.close()

def download(api, route, body):
    payload=json.dumps(body).encode()
    headers=[f"POST {route} HTTP/1.1","Host: 127.0.0.1:8100","Origin: http://127.0.0.1:8100",
             "Cookie: pc_session="+wire.TOKEN, f"Content-Length: {len(payload)}","Content-Type: application/json","",""]
    chan=wire._Channel("\r\n".join(headers).encode("ascii")+payload)
    from types import SimpleNamespace
    api.http.handler(chan,("127.0.0.1",8101),SimpleNamespace(server_port=8100))
    head,data=bytes(chan.sent).split(b"\r\n\r\n",1)
    assert int(head.split()[1])==200,data[:150]
    assert b"Cache-Control: no-store" in head and b"Content-Type: application/vnd.openxmlformats-officedocument." in head
    with ZipFile(BytesIO(data)) as z:
        assert z.testzip() is None
    return data

def test_outcome_and_private_evidence(review):
    api,t=review
    view=details(api,t)
    assert t["coverage"]["modelReview"]["status"]=="partial"
    assert t["coverage"]["fullReview"]["groups"]["main"]["confirmed"] == 1
    counts=view["reviewSummary"]
    assert [counts[k] for k in ("submittedBatches","returnedBatches","attempts","failedBatches","skippedBatches")]==[2,2,2,0,0]
    assert [counts[k] for k in ("returned","admitted","pending","rejected")]==[3,1,1,1]
    assert counts["formalAI"]+counts["formalJoint"]+counts["formalLocal"]==view["findingsCount"]
    assert not counts["legacy"] and counts["unitLabel"]=="项"
    for output in [t,view,api.send("/api/projects/alpha/history"),
                   api.send(f"/api/reviews/{t['taskId']}/progress?projectId=alpha")]:
        assert QUESTION not in str(output) and HIDDEN not in str(output)
    original=api.send(LIST,identity(t))
    assert original["revision"]==0
    ref,=original["items"]
    assert ref["decision"]=="pending" and ref["reason"]==QUESTION
    assert ref["checkCode"] == "uncertain"
    assert ref["source"]["positionText"] and ref["source"]["excerpt"]==METHOD
    query={**identity(t),"findingId":ref["id"],"locationId":ref["source"]["locationId"]}
    evidence=api.send(f"/api/reviews/{t['taskId']}/evidence?"+urlencode(query))
    assert evidence["source"]["found"] and evidence["source"]["reviewExcerpt"]==METHOD
    office=api.send("/api/office/preview",{**identity(t),"locationId":ref["source"]["locationId"]})
    assert METHOD in office["focusedText"]
    assert HIDDEN not in str(original)

def test_decisions_stay_separate_from_issued_list_and_archives(review):
    api,t=review
    ids=identity(t)
    resultfile=api.store.results_dir("alpha")/(ids["resultId"]+".json")
    logs=api.store.tasks_path("alpha")
    original=resultfile.read_bytes(),logs.read_bytes()
    formal=[details(api,t,tier) for tier in ("strict","standard","relaxed")]
    original_item=api.send(LIST,ids)["items"][0]
    body={**ids,"candidateId":original_item["id"]}
    for index,decision in enumerate(["accepted","ignored","falsePositive","pending"]):
        data=api.send(DECIDE,{**body,"revision":index,"decision":decision})
        assert data["revision"]==index+1 and data["items"][0]==dict(original_item,decision=decision)
        api.restart()
        assert data==api.send(LIST,ids)
        assert (resultfile.read_bytes(),logs.read_bytes())==original
        assert formal==[details(api,t,tier) for tier in ("strict","standard","relaxed")]
    row,=move(api,reviews(t))
    api.reject(LIST,ids,codes=(404,409))
    apply(api,RESTORE,row)
    assert api.send(LIST,ids)["revision"]==4
    row,=move(api,reviews(t))
    apply(api,PURGE,row)
    assert not (api.store.results_dir("alpha")/triage.filename(ids["taskId"])).exists()
    api.reject(LIST,ids,codes=(404,409))

def test_no_lost_update_and_revision_bound_filter(review):
    api,t=review
    ids=identity(t)
    item,=api.send(LIST,ids)["items"]
    def submit(decision):
        try:
            return triage.handle(Store(api.store.root),"decide",{**ids,"candidateId":item["id"],
                "revision":0,"decision":decision})["revision"]
        except ApiError as e:
            return e.http_status
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(submit,["ignored","accepted"]))==[1,409]
    api.reject(DOWNLOAD,{**ids,"format":"docx","revision":0,"filter":"all"},codes=(409,))
    api.reject(DOWNLOAD,{**ids,"format":"docx","revision":1,"filter":"pending"},codes=(400,))
    for key in triage.IDS:
        api.reject(LIST,{**ids,key:"other"},codes=(400,404,409))
    api.reject(LIST,{**ids,"private":"forged"})
    for key,val in [("decision","export"),("decision",{}),("candidateId","intruder"),("revision",True)]:
        api.reject(DECIDE,{**ids,"candidateId":item["id"],"decision":"pending","revision":1,key:val})
    assert api.send(LIST,ids)["revision"]==1

@pytest.mark.parametrize("fmt",["docx","xlsx"])
def test_separate_docx_xlsx_outputs_and_stable_formal_counts(review,fmt):
    api,t=review
    ids=identity(t)
    item,=api.send(LIST,ids)["items"]
    api.send(DECIDE,{**ids,"candidateId":item["id"],"decision":"accepted","revision":0})
    extra=download(api,DOWNLOAD,{**ids,"revision":1,"filter":"accepted","format":fmt})
    native=download(api,f"/api/reviews/{t['taskId']}/download",{
        "projectId":"alpha","resultId":t['resultId'],"format":fmt,"tier":"strict"})
    def strings(raw):
        if fmt=="xlsx":
            book=load_workbook(BytesIO(raw))
            assert not any(cell.data_type=="f" for sheet in book for row in sheet for cell in row)
            return "\n".join(str(c.value) for ws in book for row in ws for c in row)
        doc=Document(BytesIO(raw))
        return "\n".join([p.text for p in doc.paragraphs]+[c.text for tab in doc.tables for row in tab.rows for c in row.cells])
    left,right=strings(extra),strings(native)
    assert all(key in left for key in (QUESTION,"待人工核实","已采纳",METHOD,t["documentVersion"],t["resultId"]))
    assert QUESTION not in right and HIDDEN not in left+right
    assert all(key not in left for key in (str(api.root),"api_key", "snapshotPath"))

def test_missing_or_tampered_state_never_replaces_an_issued_revision(review):
    api,t=review
    ids=identity(t)
    original=details(api,t)
    file=api.store.results_dir("alpha")/triage.filename(t["taskId"])
    data=read_json(file)
    data["items"][0]["reason"]="覆盖痕迹"
    atomic_write_json(file,data)
    api.reject(LIST,ids,codes=(409,))
    assert details(api,t)==original
    saved=file.with_suffix(".foreign")
    file.rename(saved)
    api.reject(LIST,ids,codes=(409,))
    file.symlink_to(saved)
    api.reject(LIST,ids,codes=(409,))
    assert details(api,t)==original


OLD_REASON = ("已剔除 7 条未通过本机核对的候选（表格引文未唯一定位到单元格，请核对对应列 1 条、"
              "引文间未找到共同的对象、指标或表格关系 1 条、缺少应当列出的文内依据 4 条、"
              "原文另有测量来源或共用说明 1 条）。")

def old_review():
    return dict(status="partial", format="docx", restrictedNote="模型复核受限："+OLD_REASON,
                coverage={"totalPageCount":19,"fixedPreviewPageCount":3,
                          "structuralIndex":{"sectionCount":19},
                          "modelReview":{"status":"partial","reason":OLD_REASON,"calls":1},
                          "chapterReview":{"semantic":{"total":1,"completed":0,"attempts":1,
                                                      "restricted":1,"skipped":0,"receipts":[
                             {"start":1,"end":19,"status":"partial","reason":OLD_REASON,
                              "attempts":[{"status":"partial"}]}]}}})

def test_history_summary_preserves_unknowns_without_reinventing_rejected_rows():
    from server.exporter import _build_header_rows
    t=old_review()
    raw=json.dumps(t)
    formal = [{"directions":["semantic"]}]*16 + [{"directions":["AI12"]}]*7
    summary=review_summary.summary(t,formal)["reviewSummary"]
    assert summary["legacy"] and not summary["coverageLimited"]
    assert summary["returnedBatches"]==summary["submittedBatches"]==1
    assert summary["rejected"]==7 and [e["count"] for e in summary["exclusions"]]==[1,1,4,1]
    assert [e["reason"] for e in summary["exclusions"]]==[
        "表格引文未唯一定位到单元格，请核对对应列", "引文间未找到共同的对象、指标或表格关系",
        "缺少应当列出的文内依据", "原文另有测量来源或共用说明"]
    assert summary["exclusions"][2]["code"]=="omission"
    assert summary["returned"] is None and summary["pending"] is None and summary["admitted"] is None
    assert summary["formalAI"]==16 and summary["formalLocal"]==7 and summary["formalJoint"]==0
    assert summary["totalUnits"]==19 and summary["reviewedUnits"] is None
    header={"checkedScope":t["coverage"],"restrictedNote":t["restrictedNote"]}
    headers=dict(_build_header_rows({"header":header,"reviewSummary":summary}))
    assert "有效返回 1/1 批" in headers["检查范围"] and "旧版" in headers["受限说明"]
    assert "0/1" not in str(headers)
    assert json.dumps(t)==raw

@pytest.mark.parametrize("patch",["skipped", "unread", "failed", "missing", "limit", "direction",
                                  "evidence","materials","other","extra","diagnostic"])
def test_visible_gap_must_not_be_disguised_by_legacy_text(patch):
    t=old_review()
    cov=t["coverage"]
    chapter=cov["chapterReview"]["semantic"]
    if patch=="skipped": chapter.update(total=2,skipped=1)
    if patch=="unread": cov.update(restrictedPages=[{"pageNo":1}])
    if patch=="failed": chapter["receipts"][0]["status"]="failed"
    if patch=="missing": chapter.pop("receipts")
    if patch=="limit": t["restrictedNote"]+="；部分内容受限"
    if patch=="direction": cov["directions"]={"AI13":{"restrictedGaps":[{}]}}
    if patch=="evidence": cov["unverifiedEvidence"]=1
    if patch=="materials": cov["materials"]={"limited":["a"]}
    if patch=="other": cov["pdfVision"]={"status":"partial"}
    if patch=="extra": cov["modelReview"]["reason"]+="第 1 批达到意见数上限。"
    if patch=="diagnostic": cov["modelReview"]["diagnostic"]={"code":"limit"}
    view=review_summary.summary(t)["reviewSummary"]
    assert view["coverageLimited"]
    if patch=="missing":
        assert view["submittedBatches"] is None and view["skippedBatches"]==0

def test_context_summary_does_not_duplicate_shared_evidence_or_hidden_tiers():
    view=review_summary.summary(old_review(),[{"directions":["semantic","AI03"]},
           {"directions":["semantic"]},{"directions":["AI07","AI10"]}])["reviewSummary"]
    assert (view["formalAI"],view["formalLocal"],view["formalJoint"])==(1,1,1)

def test_legacy_failure_and_masking():
    old=old_review()
    msg="第 1 批的模型输出格式无效。"
    old["coverage"]["modelReview"].update(reason=msg, status="failed")
    assert review_summary.progress_coverage(old["coverage"])["modelReview"]["diagnostic"]["code"]=="invalid_format"
    assert "diagnostic" not in old["coverage"]["modelReview"]
    fake=OLD_REASON.replace("缺少应当列出的文内依据","NEVER_LOG_THIS_DETAIL")
    old["coverage"]["chapterReview"]["semantic"]["receipts"][0]["reason"]=fake
    assert "NEVER_LOG_THIS_DETAIL" not in str(review_summary.summary(old))

@pytest.mark.parametrize(("data","code"),[("   ","empty_text"),("{}","missing_findings"),("invalid","invalid_json")])
def test_first_failure_diagnosis_remains_after_reopening(tmp_path,monkeypatch,data,code):
    api=Client(tmp_path)
    try:
        monkeypatch.setattr(adapters.LocalModelGateway,"complete",lambda *a:{"content":data})
        task=start(api,"fail",make_model())
        assert task["status"]=="failed" and not task.get("resultId")
        api.restart()
        progress=api.send(f"/api/reviews/{task['taskId']}/progress?projectId=alpha")
        history=api.send("/api/projects/alpha/history")["history"][0]
        for event in (progress,history):
            assert event["coverage"]["modelReview"]["diagnostic"]["code"]==code
            assert event["reviewSummary"]["failedBatches"]==3 and event["reviewSummary"]["returnedBatches"]==0
            assert event["reviewSummary"]["coverageLimited"]
    finally:
        api.close()

def test_formula_like_filename_and_rule_feedback_are_plain_text():
    from server.triage_export import render
    task={"originalName":"=1+2","resultId":"result-4","documentVersion":"ver11"}
    row={"id":"candidate-4-5","category":"报告遗漏","decision":"pending","reason":"-待核实",
         "source":{"positionText":"第 1 段","excerpt":"@未确定"},"related":[],"checkReason":"请复核"}
    ws=load_workbook(BytesIO(render("xlsx",task,[row],"all",0))).active
    assert ws["A2"].value=="=1+2" and ws["A2"].quotePrefix
    assert all(cell.data_type!="f" for line in ws for cell in line)


def test_crash_between_referral_and_task_journal_never_orphans_private_record(review):
    api,t=review
    p=api.store.results_dir("alpha")/triage.filename(t["taskId"])
    assert p.is_file()
    with api.store.edit_tasks("alpha") as tasks:
        task=next(x for x in tasks if x["taskId"]==t["taskId"])
        task.pop("triageDigest")
        task.update(status="interrupted")
    entry,=move(api,reviews(t))
    apply(api,PURGE,entry)
    assert not p.exists()

def test_purge_refuses_another_versions_referral(review):
    api,t=review
    p=api.store.results_dir("alpha")/triage.filename(t["taskId"])
    raw=read_json(p)
    atomic_write_json(p,{**raw,"documentVersion":"unrelated-version"})
    entry,=move(api,reviews(t))
    api.reject(PURGE,{**chosen(entry),"confirm":True},codes=(409,))
    assert p.exists() and (api.store.results_dir("alpha")/(t["resultId"]+".json")).exists()
    atomic_write_json(p,raw)
    apply(api,RESTORE,entry)
    assert len(api.send(LIST,identity(t))["items"])==1

def test_auth_after_timeout_preserves_earlier_failure_and_never_sends_deferred_job(tmp_path,monkeypatch):
    from test_chapters import coordinator,jobs
    monkeypatch.setenv("PAPERCHECK_PARALLELISM","1")
    seen=[]
    def attempt(job):
        seen.append(job.number)
        if job.number==1:
            return {"status":"completed","findings":[]}
        if job.number==2:
            raise TimeoutError()
        if job.number==3:
            return {"status":"failed","reason":"HTTP 401","stop":True}
        pytest.fail("Skipped batch should stay local")
    for _ in range(2):
        dispatch,_=coordinator(tmp_path)
        replies=dispatch.execute("semantic",jobs(4),attempt,call_limit=6)
        assert [r["status"] for r in replies]==["completed","failed","failed","skipped"]
        assert "超时" in replies[1]["reason"] and replies[1]["calls"]==1
        assert sum(r["calls"] for r in replies)==3
        coverage=dispatch.task["coverage"]
        coverage["modelReview"]={"status":"partial","calls":3}
        summary=review_summary.summary({**dispatch.task,"status":"partial"})["reviewSummary"]
        assert [summary[k] for k in ("planned","submittedBatches","returnedBatches","failedBatches","skippedBatches")]==[4,3,1,2,1]
        prior=read_json(dispatch.path/"attempts"/"semantic-00002.json")
        assert not prior["retryPending"]
    assert seen==[1,2,3]

def test_inference_permission_denial_stays_local(tmp_path,monkeypatch):
    from test_chapters import coordinator,jobs
    dispatch,_=coordinator(tmp_path)
    def check(job):
        return {"status":"failed","reason":"本批材料未送审","diagnostic":{"code":"materials"}}
    replies=dispatch.execute("semantic",jobs(1),check)
    assert replies[0]["calls"]==0
    task=dispatch.task
    task["coverage"]["modelReview"]={"status":"failed","calls":0}
    report=review_summary.summary(task)["reviewSummary"]
    assert report["submittedBatches"]==0 and report["skippedBatches"]==0
    assert report["attempts"]==1 and report["failedBatches"]==1
