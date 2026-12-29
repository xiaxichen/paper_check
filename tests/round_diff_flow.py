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
from materials_flow import service, ROOT
from comparison_flow import LocalStandIn
from material_cases import word, workbook


def sample(folder, revision):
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
    (folder/"临床试验报告.docx").write_bytes(word("临床试验报告",claim))
    (folder/"附表.xlsx").write_bytes(workbook(rows))


def run(args):
    args.output.mkdir(exist_ok=False,parents=True,mode=0o700)
    with TemporaryDirectory(prefix="cmp-ui-") as tmp, ThreadingHTTPServer(("127.0.0.1",0),LocalStandIn) as model:
        base = Path(tmp).resolve()
        data,home,workspace = base/"data",base/"home",base/"合成试验项目"
        for d in (data,home,workspace):
            d.mkdir(mode=0o700)
        sample(base/"first",False)
        sample(base/"second",True)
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
                assert sorted(model.calls)==sorted(["catalog","probe","FIRSTSTUDY","FIRSTSTUDY"]),model.calls
        model.shutdown()
        assert runs["first"]["counts"]==runs["reopen"]["counts"]
        assert len(list((workspace/"审查结果").glob("*/*.xlsx")))==2
        assert len(list((workspace/"审查结果").glob("*/*.docx")))==2
        assert (workspace/"项目资料"/"附表.xlsx").read_bytes()==(base/"first"/"附表.xlsx").read_bytes()
        assert (workspace/"项目资料"/"修订版 2"/"附表.xlsx").read_bytes()==(base/"second"/"附表.xlsx").read_bytes()
        runs.update(modelCalls=model.calls,automaticPairs=2,source="bundle" if args.app else "workspace")
        (args.output/"results.json").write_text(json.dumps(runs,indent=2,ensure_ascii=False)+"\n")
        print("PASS",runs["source"],"all five statuses, four anchors, two preserved versions and offline restart")


if __name__=="__main__":
    parser = argparse.ArgumentParser()
    for arg in ("output","playwright","shell"):
        parser.add_argument(arg,type=Path)
    parser.add_argument("--app",type=Path)
    run(parser.parse_args())
