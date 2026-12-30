"""TC45 / G11B from a ZIP. Isolated home, private loopback test provider and synthetic documents only."""
import hashlib
import http.client
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import select
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zipfile

from docx import Document
from openpyxl import load_workbook
import pymupdf

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "tests/macos"))
from qa_support import check_arch, check_bundle

APP = "文档自查.app"
CHECKS = []
SAVED_MODELS = {"/saved/v1/models": "desktop-local-a", "/second/v1/models": "desktop-local-b"}
# Defense-in-depth for the test only. Deny the entire source checkout and developer
# runtimes after compiling the QA host. The release app itself has no sandbox dependency.
DENY_BUILD_INPUTS = [
    "/usr/bin/sandbox-exec", "-D", f"PROJECT={HERE.parents[1]}", "-D", f"PYTHON={sys.base_prefix}",
    "-D", f"UVCACHE={Path.home() / '.cache/uv'}", "-p", """
(version 1)
(allow default)
(deny file-read*
    (subpath (param "PROJECT"))
    (subpath (param "PYTHON"))
    (subpath (param "UVCACHE"))
    (subpath "/opt/homebrew")
    (subpath "/Library/Developer")
    (subpath "/Applications/Xcode.app")
    (literal "/usr/bin/python3")
    (literal "/usr/bin/clang")
    (literal "/usr/bin/swift")
    (literal "/usr/bin/swiftc")
    (literal "/usr/bin/xcrun"))
"""]


def passed(message):
    CHECKS.append(message)
    print("PASS  " + message, flush=True)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def snapshot(directory):
    return {str(p.relative_to(directory)): (digest(p), stat.S_IMODE(p.stat().st_mode))
            for p in sorted(directory.rglob("*")) if p.is_file() and not p.is_symlink()}


def run(*args, **kwargs):
    return subprocess.run(args, text=True, stdout=subprocess.PIPE, check=True, **kwargs).stdout.strip()


def create_samples(proof):
    for name in ("合成试验 甲", "鉴权失败", "网络中断"):
        doc = Document()
        doc.add_heading(name, level=1)
        doc.add_paragraph("全部受试者按中心随机序列分配。")
        doc.add_paragraph("全部受试者按出生月份分配。。")
        doc.save(proof / (name + ".docx"))
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=500, height=600)
        page.insert_text((48, 72), "Synthetic review", fontsize=18)
        page.insert_text((48, 132), "Allocation by random sequence.", fontsize=14)
        page.insert_text((48, 174), "Allocation by birth month.", fontsize=14)
        pdf.save(proof / "合成试验 乙.pdf")
        (proof / "ocr.png").write_bytes(page.get_pixmap(matrix=pymupdf.Matrix(2, 2)).tobytes())
    for sample in proof.iterdir():
        sample.chmod(0o400)


