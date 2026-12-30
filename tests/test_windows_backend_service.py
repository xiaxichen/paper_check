"""Windows 私有桌面协议。只连接本次测试启动的随机 IPv4 回环端口。"""

from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
from queue import Queue
import re
import secrets
import socket
import subprocess
import sys
import tempfile
from threading import Condition, Event, Thread
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from docx import Document
from openpyxl import load_workbook
import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import app, local_files
from server.exporter import SEVEN_COLUMNS
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store
from read_3033_config_fixture import review_model, paragraph_opinion

SHUTDOWN = "/api/desktop/shutdown"


def request(port, path, status, body=None, **headers):
    connection = HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
        response = connection.getresponse()
        data = response.read()
        if response.status != status:
            raise AssertionError((path, status, response.status))
        return response.headers, data
    finally:
        connection.close()


class PrivateService(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="pc-service-")
        self.addCleanup(temp.cleanup)
        self.base = local_files.local_path(temp.name).resolve()
        self.enterContext(patch.object(tempfile, "tempdir", str(self.base)))
        self.frontend = self.base / "frontend"
        self.frontend.mkdir()
        (self.frontend / "index.html").write_text("<h1>合成工作台</h1>", encoding="utf-8")
        self.secret = secrets.token_hex(32)
        self.store = Store(self.base / "Data")
        self.service = SnapshotService(self.store)
        self.runner = Orchestrator(self.store)
        handler = app.make_handler(self.service, self.runner, self.frontend, ResultService(self.store),
                                   desktop_session=self.secret)
        server_type = app.WindowsHTTPServer if os.name == "nt" else ThreadingHTTPServer
        # Receiving a Content-Length response does not mean the request thread
        # has finished its journal write and released the desktop busy gate.
        # Observe that boundary explicitly, without relaxing the 202 assertion.
        idle = self.idle = Condition()
        outstanding = self.outstanding = set()
        class ObservedHandler(handler):
            def do_POST(self):
                with idle:
                    outstanding.add(self)
                try:
                    super().do_POST()
                finally:
                    with idle:
                        outstanding.discard(self)
                        idle.notify_all()
        self.server = self.enterContext(server_type(("127.0.0.1", 0), ObservedHandler))
        self.port = self.server.server_port
        self.thread = Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        self.thread.start()
        self.addCleanup(self.thread.join, 3)
        self.addCleanup(self.server.shutdown)

    def authorize(self):
        headers, html = request(self.port, "/", 200, **{"X-Papercheck-Desktop": self.secret})
        self.assertNotIn(self.secret.encode("ascii"), html)
        self.assertIn("HttpOnly", headers["Set-Cookie"])
        self.assertIn("SameSite=Strict", headers["Set-Cookie"])
        self.assertIn("frame-ancestors 'none'", headers["Content-Security-Policy"])
        self.cookie = {"Cookie": headers["Set-Cookie"].split(";")[0]}

    def shutdown(self):
        with self.idle:
            self.assertTrue(self.idle.wait_for(lambda: not self.outstanding, timeout=5),
                            "A preceding command did not complete")
        _, response = request(self.port, SHUTDOWN, 202, {}, **self.cookie)
        self.assertEqual(json.loads(response), {"accepted": True})
        self.thread.join(3)
        self.assertFalse(self.thread.is_alive())

    def test_private_commands_are_bound_to_the_current_cookie_and_port(self):
        request(self.port, "/api/health", 200)
        request(self.port, "/api/projects", 403)
        request(self.port, SHUTDOWN, 403, {}, **{"X-Papercheck-Desktop": self.secret})
        self.authorize()
        for extra in ({"Host": f"localhost:{self.port}"}, {"Origin": "http://127.0.0.1:1"},
                      {"Sec-Fetch-Site": "cross-site"}, {"Cookie": "pc_session=" + "0" * 64},
                      {"Cookie": self.cookie["Cookie"] + "; pc_session=other"}):
            request(self.port, SHUTDOWN, 403, {}, **{**self.cookie, **extra})
        request(self.port, SHUTDOWN, 400, {"extra": True}, **self.cookie)
        request(self.port, "/api/projects", 200, **self.cookie)
        self.shutdown()

    def test_shutdown_busy_during_request_then_closes_without_losing_commit(self):
        self.authorize()
        entered, release = Event(), Event()
        create = self.service.create_project
        def blocked(**kwargs):
            entered.set()
            self.assertTrue(release.wait(8))
            return create(**kwargs)

        with patch.object(self.service, "create_project", side_effect=blocked), ThreadPoolExecutor(1) as pool:
            transfer = pool.submit(request, self.port, "/api/projects", 201, {"projectId": "single"}, **self.cookie)
            try:
                self.assertTrue(entered.wait(3))
                headers, response = request(self.port, SHUTDOWN, 409, {}, **self.cookie)
                self.assertEqual(json.loads(response)["error"]["code"], "desktop_busy")
                trace = headers["X-Papercheck-Trace"]
                self.assertRegex(trace, r"^[a-f0-9]{16}$")
                _,data = request(self.port,"/api/diagnostics?traceId="+trace,200,**self.cookie)
                last = json.loads(data)["events"][0]
                self.assertEqual((last["code"],last["localStatus"]),("desktop_busy",409))
            finally:
                release.set()
            transfer.result(5)
        with patch.object(self.runner.activity, "list", return_value={"active": [{"status": "indexing"}]}):
            request(self.port, SHUTDOWN, 409, {}, **self.cookie)
        self.shutdown()
        self.assertEqual(list(Store(self.store.root).load_registry()), ["single"])

    def test_shutdown_after_rejected_response_waits_for_handler_finalization(self):
        self.authorize()
        entered, release = Event(), Event()
        handler = self.server.RequestHandlerClass
        route = handler._route
        def hold(instance, method, parsed, **kwargs):
            result = route(instance, method, parsed, **kwargs)
            if parsed.path == "/api/reviews" and method == "POST":
                entered.set()
                self.assertTrue(release.wait(8))
            return result
        with patch.object(app, "WINDOWS", True), patch.object(handler, "_route", hold):
            try:
                request(self.port, "/api/reviews", 403, {}, **self.cookie)
                self.assertTrue(entered.wait(3))
                _, busy = request(self.port, SHUTDOWN, 409, {}, **self.cookie)
                self.assertEqual(json.loads(busy)["error"]["code"], "desktop_busy")
            finally:
                release.set()
        self.shutdown()

    def test_windows_private_service_requires_desktop_for_filesystem_paths(self):
        self.authorize()
        target = self.base / "未经窗口确认.xlsx"
        sentinel = self.base / "保留原稿.docx"
        sentinel.write_bytes(b"original")
        with patch.object(app, "WINDOWS", True):
            for path, data in (("/api/reviews", {"sourcePath": str(sentinel)}),
                               ("/api/reviews/ignored/export", {"savePath": str(target)}),
                               ("/api/reviews/ignored/export/", {"savePath": str(sentinel)})):
                _, resp = request(self.port, path, 403, data, **self.cookie)
                self.assertIn("另存为", json.loads(resp)["error"]["message"])
                self.assertNotIn(str(self.base), resp.decode())
        self.assertFalse(target.exists())
        self.assertEqual(sentinel.read_bytes(), b"original")
        self.shutdown()

    def test_binary_upload_requires_explicit_model_and_preserves_history_and_exports(self):
        self.authorize()
        request(self.port, "/api/projects", 201, {"projectId": "isolated"}, **self.cookie)
        name = "合成，报告；甲, 乙; 123.docx"
        doc, stream = Document(), BytesIO()
        doc.add_paragraph("任务记录已复核。。")
        doc.save(stream)
        raw = stream.getvalue()
        params = {"X-Papercheck-Name": quote(name), "X-Papercheck-Project": "isolated",
                  "X-Papercheck-Request": "submit", "X-Papercheck-Model": "rules-only"}
        request(self.port, "/api/reviews/upload", 400, raw, **self.cookie, **params)
        self.assertEqual(self.store.load_tasks("isolated"), [])
        params["X-Papercheck-Model"] = self.enterContext(review_model(paragraph_opinion("任务记录已复核。。")))
        _, response = request(self.port, "/api/reviews/upload", 201, raw, **self.cookie, **params)
        queued = json.loads(response)
        self.assertEqual(queued["originalName"], name)
        self.assertEqual(Path(queued["snapshotPath"]).read_bytes(), raw)
        ids = {k: queued[k] for k in ("projectId", "taskId")}
        _, response = request(self.port, "/api/reviews/start", 200, ids, **self.cookie)
        done = json.loads(response)
        self.assertIn(done["status"], ("completed", "partial"))
        base = "/api/reviews/" + done["taskId"]
        for fmt in ("xlsx", "docx"):
            body = {"projectId": "isolated", "resultId": done["resultId"], "tier": "standard", "format": fmt}
            headers, binary = request(self.port, base + "/download", 200, body, **self.cookie)
            self.assertEqual(headers.get_filename(), "review." + fmt)
            self.assertNotIn(self.secret.encode(), binary)
            if fmt == "docx":
                table, = [t for t in Document(BytesIO(binary)).tables if t.rows[0].cells[0].text == SEVEN_COLUMNS[0]]
                columns = [cell.text for cell in table.rows[0].cells]
                self.assertIn("任务记录已复核", " ".join(cell.text for cell in table.rows[1].cells))
            else:
                workbook = load_workbook(BytesIO(binary), read_only=True)
                columns = next(row for row in workbook.active.values if row[0] == SEVEN_COLUMNS[0])
                workbook.close()
            self.assertEqual(list(columns), list(SEVEN_COLUMNS))
            path = self.base / f"导出, 审核;清单.{fmt}"
            body["savePath"] = str(path)
            if os.name == "nt":
                # The desktop writes the bytes returned by /download in its
                # native Save dialog. Paths are off limits to the HTTP handler.
                request(self.port, base + "/export", 403, body, **self.cookie)
                self.assertFalse(path.exists())
                path.write_bytes(b"original")
                request(self.port, base + "/export", 403, body, **self.cookie)
                self.assertEqual(path.read_bytes(), b"original")
                continue
            request(self.port, base + "/export", 200, body, **self.cookie)
            original = path.read_bytes()
            request(self.port, base + "/export", 409, body, **self.cookie)
            self.assertEqual(path.read_bytes(), original)
            body["savePath"] = str(self.store.root / ("blocked." + fmt))
            request(self.port, base + "/export", 400, body, **self.cookie)
        self.shutdown()
        row, = SnapshotService(Store(self.store.root)).get_doc_history("isolated")
        self.assertEqual(row["resultId"], done["resultId"])
        self.assertEqual(row["originalName"], name)
        self.assertFalse(list(self.base.glob("papercheck-*")))

    def test_pdf_with_text_layer_reopens_from_exact_snapshot(self):
        self.authorize()
        request(self.port, "/api/projects", 201, {"projectId": "pdf"}, **self.cookie)
        with pymupdf.open() as source:
            page = source.new_page()
            page.insert_text((48, 88), "A synthetic report for the local review service. Trial count 108.")
            raw = source.tobytes()
        params = {"X-Papercheck-Name": quote("测试稿，甲; 乙.pdf"), "X-Papercheck-Project": "pdf",
                  "X-Papercheck-Request": "review-pdf", "X-Papercheck-Model": self.enterContext(review_model())}
        _, receipt = request(self.port, "/api/reviews/upload", 201, raw, **self.cookie, **params)
        ids = {k: json.loads(receipt)[k] for k in ("projectId", "taskId")}
        _, response = request(self.port, "/api/reviews/start", 200, ids, **self.cookie)
        task = json.loads(response)
        self.assertIn(task["status"], ("completed", "partial"))
        self.shutdown()
        saved = Store(self.store.root)
        self.assertEqual(Path(task["snapshotPath"]).read_bytes(), raw)
        record = ResultService(saved).query("pdf", task["taskId"], task["resultId"], "standard")
        self.assertEqual(record["documentVersion"], task["documentVersion"])
        index = SnapshotService(saved).get_parse_index("pdf", task["taskId"])
        self.assertEqual(index.totalPageCount, 1)
        self.assertIn("Trial count 108", index.pages[0].textLines[0].text)

    @unittest.skipUnless(os.name == "nt", "Windows 11 x64 Winsock 实测")
    def test_native_winsock_excludes_a_second_listener(self):
        with socket.socket() as second:
            second.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            with self.assertRaises(OSError):
                second.bind(("127.0.0.1", self.port))


