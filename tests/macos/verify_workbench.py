"""Real desktop bridge integration, using only synthetic local files and an offline provider.

papercheck/.venv/bin/python -IB tests/macos/verify_workbench.py [--app PATH] [--proof] [--proof-dir NEW]
The test host is built without Desktop.swift, so a system prompt or a real
notification is never possible. The production WKWebView and service run intact.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
from itertools import groupby
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import time

from docx import Document
import pymupdf


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MAC = ROOT / "scripts/macos"
sys.path.insert(0, str(HERE))
from qa_support import compile_host, options, qa_app, save_proof

SAMPLES = [("甲","Alpha"),("乙","Beta"),("丙","Gamma"),("丁","Delta")]


class LocalModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        assert self.path == "/v1/models" and self.headers.get("Authorization") is None
        self.server.calls.append("probe")
        self.reply({"data":[{"id":"BridgeOffline"}]})

    def do_POST(self):
        assert self.path == "/v1/chat/completions" and self.headers.get("Authorization") is None
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert payload["model"] == "BridgeOffline"
        data = json.loads(payload["messages"][-1]["content"])
        units = data["units"]
        text = "\n".join(item["text"] for item in units)
        assert "/Users/" not in text and "/private/" not in text
        [sample] = [label for label, code in SAMPLES if "Bridge"+code in text]
        self.server.calls.append(sample)
        (self.server.work/f"arrived-{sample}").touch()
        # Control the ordering of backgrounding and the final review response.
        until = time.monotonic()+35
        while not (self.server.work/f"release-{sample}").exists():
            assert time.monotonic() < until, "fixture release timeout"
            time.sleep(.04)
        texts = {u["id"]: u["text"] for u in units}
        result = {"batch": data["batch"], "findings": [], "receipts": [
            {"id": t["id"], "verdict": "clear", "evidence": [{"id": k, "quote": texts[k]} for k in t["refs"]]}
            for t in data["targets"]]}
        self.reply({"choices":[{"message":{"content":json.dumps(result, ensure_ascii=False)}, "finish_reason":"stop"}]})


def prepare(work, embedded=False):
    for name in ("home","tmp","proof"):
        (work/name).mkdir(mode=0o700)
    if not embedded:
        (work/"papercheck").mkdir(mode=0o700)
        for name in ("server","frontend",".venv"):
            (work/"papercheck"/name).symlink_to(ROOT/"papercheck"/name)
    (work/("support/Papercheck" if embedded else "papercheck/data-user")).mkdir(mode=0o700, parents=True)
    return dict(HOME=str(work/"home"), CFFIXED_USER_HOME=str(work/"home"), TMPDIR=str(work/"tmp")+"/",
                LANG="en_US.UTF-8", PATH="/usr/bin:/bin:/usr/sbin:/sbin")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources():
    paths = [MAC/"Service.swift", MAC/"ReviewPage.swift", HERE/"Workbench.swift",
             HERE/"qa_support.py", Path(__file__).resolve()]
    for pattern in ("papercheck/frontend/index.html", "papercheck/frontend/*.css", "papercheck/frontend/*.js",
                    "papercheck/server/*.py", "papercheck/server/ai/*.py"):
        paths.extend(sorted(ROOT.glob(pattern)))
    return {str(file.relative_to(ROOT)): digest(file) for file in paths}


def verify_screenshot(path, row):
    # A hidden WebKit view can freeze a fade on its first frame even when DOM
    # geometry is correct. Inspect the actual card padding and surrounding mask.
    image = pymupdf.Pixmap(str(path))
    if row:
        width, height = row["viewport"]
        x, y, card_width, _ = row["card"]
        assert image.width * height == image.height * width
        padding = image.pixel(int((x + card_width/2) * image.width/width), int((y + 7) * image.height/height))
        mask = image.pixel(2, 2)
        assert min(padding[:3]) >= 245 and max(mask[:3]) < 190, (path.name, padding, mask)
    return {"size": [image.width, image.height], "sha256": digest(path)}


def verify(work, keep, app=None, proof_dir=None):
    initial = sources()
    env = prepare(work, embedded=app is not None)
    installed, runtime = qa_app(app, work, env, initial)
    if installed:
        packages = installed/"Contents/Resources/python/lib/python3.12/site-packages"
        for name, sha in initial.items():
            if name.startswith("papercheck/"):
                assert digest(packages/name.removeprefix("papercheck/")) == sha, name
    for sample, code in SAMPLES:
        doc = Document()
        doc.add_paragraph("这是一份离线合成报告，样本标识为 Bridge"+code+"。本次复核通过。。")
        doc.save(work/f"合成稿{sample}.docx")
    compile_host(work/"Workbench", runtime["targetArchitecture"], env)
    checks, calls, ledgers = [], {}, {}
    with ThreadingHTTPServer(("127.0.0.1",0),LocalModel) as model:
        assert model.server_port != 8765
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            # Start each first-use path with its own HOME, data store and browser.
            # No fixture modifies the preferences ledger or the production scripts.
            for scenario, expected in [("priority",["probe","甲","甲"]), ("review",["probe","甲","甲","乙","乙","丙","丁","丁"]),
                                       ("escape",[]), ("finish",[])]:
                folder, environment = work, env
                if scenario != "review":
                    folder = work / scenario
                    folder.mkdir(mode=0o700)
                    environment = prepare(folder, embedded=installed is not None)
                    if scenario == "priority":
                        shutil.copyfile(work/"合成稿甲.docx", folder/"合成稿甲.docx")
                model.calls, model.work = [], folder
                args = [work/"Workbench",folder,str(model.server_port),scenario]
                if installed:
                    args.append(installed)
                run = subprocess.run(args, cwd=folder, env=environment, timeout=100, text=True,
                                     stdin=subprocess.DEVNULL,stdout=subprocess.PIPE)
                print(run.stdout, end="", flush=True)
                run.check_returncode()
                passed = [line[5:].strip() for line in run.stdout.splitlines() if line.startswith("PASS ")]
                assert passed and all("/private/" not in line and "/Users/" not in line for line in passed)
                checks.extend(passed)
                calls[scenario] = model.calls
                assert calls[scenario] == expected, (scenario, calls[scenario])
                storage = folder/("support/Papercheck" if installed else "papercheck/data-user")
                assert not (storage/"model-profiles.json").exists()
                ledger = json.loads((storage/"review-activity.json").read_text())
                ledgers[scenario] = ledger
                assert ledger["tourSeen"] is (scenario != "priority")
                if scenario in ("escape","finish"):
                    assert not ledger["tracked"] and not ledger["notices"]
                    assert ledger["notifyOnFinish"] and not ledger["guideDismissed"]
                    assert not any(p.suffix in {".docx",".xlsx",".pdf"} for p in storage.rglob("*"))
                if scenario == "priority":
                    assert len(ledger["notices"]) == 1 and ledger["notices"][0]["read"]
                if scenario != "review":
                    for proof in (folder/"proof").iterdir():
                        assert proof.name.startswith("tour-") and proof.suffix in {".png",".json"}
                        shutil.copyfile(proof,work/"proof"/proof.name)
        finally:
            model.shutdown()
            thread.join()
    layout = []
    for name, expected in (("tour-layout", {"home", "small", "settings"}),
                           ("tour-context-layout", {"existing", "pending", "grant", "receipts", "status", "paused", "results", "evidence",
                                                    "inspect", "inspect-small", "history", "selection"})):
        steps = json.loads((work/"proof"/(name+".json")).read_text())
        flows = set()
        for prefix, rows in groupby(steps, lambda row: row["screenshot"].rsplit("-", 1)[0]):
            flow = prefix.removeprefix("tour-")
            assert flow not in flows, flow
            flows.add(flow)
            rows = list(rows)
            for index, row in enumerate(rows, 1):
                assert row["screenshot"] == f"{prefix}-{index}.png" and row["last"] == (index == len(rows))
                assert row["valid"] and row["controls"] and row["guarded"]
        assert expected <= flows, (expected - flows, name)
        layout.extend(steps)
    by_name = {row["screenshot"]: row for row in layout}
    assert len(by_name) == len(layout)
    screenshots = {path.name: verify_screenshot(path, by_name.get(path.name))
                   for path in sorted((work/"proof").glob("*.png"))}
    assert by_name.keys() <= screenshots.keys()
    ledger = ledgers["review"]
    assert len(ledger["notices"]) == 3 and all(n["read"] for n in ledger["notices"])
    assert ledger["tracked"] == [] and ledger["notifyOnFinish"] is False
    if installed:
        subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", installed], check=True, env=env)
    assert initial == sources(), "UI or host source changed during execution; rerun on stable inputs"
    report = {**runtime, "manifestSHA256":runtime.get("manifestSHA256"),
              "target":"macOS 13.0","offscreen":True,"hiddenWKWebView":True,
              "isolatedHome":True,"service":"real private child on random loopback",
              "systemNotifications":"in-memory simulated delivery only","provider":"loopback synthetic",
              "providerCalls":calls["review"],"callsByScenario":calls,
              "notificationsRead":3,"priorityNotificationsRead":1,"simulatedPosts":2,
              "permissionPrompts":0,"persistedModel":False,
              "tourLayoutChecks":len(layout),"opaqueCardsWithDimmedMask":len(layout),"checks":checks,
              "sourceSHA256":initial, "screenshots":screenshots}
    if keep:
        assert all(file.is_file() and file.suffix in (".png",".json") for file in (work/"proof").iterdir())
        save_proof(work, "workbench", report, proof_dir)
    print(f"PASS  {len(layout)} spotlight placements, quiet onboarding, priority and original review flows, no persisted model")


if __name__ == "__main__":
    os.umask(0o077)
    cli = options()
    with tempfile.TemporaryDirectory(prefix="papercheck-workbench.",dir="/private/tmp") as tmp:
        verify(Path(tmp),cli.proof,cli.app,cli.proof_dir)
