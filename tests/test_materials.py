"""材料导入回归。仅使用临时目录和本地生成的材料。"""

from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import struct
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import materials as m  # noqa: E402
from server.models import ApiError, ErrorCode  # noqa: E402

PDF = b"%PDF-1.4\n% review\n%%EOF\n"


def archive(entries, compression=zipfile.ZIP_STORED):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=compression) as package:
        for name, body in entries:
            package.writestr(name, body)
    return data.getvalue()


def office(suffix, extra=(), xml=None):
    name, default = (("word/document.xml", b"<document><body/></document>") if suffix == "docx"
                     else ("xl/workbook.xml", b"<workbook><sheets/></workbook>"))
    return archive([("[Content_Types].xml", b"<Types/>"), ("_rels/.rels", b"<Relationships/>"),
                    (name, default if xml is None else xml), *extra], zipfile.ZIP_DEFLATED)


def frame(data, payload=b""):
    if not isinstance(data, bytes):
        data = json.dumps(data, ensure_ascii=False).encode()
    return len(data).to_bytes(4, "big") + data + payload


def request(entries, kind="folder", **fields):
    files = [{"path": path, "size": len(content)} for path, content in entries]
    return frame({"kind": kind, "files": files, **fields}, b"".join(body for _, body in entries))


def compressed_request(data, **fields):
    return request([("材料.ZIP", data)], "zip", **fields)


class MaterialsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "input"
        self.folder = None

    def preview(self, data, *, submission=False):
        self.source.write_bytes(data)
        self.folder = Path(tempfile.mkdtemp(dir=self.root))
        result = (m.unpack_submission if submission else m.unpack_preview)(self.source, self.folder)
        self.assertEqual(self.source.read_bytes(), data)
        self.assertEqual({item["file"] for item in result["items"]}, set(self.folder.iterdir()))
        for item in result["items"]:
            file = item["file"]
            self.assertEqual(file.parent, self.folder)
            self.assertTrue(file.name.isascii())
            self.assertFalse(file.is_symlink())
            self.assertEqual(item["size"], file.stat().st_size)
            self.assertEqual(item["sha256"], hashlib.sha256(file.read_bytes()).hexdigest())
        return result

    def rejected(self, data, *, submission=False, code=None):
        with self.assertRaises(ApiError) as ctx:
            self.preview(data, submission=submission)
        if code:
            self.assertEqual(ctx.exception.code, code)
        self.assertTrue(400 <= ctx.exception.http_status < 500)
        self.assertTrue(any("\u4e00" <= c <= "\u9fff" for c in ctx.exception.message))

    def test_raw_zip_preview_and_skipped_reasons(self):
        docs = [("报告/主稿.pdf", PDF), ("甲/附件.DOCX", office("docx")),
                ("乙/附件.xlsx", office("xlsx"))]
        other = [("__MACOSX/._主稿.pdf", PDF), (".DS_Store", b"data"), ("~$副本.docx", b"x"),
                 ("空.pdf", b""), ("材料.rar", b"rar"), ("另一个.zip", archive([])),
                 ("说明.txt", b"info"), ("表格.pdf", office("xlsx")), ("附件/Thumbs.db", b"db")]
        data = archive([("报告/", b""), *docs, *other], zipfile.ZIP_DEFLATED)
        self.source.write_bytes(data)
        raw = m.preview_zip(self.source)
        self.assertEqual(raw["fingerprint"], hashlib.sha256(data).hexdigest())
        self.assertEqual(raw["files"], [{"path": name, "size": len(body)} for name, body in docs])
        self.assertEqual([item["path"] for item in raw["skipped"]], [k for k, _ in other])
        self.assertTrue(all(item["reason"] for item in raw["skipped"]))
        self.assertIn("0 字节", raw["skipped"][3]["reason"])
        self.assertIn("解压", raw["skipped"][5]["reason"])
        result = self.preview(compressed_request(data))
        self.assertEqual(raw["skipped"], result["skipped"])
        self.assertEqual([(i["path"], i["file"].read_bytes()) for i in result["items"]], docs)

    def test_same_name_in_different_folders_and_unicode_fingerprint(self):
        files = [("甲/归档/café.pdf", PDF), ("乙/归档/café.pdf", PDF + b"2")]
        result = self.preview(request(files))
        self.assertEqual(result["kind"], "folder")
        self.assertEqual([(i["path"], i["file"].read_bytes()) for i in result["items"]], files)
        self.assertNotEqual(result["items"][0]["file"], result["items"][1]["file"])
        windows = [("乙\\归档\\cafe\u0301.pdf", files[1][1]), ("甲/归档/cafe\u0301.pdf", PDF)]
        for other in (request(windows, "files"), compressed_request(archive(windows))):
            with self.subTest():
                match = self.preview(other)
                self.assertEqual(match["fingerprint"], result["fingerprint"])
                self.assertEqual([i["path"] for i in match["items"]], [k for k, _ in files[::-1]])
        changed = self.preview(request([files[0], (files[1][0], PDF + b"3")]))
        self.assertNotEqual(changed["fingerprint"], result["fingerprint"])
        renamed = self.preview(request([files[0], ("其他.pdf", files[1][1])]))
        self.assertNotEqual(renamed["fingerprint"], result["fingerprint"])

    def test_old_windows_gbk_and_missing_utf8_flag(self):
        name = "研究资料\\原始报告.pdf"
        for encoding in ("gbk", "utf-8"):
            with self.subTest(encoding=encoding):
                raw = name.encode(encoding)
                placeholder = "X" * len(raw)
                data = archive([(placeholder, PDF)]).replace(placeholder.encode(), raw)
                result = self.preview(compressed_request(data))
                self.assertEqual(result["items"][0]["path"], "研究资料/原始报告.pdf")

    def test_streaming_zip_local_zip64_and_archive_comment(self):
        class Sequential(io.BytesIO):
            def seek(self, *_):
                raise io.UnsupportedOperation()

        buffer = Sequential()
        with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as package:
            package.comment = "合成 ZIP 备注".encode()
            with package.open("子目录/报告.pdf", "w", force_zip64=True) as entry:
                entry.write(PDF)
            package.writestr("子目录/", b"")
        result = self.preview(compressed_request(buffer.getvalue()))
        self.assertEqual([i["path"] for i in result["items"]], ["子目录/报告.pdf"])
        self.assertEqual(result["items"][0]["file"].read_bytes(), PDF)

    def test_empty_and_reference_only_previews(self):
        for data in (request([], "files"), compressed_request(archive([]))):
            self.assertEqual(self.preview(data)["items"], [])
        name = "/".join(["资料" * 100, "项目" * 100, "说明.txt"])
        result = self.preview(request([(name, b"text"), ("表.xlsx", office("xlsx"))]))
        self.assertEqual([i["path"] for i in result["items"]], ["表.xlsx"])
        self.assertLessEqual(len(result["skipped"][0]["path"]), 320)
        self.assertTrue(result["skipped"][0]["path"].endswith("说明.txt"))
        self.assertTrue(0 < len(result["skipped"][0]["reason"]) <= 160)

    def test_damaged_and_disguised_documents_are_reported(self):
        bad = [("坏.pdf", b"not a pdf"), ("坏.docx", b"PK\x03\x04truncated"),
               ("伪装.docx", office("xlsx")), ("伪装.xlsx", office("docx")),
               ("损坏.xlsx", office("xlsx", xml=b"<workbook>")),
               ("格式.docx", office("docx", xml=b"<xml/>")), ("伪装2.docx", archive([])),
               ("编码.docx", office("docx", xml=b'<?xml version="1.0" encoding="utf-99"?><document/>'))]
        for data in (request(bad, "files"), compressed_request(archive(bad))):
            result = self.preview(data)
            self.assertEqual(result["items"], [])
            self.assertEqual([i["path"] for i in result["skipped"]], [n for n, _ in bad])

    def test_submission_binds_selection_main_and_zip_fingerprint(self):
        entries = [("报告.pdf", PDF), ("旧稿.pdf", PDF + b"1"), ("参考.xlsx", office("xlsx"))]
        package = archive(entries)
        selected = ["报告.pdf", "参考.xlsx"]
        data = compressed_request(package, main=selected[0], included=selected,
                                  fingerprint=hashlib.sha256(package).hexdigest())
        result = self.preview(data, submission=True)
        self.assertEqual(result["main"], selected[0])
        self.assertEqual([i["path"] for i in result["items"]], selected)
        files = request(entries[::2], "files", included=selected, main=selected[0], fingerprint="")
        self.assertEqual(self.preview(files, submission=True)["fingerprint"], result["fingerprint"])
        for key in ("", "0" * 64, None):
            self.rejected(compressed_request(package, main=selected[0], included=selected,
                                             fingerprint=key), submission=True)
        for main, included in (("旧稿.pdf", selected), ("参考.xlsx", selected),
                               ("报告.pdf", selected + ["不存在.pdf"]),
                               ("报告.pdf", selected + ["报告.pdf"])):
            self.rejected(compressed_request(package, main=main, included=included,
                                             fingerprint=hashlib.sha256(package).hexdigest()),
                          submission=True)
        self.rejected(request(entries, main=selected[0], included=selected), submission=True)
        self.rejected(request([("报告.pdf", b"fake")], main="报告.pdf", included=["报告.pdf"]),
                      submission=True)

    def test_multiple_reports_distinguished_when_submitted(self):
        entries = [("报告甲.pdf", PDF), ("报告乙.pdf", PDF)]
        paths = [name for name, _ in entries]
        def submit(main):
            data = request(entries, "files", included=paths, main=main, fingerprint="")
            return self.preview(data, submission=True)["fingerprint"]
        self.assertNotEqual(submit(paths[0]), submit(paths[1]))

    def test_manifest_validation_and_exact_body_length(self):
        valid = request([("报告.pdf", PDF)])
        bad = [b"", b"\0\0\0", b"\0\0\0\x01", frame(b"\xff"), frame(b"[]"),
               frame(b'{"kind":"files","files":[],"files":[]}'), frame({"kind": "files"}),
               frame({"kind": [], "files": []}), frame({"kind": "folder", "files": [None]}),
               valid[:-1], valid + b"!", request([], "zip"), request([("bad.pdf", PDF)], "zip"),
               request([("one.zip", b"1"), ("two.zip", b"2")], "zip")]
        for size in (-1, True, None, 3.5, "5"):
            bad.append(frame({"kind": "files", "files": [{"path": "file.pdf", "size": size}]}))
        for n, data in enumerate(bad):
            with self.subTest(case=n):
                self.rejected(data)
        self.rejected((m.MAX_HEADER_BYTES + 1).to_bytes(4, "big"), code=ErrorCode.TOO_LARGE)

    def test_unsafe_paths_and_ambiguous_names(self):
        for name in ("/x.pdf", "../x.pdf", "目录/../x.pdf", "..\\x.pdf", "A:\\x.pdf",
                     "D:file.pdf", "\\\\server\\x.pdf", "a//x.pdf", "./x.pdf", "a.pdf:stream",
                     "aux.pdf", "a\r.pdf", "a\u202eb.pdf", "x/" * 65 + "x.pdf"):
            with self.subTest(name=name):
                self.rejected(request([(name, PDF)]))
                self.rejected(compressed_request(archive([(name, PDF)])))
        self.rejected(request([("abc\0xyz.pdf", PDF)]))
        self.rejected(compressed_request(archive([("xxx.pdf", PDF)]).replace(b"xxx.", b"x\0x.")))
        for a, b in (("café.pdf", "cafe\u0301.pdf"), ("A/B.pdf", "a\\b.PDF"),
                     ("a.pdf", "a.pdf/b.pdf"), ("a.pdf/b.pdf", "a.pdf")):
            entries = [(a, PDF), (b, PDF)]
            self.rejected(request(entries))
            self.rejected(compressed_request(archive(entries)))

    def test_special_entries_and_encryption_in_either_header(self):
        for attributes in (stat.S_IFLNK << 16, stat.S_IFIFO << 16, stat.S_IFCHR << 16, 0x400, 0x08):
            info = zipfile.ZipInfo("__MACOSX/hidden")
            info.external_attr = attributes
            self.rejected(compressed_request(archive([(info, b"target")])))
        for signature, index in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
            for flag in (1, 0x40, 0x2000):
                data = bytearray(archive([("secret.pdf", PDF)]))
                struct.pack_into("<H", data, data.index(signature) + index, flag)
                self.rejected(compressed_request(data))

    def test_zip_crc_index_and_local_header(self):
        package = archive([("a.pdf", PDF), ("note.txt", b"unchecked")])
        corrupted = [b"", b"bad", package[:-1], package.replace(PDF, PDF[:-1] + b"!"),
                     package.replace(b"unchecked", b"damaged!!"),
                     package.replace(b"a.pdf", b"b.pdf", 1)]
        for position, fmt, value in ((-14, "<HH", (1, 1)), (-10, "<I", (0xffffffff,)),
                                     (8, "<H", (12,)), (22, "<I", (1,))):
            data = bytearray(package)
            struct.pack_into(fmt, data, position, *value)
            corrupted.append(bytes(data))
        for n, data in enumerate(corrupted):
            with self.subTest(case=n):
                self.rejected(compressed_request(data))

    def test_inner_office_and_outer_zip_resource_limits(self):
        repeated = b"x" * (1024 * 1024 + 1)
        bomb = archive([("ignored.txt", repeated)], zipfile.ZIP_DEFLATED)
        self.rejected(compressed_request(bomb), code=ErrorCode.TOO_LARGE)
        for suffix in ("docx", "xlsx"):
            entries = [("fake." + suffix, office(suffix, [("media/data.bin", repeated)]))]
            self.rejected(request(entries), code=ErrorCode.TOO_LARGE)
            self.rejected(compressed_request(archive(entries)), code=ErrorCode.TOO_LARGE)
            self.rejected(request([("fake." + suffix, office(suffix, [("../file", b"abc")]))]))
            self.rejected(request([("fake." + suffix, office(suffix, xml=b'<!DOCTYPE a><a/>'))]))
        entry = office("docx", [("media/pic", b"x" * 3000)])
        with patch.object(m, "MAX_TOTAL_BYTES", 5500):
            self.rejected(request([("主稿.docx", entry), ("附件.docx", entry)]),
                          code=ErrorCode.TOO_LARGE)

    def test_size_and_count_limits_without_large_allocations(self):
        data = frame({"kind": "files", "files": [{"path": "test.pdf", "size": m.MAX_FILE_BYTES + 1}]})
        self.rejected(data, code=ErrorCode.TOO_LARGE)
        with self.source.open("wb") as stream:
            stream.truncate(m.MAX_FILE_BYTES + 1)
        with self.assertRaises(ApiError) as ctx:
            m.preview_zip(self.source)
        self.assertEqual(ctx.exception.code, ErrorCode.TOO_LARGE)
        entries = [("one.pdf", PDF), ("two.pdf", PDF)]
        for key, limit in (("MAX_FILES", 1), ("MAX_ENTRIES", 1), ("MAX_TOTAL_BYTES", len(PDF))):
            with self.subTest(limit=key), patch.object(m, key, limit):
                self.rejected(request(entries), code=ErrorCode.TOO_LARGE)
                self.rejected(compressed_request(archive(entries)), code=ErrorCode.TOO_LARGE)
        with patch.object(m, "MAX_FILES", 2):
            self.assertEqual(len(self.preview(request(entries + [("无效.pdf", b"x")]))["items"]), 2)

    def test_private_folder_and_source_links(self):
        self.source.write_bytes(request([("safe.pdf", PDF)]))
        folder = self.root / "folder"
        folder.mkdir()
        existing = folder / "material-001.pdf"
        existing.write_bytes(b"keep")
        with self.assertRaises(ApiError):
            m.unpack_preview(self.source, folder)
        self.assertEqual(existing.read_bytes(), b"keep")
        if os.name != "nt":
            linked = self.root / "linked"
            linked.symlink_to(self.source)
            with self.assertRaises(ApiError):
                m.unpack_preview(linked, self.root / "empty")
            directory = self.root / "linked-directory"
            directory.symlink_to(self.root / "empty", target_is_directory=True)
            with self.assertRaises(ApiError):
                m.unpack_preview(self.source, directory)


