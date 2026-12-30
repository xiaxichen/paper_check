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


sys.path.insert(0,str(Path(__file__).resolve().parent))
from materials_flow import service, ROOT, SyntheticModel, acknowledged
from material_cases import word, workbook


class LocalStandIn(SyntheticModel):
    """Simulate explicit per-round opinions on the selected five cell coordinates."""
    def do_POST(self):
        assert self.path=="/v1/chat/completions" and "Authorization" not in self.headers
        body=json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"]=="case-check"
        if body["messages"]==[{"role":"user","content":"Reply OK."}]:
            text="OK"
            self.server.calls.append("probe")
        else:
            data=json.loads(body["messages"][-1]["content"])
            phase=data["targets"][0]["kind"]
            self.server.calls.append(phase)
            issues,rows=[],[]
            if phase=="relation":
                sheet=next(u for u in data["units"] if u.get("cellQuotes",{}).get("1")=="CL-101")
                target=next(t["id"] for t in data["targets"] if sheet["id"] in t["refs"])
                issues.append(target)
                columns = [2,4,5,6] if sheet["cellQuotes"]["2"]=="108" else [3,4,5]
                for col in columns:
                    key={2:"共纳入",3:"完成研究",4:"筛选人数",5:"脱落人数",6:"建模集人数"}[col]
                    line=next(u for u in data["context"] if key in u["text"])
                    value=sheet["cellQuotes"][str(col)]
                    rows.append(dict(category="记录核查",severity="Error",minTier="standard",targetId=target,
                                     source=dict(id=line["id"],quote=line["text"]),reason=key+"需要核对。",
                                     related=[dict(id=sheet["id"],column=col,quote=value)]))
            text=acknowledged(data,rows,issues)
        self._reply({"choices":[dict(finish_reason="stop",message=dict(content=text))]})


def sample(folder, revision, *, report=None):
    folder.mkdir()
    claim = [
        "研究编号 CL-101。","研究结果","本研究共纳入118例受试者。",
        "完成研究的人数为105例。","筛选人数为126例。","脱落人数为6例。","建模集人数为103例。",
        "入组统计见附表.xlsx。","研究结论","FIRSTSTUDY。"
    ]
    columns = ["研究编号","纳入人数（例）","完成研究人数（例）","筛选人数（例）","脱落人数（例）","建模集人数（例）"]
    rows = [columns,["CL-101",108,105,128,4,98]]
    if revision:
        rows = [columns,["CL-101",118,100,129,4,None]]
    # Only the workbook changes in this scenario. Re-serialising identical
    # Word content can change the ZIP timestamps and create a second version.
    if report is None:
        report = word("临床试验报告",claim)
    (folder/"临床试验报告.docx").write_bytes(report)
    (folder/"附表.xlsx").write_bytes(workbook(rows))
    return report


def run(args):
    args.output.mkdir(exist_ok=False,parents=True,mode=0o700)
    with TemporaryDirectory(prefix="cmp-ui-") as tmp, ThreadingHTTPServer(("127.0.0.1",0),LocalStandIn) as model:
        base = Path(tmp).resolve()
        data,home,workspace = base/"data",base/"home",base/"合成试验项目"
        for d in (data,home,workspace):
            d.mkdir(mode=0o700)
        same_report = sample(base/"first",False)
        sample(base/"second",True,report=same_report)
        assert (base/"first"/"临床试验报告.docx").read_bytes() == (base/"second"/"临床试验报告.docx").read_bytes()
        assert (base/"first"/"附表.xlsx").read_bytes() != (base/"second"/"附表.xlsx").read_bytes()
        model.calls = []
        Thread(target=model.serve_forever,daemon=True).start()
        runs = {}
        for phase in ("first","reopen"):
            with service(data,home,args.app) as (port,session):
                options = dict(port=port,session=session,phase=phase,model=model.server_port,out=str(args.output),
                               root=str(base),pw=str(args.playwright),shell=str(args.shell),archive=True)
                env = {"HOME":str(home),"TMPDIR":str(home)+"/","CFFIXED_USER_HOME":str(home),
                       "LANG":"en_US.UTF-8","PATH":os.environ["PATH"]}
                result = subprocess.run(["node", ROOT/"tests/round_diff_flow.mjs"],input=json.dumps(options),
                                        text=True,capture_output=True,timeout=100,env=env)
                if result.returncode:
                    print(result.stderr.replace(session,"[session]")[-1600:],file=sys.stderr)
                    raise RuntimeError("comparison GUI failed in "+phase)
                runs[phase] = json.loads(result.stdout)
                assert sorted(model.calls)==sorted(["catalog","probe"]+2*["main","material","relation","synthesis"]),model.calls
        model.shutdown()
        assert runs["first"]["counts"]==runs["reopen"]["counts"]
        assert len(list((workspace/"审查结果").glob("*/*.xlsx")))==2
        assert len(list((workspace/"审查结果").glob("*/*.docx")))==2
        assert (workspace/"项目资料"/"临床试验报告.docx").read_bytes() == same_report
        assert not (workspace/"项目资料"/"修订版 2"/"临床试验报告.docx").exists()
        assert (workspace/"项目资料"/"附表.xlsx").read_bytes()==(base/"first"/"附表.xlsx").read_bytes()
        assert (workspace/"项目资料"/"修订版 2"/"附表.xlsx").read_bytes()==(base/"second"/"附表.xlsx").read_bytes()
        runs.update(modelCalls=model.calls,automaticPairs=2,source="bundle" if args.app else "workspace")
        (args.output/"results.json").write_text(json.dumps(runs,indent=2,ensure_ascii=False)+"\n")
        print("PASS",runs["source"],"change, retained, old-only and new-only, four anchors, two preserved versions and offline restart")


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    for arg in ("output","playwright","shell"):
        parser.add_argument(arg,type=Path)
    parser.add_argument("--app",type=Path)
    run(parser.parse_args())
