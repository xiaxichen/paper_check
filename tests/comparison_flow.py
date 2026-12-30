"""Exercise the actual HTML, service, downloads and history with a loopback model."""
import argparse
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread

from docx import Document
from openpyxl import load_workbook

sys.path.insert(0,str(Path(__file__).resolve().parent))
from materials_flow import acknowledged, service, SyntheticModel, ROOT
from material_cases import word, archive


class LocalStandIn(SyntheticModel):
    def do_POST(self):
        assert self.path=="/v1/chat/completions" and "Authorization" not in self.headers
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"]=="case-check"
        if body["messages"]==[{"role":"user","content":"Reply OK."}]:
            self.server.calls.append("probe")
            text = "OK"
        else:
            raw = body["messages"][-1]["content"]
            assert "/Users/" not in raw and "previewId" not in raw
            markers = [s for s in ("FIRSTSTUDY","SECONDSTUDY") if s in raw]
            data = json.loads(raw)
            if data.get("task")=="compare_reports":
                assert len(markers)==2
                self.server.calls.append("comparison")
                def quote(side,needle):
                    row=next(r for r in data[side] if needle in r["text"])
                    return {"id":row["id"],"quote":row["text"]}
                rows=[dict(kind="findings",category="前后矛盾",severity="Error",minTier="standard",
                           reason=f"两份合成报告的{label}人数不一致，请核对。",
                           evidence=[quote(side, label) for side in ("L","R")])
                      for label in ("入组","完成研究")]
                verified=dict(batch=data["batch"],outcome="checked",checked=rows[0]["evidence"],items=rows)
                self._reply({"choices":[dict(finish_reason="stop",message=dict(content=json.dumps(verified,ensure_ascii=False)))]})
                return
            if data["targets"][0]["kind"] == "synthesis":
                assert len(markers) <= 1
                self.server.calls.append("synthesis")
            else:
                assert len(markers)==1
                self.server.calls.extend(markers)
            text = acknowledged(data)
        self._reply({"choices":[{"finish_reason":"stop","message":{"content":text}}]})


def report(n,k,marker):
    return word("临床试验报告",["研究编号 CL-101。","本研究为合成审查样本。","研究结果",
                f"同一批受试者最终入组 {n} 例。",f"同一批受试者完成研究 {k} 例。",
                "研究结论",marker+"。"])


def verify_pair(files,tier="严格"):
    doc = Document(next(p for p in files if p.suffix==".docx"))
    rows = [[c.text for c in r.cells] for r in doc.tables[-1].rows]
    book = load_workbook(next(p for p in files if p.suffix==".xlsx"), read_only=True)
    all_rows = [[str(x or "") for x in r] for r in book.active.values]
    book.close()
    assert tier in str(all_rows[:7]) and tier in str([[c.text for c in row.cells] for row in doc.tables[0].rows])
    assert len(rows)==3 and all(len(row)==7 and row in all_rows for row in rows)
    assert all(text in str(rows) for text in ["118","108","105","100","临床报告.docx","试验报告.docx"])
    return rows


def run(args):
    args.output.mkdir(exist_ok=False,parents=True,mode=0o700)
    with TemporaryDirectory(prefix="cmp-ui-") as tmp, ThreadingHTTPServer(("127.0.0.1",0),LocalStandIn) as model:
        base = Path(tmp).resolve()
        data,home,workspace = base/"data",base/"home",base/"合成试验项目"
        for d in (data,home,workspace):
            d.mkdir(mode=0o700)
        (base/"两份报告.zip").write_bytes(archive({"临床报告.docx":report(118,105,"FIRSTSTUDY"),
                                               "试验报告.docx":report(108,100,"SECONDSTUDY")}))
        model.calls = []
        Thread(target=model.serve_forever,daemon=True).start()
        runs = {}
        for phase in ("first","reopen"):
            with service(data,home,args.app) as (port,session):
                options = dict(port=port,session=session,phase=phase,model=model.server_port,out=str(args.output),
                               root=str(base),pw=str(args.playwright),shell=str(args.shell),archive=True)
                env = {"HOME":str(home),"TMPDIR":str(home)+"/","CFFIXED_USER_HOME":str(home),
                       "LANG":"en_US.UTF-8","PATH":os.environ["PATH"]}
                result = subprocess.run(["node", ROOT/"tests/comparison_flow.mjs"],input=json.dumps(options),
                                        text=True,capture_output=True,timeout=100,env=env)
                if result.returncode:
                    print(result.stderr.replace(session,"[session]")[-1600:],file=sys.stderr)
                    raise RuntimeError("comparison GUI failed in "+phase)
                runs[phase] = json.loads(result.stdout)
                assert sorted(model.calls)==sorted(["catalog","probe","FIRSTSTUDY","SECONDSTUDY","synthesis","synthesis","comparison"]),model.calls
        model.shutdown()
        assert runs["first"]["group"]==runs["reopen"]["group"]
        auto = workspace/"审查结果"
        assert len(list(auto.glob("*/*.xlsx")))==len(list(auto.glob("*/*.docx")))==3
        published, = [f for f in auto.iterdir() if "互查" in f.name]
        strict = verify_pair(list(args.output.glob("互查.*")))
        assert strict==verify_pair(list(published.iterdir()))
        assert strict==verify_pair(list(args.output.glob("手动标准.*")),"标准")
        runs.update(modelCalls=model.calls,automaticPairs=3,manualRows=2,columns=7,
                    source="bundle" if args.app else "workspace")
        (args.output/"results.json").write_text(json.dumps(runs,indent=2,ensure_ascii=False)+"\n")
        print("PASS",runs["source"],"two confirmed manuscripts, two conflicts, strict full downloads, original evidence and restart")


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    for arg in ("output","playwright","shell"):
        parser.add_argument(arg,type=Path)
    parser.add_argument("--app",type=Path)
    run(parser.parse_args())