class Startup(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "随包 Windows 解释器私有管道实测")
    def test_packaged_interpreter_private_pipe_and_root_lock(self):
        interpreter = Path(sys.executable).resolve()
        installed = interpreter.parent / "Lib" / "site-packages" / "server" / "app.py"
        if not installed.is_file() or not installed.samefile(app.__file__):
            self.skipTest("使用安装包内的 python.exe 运行此项。")
        with tempfile.TemporaryDirectory(prefix="pc-桌面, 测试;-") as work:
            base = Path(work).resolve()
            data = base / "Papercheck" / "Data"
            scratch = data.parent / "Sessions" / secrets.token_hex(16) / "Temp"
            frontend = base / "frontend"
            for folder in (data, scratch, frontend):
                folder.mkdir(parents=True)
            (frontend / "index.html").write_text("synthetic", encoding="utf-8")
            env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE") if k in os.environ}
            env.update(LOCALAPPDATA=work, APPDATA=work, USERPROFILE=work, TEMP=str(scratch), TMP=str(scratch),
                       PATH=os.pathsep.join((str(interpreter.parent), str(Path(env["SYSTEMROOT"]) / "System32"))))
            args = [str(interpreter), "-IB", "-X", "utf8", "-m", "server.app", "--private-desktop",
                    "--host", "127.0.0.1", "--port", "0", "--root", str(data), "--frontend", str(frontend)]
            secret = secrets.token_hex(32)
            options = dict(cwd=work, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           creationflags=subprocess.CREATE_NO_WINDOW)
            with subprocess.Popen(args, stdin=subprocess.PIPE, **options) as child:
                try:
                    child.stdin.write((secret + "\n").encode("ascii"))
                    child.stdin.close()
                    lines = Queue()
                    def drain():
                        for line in child.stderr:
                            lines.put(line.strip())
                        lines.put(None)
                    reader = Thread(target=drain, daemon=True)
                    reader.start()
                    while True:
                        line = lines.get(timeout=30)
                        if line is None:
                            self.fail("private child exited before the readiness line")
                        self.assertNotIn(secret.encode(), line)
                        self.assertNotIn(work.encode(), line)
                        ready = re.fullmatch(rb"papercheck server listening on http://127\.0\.0\.1:(\d+) \(root=private\)", line)
                        if ready:
                            break
                    port = int(ready[1])
                    self.assertGreater(port, 0)
                    headers, _ = request(port, "/", 200, **{"X-Papercheck-Desktop": secret})
                    cookie = headers["Set-Cookie"].split(";")[0]
                    request(port, "/api/projects", 201, {"projectId": "trial"}, Cookie=cookie)
                    second = subprocess.run(args, input=(secrets.token_hex(32) + "\n").encode(),
                                            timeout=30, **options)
                    self.assertNotEqual(second.returncode, 0)
                    self.assertNotIn(b"listening on", second.stderr)
                    request(port, SHUTDOWN, 202, {}, Cookie=cookie)
                    self.assertEqual(child.wait(timeout=10), 0)
                    reader.join(timeout=3)
                finally:
                    if child.poll() is None:
                        child.kill()
            self.assertEqual(list(Store(data).load_registry()), ["trial"])
            with local_files.file_lock(data / ".service.lock"):
                self.assertTrue((data / ".service.lock").exists())

    def test_exclusive_set_before_bind_and_no_reverse_lookup(self):
        calls = []
        sock = MagicMock()
        sock.setsockopt.side_effect = lambda *args: calls.append(("option", *args))
        sock.bind.side_effect = lambda *args: calls.append(("bind", *args))
        sock.getsockname.return_value = ("127.0.0.1", 58973)
        server = app.WindowsHTTPServer.__new__(app.WindowsHTTPServer)
        server.socket, server.server_address = sock, ("127.0.0.1", 0)
        with patch.object(socket, "SO_EXCLUSIVEADDRUSE", -5, create=True), \
                patch.object(socket, "getfqdn", side_effect=AssertionError("unexpected DNS")):
            server.server_bind()
        self.assertEqual(calls, [("option", socket.SOL_SOCKET, -5, 1), ("bind", ("127.0.0.1", 0))])
        self.assertEqual(server.server_port, 58973)

    def test_malformed_handshake_rejected_before_opening_storage(self):
        for data in (b"\n", b"a" * 64, b"A" * 64 + b"\n", b"e" * 65 + b"\n", b"\xef\xbb\xbf" + b"f" * 64 + b"\n"):
            with patch.object(sys, "stdin", SimpleNamespace(buffer=BytesIO(data))), \
                    patch.object(sys, "stderr", MagicMock()), patch.object(app, "Store") as opening, \
                    self.assertRaises(SystemExit):
                app.main(["--private-desktop", "--root", "placeholder", "--port", "0"])
            opening.assert_not_called()

    def test_service_lease_released_on_abrupt_process_exit(self):
        with tempfile.TemporaryDirectory() as work:
            path = local_files.local_path(work) / ".service.lock"
            module_root = str(Path(local_files.__file__).resolve().parents[1])
            child = (
                "import os,sys\nsys.path.insert(0,sys.argv[1])\n"
                "from pathlib import Path\nfrom server.local_files import file_lock\n"
                "with file_lock(Path(sys.argv[2])):\n"
                "    print('locked',flush=True)\n    sys.stdin.buffer.read(1)\n    os._exit(0)\n"
            )
            env = {k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR", "PATH") if k in os.environ}
            env.update(HOME=work, TEMP=work, TMP=work, TMPDIR=work)
            with subprocess.Popen([sys.executable, "-IB", "-X", "utf8", "-c", child, module_root, str(path)],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=work, env=env) as process:
                try:
                    self.assertEqual(process.stdout.readline().strip(), b"locked")
                    with self.assertRaises(OSError), local_files.file_lock(path):
                        self.fail("simultaneous lease")
                    process.communicate(b"x", timeout=10)
                    self.assertEqual(process.returncode, 0)
                finally:
                    if process.poll() is None:
                        process.kill()
            with local_files.file_lock(path):
                self.assertTrue(path.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