class LoopbackProvider(ThreadingHTTPServer):
    """On reinstall, drop every connection before HTTP and count even unsuccessful probes."""
    offline = False
    offline_connections = 0

    def verify_request(self, request, client_address):
        if self.offline:
            self.offline_connections += 1
            return False
        return super().verify_request(request, client_address)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        expected = None if self.path in SAVED_MODELS else "Bearer " + self.server.marker
        if (self.path not in {"/v1/models", "/unauthorized/v1/models", "/reset/v1/models",
                              "/denied/v1/models", "/broken/v1/models", *SAVED_MODELS,
                              "/fallback/v1/models"} or self.headers.get("Authorization") != expected
                or int(self.headers.get("Content-Length", "0"))):
            self.server.calls.append("unexpected")
            self.reply(403, {})
            return
        self.server.probes.append("GET " + self.path)
        if self.path == "/denied/v1/models":
            self.reply(401, {"error": "untrusted-error-" + self.server.marker})
            return
        if self.path == "/broken/v1/models":
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        if self.path == "/fallback/v1/models":
            self.reply(404, {})
            return
        self.reply(200, {"data": [{"id": SAVED_MODELS.get(self.path, "desktop-check")}]})

    def do_POST(self):
        # Reject unexpected destinations, file references or text from another review.
        try:
            assert self.headers.get("Authorization") == "Bearer " + self.server.marker
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body["model"] == "desktop-check"
            if body["messages"] == [{"role": "user", "content": "Reply OK."}]:
                assert self.path in ("/fallback/v1/chat/completions", "/v1/chat/completions",
                                     "/unauthorized/v1/chat/completions", "/reset/v1/chat/completions")
                self.server.probes.append("POST " + self.path)
                self.reply(200, {"choices": [{"message": {"content": "OK."}}]})
                return
            data = json.loads(body["messages"][-1]["content"])
            assert set(data) == {"units"} and all(set(u) == {"text", "id"} for u in data["units"])
            text = "\n".join(u["text"] for u in data["units"])
            assert self.server.marker not in text and "/private/" not in text and "/Users/" not in text
            if self.path == "/unauthorized/v1/chat/completions":
                assert "鉴权失败" in text
                self.server.calls.append("401")
                self.reply(401, {"error": "untrusted-error-" + self.server.marker})
                return
            if self.path == "/reset/v1/chat/completions":
                assert "网络中断" in text
                self.server.calls.append("disconnect")
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            assert self.path == "/v1/chat/completions"
            if "合成试验 甲" in text:
                assert "random sequence" not in text
                first, second, label = "随机序列", "出生月份", "DOCX"
            else:
                assert "Synthetic review" in text and "随机序列" not in text
                first, second, label = "random sequence", "birth month", "PDF"
            assert not any(x in text for x in ("鉴权失败", "网络中断"))
            self.server.calls.append(label)

            def cite(part):
                source = next(u for u in data["units"] if part in u["text"])
                return {"id": source["id"], "quote": source["text"]}

            row = {"category": "前后矛盾", "source": cite(first), "related": [cite(second)],
                   "reason": "分配方法前后不一致，请核对。"}
            self.reply(200, {"choices": [{"message": {"content": json.dumps({"findings": [row]})}}]})
        except Exception:
            self.server.calls.append("unexpected")
            self.reply(400, {})

    def reply(self, status, data):
        payload = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


def verify_reports(proof, label):
    before = json.loads((proof / f"review-{label}.json").read_text())
    after = json.loads((proof / f"reopen-{label}.json").read_text())
    assert before == after and all(before.values()) and before["tier"] == "strict"
    prior_rows = None
    for phase in ("review", "reopen"):
        stem = proof / f"{phase}-{label}"
        for ext in (".docx", ".xlsx"):
            file = stem.with_suffix(ext)
            assert not file.is_symlink() and stat.S_IMODE(file.stat().st_mode) == 0o600
            with zipfile.ZipFile(file) as archive:
                assert archive.testzip() is None
        word = Document(stem.with_suffix(".docx"))
        summary = [[cell.text for cell in line.cells] for line in word.tables[0].rows]
        assert ["档位", "严格"] in summary
        rows = [[cell.text for cell in line.cells] for line in word.tables[-1].rows]
        excel = load_workbook(stem.with_suffix(".xlsx"), read_only=True)
        try:
            xlsx = [["" if c is None else str(c) for c in row] for row in excel.active.values]
        finally:
            excel.close()
        assert [r[:2] for r in xlsx[:len(summary)]] == summary
        assert xlsx[xlsx.index(rows[0]):] == rows
        assert all(len(row) == 7 for row in rows)
        assert len(before["rows"]) == len(rows) - 1 and len(rows) > 1
        if prior_rows:
            assert prior_rows == rows
        prior_rows = rows
        def location(text):
            # In this synthetic DOCX the only section, titled 合成试验 甲, is chapter 1.
            return re.sub(r"[\s、—]|对照1：", "", text.replace("合成试验 甲", "第1章"))
        for ui, row in zip(before["rows"], rows[1:]):
            assert len(ui) == 7
            for i in range(7):
                if i in (3, 5):
                    assert location(ui[i]) == location(row[i]), (ui[i], row[i])
                else:
                    assert ui[i] == row[i], (ui[i], row[i])
    passed(f"{label}: stable project, version, task, result and strict tier with {len(rows)-1} findings, "
           "matching seven-column exports before/after reinstall, ZIP integrity, 0600")


