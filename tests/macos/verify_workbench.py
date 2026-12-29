"""Real desktop bridge integration, using only synthetic local files and an offline provider.

papercheck/.venv/bin/python -IB tests/macos/verify_workbench.py [--proof]
The test host is built without Desktop.swift, so a system prompt or a real
notification is never possible. The production WKWebView and service run intact.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from pathlib import Path
import platform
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
        units = json.loads(payload["messages"][-1]["content"])["units"]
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
        self.reply({"choices":[{"message":{"content":'{"findings":[]}'}}]})


def prepare(work):
    for name in ("home","tmp","papercheck","proof"):
        (work/name).mkdir(mode=0o700)
    for name in ("server","frontend",".venv"):
        (work/"papercheck"/name).symlink_to(ROOT/"papercheck"/name)
    return dict(HOME=str(work/"home"), CFFIXED_USER_HOME=str(work/"home"), TMPDIR=str(work/"tmp")+"/",
                LANG="en_US.UTF-8", PATH="/usr/bin:/bin:/usr/sbin:/sbin")


def sources():
    frontend = ROOT/"papercheck/frontend"
    return {str(file.relative_to(ROOT)):hashlib.sha256(file.read_bytes()).hexdigest()
            for file in (MAC/"Service.swift",MAC/"ReviewPage.swift",HERE/"Workbench.swift",
                         Path(__file__).resolve(),ROOT/"papercheck/server/activity.py",frontend/"index.html",
                         *sorted(frontend.glob("*.css")),*sorted(frontend.glob("*.js")))}


def verify_screenshot(path, row):
    # A hidden WebKit view can freeze a fade on its first frame even when DOM
    # geometry is correct. Inspect the actual card padding and surrounding mask.
    image = pymupdf.Pixmap(str(path))
    width, height = row["viewport"]
    x, y, card_width, _ = row["card"]
    assert image.width * height == image.height * width
    padding = image.pixel(int((x + card_width/2) * image.width/width), int((y + 7) * image.height/height))
    mask = image.pixel(2, 2)
    assert min(padding[:3]) >= 245 and max(mask[:3]) < 190, (path.name, padding, mask)


def verify(work, keep):
    initial = sources()
    env = prepare(work)
    for sample, code in SAMPLES:
        doc = Document()
        doc.add_paragraph("这是一份离线合成报告，样本标识为 Bridge"+code+"。本次复核通过。。")
        doc.save(work/f"合成稿{sample}.docx")
    cache = Path(os.getenv("TMPDIR","/private/tmp"))/f"papercheck-swift-cache-{os.geteuid()}"
    command = ["xcrun","swiftc","-target",platform.machine()+"-apple-macos13.0",
               "-warnings-as-errors","-strict-concurrency=complete","-parse-as-library",
               "-module-cache-path",cache,MAC/"Service.swift",MAC/"ReviewPage.swift",
               HERE/"Workbench.swift","-o",work/"Workbench"]
    subprocess.run(command, check=True, cwd=work, env=env)
    checks, calls, ledgers = [], {}, {}
    with ThreadingHTTPServer(("127.0.0.1",0),LocalModel) as model:
        assert model.server_port != 8765
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            # Start each first-use path with its own HOME, data store and browser.
            # No fixture modifies the preferences ledger or the production scripts.
            for scenario, expected in [("priority",["probe","甲"]), ("review",["probe","甲","乙","丙","丁"]),
                                       ("escape",[]), ("finish",[])]:
                folder, environment = work, env
                if scenario != "review":
                    folder = work / scenario
                    folder.mkdir(mode=0o700)
                    environment = prepare(folder)
                    if scenario == "priority":
                        shutil.copyfile(work/"合成稿甲.docx", folder/"合成稿甲.docx")
                model.calls, model.work = [], folder
                run = subprocess.run([work/"Workbench",folder,str(model.server_port),scenario],
                                     cwd=folder, env=environment, timeout=100, text=True,
                                     stdin=subprocess.DEVNULL,stdout=subprocess.PIPE)
                print(run.stdout, end="", flush=True)
                run.check_returncode()
                checks.extend(run.stdout.splitlines())
                calls[scenario] = model.calls
                assert calls[scenario] == expected, (scenario, calls[scenario])
                storage = folder/"papercheck/data-user"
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
    for name, count in (("tour-layout",15),("tour-context-layout",27)):
        steps = json.loads((work/"proof"/(name+".json")).read_text())
        assert len(steps) == count
        for row in steps:
            assert row["valid"] and row["controls"] and row["guarded"]
            verify_screenshot(work/"proof"/row["screenshot"], row)
        layout.extend(steps)
    ledger = ledgers["review"]
    assert len(ledger["notices"]) == 3 and all(n["read"] for n in ledger["notices"])
    assert ledger["tracked"] == [] and ledger["notifyOnFinish"] is False
    assert initial == sources(), "UI or host source changed during execution; rerun on stable inputs"
    report = {"command":"papercheck/.venv/bin/python -IB tests/macos/verify_workbench.py --proof",
              "architecture":platform.machine(),"target":"macOS 13.0","offscreen":True,
              "isolatedHome":True,"service":"real private child on random loopback",
              "systemNotifications":"in-memory simulated delivery only","provider":"loopback synthetic",
              "providerCalls":calls["review"],"callsByScenario":calls,
              "notificationsRead":3,"priorityNotificationsRead":1,"simulatedPosts":2,
              "permissionPrompts":0,"persistedModel":False,
              "tourLayoutChecks":len(layout),"opaqueCardsWithDimmedMask":len(layout),"checks":checks,
              "sourceSHA256":initial}
    (work/"proof"/"workbench.json").write_text(json.dumps(report, ensure_ascii=False,indent=2)+"\n")
    if keep:
        target = Path(tempfile.mkdtemp(prefix="papercheck-workbench-proof-"))
        print("原生复验记录", target)
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        for file in (work/"proof").iterdir():
            assert file.is_file() and file.suffix in (".png",".json")
            shutil.copyfile(file,target/file.name)
    print(f"PASS  {len(layout)} spotlight placements, quiet onboarding, priority and original review flows, no persisted model")


if __name__ == "__main__":
    os.umask(0o077)
    assert sys.argv[1:] in ([],["--proof"])
    with tempfile.TemporaryDirectory(prefix="papercheck-workbench.",dir="/private/tmp") as tmp:
        verify(Path(tmp),bool(sys.argv[1:]))
