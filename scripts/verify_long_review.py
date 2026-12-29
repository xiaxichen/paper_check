"""Exercise the full long-document path against a deterministic in-memory model.

This counts characters, never estimates provider token limits. It does not
read a local model profile and cannot send the fixture over the network.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import socket
import sys
from tempfile import TemporaryDirectory
import threading
import time
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

from docx import Document

ROOT = Path(__file__).resolve().parents[1]
IN_APP = Path(sys.executable).resolve().parents[1].parts[-3:]==("Contents","Resources","python")
if not IN_APP:
    sys.path.insert(0, str(ROOT/"papercheck"))
from server import adapters
from server.exporter import export_to_docx, export_to_xlsx
from server.orchestrator import Orchestrator
from server.snapshot import SnapshotService
from server.store import Store


def generate(path, paragraphs):
    doc = Document()
    doc.add_heading("摘要",1)
    doc.add_paragraph("本次试验登记的有效样本共 578 台。")
    body = ("巡检记录由各个区域的值班人员逐项填写，原始表格保存在项目档案内。"
            "试验期间，设备按规定间隔记录读数，交接人员在巡检结束后完成核对。"
            "出现读数缺失时，值班人员查阅设备记录并注明缺失原因。")
    for n in range(paragraphs):
        if not n%50:
            doc.add_heading(f"第 {n//50+1} 部分  巡检记录",1)
        suffix="本区域采集频律按试验计划执行。" if n==paragraphs//2 else ""
        doc.add_paragraph(f"检查段落{n:06d}。" + body * 12 + suffix)
    doc.add_heading("附录 统计口径",1)
    doc.add_paragraph("复核汇总后，有效样本共 568 台。")
    from io import BytesIO
    source=BytesIO()
    doc.save(source)
    with ZipFile(source) as raw, ZipFile(path,"x") as stable:
        for name in sorted(raw.namelist()):
            stable.writestr(ZipInfo(name,date_time=(2026,12,26,0,0,0)),raw.read(name),compress_type=ZIP_DEFLATED)
    return sum(len(p.text) for p in doc.paragraphs)


def check(out,quantum,limit):
    out.mkdir(parents=True,exist_ok=False)
    calls=[]
    seen = Counter()
    lock=threading.Lock()
    active=peak=0
    context_hit=False

    def blocked(*args,**kwargs):
        raise AssertionError("unexpected network call")

    def completion(self,model_config_id,payload):
        nonlocal active,peak,context_hit
        content=json.loads(payload["messages"][1]["content"])
        main="\n".join(u["text"] for u in content["units"])
        context="\n".join(u["text"] for u in content.get("context",[]))
        assert len(main)<=12100 and len(context)<=1810
        with lock:
            active+=1
            peak=max(peak,active)
            if "568 台" in main and "578 台" in context:
                context_hit=True
            seen.update(re.findall(r"检查段落(\d{6})",main))
            calls.append([len(content["units"]),len(main),len(context)])
        try:
            time.sleep(.012)
            return {"content":'{"findings":[]}'}
        finally:
            with lock:
                active-=1

    with TemporaryDirectory(prefix="review-volume-") as d:
        store=Store(Path(d)/"s")
        svc=SnapshotService(store)
        svc.create_project("volume")
        path=out/"长稿-合成巡检.docx"
        size=generate(path,quantum)
        profile=adapters.register_session_model("http://127.0.0.1:1","in-memory-only","")
        t,_=svc.create_review("volume","one",str(path.resolve()),profile,model_call_limit=limit)
        svc.record_doc_history(t)
        started=time.monotonic()
        with patch.object(socket.socket,"connect",blocked), patch.object(adapters.LocalModelGateway,"complete",completion):
            result=Orchestrator(store).start_review("volume",t["taskId"])
            elapsed=time.monotonic()-started
            assert len(calls)<=limit
            assert result["status"] in ("completed","partial")
            assert all(v==1 for v in seen.values())
            assert set(seen)=={f"{n:06d}" for n in range(len(seen))}
            assert result["coverage"]["modelReview"]["calls"]==len(calls)
            assert result["coverage"]["modelCallLimit"]==limit
            assert len(list(store.results_dir("volume").glob("*.json")))==1
            assert sum(x["eventType"]=="results_finalized" for x in result["events"])==1
            assert sum(f["ruleId"]=="AI04-CROSS-VALUE" and len(f["related"])>=1 for f in result["findings"])==1
            assert sum(f["ruleId"]=="AI02-SUSPICIOUS-WORD" for f in result["findings"])==1
            if len(seen)==quantum:
                assert result["status"]=="completed" and context_hit
            else:
                assert result["status"]=="partial" and len(calls)==limit and "上限" in result["restrictedNote"]
            count=len(calls)
            for fmt,export in (("xlsx",export_to_xlsx),("docx",export_to_docx)):
                export(store,"volume",t["taskId"],result["resultId"],"standard",str((out/("审查清单."+fmt)).resolve()))
            assert count==len(calls)
            assert hashlib.sha256(path.read_bytes()).hexdigest()==t["sourceSha256"]
            summary={k:result[k] for k in ["projectId","taskId","resultId","documentVersion","status","sourceSha256","restrictedNote"]}
            summary.update(executedAt=datetime.now(timezone.utc).isoformat(),fixtureChars=size,markers=quantum,
                           submittedMarkers=len(seen),backendSeconds=round(elapsed,3),callingMode="in-memory synthetic",
                           networkCalls=0,attemptLimit=limit,requests=count,maxConcurrent=peak,embeddedRuntime=IN_APP,
                           lastGroupRecallsAbstract=context_hit,additionalCallsForExports=len(calls)-count,
                           chapters=result["coverage"]["chapterReview"],findings=result["findings"])
            (out/"verification.json").write_text(json.dumps(summary,ensure_ascii=False,indent=2))
            print(json.dumps({k:v for k,v in summary.items() if k not in ("chapters","findings")},ensure_ascii=False))


if __name__=="__main__":
    cli=argparse.ArgumentParser()
    cli.add_argument("--output",required=True,type=Path)
    cli.add_argument("--paragraphs",type=int,default=1000)
    cli.add_argument("--limit",choices=(24,96,240),type=int,default=240)
    a=cli.parse_args()
    if not __debug__ or not 100<=a.paragraphs<=2000:
        raise SystemExit("Run with assertions enabled, between 100 and 2000 paragraphs.")
    check(a.output.resolve(),a.paragraphs,a.limit)
