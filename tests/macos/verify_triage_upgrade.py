"""Old and new Mac builds consume identical synthetic replies in an isolated home.

Only the new application can retain pending candidates. Reading an old result
never makes up the missing details and must leave its private artifacts intact.
"""
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys
import argparse
import json
from tempfile import TemporaryDirectory
from threading import Thread
from urllib.parse import quote
from hashlib import sha256

sys.path.insert(0,str(Path(__file__).resolve().parent))
from verify_triage import api, MODEL, IDS, PROJECT, report, result_path, LocalReplies


def run(previous, current, sample_bytes=None):
    with TemporaryDirectory(prefix="pc-upgrade-") as temporary, ThreadingHTTPServer(("127.0.0.1",0),LocalReplies) as model:
        ui = Path(temporary)
        storage, home = ui/"data",ui/"home"
        home.mkdir(mode=0o700)
        storage.mkdir(mode=0o700)
        sample=ui/"模型研究报告.docx"
        if sample_bytes is None:
            report(sample)
        else:
            sample.write_bytes(sample_bytes)
        raw = sample.read_bytes()
        model.calls=[]
        thread=Thread(target=model.serve_forever,kwargs={"poll_interval":0.02},daemon=True)
        thread.start()
        def invoke(req,key):
            model_settings = req("/api/model/session",{
                "endpoint":f"http://127.0.0.1:{model.server_port}/v1","model":MODEL,"remember":False},201)
            job=req("/api/reviews/upload",raw,201,{
                "Content-Type":"application/octet-stream","X-Papercheck-Project":PROJECT,
                "X-Papercheck-Name":quote(sample.name),"X-Papercheck-Request":key,
                "X-Papercheck-Model":model_settings["modelConfigId"]})
            task=req("/api/reviews/start",{"projectId":PROJECT,"taskId":job["taskId"]})
            ids={k:task[k] for k in IDS}
            result=req(result_path(ids))
            req("/api/model/release", {"modelConfigId":model_settings["modelConfigId"]})
            return ids, result
        try:
            with api(storage,home,previous) as req:
                req("/api/projects",{"projectId":PROJECT,"name":"升级前模拟项目"},201)
                old,oldview=invoke(req,"prior")
                assert "reviewSummary" not in oldview and oldview["status"]=="partial"
                initial=oldview["header"]["checkedScope"]["chapterReview"]["semantic"]
                assert initial["total"]==initial["attempts"]==initial["restricted"]==1
                assert initial["completed"]==0
            paths=[storage/"projects"/PROJECT/"results"/(old["resultId"]+".json"),sample]
            def fingerprint(files):
                return [sha256(p.read_bytes()).hexdigest() for p in files]
            frozen=fingerprint(paths)
            journal=[storage/"projects"/PROJECT/name for name in ("tasks.json","doc-history.json")]
            before=fingerprint(journal)
            with api(storage,home,current) as req:
                same=req(result_path(old))
                view=same["reviewSummary"]
                assert same["findings"]==oldview["findings"] and view["legacy"]
                assert view["pending"] is None and view["returned"] is None
                assert not view["coverageLimited"] and view["returnedBatches"]==1,view
                assert req("/api/triage/list",old)["items"]==[]
                history=req("/api/projects/"+PROJECT+"/history")["history"]
                assert not history[0]["reviewSummary"]["coverageLimited"]
                assert model.calls==["catalog","review"] and fingerprint(journal)==before
                new,currentview=invoke(req,"current")
                now=currentview["reviewSummary"]
                assert not now["legacy"] and currentview["status"]=="completed"
                assert now["submittedUnits"]==now["reviewedUnits"]==19
                assert now["returned"]==23 and now["admitted"]==16 and now["pending"]==6 and now["rejected"]==1
                assert len(req("/api/triage/list",new)["items"])==6
                assert req(result_path(old))["reviewSummary"]==view
                assert model.calls==["catalog","review"]*2
                assert fingerprint(paths)==frozen
            return dict(sampleSHA256=sha256(raw).hexdigest(),legacyAsSaved={"status":"partial","completed":0,"restricted":1},
                        legacyDisplayed=view,current=now,legacyFindings=oldview["findingsCount"],
                        currentFindings=currentview["findingsCount"],oldArtifactsMatched=True,
                        oldJournalUnchangedOnReopen=True,reviewRequestsDuringReopen=0,
                        syntheticReviewRequestsPerVersion=1,externalRequests=0)
        finally:
            model.shutdown()
            thread.join(3)

if __name__ == "__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("previous",type=Path)
    parser.add_argument("current",type=Path)
    parser.add_argument("proof",type=Path)
    args=parser.parse_args()
    assert __debug__
    outcome=run(args.previous,args.current)
    with args.proof.open("x", encoding="utf-8") as f:
        json.dump(outcome,f,ensure_ascii=False,indent=2)
    print("PASS 1025 > 1026, two independent runs, offline reopen, legacy records left intact")
