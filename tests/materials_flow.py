"""Run the production service and GUI with two synthetic studies and an offline model.
No system profiles, external requests or test keys are used. Use a fresh output directory.
"""
from __future__ import annotations
import argparse
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from docx import Document
from openpyxl import load_workbook
sys.path.insert(0,str(Path(__file__).parent))
from material_cases import issue_fixture

ROOT=Path(__file__).resolve().parents[1]


def acknowledged(data, findings=(), issues=()):
    """Only fixtures. Confirm the exact IDs and texts delivered by the loopback server."""
    units = {u["id"]: u["text"] for u in data["units"]}
    receipts = [{"id": t["id"], "verdict": "issue" if t["id"] in issues else "clear",
                 "evidence": [{"id": k, "quote": units[k]} for k in t["refs"]]} for t in data["targets"]]
    return json.dumps({"batch": data["batch"], "findings": findings, "receipts": receipts,
                       "keepIds":[r["id"] for r in data.get("priorFindings",[])]}, ensure_ascii=False)


class SyntheticModel(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def _reply(self,payload):
        body=json.dumps(payload,ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type","application/json")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        assert self.path=="/v1/models" and not self.headers.get("Authorization")
        self.server.calls.append("catalog")
        self._reply({"data":[]})

    def suggestions(self, data):
        """The optional request sees selected names and excerpts only, before review."""
        assert set(data) == {"task","batch","files"} and len(data["files"]) == 5
        rows = data["files"]
        assert len({row["id"] for row in rows}) == len(rows)
        assert all(set(row) == {"id","name","text"} and 0 < len(row["text"]) <= 600
                   and "/" not in row["name"] and "\\" not in row["name"] for row in rows)
        assert not any(key in str(data) for key in ("项目资料/", "01-临床/", "02-药理/", "02-补交佐证/"))
        shared, = [r for r in rows if r["name"] == "共用说明.docx" and "符合本研究纳入条件" in r["text"]]
        references = {}
        for study in ("CL-101","PK-202"):
            report, = [r for r in rows if study in r["text"] and "本研究共纳入" in r["text"]]
            sheet, = [r for r in rows if study in r["text"] and r["name"] == "附表.xlsx"]
            references[report["id"]] = [
                {"id":sheet["id"],"reason":"表中研究编号与本稿一致。"},
                {"id":shared["id"],"reason":"两稿均引用该入组人数定义。"}]
        self.server.calls.append("suggest_materials")
        return {"batch":data["batch"],"files":[
            {"id":r["id"],"role":"report" if r["id"] in references else "support",
             "reason":"有独立的研究对象、结果和结论。" if r["id"] in references else "提供人数统计或指标说明。",
             "references":references.get(r["id"],[])} for r in rows]}

    def do_POST(self):
        assert self.path=="/v1/chat/completions" and "Authorization" not in self.headers
        body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"]=="case-check" and not {"thinking","reasoning_effort"} & body.keys()
        if body["messages"]==[{"role":"user","content":"Reply OK."}]:
            reply="OK"
            self.server.calls.append("probe")
        else:
            raw=body["messages"][-1]["content"]
            assert not any(tag in str(body) for tag in (self.server.private_root, "/Users/", "previewId",
                                                        "pc_session=", "snapshotPath","说明.txt"))
            data=json.loads(raw)
            if data.get("task") == "suggest_materials":
                proposal = self.suggestions(data)
                self._reply({"choices":[{"finish_reason":"stop","message":{"content":json.dumps(proposal)}}],
                             "usage":{"prompt_tokens":248,"completion_tokens":72,"total_tokens":320}})
                return
            phase = data["targets"][0]["kind"]
            assert phase in {"main","material","relation","synthesis"}
            assert all(t["kind"] == phase for t in data["targets"])
            assert ("CL-101" in raw) != ("PK-202" in raw)
            clinical = "CL-101" in raw
            study, expected, observed = ("clinical","118","108") if clinical else ("ppk","72","72")
            assert ("02-药理" if clinical else "01-临床") not in raw
            if phase in ("main","relation","synthesis"):
                source, = [u for u in data["units"] + data["context"] if "本研究共纳入" in u["text"]]
                assert source["id"].startswith("U") and expected in source["text"]
            if phase in ("material","relation"):
                sheet, = [u for u in data["units"] if u.get("cellQuotes",{}).get("2")==observed]
                assert sheet["id"].startswith("M") and "B2" in sheet["position"]
                assert ("CL-101" if clinical else "PK-202") in sheet["text"]
                assert any("符合本研究纳入条件" in u["text"] for u in data["units"])
            reply = self.server.respond(data)["content"]
            rows = json.loads(reply)["findings"]
            assert len(rows) == int(clinical and phase=="relation")
            if rows:
                assert rows[0]["source"]["id"] == source["id"]
                assert rows[0]["related"] == [{"id":sheet["id"],"column":2,"quote":"108"}]
            self.server.calls.append(study+"."+phase)
        self._reply({"choices":[{"finish_reason":"stop","message":{"content":reply}}]})


@contextmanager
def service(data, home, app):
    if app:
        host=app/"Contents/Resources/python/bin/python3.12"
        command=[host,"-IB","-m","server.app"]
    else:
        command=[sys.executable,"-EsB","-m","server.app"]
    env={"PATH":"/usr/bin:/bin:/usr/sbin:/sbin","LANG":"en_US.UTF-8",
         "HOME":str(home),"CFFIXED_USER_HOME":str(home),"TMPDIR":str(home)+"/"}
    with (home/"service.log").open("w+b") as log:
        child=subprocess.Popen([*command,"--private-desktop","--root",data,"--port","0"],
            cwd=home if app else ROOT/"papercheck",env=env,stdin=subprocess.PIPE,stderr=subprocess.PIPE,
            stdout=subprocess.DEVNULL)
        session=secrets.token_hex(32)
        try:
            child.stdin.write(session.encode()+b"\n")
            child.stdin.close()
            while True:
                line=child.stderr.readline()
                if not line:
                    raise RuntimeError("local test service did not start")
                match=re.search(rb"listening on http://127.0.0.1:(\d+)",line)
                if match:
                    break
            reader=Thread(target=lambda:log.write(child.stderr.read()),daemon=True)
            reader.start()
            port=int(match[1])
            assert port>1024 and port!=8765
            yield port,session
            conn=HTTPConnection("127.0.0.1",port,timeout=10)
            conn.request("POST","/api/desktop/shutdown",b"{}",{"Cookie":"pc_session="+session,
                                                                "Content-Type":"application/json"})
            response=conn.getresponse()
            assert response.status==202 and json.loads(response.read())["accepted"]
            conn.close()
            assert child.wait(timeout=12)==0
            reader.join(5)
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=8)


def run(args):
    # Keep the shared service helper independent from this case's model.
    sys.path.insert(0,str(ROOT/"papercheck"))
    from records_3033 import result
    args.output.mkdir(mode=0o700,parents=True,exist_ok=False)
    with TemporaryDirectory(prefix="bundle-qa-") as temp, ThreadingHTTPServer(("127.0.0.1",0),SyntheticModel) as model:
        base=Path(temp).resolve()
        data=base/"storage"
        data.mkdir(mode=0o700)
        home=base/"user"
        home.mkdir()
        issue_fixture(base/"samples")
        if args.archive:
            (base/"合成试验项目").mkdir()
        files=base/"samples"/"项目文件夹"
        def fingerprint():
            return {p.relative_to(files).as_posix():sha256(p.read_bytes()).hexdigest()
                    for p in files.rglob("*") if p.is_file()}
        before=fingerprint()
        model.calls=[]
        model.respond=result
        model.private_root=str(base)
        Thread(target=model.serve_forever,daemon=True).start()
        results={}
        for phase in ("first","reopen"):
            with service(data,home,args.app) as (port,session):
                options=dict(port=port,session=session,phase=phase,model=model.server_port,out=str(args.output),
                             root=str(base),pw=str(args.playwright),shell=str(args.shell),archive=args.archive)
                local_env={"HOME":str(home),"TMPDIR":str(home)+"/","CFFIXED_USER_HOME":str(home),
                           "LANG":"en_US.UTF-8","PATH":os.environ["PATH"]}
                node=subprocess.run(["node",ROOT/"tests/materials_flow.mjs"],input=json.dumps(options),
                                    text=True,capture_output=True,timeout=140,env=local_env)
                if node.returncode:
                    print(node.stderr.replace(session,"[session]")[-950:],file=sys.stderr)
                    raise RuntimeError("Materials GUI failed during "+phase)
                results[phase]=json.loads(node.stdout)
            expected = ["catalog","probe","suggest_materials"] + [study+"."+step for study in ("clinical","ppk")
                                              for step in ("main","material","relation","synthesis")]
            assert model.calls == expected, model.calls
        model.shutdown()
        assert before==fingerprint()
        assert results["first"]["ids"]==results["reopen"]["ids"]
        if args.archive:
            work=base/"合成试验项目"
            copies=work/"项目资料"
            results_root=work/"审查结果"
            for path, digest in before.items():
                if path.endswith(".txt"):
                    continue
                sub="01-首次报告" if "报告." in path else "02-补交佐证"
                assert sha256((copies/sub/path).read_bytes()).hexdigest()==digest
            assert len(list(results_root.glob("*/*.docx")))==len(list(results_root.glob("*/*.xlsx")))==2
            raw=(work/".papercheck/index.json").read_text(encoding="utf8")
            index=json.loads(raw)
            assert len(index["results"])==2 and len(index["materials"])==5
            assert all(k not in raw for k in (str(base),session,"case-check","pc_session="))
            assert index["revision"]==3
            results["archive"]={"autoFiles":4,"revision":index["revision"],
                                "active":len(index["materials"]),"folders":sorted(p.name for p in results_root.iterdir())}
        for stem,count in (("临床",1),("药理",0)):
            doc=Document(args.output/(stem+".docx"))
            book=load_workbook(args.output/(stem+".xlsx"),read_only=True)
            assert "审查覆盖" in book.sheetnames and doc.tables[2].rows[0].cells[-1].text == "逐项确认"
            excel=[list(map(lambda c:str(c or ""),row)) for row in book.active.values]
            book.close()
            word=[[cell.text for cell in row.cells] for row in doc.tables[1].rows]
            assert len(word)==count+1
            for row in word:
                assert len(row)==7 and row in excel, (stem,str(row)[:135])
            if args.archive:
                auto_dir,=[p for p in results_root.iterdir() if ("临床试验" if count else "群体") in p.name]
                stored=Document(next(auto_dir.glob("*.docx")))
                assert word==[[c.text for c in r.cells] for r in stored.tables[1].rows]
                auto_book=load_workbook(next(auto_dir.glob("*.xlsx")),read_only=True)
                assert all(row in [list(map(lambda c:str(c or ""),r)) for r in auto_book.active.values] for row in word)
                auto_book.close()
            if count:
                assert all(t in str(word[-1]) for t in ["118","108","01-临床/附表.xlsx","入组统计!B2"])
        results.update(calls=model.calls, reports=2, originalsUnchanged=True, exportedFiles=4,
                       repeatedReviewRequests=0, testModel="temporary synthetic loopback",
                       runtime="embedded" if args.app else "workspace")
        (args.output/"results.json").write_text(json.dumps(results,indent=2,ensure_ascii=False)+"\n")
        print("PASS",results["runtime"],"2 reports, 4 outputs, full evidence, restart and scoped model contexts")


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output",type=Path)
    parser.add_argument("playwright",type=Path)
    parser.add_argument("shell",type=Path)
    parser.add_argument("--app",type=Path)
    parser.add_argument("--archive",action="store_true")
    run(parser.parse_args())
