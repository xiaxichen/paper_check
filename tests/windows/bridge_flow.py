r"""在一次性 PC1020 兼容瓶中联测 Windows 私有服务和无头 Chromium。
宿主运行此脚本。兼容瓶只执行下方 windows_service，服务与测试数据均在 C:\BridgeQA 内。
"""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
from queue import Queue
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from textwrap import dedent
from threading import Thread
from zipfile import ZipFile


NAME = "分组记录（合成）"
MODEL = "synthetic-review"
FORMATS = ("docx", "pdf")
TEXT = [
    "分组记录（合成）",
    "本研究仅设两个组，所有受试者只分组一次。",
    "研究设计",
    "所有受试者的分配均由中心计算机产生的随机序列决定。",
    "实际分组",
    "全部受试者均按出生月份的奇偶分配，未使用任何随机序列。",
    "本记录仅供本机流程测试。。",
]


def manuscript(base):
    import pymupdf
    from docx import Document
    word = Document()
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=595, height=420)
        for index, line in enumerate(TEXT):
            heading = index in (0, 2, 4)
            if heading:
                word.add_heading(line, level=1 if not index else 2)
            else:
                word.add_paragraph(line)
            page.insert_text((46, 54 + index * 43), line, fontname="china-s",
                             fontsize=18 if not index else 14 if heading else 12)
        assert page.get_text().splitlines() == TEXT
        pdf.save(base / (NAME + ".pdf"))
    word.save(base / (NAME + ".docx"))


def windows_service():
    """仅使用专用兼容瓶内复制的解释器和前端。会话通过两层匿名管道传递。"""
    run, phase = sys.argv[1:]
    assert re.fullmatch(r"[a-f0-9]{32}", run) and phase in ("first", "reopen")
    base = Path(r"C:\BridgeQA")
    python = base / "python"
    assert Path(sys.executable).resolve() == python / "python.exe" and sys.maxsize > 2**32
    library = python / "Lib" / "site-packages"
    work = base / run
    data = work / "Papercheck" / "Data"
    temp = data.parent / "Sessions" / secrets.token_hex(16) / "Temp"
    if phase == "first":
        data.mkdir(parents=True)
    temp.mkdir(parents=True)
    env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR")}
    env.update(LOCALAPPDATA=str(work), APPDATA=str(work), USERPROFILE=str(work),
               TEMP=str(temp), TMP=str(temp), ORT_DISABLE_TELEMETRY="1", PAPERCHECK_OCR_HELPER="",
               PATH=os.pathsep.join((str(Path(env["SYSTEMROOT"]) / "System32"), env["WINDIR"], str(python))))
    os.environ.update(env)
    if phase == "first":
        manuscript(work)
    key = sys.stdin.buffer.readline(67).strip()
    assert re.fullmatch(rb"[a-f0-9]{64}", key)
    command = [str(python / "python.exe"), "-IB", "-X", "utf8", "-m", "server.app", "--private-desktop",
               "--host", "127.0.0.1", "--port", "0", "--root", str(data), "--frontend", str(library / "frontend")]
    with subprocess.Popen(command, cwd=library, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW) as child:
        try:
            child.stdin.write(key + b"\n")
            child.stdin.close()
            def drain():
                for raw in child.stderr:
                    match = re.fullmatch(rb"papercheck server listening on http://127\.0\.0\.1:(\d+) \(root=private\)",
                                         raw.strip())
                    if match:
                        print("READY", match[1].decode(), sys.version.split()[0], flush=True)
            reader = Thread(target=drain, daemon=True)
            reader.start()
            code = child.wait(timeout=240)
            reader.join(2)
            assert code == 0 and not list(temp.glob("papercheck-download-*"))
        finally:
            if child.poll() is None:
                child.kill()


class LoopbackModel(BaseHTTPRequestHandler):
    """仅响应合成文本，请求分类计数，无磁盘日志。空目录促使前端验证时发起一次无稿件探测。"""
    def log_message(self, *_):
        pass

    def send_json(self, obj):
        raw = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        assert self.path == "/v1/models" and "Authorization" not in self.headers
        self.server.calls.append("catalog")
        self.send_json({"data": []})

    def do_POST(self):
        assert self.path == "/v1/chat/completions" and "Authorization" not in self.headers
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["model"] == MODEL
        messages = request["messages"]
        if messages == [{"role": "user", "content": "Reply OK."}]:
            self.server.calls.append("probe")
            content = "OK"
        else:
            self.server.calls.append("review")
            units = json.loads(messages[-1]["content"])["units"]
            def excerpt(text):
                unit, = (u for u in units if text in u["text"])
                return {"id": unit["id"], "quote": text}
            content = json.dumps({"findings": [{
                "source": excerpt(TEXT[3]), "related": [excerpt(TEXT[5])],
                "reason": "分配方法前后不一致，请核对。", "category": "前后矛盾",
            }]})
        self.send_json({"choices": [{"message": {"content": content}}]})


