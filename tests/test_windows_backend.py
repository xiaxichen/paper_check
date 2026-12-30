"""1020 后端回归。合成稿、隔离存储和模拟凭据，标准库 unittest 可复跑。"""

from __future__ import annotations

import ctypes as ct
import errno
from io import BytesIO
import json
import os
from pathlib import Path, PureWindowsPath
import secrets
import stat
import sys
import tempfile
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import quote

from docx import Document
import pymupdf

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, app, browser, local_files, model_settings, results, snapshot, store, win_credentials
from server.models import ApiError, ErrorCode
from server.orchestrator import Orchestrator
from server.snapshot import SnapshotService
from server.store import Store, atomic_write_json
from chat_review_fixture import case_profile


def document(kind):
    if kind == "pdf":
        with pymupdf.open() as doc:
            doc.new_page().insert_text((40, 80), "Synthetic review. Count 108.")
            return doc.tobytes()
    doc, data = Document(), BytesIO()
    doc.add_paragraph("合成报告，筛查表记录为 108 行。")
    doc.save(data)
    return data.getvalue()


class Isolated(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="pc-中文 空格,分号;-")
        self.addCleanup(tmp.cleanup)
        self.base = local_files.local_path(tmp.name).resolve()
        self.data = Store(self.base / "Data")
        self.service = SnapshotService(self.data)
        self.service.create_project("Test")
        self.original = self.base / "报告，修订；v2, 含;标点.pdf"
        self.original.write_bytes(document("pdf"))


class Paths(unittest.TestCase):
    def test_windows_filenames_count_utf16_units(self):
        for name in ("小, 样; 本.pdf", "甲" * 250 + ".docx", "𠀀" * 125 + ".pdf", "company.txt", "com10.pdf"):
            self.assertTrue(local_files.valid_windows_name(name), name)
        for name in ("", ".", "..", "NUL.pdf", "CoN .docx", "LPT¹.docx", "COM9", "AUX",
                     "conout$.pdf", "prn.txt", "a.", "b ", "c\x00", "a:b.docx", "a|b", "a/b",
                     "x\\y", "甲" * 251 + ".docx", "𠀀" * 126 + ".docx"):
            self.assertFalse(local_files.valid_windows_name(name), name)

    def test_path_preflight_before_access(self):
        path = "C:/资料 审查,甲;乙/" + ("长目录/" * 80) + "清单.docx"
        normalized = local_files.windows_path(path)
        self.assertEqual(normalized, PureWindowsPath("\\\\?\\" + path))
        self.assertEqual(local_files.windows_path(normalized), normalized)
        for raw in ("project.docx", "C:relative", r"\root", r"\\server\share\test", r"\\.\C:\a",
                    r"\\?\UNC\host\share\a", r"\\?\GLOBALROOT\Device\a", r"\\?\C:\..\a",
                    r"C:\NUL.txt", r"C:\Data.\a", r"C:\D \a", r"C:\.\b", r"C:\a:b.docx"):
            with self.subTest(raw=raw), self.assertRaises(ApiError):
                local_files.windows_path(raw)
        with patch.object(local_files, "WINDOWS", True):
            for value in ("CON", "Test.", "Nul.any", "COM2", "a:b"):
                with self.assertRaises(ApiError):
                    local_files.check_id(value, "projectId")

    def test_private_root_and_session_temp_are_separate(self):
        base = r"C:\Users\合成, 人;甲\AppData\Local"
        data = base + r"\Papercheck\Data"
        temp = base + "\\Papercheck\\Sessions\\" + "e" * 32 + "\\Temp"
        env = {"LOCALAPPDATA": base, "TEMP": temp, "TMP": temp}
        self.assertEqual(app._windows_desktop_paths(data, env)[1], local_files.windows_path(temp))
        for root, config in ((data, {**env, "TMP": data}), (data, {**env, "TEMP": ""}),
                             (data, {**env, "TMP": data, "TEMP": data}), (temp, env),
                             (data, {**env, "LOCALAPPDATA": "Z:\\"})):
            with self.assertRaises(ApiError):
                app._windows_desktop_paths(root, config)

    def test_nonlocal_volume_and_reparse_points(self):
        path = local_files.windows_path(r"C:\test")
        with patch.object(local_files, "_kernel") as kernel:
            for kind in (0, 1, 4, 5, 6):
                kernel.return_value.GetDriveTypeW.return_value = kind
                with self.assertRaises(ApiError):
                    local_files._local_volume(path)
            kernel.return_value.GetDriveTypeW.return_value = 2
            local_files._local_volume(path)
            with self.assertRaises(ApiError):
                local_files._local_volume(path, fixed=True)
            kernel.return_value.GetDriveTypeW.return_value = 3
            local_files._local_volume(path, fixed=True)
        for flag in (0x0400, 0x1000, 0x40000, 0x400000):
            self.assertFalse(local_files._plain(SimpleNamespace(st_mode=stat.S_IFREG, st_file_attributes=flag)))


