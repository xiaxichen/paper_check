"""Repeatable, synthetic-only loopback benchmark. No saved model or user documents."""
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import Thread
from time import perf_counter
import argparse
import json
import sys

ROOT = Path(__file__).resolve().parents[1]


def trial(args):
    home = Path(args.source).resolve() if args.source else ROOT
    sys.path[:0] = [str(home/"papercheck"), str(home/"tests")]
    from server import adapters
    from server.orchestrator import Orchestrator
    from test_material_review import intake
    from server.exporter import export_to_docx, export_to_xlsx
    if not args.source:
        from server.review_scope import scope
        from test_full_review import sample
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    requests = []

    class Local(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            assert not self.headers.get("Authorization")
            chat = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            body = json.loads(chat["messages"][1]["content"])
            requests.append(body)
            reply = {"findings": []}
            if "targets" in body:
                texts = {u["id"]: u["text"] for u in body["units"]}
                reply.update(batch=body["batch"], receipts=[dict(id=t["id"], verdict="clear",
                    evidence=[dict(id=k, quote=texts[k]) for k in t["refs"]])
                    for t in body["targets"] if not (self.server.omit and t["id"]=="R1_12")])
            data = json.dumps({"choices":[dict(message={"content":json.dumps(reply,ensure_ascii=False)},
                                               finish_reason="stop")]},ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Length",str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    runs = []
    with ThreadingHTTPServer(("127.0.0.1",0), Local) as server:
        pid = "session-" + "b"*32
        adapters._activate_profile(pid, replace(adapters._profile(f"http://127.0.0.1:{server.server_port}/v1",
                                                                   "coverage-test",""),verified=True))
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            cases = ["原值", "改动", "还原"] + (["缺号"] if not args.source else [])
            for case in cases:
                d = out / "合成样本" / case
                if not args.source:
                    d.mkdir(parents=True, exist_ok=True)
                    for name, data in sample(case == "改动").items():
                        (d/name).write_bytes(data)
                entries = {name:(d/name).read_bytes() for name in ["合成报告.docx", "合成佐证.xlsx"]}
                server.omit = case=="缺号"
                durations = []
                for i in range(1 if server.omit else 3):
                    with TemporaryDirectory() as scratch:
                        requests.clear()
                        plan = {"main":"合成报告.docx","references":["合成佐证.xlsx"],
                                "modelCallLimit":24 if args.source else "all"}
                        service, (task,) = intake(Path(scratch),entries,[plan],config=pid)
                        start = perf_counter()
                        if not args.source:
                            options = {"projectId":"pilot","taskId":task["taskId"]}
                            view = scope(service, options)
                            scope(service, dict(options, fingerprint=view["fingerprint"]), authorize=True)
                        t = Orchestrator(service.store).start_review("pilot",task["taskId"])
                        durations.append(round((perf_counter()-start)*1000,1))
                        assert t["status"] in ("partial","completed")
                        if not args.source and i==0:
                            for fmt, export in (("xlsx",export_to_xlsx),("docx",export_to_docx)):
                                dest = out/"双格式报告"/(case+"核对结果."+fmt)
                                dest.parent.mkdir(exist_ok=True)
                                export(service.store,"pilot",task["taskId"],t["resultId"],"strict",str(dest))
                scope_report = t["coverage"].get("fullReview",{})
                target = [r for r in scope_report.get("items", []) if r["id"]=="R1_12"]
                refs = {row["id"]:len(row["text"]) for body in requests
                        for row in body["units"]+body.get("context",[]) if row["id"].startswith("M")}
                run = dict(case=case, calls=len(requests), ms=durations, medianMs=median(durations),
                           sentMaterial=refs, status=t["status"], groups=scope_report.get("groups"),
                           issues=[{"rule":x["ruleId"],"reason":x["reason"],
                                    "source":x["source"].get("positionText"),"related":[y.get("positionText")
                                    for y in x["related"]]} for x in t["findings"]],
                           target=[{k:v for k,v in item.items() if k not in ("sources","diagnostic")} for item in target],
                           requests=[[x["id"] for x in body.get("targets",[])] for body in requests])
                print(case, run["status"],len(refs),run["calls"],run["medianMs"],len(run["issues"]))
                if not args.source:
                    assert len(refs)==15 and refs["M1R12"]==905
                    assert len(run["issues"])==int(case=="改动")
                    assert target[0]["status"] == ("pending" if server.omit else "confirmed")
                runs.append(run)
        finally:
            server.shutdown()
            adapters._forget_profile(pid)
    (out/("1027.json" if args.source else "3029.json")).write_text(json.dumps(runs,ensure_ascii=False,indent=2))


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--source",help="Path to a frozen, source-only 1027 checkout, after the full run.")
    trial(parser.parse_args())