def request(port, path, status, cookie=None):
    assert 1024 < port <= 65535 and port != 8765
    conn = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        if path == "/api/desktop/shutdown":
            conn.request("POST", path, b"{}", {"Cookie": "pc_session=" + cookie, "Content-Type": "application/json"})
        else:
            conn.request("GET", path, headers={"Cookie": "pc_session=" + cookie} if cookie else {})
        response = conn.getresponse()
        assert response.status == status, (path, response.status)
        return json.loads(response.read())
    finally:
        conn.close()


@contextmanager
def service(ct, bottle, run, phase, key):
    cx = Path("/Applications/CrossOver.app/Contents/SharedSupport/CrossOver")
    env = dict(PATH="/usr/bin:/bin:/usr/sbin:/sbin", HOME=str(ct / "home"), CFFIXED_USER_HOME=str(ct / "home"),
               TMPDIR=str(ct / "tmp") + "/", USER="qa", CX_ROOT=str(cx), CX_BOTTLE_PATH=str(ct / "bottles"),
               CX_USER_BOTTLE_PATH=str(ct / "bottles"), LANG="en_US.UTF-8", LC_ALL="C",
               ORT_DISABLE_TELEMETRY="1", PYTHONDONTWRITEBYTECODE="1")
    runner = "runner-" + run + ".py"
    if phase == "first":
        shutil.copyfile(__file__, bottle / runner)
    command = [str(cx / "bin/wine"), "--bottle", "PC1020", "--no-convert",
               r"C:\BridgeQA\python\python.exe", "-IB", "-X", "utf8", "C:\\BridgeQA\\" + runner, run, phase]
    with subprocess.Popen(command, cwd=bottle, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE) as process:
        process.stdin.write((key + "\n").encode())
        process.stdin.close()
        lines = Queue()
        def drain():
            for line in process.stdout:
                if line.startswith(b"READY "):
                    lines.put(line)
            lines.put(None)
        thread = Thread(target=drain, daemon=True)
        thread.start()
        try:
            ready = lines.get(timeout=60)
            if not ready:
                diagnostic = process.stderr.read(2000).decode(errors="replace").replace(key, "[redacted]")
                raise RuntimeError("Windows 服务启动失败 " + diagnostic)
            _, port, version = ready.decode().split()
            port = int(port)
            try:
                assert request(port, "/api/projects", 403)["error"]["code"] == "desktop_session_required"
                yield port, version, request(port, "/api/health", 200)["version"]
            finally:
                assert request(port, "/api/desktop/shutdown", 202, key) == {"accepted": True}
                assert process.wait(timeout=20) == 0
        finally:
            if process.poll() is None:
                process.kill()
            thread.join(2)


def sha(path):
    return sha256(path.read_bytes()).hexdigest()


def verify_exports(out, ext, count):
    from docx import Document
    from openpyxl import load_workbook
    name = ("Word" if ext == "docx" else "PDF") + "稿-审查清单."
    doc = Document(out / (name + "docx"))
    rows = [[c.text for c in row.cells] for row in doc.tables[-1].rows]
    book = load_workbook(out / (name + "xlsx"), read_only=True)
    try:
        data = [[str(value or "") for value in row] for row in book.active.values]
    finally:
        book.close()
    start = next(i for i, row in enumerate(data) if row[0] == "序号")
    assert len(rows) == count + 1 and rows == data[start:]
    assert rows[0] == ["序号", "等级", "问题类别", "原文位置", "原文摘录", "对照位置与内容", "判断依据"]
    assert any("随机序列" in row[4] and "出生月份" in row[5] for row in rows)
    return rows[0]


