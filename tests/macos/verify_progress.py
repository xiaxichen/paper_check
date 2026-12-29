"""Run with papercheck/.venv/bin/python -IB tests/macos/verify_progress.py.

Sign (but never launch) a temporary app. Run an offscreen host with a fake
notification sink, a local fault injector and an isolated real child service.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import tempfile
from threading import Thread


HERE = Path(__file__).resolve().parent
PROJECT = HERE.parents[1]
MAC = PROJECT / "scripts/macos"
PAGE = b"""<!doctype html><meta charset=utf-8><script>
const bridge = window.webkit.messageHandlers.papercheckProgress;
const send = (action,eventId) => bridge.postMessage({action,eventId:eventId || ""});
window.opened = []; window.last = {}; window.refreshes = 0;
window.work = {submitting:false, exporting:false, active:false};
window.PapercheckActivity = {
    native(event) { window.last=event },
    open(id,preserve) { opened.push({id,preserve}) },
    busy() { return window.work },
    refresh() { if (++refreshes>=2) window.work.active=false }
};
send("ready");
</script>"""


class Fixture(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, payload, status=200, location=None):
        html = isinstance(payload, bytes)
        body = payload if html else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html" if html else "application/json")
        self.send_header("Content-Length", str(len(body)))
        if location:
            self.send_header("Location", location)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/" and self.headers.get("X-Papercheck-Desktop") == "a"*64:
            return self.reply(PAGE)
        if self.path != "/api/reviews/activity?native=1":
            self.server.unexpected.append("unexpected GET or followed a redirect")
            return self.reply({}, 400)
        self.handle_activity()

    def do_POST(self):
        self.handle_activity()

    def handle_activity(self):
        server = self.server
        phase = (server.root / "phase").read_text()
        if (self.headers.get("Cookie") != "pc_session=" + "a"*64
                or self.headers.get("X-Papercheck-Desktop") or self.headers.get("Authorization")
                or self.headers.get("Host") != f"127.0.0.1:{server.server_port}"
                or self.headers.get("Cache-Control") != "no-store"):
            server.unexpected.append("native request isolation")
            return self.reply({}, 403)
        if phase == "redirect":
            return self.reply({}, 302, f"http://127.0.0.1:{server.server_port}/rejected")
        if self.command == "POST":
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/api/reviews/activity/claim" and data == {
                    "channel": "system", "eventId": data.get("eventId")}:
                eid = data["eventId"]
                claimed = eid not in server.claims
                server.claims.add(eid)
                if phase not in {"deliver", "refuse-post"}:
                    server.unexpected.append("claimed a suppressed event")
                return self.reply({"claimed": claimed})
            if self.path == "/api/reviews/interrupt" and data == {
                    "projectId": "project", "taskId": "task", "interruptKind": "exit"}:
                server.pauses.append(phase)
                if phase == "reject-pause":
                    return self.reply({}, 409)
                server.saving = 2
                return self.reply({"accepted": True}, 202)
            server.unexpected.append("unexpected POST")
            return self.reply({}, 400)
        notices = []
        if phase in {"denied", "foreground", "deliver", "disabled", "refuse-post"}:
            for index, status in enumerate(("completed", "partial", "failed", "interrupted", "paused")):
                eid = "notice-" + f"{index + (10 if phase == 'refuse-post' else 0):032x}"
                notices.append({"eventId": eid, "status": status, "claimed": eid in server.claims,
                                "resultId": "result" if index < 2 else None,
                                "originalName": "private.docx", "reason": "synthetic secret"})
            notices.extend([notices[0], dict(notices[0], eventId="bad-id"),
                            dict(notices[0], resultId=None, eventId="notice-"+"f"*32)])
            if phase == "refuse-post":
                notices = notices[:1]
        jobs = []
        if phase in {"reviewing","queued","indexing","aggregating","reject-pause","save","other","multiple"}:
            state = phase if phase in {"queued","indexing","aggregating"} else "reviewing"
            job = {"projectId":"project","taskId":"task","documentVersion":"v2" if phase=="other" else "v1",
                   "status":state, "progress":{"pauseRequested":server.saving > 0}}
            jobs = [job] if phase != "multiple" else [job, dict(job, taskId="second")]
            if phase == "save" and server.saving >= 0:
                if server.saving:
                    server.saving -= 1
                else:
                    jobs = []
        self.reply({"notifyOnFinish":phase!="disabled", "unread":notices, "active":jobs})


def verify(root):
    home = root / "home"
    for name in ("home", "tmp", "papercheck"):
        (root/name).mkdir(mode=0o700)
    for name in ("server", "frontend", ".venv"):
        (root/"papercheck"/name).symlink_to(PROJECT/"papercheck"/name)
    (root/"phase").write_text("idle")
    env = dict(HOME=str(home), CFFIXED_USER_HOME=str(home), TMPDIR=str(root/"tmp")+"/",
               LANG="en_US.UTF-8", PATH="/usr/bin:/bin:/usr/sbin:/sbin")
    compiler = ["xcrun", "swiftc", "-target", platform.machine()+"-apple-macos13.0",
                "-strict-concurrency=complete", "-warnings-as-errors", "-parse-as-library", "-module-cache-path",
                Path(os.getenv("TMPDIR", "/private/tmp"))/f"papercheck-swift-cache-{os.geteuid()}",
                MAC/"Service.swift", MAC/"ReviewPage.swift"]
    app = root/"文档自查.app"
    (app/"Contents/MacOS").mkdir(parents=True)
    shutil.copyfile(MAC/"Info.plist", app/"Contents/Info.plist")
    subprocess.run([*compiler, "-O", "-D", "EMBEDDED_RUNTIME", MAC/"Desktop.swift",
                    "-o", app/"Contents/MacOS/Papercheck"], check=True, env=env)
    subprocess.run(["codesign", "--force", "--sign", "-", "--timestamp=none", app], check=True, env=env)
    subprocess.run(["codesign", "--verify", "--strict", app], check=True, env=env)
    print("PASS  macOS 13 deployment target and ad-hoc seal (temporary app was not launched)", flush=True)
    subprocess.run([*compiler, HERE/"Progress.swift", "-o", root/"Progress"], check=True, env=env)
    with ThreadingHTTPServer(("127.0.0.1",0), Fixture) as server:
        server.root = root
        server.unexpected, server.pauses, server.claims, server.saving = [], [], set(), -1
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            subprocess.run([root/"Progress",root,str(server.server_port)], cwd=root, env=env,
                           stdin=subprocess.DEVNULL, check=True, timeout=50)
        finally:
            server.shutdown()
            thread.join()
        assert server.unexpected == [], server.unexpected
        assert server.pauses == ["reject-pause", "save"], server.pauses
        assert len(server.claims) == 5, len(server.claims)
    print("PASS  private cookie, no redirects, no unexpected requests or duplicate pauses")


if __name__ == "__main__":
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="papercheck-progress.", dir="/private/tmp") as work:
        verify(Path(work))