class FileTests(Isolated):
    def test_no_posix_uid_and_windows_long_unicode_upload(self):
        class WithoutUid:
            def __getattr__(self, key):
                if key == "geteuid":
                    raise AttributeError(key)
                return getattr(os, key)

        with patch.object(snapshot, "os", WithoutUid()), patch.object(browser, "WINDOWS", True), \
                patch.object(tempfile, "tempdir", str(self.base)):
            for kind in ("pdf", "docx"):
                name = "中文，稿; " + "资料" * 60 + "." + kind
                raw = document(kind)
                headers = {"X-Papercheck-Name": quote(name), "Content-Length": str(len(raw)),
                           "X-Papercheck-Project": "Test", "X-Papercheck-Request": "upload-" + kind}
                for expected in (True, False):
                    record, created = browser.accept_upload(
                        SimpleNamespace(headers=headers, rfile=BytesIO(raw)), self.service, case_profile(self), Lock())
                    self.assertEqual(created, expected)
                    self.assertEqual(record["originalName"], name)
                    self.assertEqual(Path(record["snapshotPath"]).read_bytes(), raw)
                    self.assertEqual(record["sourcePath"], "")
                self.assertFalse(list(self.base.glob("papercheck-upload-*")))
            for name in ("CON.pdf", "stream:secret.pdf", "bad%FF.docx", "../a.pdf"):
                with self.assertRaises(ApiError):
                    browser.accept_upload(SimpleNamespace(headers={**headers, "X-Papercheck-Name": name},
                                                           rfile=BytesIO(raw)), self.service, case_profile(self), Lock())
        self.assertEqual(len(self.service.get_doc_history("Test")), 2)

    def test_readonly_punctuation_long_path_and_rollback(self):
        work = self.base / ("项目资料， " * 9 + "稿") / ("a" * 100) / ("b" * 95)
        work.mkdir(parents=True)
        self.addCleanup(work.rmdir)
        source = work / self.original.name
        source.write_bytes(self.original.read_bytes())
        self.addCleanup(local_files.remove_owned, source, source.lstat())
        source.chmod(0o444)
        before = snapshot._file_stamp(source)
        self.assertGreater(len(str(source)), 260)
        with patch.object(self.data, "save_tasks", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaisesRegex(ApiError, "空间不足"):
                self.service.create_review("Test", "retry", str(source), case_profile(self))
        self.assertEqual(list(self.data.snapshots_dir("Test").iterdir()), [])
        self.assertEqual(self.data.load_tasks("Test"), [])
        record, _ = self.service.create_review("Test", "retry", str(source), case_profile(self))
        copy = Path(record["snapshotPath"])
        self.assertEqual(copy.read_bytes(), source.read_bytes())
        self.assertFalse(copy.stat().st_mode & stat.S_IWRITE)
        self.assertFalse(source.stat().st_mode & stat.S_IWRITE)
        self.assertEqual(snapshot._file_stamp(source), before)
        self.assertEqual(record["originalName"], source.name)

    def test_sharing_violation_and_access_denied_are_actionable(self):
        busy = PermissionError("sensitive path")
        busy.winerror = 32
        for problem, word in [(busy, "占用"), (PermissionError("sensitive path"), "权限")]:
            with patch.object(snapshot, "reading", side_effect=problem), \
                    self.assertRaisesRegex(ApiError, word) as ctx:
                self.service.create_review("Test", "read", str(self.original), case_profile(self))
            self.assertNotIn("sensitive", str(ctx.exception))
        self.assertEqual(self.data.load_tasks("Test"), [])

    def test_windows_case_aliases_and_existing_file_protected(self):
        with patch.object(store, "WINDOWS", True):
            with self.assertRaises(ApiError):
                self.service.create_project("test")
            with self.assertRaises(ApiError):
                self.data.load_tasks("TEST")
            self.assertEqual(list(self.data.load_registry()), ["Test"])
        record, _ = self.service.create_review("Test", "first", str(self.original), case_profile(self))
        target = self.data.results_dir("Test") / "fixed.json"
        original = b"previous result"
        target.write_bytes(original)
        with patch.object(results, "WINDOWS", True), self.assertRaises(ApiError) as problem:
            results.finalize_results(self.data, "Test", record["documentVersion"], record["taskId"], "fixed", [])
        self.assertEqual(problem.exception.http_status, 409)
        self.assertEqual(target.read_bytes(), original)
        self.assertFalse(list(target.parent.glob(".papercheck-*")))

    def test_safe_rollback_skips_a_replaced_copy_or_hardlink(self):
        candidate = self.base / "copy.tmp"
        candidate.write_bytes(b"test")
        ident = candidate.lstat()
        candidate.rename(candidate.with_suffix(".old"))
        candidate.write_bytes(b"replacement")
        local_files.remove_owned(candidate, ident)
        self.assertEqual(candidate.read_bytes(), b"replacement")
        link = self.base / "linked.tmp"
        os.link(candidate, link)
        local_files.remove_owned(link, link.lstat())
        self.assertTrue(link.exists())

    def test_file_lease_survives_contention(self):
        path = self.data.root / ".service.lock"
        with local_files.file_lock(path):
            with self.assertRaises(OSError), local_files.file_lock(path):
                self.fail("a second service acquired the lease")
        with local_files.file_lock(path):
            self.assertTrue(path.exists())

    def test_interrupted_checkpoint_restores_ownership(self):
        task, _ = self.service.create_review("Test", "resume", str(self.original), case_profile(self))
        self.service.record_doc_history(task)
        task.update(status="indexing", sequence=3)
        self.data.replace_task("Test", task)
        marker = self.data.root / ".active-review.json"
        atomic_write_json(marker, {k: task[k] for k in ("projectId", "taskId", "documentVersion", "sequence")})
        with local_files.file_lock(self.data.root / ".review.lock"):
            Orchestrator(self.data)
            self.assertEqual(self.service.list_tasks("Test")[0]["status"], "indexing")
        Orchestrator(Store(self.data.root))
        row, = self.service.get_doc_history("Test")
        self.assertEqual(row["status"], "interrupted")
        self.assertEqual(row["progress"]["interruptKind"], "unexpected")
        self.assertFalse(marker.exists())

    def test_reopen_repairs_only_missing_history_after_task_commit(self):
        first, _ = self.service.create_review("Test", "index-crash", str(self.original), case_profile(self))
        later, _ = self.service.create_review("Test", "later", str(self.original), case_profile(self))
        self.service.record_doc_history(later)
        original = self.data.tasks_path("Test").read_bytes()
        snapshots = set(self.data.snapshots_dir("Test").iterdir())
        restarted = SnapshotService(Store(self.data.root))
        with patch.object(snapshot, "WINDOWS", True):
            for _ in range(2):
                rows = restarted.get_doc_history("Test")
                self.assertEqual([r["taskId"] for r in rows], [first["taskId"], later["taskId"]])
        self.assertEqual(self.data.tasks_path("Test").read_bytes(), original)
        self.assertEqual(set(self.data.snapshots_dir("Test").iterdir()), snapshots)

    def test_missing_single_source_containing_punctuation(self):
        with self.assertRaises(ApiError) as problem:
            snapshot._validate_source(str(self.base / "缺失, 目录;中.pdf"))
        self.assertEqual(problem.exception.code, ErrorCode.NOT_FOUND)
        with self.assertRaises(ApiError) as problem:
            snapshot._validate_source(f"{self.original};{self.original}")
        self.assertEqual(problem.exception.code, ErrorCode.MULTIPLE_FILES)

    def test_windows_rename_race_and_transient_replace(self):
        target = self.base / "新建，审核; 清单.docx"
        def competing_writer(staged, destination):
            self.assertEqual(Path(staged).read_bytes(), b"complete")
            target.write_bytes(b"winner")
            raise FileExistsError()
        # Exercise the Windows publication branch on macOS with a simulated
        # Windows rename. Keep real files, exclusive staging and fsync.
        with patch.object(local_files, "WINDOWS", True), \
                patch.object(local_files, "local_path", side_effect=Path), \
                patch.object(local_files, "pin_directory"), \
                patch.object(os, "rename", side_effect=competing_writer), \
                patch.object(os, "link", side_effect=AssertionError("link on Windows")):
            with self.assertRaises(FileExistsError):
                local_files.publish_file(target, lambda stream: stream.write(b"complete"))
        self.assertEqual(target.read_bytes(), b"winner")
        self.assertFalse(list(self.base.glob(".papercheck-*")))
        busy = PermissionError()
        busy.winerror = 32
        with patch.object(local_files, "WINDOWS", True), patch.object(local_files.time, "sleep"), \
                patch.object(os, "replace", side_effect=[busy, busy, None]) as rename:
            local_files._replace(target, target)
            self.assertEqual(rename.call_count, 3)


class Credentials(Isolated):
    def setUp(self):
        super().setUp()
        self.profiles = self.enterContext(patch.object(adapters, "_profiles", {}))
        self.enterContext(patch.object(model_settings, "check_profile", return_value=None))
        self.enterContext(patch.object(model_settings, "WINDOWS", True))
        self.sealed = {}
        self.calls = []
        self.models = model_settings.SavedModels(self.data)
        self.assertIsInstance(self.models.keychain, model_settings.WindowsCredentials)
        self.options = {"endpoint": "https://service.invalid/private-route/v1", "model": "synthetic",
                        "apiKey": "a" * 8192, "remember": True}

    def fake(self, value, account, *, decrypt=False):
        self.calls.append((account, decrypt))
        if decrypt:
            if (account, value) not in self.sealed:
                raise ValueError("wrong account")
            return self.sealed[account, value]
        protected = secrets.token_bytes(60)
        self.sealed[account, protected] = value
        return protected

    def test_explicit_save_restore_forget_and_temporary_secret(self):
        with patch.object(win_credentials, "transform", side_effect=self.fake):
            temp = self.models.configure({**self.options, "remember": False})["modelConfigId"]
            self.models.release(temp)
            self.assertFalse(self.calls)
            self.assertFalse(self.models.keychain.folder.exists())
            key = self.models.configure(self.options)["modelConfigId"]
            self.assertEqual(len(self.calls), 1)
            self.assertTrue(self.calls[0][0].endswith(key.encode()))
            self.profiles.clear()
            fresh = model_settings.SavedModels(Store(self.data.root))
            self.assertEqual(fresh.list()[0]["modelConfigId"], key)
            self.assertEqual(len(self.calls), 1)
            for file in self.data.root.rglob("*"):
                if file.is_file():
                    self.assertNotIn(b"private-route", file.read_bytes())
                    self.assertNotIn(self.options["apiKey"].encode(), file.read_bytes())
            fresh.configure({"modelConfigId": key})
            self.assertTrue(self.calls[-1][1])
            self.assertEqual(adapters._resolve(key).key, self.options["apiKey"])
            with patch.object(model_settings, "atomic_write_json", side_effect=PermissionError()), \
                    self.assertRaises(ApiError):
                fresh.forget(key)
            self.assertTrue(fresh.list())
            with patch.object(fresh.keychain, "delete", side_effect=PermissionError()), self.assertRaises(ApiError):
                fresh.forget(key)
            self.assertTrue(fresh.list())
            fresh.forget(key)
            self.assertFalse(fresh.list())
            self.assertEqual(list(fresh.keychain.folder.iterdir()), [])
            self.assertIsNone(adapters._resolve(key))

    def test_save_failure_no_cleartext_fallback(self):
        with patch.object(win_credentials, "transform", side_effect=OSError("unavailable")), \
                self.assertRaisesRegex(ApiError, "本次运行"):
            self.models.configure(self.options)
        self.assertFalse(self.models.path.exists())
        with patch.object(win_credentials, "transform", side_effect=self.fake), \
                patch.object(model_settings, "atomic_write_json", side_effect=PermissionError()), \
                self.assertRaises(ApiError):
            self.models.configure(self.options)
        self.assertEqual(list(self.models.keychain.folder.iterdir()), [])
        self.assertFalse(self.models.list())
        self.assertFalse(self.profiles)

    def test_native_call_contract_and_buffer_cleanup(self):
        kernel, crypt = MagicMock(), MagicMock()
        data = ct.create_string_buffer(5)
        def operation(source, description, context, reserved, prompt, flags, output):
            self.assertIsNone(description)
            self.assertIsNone(reserved)
            self.assertIsNone(prompt)
            self.assertEqual(flags, 1)
            self.assertEqual(ct.string_at(context._obj.pbData, context._obj.cbData), b"session")
            self.assertEqual(ct.string_at(source._obj.pbData, source._obj.cbData), b"sample")
            data.raw = b"stamp"
            output._obj.cbData, output._obj.pbData = len(data), ct.addressof(data)
            return 1
        crypt.CryptProtectData.side_effect = operation
        crypt.CryptUnprotectData.side_effect = operation
        with patch.object(ct, "WinDLL", create=True, side_effect=[crypt, kernel, crypt, kernel]):
            for decrypt in (False, True):
                self.assertEqual(win_credentials.transform(b"sample", b"session", decrypt=decrypt), b"stamp")
                self.assertEqual(data.raw, b"\x00" * 5)
        self.assertEqual(kernel.LocalFree.call_count, 2)
        self.assertEqual(crypt.CryptProtectData.call_count, 1)
        self.assertEqual(crypt.CryptUnprotectData.call_count, 1)

    @unittest.skipUnless(sys.platform == "win32", "Windows 11 x64 隔离测试账户实测")
    def test_native_dpapi_account_binding(self):
        key = self.models.configure(self.options)["modelConfigId"]
        saved = self.models.keychain.folder / (key + ".dpapi")
        self.assertNotIn(self.options["apiKey"].encode(), saved.read_bytes())
        raw = self.models.keychain.read(key)
        self.assertEqual(json.loads(raw)["key"], self.options["apiKey"])
        wrong_id = "session-" + secrets.token_hex(16)
        other = saved.parent / (wrong_id + ".dpapi")
        other.write_bytes(saved.read_bytes())
        with self.assertRaises(ApiError):
            self.models.keychain.read(wrong_id)
        self.models.forget(key)
        self.assertFalse(saved.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