def verify_snapshots(fixture, originals):
    project, = (fixture / "Papercheck" / "Data" / "projects").iterdir()
    tasks = json.loads((project / "tasks.json").read_text(encoding="utf-8"))
    assert len(tasks) == 2 and {task["format"] for task in tasks} == set(FORMATS)
    for task in tasks:
        ext = task["format"]
        snapshot = project / "snapshots" / task["documentVersion"] / ("report." + ext)
        assert task["status"] == "completed" and task["sourceSha256"] == originals[ext] == sha(snapshot)
    return sha(project / "tasks.json")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, required=True)
    parser.add_argument("--candidate", default="stage02")
    parser.add_argument("--playwright", type=Path, default=Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright")
    parser.add_argument("--chromium", type=Path)
    args = parser.parse_args()
    build = args.build.resolve()
    assert build.parent == Path("/private/tmp") and build.name.startswith("papercheck-winbuild.")
    assert re.fullmatch(r"(?:candidate|stage)[0-9]+", args.candidate)
    ct = build / "cx-test"
    bottle = ct / "bottles" / "PC1020" / "drive_c" / "BridgeQA"
    assert bottle.parent.is_dir() and bottle.resolve() == bottle
    bottle.mkdir(exist_ok=True)
    source = build / args.candidate / "payload" / "python"
    assembly = source.parent / "Papercheck.dll"
    cs = Path(__file__).resolve().parents[2] / "desktop" / "windows" / "Browser.cs"
    bridge = dedent(re.search(r'private const string Bridge = """\n([\s\S]*?)\n\s*""";',
                              cs.read_text(encoding="utf-8"))[1])
    assert bridge.encode("utf-16le") in assembly.read_bytes()
    package = bottle / "python"
    if not package.exists():
        shutil.copytree(source, package)
    def fingerprint(folder):
        h = sha256()
        for path in sorted(folder.rglob("*")):
            if path.is_file():
                h.update((path.relative_to(folder).as_posix() + "\0" + sha(path)).encode())
        return h.hexdigest()
    package_id = fingerprint(source)
    assert fingerprint(package) == package_id
    shell = args.chromium or sorted((Path.home() / "Library/Caches/ms-playwright").glob(
        "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"))[-1]
    run = secrets.token_hex(16)
    fixture = bottle / run
    (build / "bridge").mkdir(exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="flow-", dir=build / "bridge"))
    out = work / "proof"
    out.mkdir()
    print("测试临时目录", work.name, flush=True)
    result = {"windowsPythonTreeSha256": package_id, "synthetic": True, "nativeWebView2": False,
              "assemblySha256": sha(assembly), "browserSourceSha256": sha(cs), "stage": args.candidate,
              "startedUtc": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    sessions = []
    with ThreadingHTTPServer(("127.0.0.1", 0), LoopbackModel) as model:
        assert model.server_port != 8765
        model.calls = []
        thread = Thread(target=model.serve_forever, daemon=True)
        thread.start()
        try:
            for phase in ("first", "reopen"):
                home = work / phase
                home.mkdir()
                sessions.append(secrets.token_hex(32))
                with service(ct, bottle, run, phase, sessions[-1]) as (port, version, server):
                    if phase == "first":
                        result.update(python=version, service=server)
                        originals = {ext: sha(fixture / (NAME + "." + ext)) for ext in FORMATS}
                        assert not model.calls
                    else:
                        assert request(port, "/api/projects", 403, sessions[0])["error"]["code"] == "desktop_session_required"
                    params = dict(phase=phase, port=port, session=sessions[-1], modelPort=model.server_port, bridge=bridge,
                                  model=MODEL, name=NAME, fixture=str(fixture), out=str(out))
                    cmd = [shutil.which("node"), str(Path(__file__).with_suffix(".mjs").resolve()),
                           str(args.playwright.resolve()), str(shell.resolve())]
                    env = dict(HOME=str(home), TMPDIR=str(home) + "/", CFFIXED_USER_HOME=str(home), PATH="/usr/bin:/bin")
                    proc = subprocess.run(cmd, input=json.dumps(params).encode(), cwd=home, env=env,
                                          capture_output=True, timeout=190)
                    if proc.returncode:
                        error = proc.stderr.decode(errors="replace")
                        for key in sessions:
                            error = error.replace(key, "[redacted]")
                        raise RuntimeError(error[:3000])
                    result[phase] = json.loads(proc.stdout)
                    assert result[phase]["bridgeSha256"] == sha256(bridge.encode()).hexdigest()
                print(phase, "已正常退出", model.calls, flush=True)
                assert model.calls == ["catalog", "probe", "review", "review"]
                assert originals == {ext: sha(fixture / (NAME + "." + ext)) for ext in FORMATS}
                result[phase]["tasksSha256"] = verify_snapshots(fixture, originals)
        finally:
            model.shutdown()
            thread.join(2)
    assert result["first"]["manuscripts"] == result["reopen"]["manuscripts"]
    assert result["first"]["tasksSha256"] == result["reopen"]["tasksSha256"]
    result.update(modelCalls=model.calls, originalSha256=originals, originalsUnchanged=True,
                  snapshotsMatch=True, cleanShutdownCount=2, oldSessionRejected=True, noExtraReviews=True)
    for ext in FORMATS:
        result["columns"] = verify_exports(out, ext, result["first"]["manuscripts"][ext]["count"])
        source_file = NAME + "." + ext
        shutil.copyfile(fixture / source_file, out / source_file)
    assert fingerprint(package) == package_id
    for folder in (fixture, out):
        for file in folder.rglob("*"):
            if file.is_file():
                payload = file.read_bytes()
                if file.suffix in (".docx", ".xlsx"):
                    with ZipFile(file) as archive:
                        payload = b"".join(archive.read(path) for path in archive.namelist())
                        assert not any(s in payload for s in [b"BridgeQA", b"/Users/", b"/private/tmp/", b"pc_session="])
                assert all(key.encode() not in payload for key in sessions)
    result.update(sessionInDataOrEvidence=False, proofSha256={p.name: sha(p) for p in sorted(out.iterdir())})
    (out / "results.json").write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("联测通过", out.name, flush=True)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("请启用断言")
    if os.name == "nt":
        windows_service()
    else:
        main()