@unittest.skipUnless(os.name == "posix", "目录直接读取仅在 POSIX 平台启用")
class WorkingDirectoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.work = self.root / "工作目录"
        self.work.mkdir()

    def run_import(self, output=None):
        output = output or Path(tempfile.mkdtemp(dir=self.root))
        result = m.unpack_directory(self.work, output)
        self.assertEqual(result["kind"], "folder")
        self.assertEqual({i["file"] for i in result["items"]}, set(output.iterdir()))
        return result

    def test_nested_names_and_equivalent_browser_upload(self):
        files = [("甲/文档/报告.pdf", PDF), ("乙/文档/报告.pdf", PDF + b"2"),
                 ("参考/cafe\u0301.xlsx", office("xlsx"))]
        for path, data in files:
            file = self.work / path
            file.parent.mkdir(parents=True)
            file.write_bytes(data)
        result = self.run_import()
        self.assertFalse(result["skipped"])
        self.assertEqual({i["path"] for i in result["items"]},
                         {"甲/文档/报告.pdf", "乙/文档/报告.pdf", "参考/café.xlsx"})
        payload = self.root / "request"
        payload.write_bytes(request(files))
        uploaded = m.unpack_preview(payload, self.root / "browser")
        self.assertEqual(result["fingerprint"], uploaded["fingerprint"])

    def test_unsafe_and_unselected_entries_are_never_opened(self):
        outside = self.root / "other"
        outside.mkdir()
        target = outside / "target.pdf"
        target.write_bytes(PDF)
        (self.work / "文件链接.pdf").symlink_to(target)
        (self.work / "目录链接").symlink_to(outside)
        os.link(target, self.work / "硬链接.pdf")
        os.mkfifo(self.work / "管道.pdf")
        for directory in (".git", "__MACOSX", "演示.APP", "素材.photoslibrary", "报告.pages"):
            (self.work / directory).mkdir()
            (self.work / directory / "隐私.pdf").write_bytes(PDF)
        for name in (".报告.pdf.icloud", ".隐藏.pdf", "~$草稿.docx", "备份.zip", "说明.txt",
                     "占位.pdf", "隐藏属性.pdf"):
            (self.work / name).write_bytes(PDF)
        (self.work / "唯一.pdf").write_bytes(PDF)
        real_open, real_stat = os.open, os.stat
        opened = []

        def trace(name, flags, *args, **kwargs):
            if kwargs.get("dir_fd") is not None:
                opened.append(name)
            return real_open(name, flags, *args, **kwargs)

        def metadata(name, *args, **kwargs):
            if kwargs.get("dir_fd") is not None and name in ("占位.pdf", "隐藏属性.pdf"):
                return SimpleNamespace(st_mode=stat.S_IFREG,
                                       st_flags=0x40000000 if name == "占位.pdf" else 0x8000)
            return real_stat(name, *args, **kwargs)

        with patch.object(os, "open", trace), patch.object(os, "stat", metadata):
            result = self.run_import()
        self.assertEqual(opened, ["唯一.pdf"])
        self.assertEqual([i["path"] for i in result["items"]], ["唯一.pdf"])
        reasons = {i["path"]: i["reason"] for i in result["skipped"]}
        self.assertEqual(len(reasons), len(list(self.work.iterdir())) - 1)
        for name, reason in (("占位.pdf", "云端"), (".报告.pdf.icloud", "云端"), ("硬链接.pdf", "硬链接"),
                             ("演示.APP", "包目录"), ("隐藏属性.pdf", "隐藏"), ("管道.pdf", "管道")):
            self.assertIn(reason, reasons[name])

    def test_unsafe_roots_and_output_directory_inside_workspace(self):
        linked = self.root / "link"
        linked.symlink_to(self.work)
        package = self.root / "应用.app"
        package.mkdir()
        for directory in (package, linked):
            with self.assertRaises(ApiError):
                m.unpack_directory(directory, self.root / "target")
        with self.assertRaises(ApiError):
            m.unpack_directory(self.work, self.work)
        (self.work / "报告.pdf").write_bytes(PDF)
        result = self.run_import(self.work / "out")
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["skipped"][0]["path"], "out")

    def test_swap_between_stat_and_open(self):
        real_open = os.open
        external = self.root / "外部.pdf"
        external.write_bytes(PDF)
        item = self.work / "文件.pdf"
        item.write_bytes(PDF)

        def swap(name, flags, *args, **kwargs):
            if kwargs.get("dir_fd") is not None and name == item.name:
                item.rename(self.root / "old")
                item.symlink_to(external)
            return real_open(name, flags, *args, **kwargs)

        with patch.object(os, "open", swap):
            result = self.run_import()
        self.assertFalse(result["items"])
        self.assertIn("变更", result["skipped"][0]["reason"])
        self.assertEqual(external.read_bytes(), PDF)

    def test_copy_rechecked_after_file_or_ancestor_change(self):
        sub = self.work / "子目录"
        sub.mkdir()
        item = sub / "报告.pdf"
        item.write_bytes(PDF)
        original = m._chunks

        def replace_file(stream, size):
            yield from original(stream, size)
            item.rename(self.root / "original.pdf")
            item.write_bytes(PDF)

        def move_directory(stream, size):
            yield from original(stream, size)
            sub.rename(self.root / "moved")
            sub.mkdir()

        for change in (replace_file, move_directory):
            with self.subTest(change=change.__name__), patch.object(m, "_chunks", change):
                result = self.run_import()
                self.assertFalse(result["items"])
                self.assertIn("变更", result["skipped"][0]["reason"])

    def test_size_count_and_depth_have_visible_reasons(self):
        for name in ("a.pdf", "b.pdf"):
            (self.work / name).write_bytes(PDF)
        for key, limit, reason in (("MAX_FILES", 1, "份材料"), ("MAX_TOTAL_BYTES", len(PDF), "合计"),
                                   ("MAX_ENTRIES", 1, "扫描上限")):
            with self.subTest(key=key), patch.object(m, key, limit):
                result = self.run_import()
                self.assertEqual(len(result["items"]), 1)
                self.assertIn(reason, result["skipped"][0]["reason"])
        nested = self.work / "nested"
        nested.mkdir()
        (nested / "deep.pdf").write_bytes(PDF)
        with patch.object(m, "MAX_DEPTH", 1):
            result = self.run_import()
            self.assertEqual(len(result["items"]), 2)
            self.assertIn("层", result["skipped"][0]["reason"])
        with (self.work / "大文件.pdf").open("wb") as file:
            file.truncate(m.MAX_FILE_BYTES + 1)
        result = self.run_import()
        self.assertEqual(len(result["items"]), 3)
        self.assertIn("200 MiB", result["skipped"][0]["reason"])

    def test_invalid_office_skipped_without_leaving_a_copy(self):
        (self.work / "1.docx").write_bytes(office("docx", [("../x", b"")]))
        (self.work / "2.docx").write_bytes(office("docx"))
        result = self.run_import()
        self.assertEqual([i["path"] for i in result["items"]], ["2.docx"])
        self.assertEqual([i["path"] for i in result["skipped"]], ["1.docx"])


if __name__ == "__main__":
    unittest.main()
