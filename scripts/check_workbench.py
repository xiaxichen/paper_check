"""Workbench integration check with a private, temporary store and generated reports.

Default: local rules and a local fake model only. With --deepseek, getpass
prompts for the API key. Only two short synthetic reports enable that model.
"""
import argparse
import getpass
import hashlib
import http.client
from urllib.parse import urlsplit
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import ExitStack, contextmanager
from unittest.mock import patch

from docx import Document
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
EMBEDDED = Path(sys.executable).resolve().parents[1]
IN_APP = EMBEDDED.parts[-3:] == ("Contents","Resources","python")
PROGRAM = EMBEDDED/"lib/python3.12/site-packages" if IN_APP else ROOT/"papercheck"
if IN_APP:
    assert sys.flags.isolated and sys.dont_write_bytecode
    os.environ["PAPERCHECK_OCR_HELPER"] = str(EMBEDDED.parents[1]/"MacOS/PapercheckOCR")
else:
    sys.path.insert(0,str(PROGRAM))
import server
assert Path(server.__file__).resolve().is_relative_to(PROGRAM)
from server.app import make_handler
from server.adapters import LocalModelGateway
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


@contextmanager
def listen(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval":0.05}, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(5)


class DemoModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_GET(self):
        data = json.dumps({"data":[{"id":"test-model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if req.get("messages") == [{"role": "user", "content": "Reply OK."}]:
            data = json.dumps({"choices":[{"message":{"content":"OK"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        data = json.loads(req["messages"][-1]["content"])
        units = data["units"]
        claims = [u for u in units if "分配" in u["text"]]
        def evidence(c):
            return {"id": c["id"], "quote": c["text"]}
        rows = []
        if len(claims) == 2 and "出生月份" in claims[1]["text"]:
            rows.append({"source":evidence(claims[0]), "related":[evidence(claims[1])],
                         "reason":"分配方法前后不一致，请核对。", "category":"前后矛盾"})
        weight = [u for u in units if "基线体重" in u["text"]]
        if len(weight)==2 and "均由受试者自行填报" in weight[1]["text"]:
            rows.append({"source":evidence(weight[0]),"related":[evidence(weight[1])],
                         "reason":"同一批基线体重在分析和附录中记载的来源不同，请核对。","category":"前后矛盾"})
        texts = {unit["id"]: unit["text"] for unit in units}
        receipts = [{"id": t["id"], "verdict": "clear",
                     "evidence": [{"id": key, "quote": texts[key]} for key in t["refs"]]} for t in data["targets"]]
        result = {"batch": data["batch"], "receipts": receipts, "findings": rows}
        body = json.dumps({"choices":[{"message":{"content":json.dumps(result, ensure_ascii=False)}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def check_files(output, label, count):
    table = Document(output/(label+".docx")).tables[1]
    docx = [[c.text for c in row.cells] for row in table.rows]
    book = load_workbook(output/(label+".xlsx"),read_only=True)
    try:
        xlsx = [[str(x or "") for x in row[:7]] for row in book.active.values]
        header = next(i for i, row in enumerate(xlsx) if row[0]=="序号")
        assert len(docx) == count+1 and docx == xlsx[header:]
    finally:
        book.close()


def main():
    assert __debug__, "Run with assertions enabled"
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deepseek",action="store_true")
    parser.add_argument("--clinical",action="store_true",
                        help="Include the PPK/PBPK source comparison in the same two synthetic documents.")
    parser.add_argument("--output",type=Path)
    parser.add_argument("--playwright",default=str(Path.home()/".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright"))
    parser.add_argument("--chromium",default="")
    args=parser.parse_args()
    out = args.output.resolve() if args.output else Path(tempfile.mkdtemp(prefix="workbench-proof-"))
    if args.output:
        out.mkdir(parents=True,exist_ok=False)
    chromium = args.chromium
    if not chromium:
        cached = list((Path.home()/"Library/Caches/ms-playwright").glob("chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))
        chromium = str(cached[-1]) if cached else ""
    browser_env = {k:os.environ[k] for k in ("HOME","PATH","LANG","TMPDIR","USER") if k in os.environ}
    live = args.deepseek
    with tempfile.TemporaryDirectory(prefix="papercheck-ui-") as temp, ExitStack() as stack:
        temporary = Path(temp)
        browser_env.update(HOME=temp, CFFIXED_USER_HOME=temp, TMPDIR=temp)
        for letter in ("A","B"):
            shutil.copyfile(ROOT/"tests/fixtures/lighting"/("园区照明跟踪报告-"+letter+".pdf"),temporary/(letter+".pdf"))
        for i in [0,1]:
            report = Document()
            report.add_heading("合成研究报告", level=1)
            report.add_paragraph("本研究仅设两个组，所有受试者只分组一次。")
            report.add_heading("研究设计",level=2)
            report.add_paragraph("所有受试者的分配均由中心计算机产生的随机序列决定。")
            report.add_heading("实际分组",level=2)
            report.add_paragraph("全部受试者均按出生月份的奇偶分配，未使用任何随机序列。" if i == 0
                                 else "各中心严格依照上述计算机随机序列分配受试者。")
            if args.clinical:
                report.add_heading("临床药理分析资料",level=2)
                report.add_paragraph("群体药代动力学（PPK）和生理药代动力学（PBPK）分析使用相同的受试者资料。")
                report.add_paragraph("两项分析中使用的全部基线体重均由研究中心在现场称量，未采用自报数据。")
                report.add_heading("附录 A　数据来源核查",level=2)
                report.add_paragraph("本次两项分析纳入的基线体重均由受试者自行填报，研究中心从未进行现场称量。" if i==0
                                     else "本次两项分析的基线体重均取自研究中心现场称量的登记表。")
            report.save(temporary/("control.docx" if i else "conflict.docx"))

        def checksums():
            return {p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in temporary.glob("*") if p.is_file()}

        before=checksums()
        if live:
            if not sys.stdin.isatty():
                raise SystemExit("请在交互式终端中提供密钥。")
            token=getpass.getpass("DeepSeek API key (hidden): ").strip()
            if not token:
                return 2
            endpoint="https://api.deepseek.com/v1"
        else:
            token="temporary-synthetic-key"
            endpoint="http://127.0.0.1:"+str(stack.enter_context(listen(DemoModel)))+"/v1"
        # Keep both lighting reports on a separate keyless loopback model.
        local_port=stack.enter_context(listen(DemoModel))
        local=f"http://127.0.0.1:{local_port}/v1"
        local_requests=[]
        store=Store(temporary/"store")
        svc=SnapshotService(store)
        results=ResultService(store)
        orch=Orchestrator(store,results)
        window=secrets.token_hex(32)
        port=stack.enter_context(listen(make_handler(svc,orch,PROGRAM/"frontend",results,desktop_session=window)))
        calls=0
        send = LocalModelGateway.complete
        requests=[]
        destination=urlsplit(endpoint)
        original_request=http.client.HTTPConnection.request

        def observe(connection,method,url,body=None,headers=None,**kwargs):
            if connection.host=="127.0.0.1" and connection.port==local_port:
                assert "Authorization" not in (headers or {})
                local_requests.append(method+" "+url)
                return original_request(connection,method,url,body,headers or {},**kwargs)
            if connection.host != destination.hostname or connection.port != (destination.port or 443):
                raise RuntimeError("Unexpected inference destination")
            if method=="GET" and url=="/v1/models" and not body:
                requests.append("catalog")
            elif method=="POST" and url=="/v1/chat/completions":
                messages=json.loads(body)["messages"]
                if messages==[{"role":"user","content":"Reply OK."}]:
                    requests.append("probe")
                elif len(messages)==2 and ("合成研究报告" in messages[1]["content"] or
                                            (not live and destination.hostname == "127.0.0.1")):
                    requests.append("review")
                else:
                    raise RuntimeError("Unexpected model data")
            else:
                raise RuntimeError("Unexpected inference path")
            return original_request(connection,method,url,body,headers or {},**kwargs)
        stack.enter_context(patch.object(http.client.HTTPConnection,"request",observe))

        def checked(gateway, config, payload):
            nonlocal calls
            from server.adapters import _resolve
            if _resolve(config).endpoint==local+"/chat/completions":
                return send(gateway, config, payload)
            # Only the synthetic allocation example is allowed in a live request.
            if live and (calls>=2 or "合成研究报告" not in payload["messages"][-1]["content"]):
                raise RuntimeError("Unexpected model input")
            calls+=1
            return send(gateway, config, payload)

        stack.enter_context(patch.object(LocalModelGateway,"complete",checked))
        command=["node",str(Path(__file__).with_suffix(".mjs")),str(port),str(temporary),
                 str(out),args.playwright,chromium]
        settings={"session":window,"local":local,"target":{"endpoint":endpoint,"key":token,
                  "model":"deepseek-flash" if live else "test-model"}}
        proc=subprocess.run(command, cwd=ROOT, env=browser_env,input=json.dumps(settings),
                            capture_output=True,text=True,timeout=240)
        if proc.returncode:
            print(proc.stderr.replace(token,"[redacted]").replace(window,"[redacted]")[-900:],file=sys.stderr)
            return 1
        measured=json.loads(proc.stdout)
        assert local_requests[0]=="GET /v1/models" and local_requests.count("POST /v1/chat/completions")>=2
        expected = 2 if live else 4  # local fixture includes a final consistency pass per report
        assert calls==expected and before==checksums() and requests==["catalog","probe"]+["review"]*expected
        assert not any(token.encode() in p.read_bytes() for p in (temporary/"store").rglob("*") if p.is_file())
        check_files(out,"rules",measured["standard"])
        check_files(out,"semantic",measured["modelCount"])
        checked=[]
        for task in svc.load_tasks(next(iter(store.load_registry()))):
            if task.get("originalName") not in ("conflict.docx","control.docx"):
                continue
            model=task.get("coverage",{}).get("modelReview",{})
            if not model.get("calls"):
                continue
            checked.append({k:task.get(k) for k in ("taskId","documentVersion","resultId","status",
                                                     "originalName","sourceSha256","findings")})
            checked[-1]["modelReview"]=model
        assert len(checked)==2 and all(r["status"]=="completed" for r in checked)
        for path in (temporary/"conflict.docx",temporary/"control.docx"):
            shutil.copyfile(path,out/path.name)
        (out/"model-receipts.json").write_text(json.dumps(checked,ensure_ascii=False,indent=2))
        measured.update(model="deepseek-flash" if live else "synthetic",modelRequests=calls,
                        clinicalComparison=args.clinical,localModelRequests=len(local_requests)-1,
                        service=server.__version__,embeddedRuntime=IN_APP,
                        preflightCatalogRequests=requests.count("catalog"),
                        preflightWithoutReport=requests.count("probe"),
                        originalUnchanged=True,sameSevenColumns=True, keyInStore=False)
        record=json.dumps(measured,ensure_ascii=False,indent=2)
        (out/"results.json").write_text(record+"\n",encoding="utf-8")
        if args.clinical:
            source_claims=[r["findings"] for r in checked if r["originalName"]=="conflict.docx"][0]
            anchor_sets=[" ".join(e["excerpt"] for e in (f["source"],*f["related"]))
                         for f in source_claims if f["ruleId"]=="MODEL-SEMANTIC"]
            assert any("体重" in t and "称量" in t and "自行填报" in t for t in anchor_sets)
            assert any("随机序列" in t and "出生月份" in t for t in anchor_sets)
        print(record)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
