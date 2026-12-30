"""工作目录、材料预检和确认提交的 HTTP 联调。套接字使用内存通道，模型由合成回执代替。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import errno
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zipfile

from docx import Document
from openpyxl import Workbook
import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import material_batches, workspace  # noqa: E402
from server.app import make_handler  # noqa: E402
from server.models import ApiError  # noqa: E402
from server.orchestrator import Orchestrator  # noqa: E402
from server.snapshot import SnapshotService  # noqa: E402
from server.store import Store  # noqa: E402

DIRECTORY = "/api/projects/alpha/directory"
WORKSPACE = "/api/projects/alpha/materials/preview"
PREVIEW = "/api/materials/preview"
RELEASE = "/api/materials/release"
SUBMIT = "/api/reviews/materials"
TOKEN = "c" * 64


def manuscript(project: str) -> bytes:
    doc = Document()
    doc.add_heading(f"{project} 研究报告", level=1)
    doc.add_paragraph(f"本研究纳入 {project} 项目数据，详见附表.xlsx。")
    output = BytesIO()
    doc.save(output)
    return output.getvalue()


def spreadsheet(number: int) -> bytes:
    output = BytesIO()
    book = Workbook()
    book.active.append(["项目", "计数"])
    book.active.append(["人数", number])
    book.save(output)
    book.close()
    return output.getvalue()


def pdf(title: str) -> bytes:
    with pymupdf.open() as draft:
        draft.new_page().insert_text((60, 80), title)
        return draft.tobytes()


def payload(entries: dict, kind="files") -> bytes:
    if kind == "zip":
        archive = BytesIO()
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as package:
            for name, content in entries.items():
                package.writestr(name, content)
        entries = {"资料.zip": archive.getvalue()}
    files = [{"path": name, "size": len(content)} for name, content in entries.items()]
    header = json.dumps({"kind": kind, "files": files}, ensure_ascii=False).encode()
    return len(header).to_bytes(4, "big") + header + b"".join(entries.values())


class _Channel:
    """让 BaseHTTPRequestHandler 走完整请求行、头部、会话、路由与响应处理。"""

    def __init__(self, data: bytes):
        self.data = data
        self.sent = bytearray()

    def makefile(self, mode, size):
        return BytesIO(self.data)

    def sendall(self, body):
        self.sent.extend(body)


@unittest.skipUnless(os.name == "posix", "本轮工作目录仅使用 POSIX 路径授权")
class WorkspaceIntakeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = {
            "甲/报告.docx": manuscript("甲"), "乙/报告.docx": manuscript("乙"),
            "甲/附表.xlsx": spreadsheet(12), "乙/附表.xlsx": spreadsheet(34),
            "共用/方案.pdf": pdf("Shared protocol"),
            "丙/报告.pdf": pdf("Unassigned report"), "丙/附表.xlsx": spreadsheet(56),
            "说明.txt": b"not part of review",
        }

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        from server import adapters
        import chat_review_fixture
        self.stack.enter_context(patch.dict(os.environ, PAPERCHECK_BASE_URL="http://127.0.0.1:51099/v1",
                                              PAPERCHECK_MODEL="workspace-fixture", PAPERCHECK_API_KEY=""))
        self.stack.enter_context(patch.object(adapters.LocalModelGateway,"complete",chat_review_fixture.clear))
        self.root = Path(self.stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.work = self.root / "工作 甲"
        self.other = self.root / "工作 乙"
        self.other.mkdir()
        self.alternative = self.root / "工作 甲（新）"
        self.alternative.mkdir()
        for name, content in self.files.items():
            original = self.work / name
            original.parent.mkdir(parents=True, exist_ok=True)
            original.write_bytes(content)
        self.stack.enter_context(patch.object(Path, "home", return_value=self.root / "home"))
        self.start_app()
        self.send("/api/projects", {"projectId": "alpha", "name": "甲项目"}, status=201)
        self.send("/api/projects", {"projectId": "beta", "name": "乙项目",
                                    "directory": str(self.other)}, status=201)

    def start_app(self):
        if hasattr(self, "handler"):
            self.handler.material_batches.close()
        self.store = Store(self.root / "store")
        self.service = SnapshotService(self.store)
        self.handler = make_handler(self.service, Orchestrator(self.store), desktop_session=TOKEN)
        self.handler.log_request = lambda *args, **kwargs: None
        self.stack.callback(self.handler.material_batches.close)

    def send(self, route, body=None, *, status=200, headers=None):
        method = "GET" if body is None else "POST"
        binary = isinstance(body, bytes)
        raw = body if binary else json.dumps(body).encode() if body is not None else b""
        meta = {"Host": "127.0.0.1:8100", "Origin": "http://127.0.0.1:8100",
                "Cookie": "pc_session=" + TOKEN, "Content-Length": str(len(raw)),
                "Content-Type": "application/octet-stream" if binary else "application/json",
                **(headers or {})}
        lines = [f"{method} {route} HTTP/1.1", *(f"{k}: {v}" for k, v in meta.items()), "", ""]
        channel = _Channel("\r\n".join(lines).encode("ascii") + raw)
        self.handler(channel, ("127.0.0.1", 8101), SimpleNamespace(server_port=8100))
        head, payload_bytes = bytes(channel.sent).split(b"\r\n\r\n", 1)
        self.assertIn(b"Cache-Control: no-store", head)
        actual = int(head.split()[1])
        result = json.loads(payload_bytes)
        if status is None:
            return actual, result
        self.assertEqual(actual, status, (route, result.get("error")))
        if status >= 400:
            self.assertTrue(result["error"]["code"])
            self.assertTrue(result["error"]["message"])
        return result

    def bind(self, path=None):
        return self.send(DIRECTORY, {"directory": str(path if path is not None else self.work)})

    def preview(self):
        self.bind()
        return self.send(WORKSPACE, {})

    def submission(self, preview):
        return {"projectId": "alpha", "requestId": "request-1", "modelConfigId": "server-env",
                "previewId": preview["previewId"], "fingerprint": preview["fingerprint"],
                "plans": [{"main": "甲/报告.docx", "references": ["甲/附表.xlsx", "共用/方案.pdf"]},
                          {"main": "乙/报告.docx", "references": ["乙/附表.xlsx", "共用/方案.pdf"]}]}

    def assert_uncommitted(self):
        self.assertEqual(self.store.load_tasks("alpha"), [])
        self.assertEqual(self.store.load_doc_history("alpha"), [])
        self.assertEqual(list(self.store.snapshots_dir("alpha").iterdir()), [])

    def test_set_switch_cancel_restart_and_isolation(self):
        self.send(WORKSPACE, {}, status=400)
        self.assertEqual(self.bind()["directory"], str(self.work))
        self.start_app()
        self.assertEqual(workspace.bound_folder(self.service, "alpha")[0], self.work)
        self.assertEqual(workspace.bound_folder(self.service, "beta")[0], self.other)
        self.assertEqual(self.send("/api/projects/alpha")["directory"], str(self.work))
        self.send(DIRECTORY, {"directory":str(self.other)}, status=409)
        self.assertEqual(workspace.bound_folder(self.service,"alpha")[0],self.work)
        self.assertEqual(self.bind(self.alternative)["directory"], str(self.alternative))
        self.assertEqual(self.send(WORKSPACE, {})["files"], [])
        self.bind("")
        self.start_app()
        projects = {p["projectId"]: p["directory"] for p in self.send("/api/projects")["projects"]}
        self.assertEqual(projects, {"alpha": "", "beta": str(self.other)})
        self.assertEqual(self.send("/api/projects/alpha")["directory"], "")
        self.assertNotIn("workspaceIdentity", self.store.load_registry()["alpha"])
        self.send(WORKSPACE, {}, status=400)
        self.assertEqual(workspace.bound_folder(self.service, "beta")[0], self.other)
        self.assert_uncommitted()

    def test_old_preference_is_not_a_grant_and_failed_switch_rolls_back(self):
        self.store.set_project_directory("alpha", str(self.work))
        self.send(WORKSPACE, {}, status=400)
        self.bind()
        previous = self.store.load_registry()
        with patch.object(self.store, "save_registry", side_effect=OSError(errno.ENOSPC, "test")):
            self.send(DIRECTORY, {"directory": str(self.alternative)}, status=507)
        self.assertEqual(self.store.load_registry(), previous)
        self.assertEqual(self.service.get_project("alpha")["directory"], str(self.work))
        self.assertEqual(workspace.bound_folder(self.service, "alpha")[0], self.work)

    def test_session_and_folder_scoping(self):
        self.send(DIRECTORY, {"directory": str(self.work)}, headers={"Cookie": ""}, status=403)
        self.send(WORKSPACE, {}, headers={"Origin": "https://example.invalid"}, status=403)
        self.send(WORKSPACE, {"directory": str(self.work)}, status=400)
        self.send("/api/projects/not-found/directory", {"directory": str(self.work)}, status=404)
        self.send("/api/projects/not-found/materials/preview", {}, status=404)
        self.send(DIRECTORY, {"directory": str(self.other), "scan": True}, status=400)
        alias = self.root / "alias"
        alias.symlink_to(self.work)
        package = self.root / "test.app" / "Contents"
        package.mkdir(parents=True)
        for path in (None, "relative", self.work / "说明.txt", self.store.root,
                     self.store.root / "projects", self.root, alias, package):
            with self.subTest(path=path):
                self.send(DIRECTORY, {"directory": None if path is None else str(path)}, status=400)
        self.assertEqual(self.store.get_project_directory("alpha"), "")
        self.assertEqual(self.store.get_project_directory("beta"), str(self.other))
        self.assert_uncommitted()

    def test_lost_permissions_moved_and_replaced_folder(self):
        self.bind()
        real_access = os.access
        with patch.object(os, "access", lambda p, mode: p != self.work and real_access(p, mode)):
            self.send(WORKSPACE, {}, status=400)
        self.work.rename(self.root / "moved")
        self.send(WORKSPACE, {}, status=400)
        self.work.mkdir()
        (self.work / "new.pdf").write_bytes(pdf("replacement"))
        self.send(WORKSPACE, {}, status=409)
        self.assertEqual(self.handler.material_batches.previews, {})
        self.bind()
        self.assertEqual([f["path"] for f in self.send(WORKSPACE, {})["files"]], ["new.pdf"])
        self.assert_uncommitted()

    def test_preview_release_scope_and_change_before_confirmation(self):
        preview = self.preview()
        key = preview["previewId"]
        scratch = Path(self.handler.material_batches.previews[key].folder.name)
        self.assertTrue(scratch.is_dir())
        self.assertNotIn(str(self.root), json.dumps(preview, ensure_ascii=False))
        self.assertEqual([s["path"] for s in preview["skipped"]], ["说明.txt"])
        self.assertEqual({"甲/报告.docx", "乙/报告.docx", "共用/方案.pdf", "丙/报告.pdf"},
                         {r["path"] for r in preview["reports"]})
        self.assertTrue(all(not r["references"] for r in preview["reports"]))
        self.assertTrue(all(not f["roleLocked"] and "格式" in f["reason"] for f in preview["files"]))
        submission = self.submission(preview)
        self.send(SUBMIT, dict(submission, projectId="beta"), status=409)
        self.assertEqual(self.store.load_tasks("beta"), [])
        self.bind(self.alternative)
        self.send(SUBMIT, submission, status=409)
        self.assert_uncommitted()
        self.send(RELEASE, {"previewId": key})
        self.assertFalse(scratch.exists())
        self.bind()
        self.send(SUBMIT, submission, status=409)
        self.assert_uncommitted()

    def test_confirm_only_chosen_snapshots_and_replay_after_restart(self):
        preview = self.preview()
        self.assert_uncommitted()
        submission = self.submission(preview)
        result = self.send(SUBMIT, submission, status=201)
        self.assertEqual(self.handler.material_batches.previews, {})
        tasks = result["tasks"]
        self.assertEqual(len(tasks), 2)
        self.assertEqual(len({t["taskId"] for t in tasks}), 2)
        self.assertEqual(len({t["documentVersion"] for t in tasks}), 2)
        snapshots = self.store.snapshots_dir("alpha")
        expected = set()
        for index, (task, plan) in enumerate(zip(tasks, submission["plans"]), 1):
            self.assertEqual(task["status"], "queued")
            self.assertEqual(task["originalName"], "报告.docx")
            self.assertEqual(task["sourcePath"], "")
            meta = task["materials"]
            self.assertEqual((meta["index"], meta["count"], meta["groupId"]),
                             (index, 2, result["groupId"]))
            self.assertEqual([f["path"] for f in meta["files"]], [plan["main"], *plan["references"]])
            main = Path(task["snapshotPath"])
            self.assertEqual(main.read_bytes(), self.files[plan["main"]])
            expected.add(main)
            related = list(material_batches.reference_sources(self.store, task))
            self.assertEqual([name for _, name in related], plan["references"])
            for path, name in related:
                self.assertEqual(path.read_bytes(), self.files[name])
                expected.add(path)
        self.assertEqual(len(expected), 5)
        self.assertEqual({p for p in snapshots.rglob("*") if p.is_file()}, expected)
        self.assertTrue(all(stat.S_IMODE(p.stat().st_mode) == 0o444 for p in expected))
        self.assertEqual({p.relative_to(self.work).as_posix(): p.read_bytes()
                          for p in self.work.rglob("*") if p.is_file()
                          and ".papercheck" not in p.relative_to(self.work).parts}, self.files)
        self.assertTrue((self.work/".papercheck"/"index.json").is_file())
        self.assertEqual(list((self.work/"项目资料").iterdir()), [])
        self.start_app()
        self.assertEqual(self.send(SUBMIT, submission), result)
        self.assertEqual(self.send("/api/projects/alpha/tasks")["tasks"], tasks)
        history = self.send("/api/projects/alpha/history")["history"]
        self.assertEqual([h["taskId"] for h in history], [t["taskId"] for t in tasks])
        self.send(SUBMIT, dict(submission, plans=submission["plans"][:1]), status=409)
        self.assertEqual(len(self.store.load_tasks("alpha")), 2)
        self.assertEqual(self.store.load_tasks("beta"), [])

    def test_upload_preview_and_pdf_confirmation(self):
        previews = [self.send(PREVIEW, payload(self.files, kind)) for kind in ("zip", "folder", "files")]
        self.assertEqual({p["kind"] for p in previews}, {"zip", "folder", "files"})
        self.assertEqual(len({p["fingerprint"] for p in previews}), 1)
        self.assert_uncommitted()
        body = self.submission(previews[0])
        body["plans"] = [{"main": "丙/报告.pdf", "references": ["甲/报告.docx"]}]
        task = self.send(SUBMIT, body, status=201)["tasks"][0]
        self.assertEqual(task["format"], "pdf")
        self.assertEqual(task["materials"]["kind"], "zip")
        self.assertEqual(Path(task["snapshotPath"]).read_bytes(), self.files["丙/报告.pdf"])
        self.assertEqual(len(list(material_batches.reference_sources(self.store, task))), 1)

    def test_bad_transport_or_untrusted_plan_never_commits(self):
        data = payload(self.files)
        self.send(PREVIEW, data, headers={"Content-Type": "application/json"}, status=400)
        self.send(PREVIEW, data[:-1], headers={"Content-Length": str(len(data))}, status=400)
        self.send(PREVIEW, data + b"x", status=400)
        self.send(PREVIEW, payload({"../bad.pdf": b"fake"}, "zip"), status=400)
        self.assertEqual(self.handler.material_batches.previews, {})
        submission = self.submission(self.preview())
        first, second = submission["plans"]
        self.send(SUBMIT, dict(submission, fingerprint="changed"), status=409)
        self.send(SUBMIT, dict(submission, modelConfigId=""), status=400)
        self.send(SUBMIT, dict(submission, directory=str(self.other)), status=400)
        for plan in (first, {"main": "甲/附表.xlsx"}, {"main": "missing.pdf"},
                     dict(second, references=["乙/报告.docx"]), dict(second, references=["missing.pdf"]),
                     dict(second, references=["甲/附表.xlsx"] * 2), dict(second, modelCallLimit=True),
                     dict(second, pdfVision=True), dict(second, snapshotPath="/invalid")):
            with self.subTest(plan=plan):
                self.send(SUBMIT, dict(submission, plans=[first, plan]), status=400)
                self.assert_uncommitted()
        self.assertEqual(len(self.send(SUBMIT, submission, status=201)["tasks"]), 2)

    def test_concurrent_duplicate_submissions_are_atomic(self):
        body = self.submission(self.preview())
        with ThreadPoolExecutor(max_workers=2) as workers:
            replies = list(workers.map(lambda _: self.send(SUBMIT, body, status=None), range(2)))
        self.assertEqual(sorted(status for status, _ in replies), [200, 201])
        self.assertEqual(replies[0][1], replies[1][1])
        self.assertEqual(len(self.store.load_tasks("alpha")), 2)
        self.assertEqual(len(self.store.load_doc_history("alpha")), 2)

    def test_snapshot_and_registry_write_failures_roll_back_the_batch(self):
        body = self.submission(self.preview())
        copy = material_batches._copy_snapshot

        def fail_on_second_report(source, target):
            if source.read_bytes() == self.files["乙/报告.docx"]:
                raise OSError(errno.ENOSPC, "test")
            return copy(source, target)

        with patch.object(material_batches, "_copy_snapshot", fail_on_second_report):
            self.send(SUBMIT, body, status=507)
        self.assert_uncommitted()
        with patch.object(self.store, "save_tasks", side_effect=OSError(errno.ENOSPC, "test")):
            self.send(SUBMIT, body, status=507)
        self.assert_uncommitted()
        self.send(SUBMIT, body, status=201)

    def test_history_index_recovers_after_commit_without_duplicate_snapshots(self):
        body = self.submission(self.preview())
        with patch.object(self.store, "save_doc_history", side_effect=OSError(errno.ENOSPC, "test")):
            self.send(SUBMIT, body, status=500)
        tasks = self.store.load_tasks("alpha")
        self.assertEqual(len(tasks), 2)
        self.assertFalse(self.store.load_doc_history("alpha"))
        self.start_app()
        restored = self.send("/api/projects/alpha/history")["history"]
        self.assertEqual([h["taskId"] for h in restored], [t["taskId"] for t in tasks])
        self.assertEqual(self.send(SUBMIT, body)["tasks"], tasks)
        self.assertEqual(len(self.store.load_doc_history("alpha")), 2)

    def test_cached_or_final_reference_changes_are_detected(self):
        preview = self.preview()
        cached = self.handler.material_batches.previews[preview["previewId"]].data["items"]
        ref = next(i["file"] for i in cached if i["path"] == "甲/附表.xlsx")
        ref.write_bytes(b"x" * ref.stat().st_size)
        self.send(SUBMIT, self.submission(preview), status=409)
        self.assert_uncommitted()
        task = self.send(SUBMIT, self.submission(self.preview()), status=201)["tasks"][0]
        shared = next(material_batches.reference_sources(self.store, task))[0]
        shared.chmod(0o600)
        shared.write_bytes(b"x" * shared.stat().st_size)
        with self.assertRaises(ApiError):
            list(material_batches.reference_sources(self.store, task))
        self.assertNotEqual(hashlib.sha256(shared.read_bytes()).hexdigest(),
                            task["materials"]["files"][1]["sha256"])


if __name__ == "__main__":
    unittest.main()