def exercise_service(root, app, env, version):
    """Exercise repeated clean binds and same-port restarts without touching the user's listener."""
    exe = app / "Contents/Resources/python/bin/python3.12"
    port = 0

    def request(i):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            cross_origin = i % 4 == 3
            headers = {"Origin": "https://example.invalid"} if cross_origin else {}
            conn.request("GET", "/api/health", headers=headers)
            response = conn.getresponse()
            data = json.loads(response.read())
            if cross_origin:
                assert response.status == 403 and data["error"]["code"] == "origin_denied"
            else:
                assert response.status == 200 and data == {"status": "ok", "version": version}
        finally:
            conn.close()

    for _ in range(3):
        args = [*DENY_BUILD_INPUTS, exe, "-IB", "-m", "server.app", "--root", root / "stress",
                "--host", "127.0.0.1", "--port", str(port)]
        with subprocess.Popen(args, env=env, cwd=root, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True) as proc:
            try:
                assert select.select([proc.stderr], [], [], 30)[0], "no service startup signal"
                line = proc.stderr.readline()
                bound = re.match(r"papercheck server listening on http://127\.0\.0\.1:(\d+) ", line)
                assert bound and port in (0, int(bound[1]))
                port = int(bound[1])
                with ThreadPoolExecutor(max_workers=4) as pool:
                    list(pool.map(request, range(24)))
            finally:
                proc.terminate()
                proc.wait(timeout=8)
    passed("three starts on one random port, 54 same-origin health checks and 18 blocked foreign origins with four workers")


def desktop(root, app, env, version):
    """Only request health from a listener whose process is this launcher's own child."""
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind(("127.0.0.1", 8765))
        except OSError:
            raise SystemExit("8765 已占用，未接触已有服务。请在空闲时复验应用本体。") from None
    with subprocess.Popen([*DENY_BUILD_INPUTS, app / "Contents/MacOS/Papercheck"], cwd=root, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, start_new_session=True) as proc:
        try:
            deadline = time.monotonic() + 35
            while time.monotonic() < deadline and proc.poll() is None:
                children = subprocess.run(["/usr/bin/pgrep", "-P", str(proc.pid)], capture_output=True, text=True)
                for pid in children.stdout.split():
                    listener = subprocess.run(["/usr/sbin/lsof", "-nP", "-a", "-p", pid,
                                               "-iTCP:8765", "-sTCP:LISTEN"], capture_output=True, text=True)
                    if "127.0.0.1:8765 (LISTEN)" not in listener.stdout:
                        continue
                    cmd = run("/bin/ps", "-o", "command=", "-p", pid).replace("/private/tmp/", "/tmp/")
                    assert str(app).replace("/private/tmp/", "/tmp/") + "/Contents/Resources/python/bin/python3.12" in cmd
                    assert "/home/Library/Application Support/Papercheck" in cmd and "-IB -m server.app" in cmd
                    conn = http.client.HTTPConnection("127.0.0.1", 8765, timeout=3)
                    try:
                        conn.request("GET", "/api/health")
                        assert json.loads(conn.getresponse().read()) == {"status": "ok", "version": version}
                        for endpoint in ("/","/api/projects","/api/model/profiles"):
                            conn.request("GET",endpoint)
                            denied=conn.getresponse()
                            assert denied.status==403
                            assert json.loads(denied.read())["error"]["code"]=="desktop_session_required"
                    finally:
                        conn.close()
                    time.sleep(1)
                    run(root / "Check", root, app, "quit", str(proc.pid), cwd=root, env=env, timeout=12)
                    assert proc.wait(timeout=15) == 0
                    assert subprocess.run(["/bin/ps", "-p", pid], capture_output=True).returncode != 0
                    passed("actual signed app, own Python listener on 127.0.0.1:8765, health, unrelated clients denied for /, projects and profiles, normal quit")
                    return
                time.sleep(.2)
            raise RuntimeError("application did not start its own embedded server")
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=8)


def check(package, root, proof_dir, launch):
    assert os.geteuid() != 0 and sys.flags.isolated and not sys.flags.optimize
    assert package.is_file() and package.name.endswith(("-macos-arm64.zip", "-macos-x86_64.zip"))
    fingerprint = digest(package)
    assert package.with_suffix(".zip.sha256").read_text().split() == [fingerprint, package.name]
    with zipfile.ZipFile(package) as archive:
        assert archive.testzip() is None
        names = archive.namelist()
        assert len(names) == len(set(names))
        assert all(name.startswith(package.stem + "/") and ".." not in Path(name).parts for name in names)
        assert all(not stat.S_ISLNK(item.external_attr >> 16) for item in archive.infolist())
    unpacked = root / "解压 试用包"
    run("/usr/bin/ditto", "-x", "-k", package, unpacked)
    src = unpacked / package.stem
    manifest = json.loads((src / "manifest.json").read_text())
    assert (src / "安装与回退.txt").is_file() and manifest["name"] == package.stem
    home = root / "home"
    tmp = root / "tmp"
    support = home / "Library/Application Support"
    store = support / "Papercheck"
    unrelated = support / "UnrelatedTestAgent/settings.json"
    proof = root / "proof"
    for item in (home / "Applications", unrelated.parent, tmp, proof):
        item.mkdir(parents=True, mode=0o700)
    unrelated.write_text('{"fixture":"preserve"}')
    assert not store.exists()
    env = {"HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(tmp) + "/",
           "LANG": "en_US.UTF-8", "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
           "PYTHONPATH": str(root / "outside"), "PYTHONHOME": str(root / "outside")}
    app = home / "Applications" / APP
    run("/usr/bin/ditto", src / APP, app)
    assert (app / "Contents/Resources/build.json").read_bytes() == (src / "manifest.json").read_bytes()
    info = check_bundle(app, manifest, root, env, DENY_BUILD_INPUTS)
    target = info["targetArchitecture"]
    runtime = app / "Contents/Resources/python"
    packages = runtime / "lib/python3.12/site-packages"
    for path, sha in manifest["sourceSHA256"].items():
        if path.startswith("papercheck/"):
            assert digest(packages / path.removeprefix("papercheck/")) == sha
    for path in ("scripts/macos/Service.swift", "scripts/macos/ReviewPage.swift"):
        assert digest(HERE.parents[1] / path) == manifest["sourceSHA256"][path]
    checker = (HERE / "runtime_check.py").read_bytes()
    if "architecture" not in manifest["runtime"]:
        # Replay the legacy arm64 check only when its exact original hash matches.
        checker = checker.replace(b"import os\n", b"", 1).replace(b'    "architecture": os.uname().machine,\n', b"", 1)
    assert hashlib.sha256(checker).hexdigest() == manifest["sourceSHA256"]["scripts/release/runtime_check.py"]
    (root / "runtime_check.py").write_bytes(checker)
    passed(f"ZIP SHA-256, extracted signature, {info['nativeFilesVerified']} signed {target} files, "
           f"Mach-O deployment targets, service and frontend hashes ({info['executionMode']} on {info['hostArchitecture']})")
    negative = """
import sys
for path in sys.argv[1:]:
    try:
        with open(path, "rb"):
            raise SystemExit("developer input still readable")
    except PermissionError:
        continue
"""
    blocked = [HERE.parent / "macos/Service.swift", Path(sys.base_prefix) / "lib/libpython3.12.dylib",
               Path("/usr/bin/python3"), Path("/usr/bin/xcrun")]
    assert all(p.is_file() for p in blocked)
    run(*DENY_BUILD_INPUTS, runtime / "bin/python3.12", "-IB", "-c", negative, *blocked, cwd=root, env=env)
    passed("OS read-denial control: source tree, developer Python, system Python and xcrun inaccessible")
    check_runtime = json.loads(run(*DENY_BUILD_INPUTS, runtime / "bin/python3.12", "-IB", root / "runtime_check.py",
                                   cwd=root, env=env))
    assert check_runtime == manifest["runtime"]
    passed("relocated runtime, isolated imports, TLS trust store, NumPy/OpenBLAS, PDF, DOCX and Excel")
    exercise_service(root, app, env, manifest["runtime"]["service"])
    run("xcrun", "swiftc", "-target", target + "-apple-macos13.0", "-parse-as-library",
        "-module-cache-path", root / "swift-cache", "-D", "EMBEDDED_RUNTIME", HERE.parent / "macos/Service.swift",
        HERE.parent / "macos/ReviewPage.swift", HERE / "Check.swift", "-o", root / "Check")
    check_arch(root / "Check", target)
    run(*DENY_BUILD_INPUTS, root / "Check", root, app, "isolation", cwd=root, env=env, timeout=15)
    passed("isolated Application Support; symlink rejected as private data directory")
    create_samples(proof)
    with (proof / "ocr.png").open("rb") as image:
        raw = run(*DENY_BUILD_INPUTS, app / "Contents/MacOS/PapercheckOCR", stdin=image, env=env, cwd=root, timeout=45)
        ocr = json.loads(raw)
        assert "random sequence" in " ".join(line["text"] for line in ocr["lines"])
        quality = "fast fallback" if ocr.get("fastFallback") else "accurate"
        passed(f"embedded Vision OCR revision {ocr['revision']} ({quality}) on a synthetic PNG")
    # A direct helper check does not exercise the service's child environment.
    # Force the real production wrapper to start its copy without access to
    # user homes and verify that its private preferences directory is removed.
    sterile = [*DENY_BUILD_INPUTS[:-1],DENY_BUILD_INPUTS[-1]+
               '(deny file-read* file-write* (subpath "/Users"))\n']
    wrapped = """
import pathlib,sys,os
import pymupdf
from server.ocr import _recognize
private=pathlib.Path(os.environ['TMPDIR'])
before=set(private.glob('papercheck-vision-*'))
rev,rows=_recognize(sys.stdin.buffer.read(),pymupdf.Rect(0,0,900,260))
assert 'random sequence' in ' '.join(line.text for line in rows)
assert set(private.glob('papercheck-vision-*'))==before
print(rev)
"""
    with (proof / "ocr.png").open("rb") as image:
        reported = run(*sterile,runtime/"bin/python3.12","-IB","-c",wrapped,stdin=image,
                       env={**env,"PAPERCHECK_OCR_HELPER":str(app/"Contents/MacOS/PapercheckOCR")},
                       cwd=root,timeout=55)
        assert int(reported)==ocr["revision"]
    passed("nested OCR with all /Users denied, private disposable preferences, successful recognition and cleanup")
    (root / "existing.docx").write_bytes(b"preserve")
    (root / "link.docx").symlink_to("existing.docx")
    before = snapshot(proof)
    sealed = snapshot(app)
    if launch:
        desktop(root, app, env, manifest["runtime"]["service"])
        assert store.is_dir() and not (store / "projects.json").exists()
    marker = "qa-" + secrets.token_hex(24)
    warnings = 0
    with LoopbackProvider(("127.0.0.1", 0), Provider) as model:
        model.marker, model.calls, model.probes = marker, [], []
        thread = threading.Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            for phase in ("review", "reopen"):
                if phase == "reopen":
                    model.offline = True
                    backed_up = root / "backup"
                    run("/usr/bin/ditto", store, backed_up)
                    saved = snapshot(store)
                    reports = snapshot(proof)
                    assert saved and saved == snapshot(backed_up)
                    assert sealed == snapshot(app)
                    app.rename(root / "retired.app")
                    assert not app.exists() and saved == snapshot(store)
                    assert reports == snapshot(proof) and unrelated.read_text() == '{"fixture":"preserve"}'
                    app = app.parent / "移机 复装" / APP
                    run("/usr/bin/ditto", src / APP, app)
                    run("codesign", "--verify", "--deep", "--strict", app)
                    assert sealed == snapshot(app)
                    passed("backup verified, first-install withdrawal, settings and prior reports intact, relocated reinstall")
                    if launch:
                        desktop(root, app, env, manifest["runtime"]["service"])
                proc = subprocess.run([*DENY_BUILD_INPUTS, root / "Check", root, app, phase, str(model.server_port)],
                                      input=marker, cwd=root, env=env,
                                      capture_output=True, text=True, timeout=165)
                assert marker not in proc.stderr + proc.stdout
                warnings += proc.stderr.count("sandbox_extension_issue_file")
                for line in proc.stdout.splitlines():
                    if line.startswith("PASS  "):
                        passed(line[6:])
                    elif line.startswith("FAIL  "):
                        print(line)
                if proc.returncode:
                    raise SystemExit(f"{phase} WebKit verification failed ({proc.returncode}), calls: {model.calls}")
                if phase == "review":
                    calls = list(model.calls)
                    assert 1 <= calls.count("401") <= 3 and 1 <= calls.count("disconnect") <= 3
                    assert calls == ["DOCX", "PDF"] + ["401"] * calls.count("401") + ["disconnect"] * calls.count("disconnect")
                else:
                    assert model.calls == calls
                assert model.probes == ["GET /denied/v1/models", "GET /broken/v1/models",
                                        "GET /fallback/v1/models", "POST /fallback/v1/chat/completions",
                                        "GET /v1/models", "POST /v1/chat/completions",
                                        "GET /unauthorized/v1/models", "POST /unauthorized/v1/chat/completions",
                                        "GET /reset/v1/models", "POST /reset/v1/chat/completions",
                                        "GET /saved/v1/models", "GET /second/v1/models"], model.probes
        finally:
            model.shutdown()
            thread.join()
    assert model.offline and model.offline_connections == 0
    passed("offline reinstall, model list, history and both exports made zero provider connection attempts")
    reopened = snapshot(store)
    if "papercheck/server/diagnostic_log.py" in manifest["sourceSHA256"]:
        # Reopening intentionally appends a new diagnostic run. All other
        # application files, including saved profiles and results, stay identical.
        relative = "diagnostics/events.jsonl"
        active = store / relative
        assert stat.S_IMODE(active.parent.stat().st_mode) == 0o700
        assert reopened[relative][1] == 0o600
        original = (backed_up / relative).read_bytes()
        current = active.read_bytes()
        assert current.startswith(original) and len(current) > len(original)
        added = [json.loads(row) for row in current[len(original):].splitlines()]
        assert any(e["action"] == "service.start" and e["outcome"] == "ok" for e in added)
        assert all(e["stage"] not in ("model.catalog","model.probe","model.text","model.vision",
                                     "credential.read","credential.write","credential.delete") for e in added)
        assert all(s not in current for s in (marker.encode(), b"Reply OK.", str(root).encode()))
        assert {**reopened, relative:saved[relative]} == saved
        passed("private diagnostics appended after restart, no credential or provider call on reopen")
    else:
        assert reopened == saved
    assert all(snapshot(proof)[path] == value for path, value in reports.items())
    assert all(snapshot(proof)[path] == value for path, value in before.items())
    assert snapshot(app) == sealed
    assert stat.S_IMODE(store.stat().st_mode) == 0o700
    assert not (store / "projects/review.docx").exists()
    assert (root / "existing.docx").read_bytes() == b"preserve"
    assert (root / "link.docx").readlink() == Path("existing.docx")
    assert not list(root.rglob(".papercheck-*.tmp"))
    assert unrelated.read_text() == '{"fixture":"preserve"}'
    profiles = json.loads((store / "model-profiles.json").read_text())
    assert len(profiles) == 2
    assert all(not p["hasKey"] and not p["remote"] and "key" not in p for p in profiles.values())
    assert {p["model"]: p["endpoint"] for p in profiles.values()} == {
        name: f"http://127.0.0.1:{model.server_port}" + path.removesuffix("/models") + "/chat/completions"
        for path, name in SAVED_MODELS.items()
    }
    assert not any(marker.encode() in path.read_bytes() for folder in (proof, home / "Library", tmp)
                   for path in folder.rglob("*") if path.is_file() and not path.is_symlink())
    for report in proof.glob("*.*"):
        if report.suffix in {".docx", ".xlsx"}:
            with zipfile.ZipFile(report) as archive:
                assert all(marker.encode() not in archive.read(name) for name in archive.namelist())
    assert all(stat.S_IMODE(p.stat().st_mode) == 0o700 for p in store.rglob("*") if p.is_dir())
    snapshot_modes = set()
    for path, (_, mode) in saved.items():
        if "snapshots" in Path(path).parts and Path(path).suffix.lower() in {".pdf", ".docx"}:
            assert mode in {0o400, 0o444}, (path, oct(mode))
            snapshot_modes.add(format(mode, "04o"))
        else:
            assert not mode & 0o077, (path, oct(mode))
    for sample in (proof / "合成试验 甲.docx", proof / "合成试验 乙.pdf"):
        assert any(sha == digest(sample) and mode & 0o222 == 0 for sha, mode in saved.values())
    assert snapshot_modes
    passed(f"private 0700 data directories, unchanged read-only snapshots {sorted(snapshot_modes)}, exports and synthetic adjacent settings")
    passed("no secret marker in logs, results, store or exports; zero additional model calls after restart")
    for label in ("word", "pdf"):
        verify_reports(proof, label)
    run("codesign", "--verify", "--deep", "--strict", app)
    passed("application unchanged after reviews, relocation, exports and restart")
    record = {
        "build": manifest["name"], "sha256": fingerprint, "system": run("sw_vers", "-productVersion"),
        "osBuild": run("sw_vers", "-buildVersion"), **info,
        "desktopBinaryLaunched": launch, "isolatedHome": True, "nativePanelCallbacks": "test",
        "model": "synthetic loopback", "requestsReceived": model.calls,
        "reopenRequests": len(model.calls) - len(calls), "reopenConnectionAttempts": model.offline_connections,
        "savedKeylessModels": sorted(SAVED_MODELS.values()), "defaultTier": "strict",
        "verificationRequests": model.probes, "offlineEndpoint": "loopback provider disconnected mid-response",
        "WebKitFileAuthorizationWarnings": warnings, "checks": CHECKS, "artifactSHA256Modes": {
            k: {"sha256": checksum, "mode": format(mode, "04o")} for k, (checksum, mode) in snapshot(proof).items()
        },
    }
    (proof / "verification.json").write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    shutil.copytree(proof, proof_dir)
    print(f"验收记录 {proof_dir}")


if __name__ == "__main__":
    os.umask(0o077)
    if sys.flags.optimize:
        raise SystemExit("启动验收时请启用 Python 断言。")
    if len(sys.argv) not in (3, 4) or (len(sys.argv) == 4 and sys.argv[3] != "--headless"):
        raise SystemExit("verify.py ZIP NEW_PROOF_DIRECTORY [--headless]")
    destination = Path(sys.argv[2]).resolve()
    assert not destination.exists()
    with tempfile.TemporaryDirectory(prefix="papercheck-install.", dir="/private/tmp") as isolated:
        check(Path(sys.argv[1]).resolve(), Path(isolated), destination, len(sys.argv) == 3)
