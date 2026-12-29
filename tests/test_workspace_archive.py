"""隔离临时目录内的合成原件，覆盖 POSIX 归档、版本、排他发布和回滚。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import workspace_archive as archive  # noqa: E402
from server.models import ApiError  # noqa: E402


def identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)]


@unittest.skipUnless(os.name == "posix", "工作目录权限仅用于 POSIX")
class WorkspaceArchiveTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / "项目甲"
        self.root.mkdir()
        self.args = self.root, identity(self.root), "alpha"
        self.meta = self.root / ".papercheck"
        self.materials = self.root / "项目资料"
        self.results = self.root / "审查结果"
        self.index = self.meta / "index.json"
        self.serial = 0

    def item(self, path="稿件.pdf", data=b"synthetic draft"):
        self.serial += 1
        source = self.base / f"preview-{self.serial}"
        source.write_bytes(data)
        source.chmod(0o444)
        return {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                "file": source}

    def submit(self, *items, kind="files", **kwargs):
        return archive.archive_materials(*self.args, list(items), kind=kind, **kwargs)

    def inventory(self):
        return archive.active_inventory(*self.args)

    def pair(self):
        return {"问题清单.xlsx": self.item(data=b"spreadsheet")["file"],
                "核对报告.docx": self.item(data=b"word report")["file"]}

    def export(self, files, *, folder="审查第 1 轮", result="r-1", metadata=None):
        return archive.write_result_pair(*self.args, folder=folder, files=files, task_id="task-1",
                                         result_id=result, metadata=metadata)

    @contextmanager
    def rejected(self, status=None):
        with self.assertRaises(ApiError) as caught:
            yield
        if status:
            self.assertEqual(caught.exception.http_status, status, caught.exception.message)
        self.assertNotIn(str(self.base), caught.exception.message)

    def test_queries_are_read_only_for_legacy_folder(self):
        (self.root / "旧文件.pdf").write_bytes(b"unchanged")
        for create_existing_meta in (False, True):
            if create_existing_meta:
                self.meta.mkdir()
            before = list(self.root.rglob("*"))
            self.assertEqual(self.inventory(), (0, []))
            self.assertEqual(archive.inactive_paths(*self.args), set())
            self.assertEqual(archive.excluded_copies(*self.args), {})
            self.assertEqual(list(self.root.rglob("*")), before)

    def test_existing_directories_are_preserved_and_owner_is_exclusive(self):
        for path in self.materials, self.results:
            path.mkdir()
            (path / "用户文件.pdf").write_bytes(b"existing")
        archive.ensure_layout(*self.args)
        initial = self.index.stat().st_ino
        archive.ensure_layout(*self.args)
        self.assertEqual(self.index.stat().st_ino, initial)
        self.assertEqual(set(self.root.iterdir()), {self.materials, self.results, self.meta})
        self.assertEqual(stat.S_IMODE(self.index.stat().st_mode), 0o600)
        for path in self.materials, self.results:
            self.assertEqual((path / "用户文件.pdf").read_bytes(), b"existing")
        for action in archive.ensure_layout, archive.active_inventory, archive.inactive_paths:
            with self.assertRaisesRegex(ApiError, "其他项目.*子目录"):
                action(self.root, self.args[1], "beta")
        with self.rejected(409):
            archive.archive_materials(self.root, self.args[1], "beta", [self.item()], kind="files")
        self.assertEqual(self.inventory(), (0, []))

    def test_invalid_binding_or_layout_collision(self):
        with self.rejected(409):
            archive.ensure_layout(self.root, identity(self.base), "alpha")
        for occupied in self.results, self.materials, self.meta:
            occupied.write_bytes(b"personal")
            with self.rejected(409):
                archive.ensure_layout(*self.args)
            self.assertEqual(list(self.root.iterdir()), [occupied])
            self.assertEqual(occupied.read_bytes(), b"personal")
            occupied.unlink()
        initial = self.base / "original"
        self.root.rename(initial)
        self.root.mkdir()
        with self.rejected(409):
            self.submit(self.item())
        self.assertEqual(list(self.root.iterdir()), [])
        self.root.rmdir()
        self.root.symlink_to(initial)
        with self.rejected(409):
            archive.ensure_layout(*self.args)
        self.assertEqual(list(initial.iterdir()), [])

    def test_index_is_private_validated_and_never_follows_links(self):
        self.meta.mkdir()
        self.index.write_bytes(b"not a PaperCheck index")
        with self.rejected(409):
            archive.ensure_layout(*self.args)
        self.assertEqual(self.index.read_bytes(), b"not a PaperCheck index")
        self.index.unlink()
        target = self.base / "protected"
        target.write_bytes(b"private")
        self.index.symlink_to(target)
        with self.rejected(409):
            archive.ensure_layout(*self.args)
        self.index.unlink()
        os.link(target, self.index)
        with self.rejected(409):
            archive.ensure_layout(*self.args)
        self.assertEqual(target.read_bytes(), b"private")
        self.index.unlink()
        self.submit(self.item())
        contents = self.index.read_text()
        self.assertNotIn(str(self.base), contents)
        self.assertNotIn("synthetic draft", contents)
        changed = json.loads(contents)
        record = next(iter(changed["materials"].values()))
        record["active"] = "../protected"
        record["copies"]["../protected"] = next(iter(record["copies"].values()))
        self.index.write_text(json.dumps(changed))
        with self.rejected():
            self.inventory()
        self.assertEqual(target.read_bytes(), b"private")

    def test_folder_and_zip_preserve_histories_and_identical_siblings(self):
        items = [self.item("总包/甲/同名.xlsx", b"same"), self.item("总包/乙/同名.xlsx", b"same")]
        first = self.submit(*items, kind="folder")
        self.assertEqual((first["copied"], first["reused"], first["versioned"]), (2, 0, 0))
        self.assertEqual([r["archivedPath"] for r in first["files"]],
                         ["项目资料/总包/甲/同名.xlsx", "项目资料/总包/乙/同名.xlsx"])
        for row in first["files"]:
            path = self.root / row["archivedPath"]
            self.assertEqual(path.read_bytes(), b"same")
            self.assertEqual(path.stat().st_nlink, 1)
        self.assertEqual(self.submit(*items, kind="folder")["reused"], 2)
        packed = self.submit(*items, kind="zip", container="研究.甲.ZIP")
        self.assertEqual(packed["files"][0]["archivedPath"], "项目资料/研究.甲/总包/甲/同名.xlsx")
        self.assertEqual(self.submit(*items, kind="zip", container="研究.甲.zip")["reused"], 2)
        self.assertEqual(len(archive.active_items(*self.args)), 4)
        self.assertEqual(self.inventory()[0], 2)

    def test_versions_roles_replay_and_rescan_keep_newest(self):
        name = "甲/报告.docx"
        old, new = self.item(name), self.item(name, b"revision")
        original = self.submit(old, kind="folder", roles={name: "report"})
        previous = original["files"][0]["archivedPath"]
        latest = self.submit(new, kind="folder", expected_revision=1)
        actual = latest["files"][0]["archivedPath"]
        self.assertTrue(actual.endswith("/甲/报告.docx"))
        self.assertEqual(latest["versioned"], 1)
        self.assertNotEqual(previous, actual)
        self.assertEqual(archive.inactive_paths(*self.args), {previous})
        self.assertEqual((self.root / previous).read_bytes(), b"synthetic draft")
        self.assertEqual((self.root / actual).read_bytes(), b"revision")
        expected = (2, [{"logicalPath": previous, "archivedPath": actual, "path": name,
                         "role": "report", "roleExplicit": True, "size": new["size"], "expandedSize": 0,
                         "sha256": new["sha256"]}])
        self.assertEqual(self.inventory(), expected)
        self.assertEqual(self.submit(old, roles={name: "support"})["reused"], 1)
        # 同时扫描当前稿及旧稿，故意让旧稿排序在后。
        repeat = self.submit(dict(new, path=actual), dict(old, path=previous), in_place=True)
        self.assertEqual([r["disposition"] for r in repeat["files"]], ["existing", "existing"])
        self.assertEqual(self.inventory(), expected)
        updated = self.submit(dict(new, path=actual), in_place=True, roles={actual: "support"})
        self.assertEqual(updated["revision"], 3)
        self.assertEqual(self.inventory()[1][0]["role"], "support")
        with self.rejected(409):
            self.submit(self.item("未提交.pdf"), expected_revision=2)
        self.assertFalse((self.materials / "未提交.pdf").exists())
        (self.root / previous).write_bytes(b"user edits")
        self.assertEqual(archive.inactive_paths(*self.args), set())

    def test_cross_batch_case_and_unicode_normalization(self):
        initial = self.item("Drafts/Café.docx")
        variant = self.item("DRAFTS/CAFE\N{COMBINING ACUTE ACCENT}.DOCX")
        self.submit(initial)
        self.assertEqual(self.submit(variant)["reused"], 1)
        self.assertEqual(self.inventory()[0], 1)
        self.assertEqual(len(self.inventory()[1]), 1)
        newer = self.submit(self.item("drafts/café.docx", b"edit"))
        self.assertEqual(newer["versioned"], 1)
        self.assertEqual(self.inventory()[1][0]["logicalPath"], "项目资料/Drafts/Café.docx")
        other = self.submit(self.item("dRaFtS/细节/附表.xlsx"))
        self.assertEqual(other["files"][0]["archivedPath"], "项目资料/Drafts/细节/附表.xlsx")

    def test_reupload_missing_historical_copy_keeps_active_revision(self):
        old, new = self.item(), self.item(data=b"new version")
        first = self.submit(old)
        self.submit(new)
        latest = self.inventory()
        (self.root / first["files"][0]["archivedPath"]).unlink()
        restored = self.submit(old)
        self.assertEqual(self.inventory(), latest)
        self.assertEqual(archive.inactive_paths(*self.args), {restored["files"][0]["archivedPath"]})

    def test_current_limits_roll_back_whole_batch_and_exclude_history_and_replays(self):
        first = self.item("甲.pdf", b"12345")
        second = self.item("甲.pdf", b"123456")
        with patch.object(archive.materials, "MAX_FILES", 2), patch.object(archive.materials, "MAX_TOTAL_BYTES", 10):
            self.submit(first, roles={"甲.pdf": "report"})
            self.submit(second)
            self.submit(first)
            original = self.inventory()
            row = original[1][0]
            logical, current = row["logicalPath"], row["archivedPath"]
            self.submit(dict(second, path=logical), existing={logical: current})
            self.assertEqual(self.inventory(), original)
            self.assertEqual(original[0], 2)
            before = self.index.read_bytes()
            with self.rejected(413):
                self.submit(self.item("乙.pdf", b"12345"))
            with self.rejected(413):
                self.submit(self.item("乙.pdf", b"1"), self.item("丙/附表.xlsx", b"2"))
            self.assertEqual(self.index.read_bytes(), before)
            self.assertFalse((self.materials / "乙.pdf").exists())
            self.assertFalse((self.materials / "丙").exists())
            self.submit(self.item("乙.pdf", b"1234"))
            self.assertEqual(self.inventory()[0], 3)
            with self.rejected(413):
                self.submit(self.item("甲.pdf", b"too many bytes"))
            self.assertEqual(self.inventory()[0], 3)
            self.assertFalse((self.materials / "修订版 3").exists())

    def test_current_office_expanded_bytes_are_counted_separately(self):
        first = dict(self.item("报告.docx", b"A"), expandedSize=9)
        second = dict(self.item("附表.xlsx", b"B"), expandedSize=2)
        with patch.object(archive.materials, "MAX_TOTAL_BYTES", 10):
            self.submit(first)
            self.submit(first)
            with self.rejected(413):
                self.submit(second)
            self.assertFalse((self.materials / "附表.xlsx").exists())
            self.assertEqual(self.inventory()[1][0]["expandedSize"], 9)
            self.submit(dict(self.item("报告.docx", b"C"), expandedSize=8), second)
            self.assertEqual(self.inventory()[0], 2)
            for invalid in (-1, True, "1"):
                with self.rejected(400):
                    self.submit(dict(first, expandedSize=invalid))

    def test_in_place_and_picker_mapping_preserve_original_and_root_scope(self):
        source = self.item("资料/报告.pdf")
        original = self.root / source["path"]
        original.parent.mkdir()
        original.write_bytes(source["file"].read_bytes())
        before = original.stat().st_mtime_ns
        self.submit(source, in_place=True)
        selected = self.submit(dict(source, path="报告.pdf"), existing={"报告.pdf": source["path"]})
        self.assertEqual(selected["files"][0]["disposition"], "existing")
        self.assertEqual(list(self.materials.rglob("*")), [])
        self.assertEqual(original.stat().st_mtime_ns, before)
        self.assertFalse(self.inventory()[1][0]["roleExplicit"])
        self.assertEqual(self.submit(source)["copied"], 1)
        self.assertEqual({r["logicalPath"] for r in self.inventory()[1]},
                         {"资料/报告.pdf", "项目资料/资料/报告.pdf"})
        original.write_bytes(b"user revision")
        with self.rejected(409):
            self.submit(source, in_place=True)
        self.assertEqual(self.inventory()[0], 2)
        self.assertEqual(self.submit(self.item(source["path"], b"user revision"), in_place=True)["revision"], 3)
        self.assertEqual(len(self.inventory()[1]), 2)

    def test_unmanaged_name_collisions_are_retained(self):
        self.materials.mkdir()
        original = self.materials / "报告.pdf"
        original.write_bytes(b"personal")
        first = self.item("报告.pdf", b"incoming")
        row = self.submit(first)["files"][0]
        self.assertEqual(row["disposition"], "versioned")
        self.assertEqual(self.submit(first)["reused"], 1)
        self.assertEqual(self.inventory()[1][0]["logicalPath"], row["archivedPath"])
        self.submit(self.item("项目资料/报告.pdf", b"personal"), in_place=True)
        self.assertEqual(len(self.inventory()[1]), 2)
        self.assertEqual(self.submit(first)["reused"], 1)
        self.assertEqual(original.read_bytes(), b"personal")
        same = self.materials / "相同.pdf"
        same.write_bytes(b"same")
        self.assertEqual(self.submit(self.item("相同.pdf", b"same"))["reused"], 1)

    def test_bad_relative_paths_and_conflicting_members(self):
        for name in ("../a.pdf", "/a.pdf", "x//a.pdf", "x/./a.pdf", "x/../a.pdf",
                     "a\\b.pdf", ".papercheck/index.json", "x/.hidden/a.pdf", "x.app/a.pdf",
                     "C:/outside.pdf", "a\0.pdf"):
            with self.subTest(name=name), self.rejected(400):
                self.submit(self.item(name))
        with self.rejected(400):
            self.submit(self.item(), kind="zip", container="../escape.zip")
        with self.rejected(400):
            self.submit(self.item(), existing={"稿件.pdf": "审查结果/第一轮/报告.pdf"})
        with self.rejected(400):
            self.submit(self.item("目录/文件.docx"), self.item("目录/文件.DOCX"))
        with self.rejected(400):
            self.submit(self.item(), roles={"稿件.pdf": "guess"})
        self.assertEqual(self.inventory(), (0, []))
        self.assertEqual(list(self.materials.rglob("*")), [])

    def test_no_follow_symlinks_hardlinks_special_files_or_source_links(self):
        archive.ensure_layout(*self.args)
        outside = self.base / "外部"
        outside.mkdir()
        (self.materials / "甲").symlink_to(outside)
        with self.rejected(409):
            self.submit(self.item("甲/报告.pdf"))
        self.assertEqual(list(outside.iterdir()), [])
        protected = outside / "private"
        protected.write_bytes(b"private")
        (self.materials / "链接.pdf").symlink_to(protected)
        os.link(protected, self.materials / "硬链.pdf")
        os.mkfifo(self.materials / "管道.pdf")
        for name in ("链接.pdf", "硬链.pdf", "管道.pdf"):
            with self.subTest(name=name), self.rejected(409):
                self.submit(self.item(name))
        with self.rejected():
            self.submit(dict(self.item(), file=self.materials / "链接.pdf"))
        (outside / "原稿.pdf").write_bytes(b"private")
        with self.rejected():
            self.submit(dict(self.item(data=b"private"), file=self.materials / "甲/原稿.pdf"))
        self.assertEqual(protected.read_bytes(), b"private")
        self.assertEqual(self.inventory(), (0, []))

    def test_original_changed_during_another_copy_cancels_commit(self):
        first = self.item("原稿.pdf", b"first")
        second = self.item("补交/补充材料.pdf", b"second")
        original = self.root / first["path"]
        original.write_bytes(b"first")
        transfer = archive._transfer

        def edit_during_copy(source, *args, **kwargs):
            if source == second["file"]:
                original.write_bytes(b"manual revision")
            return transfer(source, *args, **kwargs)

        with patch.object(archive, "_transfer", edit_during_copy), self.rejected(409):
            self.submit(first, second, existing={"原稿.pdf": "原稿.pdf"})
        self.assertEqual(original.read_bytes(), b"manual revision")
        self.assertEqual(self.inventory(), (0, []))
        self.assertEqual(list(self.materials.iterdir()), [])

    def test_directory_replaced_mid_copy_never_writes_through_symlink(self):
        archive.ensure_layout(*self.args)
        outside = self.base / "外部"
        outside.mkdir()
        transfer = archive._transfer

        def redirect(source, *args, **kwargs):
            self.materials.rename(self.root / "原目录")
            self.materials.symlink_to(outside)
            return transfer(source, *args, **kwargs)

        with patch.object(archive, "_transfer", redirect), self.rejected(409):
            self.submit(self.item("材料/文件.pdf"))
        self.assertEqual(list(outside.iterdir()), [])
        self.assertEqual(list((self.root / "原目录").iterdir()), [])
        self.assertEqual(list(self.meta.iterdir()), [self.index])
        self.assertEqual(self.inventory(), (0, []))

    def test_failure_rolls_back_only_unchanged_new_files_and_empty_directories(self):
        self.submit(self.item("保留.pdf"))
        initial = self.index.read_bytes()
        planned = self.item("新目录/本轮.docx")
        damaged = dict(self.item("新目录/破损.pdf"), sha256="0" * 64)
        with self.rejected(409):
            self.submit(planned, damaged)
        self.assertFalse((self.materials / "新目录").exists())

        def fail(*args, **kwargs):
            (self.materials / planned["path"]).write_bytes(b"manual change")
            raise OSError(errno.ENOSPC, "disk full")

        with patch.object(archive.os, "replace", fail), self.rejected(507):
            self.submit(planned, self.item("另一个目录/原始.docx"))
        self.assertEqual(self.index.read_bytes(), initial)
        self.assertEqual((self.materials / planned["path"]).read_bytes(), b"manual change")
        self.assertFalse((self.materials / "另一个目录").exists())
        self.assertEqual(list(self.meta.iterdir()), [self.index])

    def test_foreign_file_wins_exclusive_publication_race(self):
        archive.ensure_layout(*self.args)
        rename = archive._rename_new

        def race(src, name, dst, target):
            (self.materials / target).write_bytes(b"concurrent save")
            return rename(src, name, dst, target)

        with patch.object(archive, "_rename_new", race), self.rejected(409):
            self.submit(self.item())
        self.assertEqual((self.materials / "稿件.pdf").read_bytes(), b"concurrent save")
        self.assertEqual(self.inventory(), (0, []))
        self.assertEqual(list(self.meta.iterdir()), [self.index])

    def test_result_pair_idempotency_and_user_edits(self):
        self.submit(self.item())
        preexisting = self.results / "审查第 1 轮"
        preexisting.mkdir()
        files = self.pair()
        summary = {"main": "项目资料/稿件.pdf", "references": ["共用/佐证.xlsx"], "count": 3}
        first = self.export(files, metadata=summary)
        self.assertEqual(list(preexisting.iterdir()), [])
        self.assertEqual(self.export(files, folder="重新生成名"), first)
        self.assertEqual(json.loads(self.index.read_bytes())["results"]["task-1/r-1"]["metadata"], summary)
        edited = self.root / first["问题清单.xlsx"]
        edited.write_bytes(b"private annotations")
        second = self.export(files, metadata=summary)
        self.assertNotEqual(first, second)
        self.assertEqual(edited.read_bytes(), b"private annotations")
        self.assertEqual(self.export(files), second)
        self.assertEqual(len({Path(path).parent for path in second.values()}), 1)
        for key, path in second.items():
            self.assertEqual((self.root / path).read_bytes(), files[key].read_bytes())
        (self.root / second["核对报告.docx"]).unlink()
        third = self.export(files)
        self.assertNotEqual(second, third)
        self.assertNotEqual(self.export(files, result="r-2"), third)
        self.assertEqual(self.inventory()[0], 1)

    def test_result_pair_rejects_bad_metadata_and_names(self):
        files = self.pair()
        for metadata in ({"text": "manuscript"}, {"apiKey": "secret"}, {"report": str(self.base)},
                         {"urls": ["https://example.invalid"]}, {"value": float("nan")}):
            with self.rejected(400):
                self.export(files, metadata=metadata)
        with self.rejected(400):
            self.export(files, folder="../bad")
        with self.rejected(400):
            self.export({"../escaped.xlsx": next(iter(files.values()))})
        self.assertFalse(self.results.exists())

    def test_moved_round_keeps_original_name_reserved_for_historical_receipts(self):
        files = self.pair()
        first = self.export(files)
        original = self.root / Path(first["问题清单.xlsx"]).parent
        original.rename(self.root / "用户移走的文件夹")
        second = self.export(files)
        self.assertNotEqual(first, second)
        self.assertFalse(original.exists())
        self.assertEqual(set(archive.excluded_copies(*self.args)), set(first.values()) | set(second.values()))

    def test_picker_exclusions_include_original_digests_of_all_result_pairs_and_old_drafts(self):
        old = self.item("甲/报告.pdf")
        initial = self.submit(old)["files"][0]["archivedPath"]
        current = self.submit(self.item(old["path"], b"new"))["files"][0]["archivedPath"]
        files = self.pair()
        first = self.export(files, metadata={"report": current})
        (self.root / first["问题清单.xlsx"]).write_bytes(b"user edited")
        second = self.export(files)
        other = self.export(files, result="r-2")
        expected = {initial: old["sha256"]}
        for pair in first, second, other:
            expected.update({path: hashlib.sha256(files[name].read_bytes()).hexdigest()
                             for name, path in pair.items()})
        (self.root / initial).write_bytes(b"manually edited old draft")
        before = self.index.read_bytes()
        self.assertEqual(archive.excluded_copies(*self.args), expected)
        self.assertEqual(archive.inactive_paths(*self.args), set())
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(json.loads(before)["results"]["task-1/r-1"]["metadata"]["report"], current)
        with self.rejected(409):
            archive.excluded_copies(self.root, self.args[1], "beta")

    def test_failed_result_pair_never_publishes_half_or_removes_old_files(self):
        files = self.pair()
        first = self.export(files)
        existing = set(self.results.iterdir())
        before = self.index.read_bytes()
        with self.rejected(409):
            self.export({**files, "核对报告.docx": self.base / "missing"}, result="r-2")
        self.assertEqual(set(self.results.iterdir()), existing)
        with patch.object(archive.os, "replace", side_effect=OSError(errno.ENOSPC, "full")), self.rejected(507):
            self.export(files, result="r-2")
        self.assertEqual(set(self.results.iterdir()), existing)
        self.assertEqual(self.index.read_bytes(), before)
        self.assertEqual(self.export(files), first)

    def test_parallel_writers_reuse_one_file_and_one_result_pair(self):
        sample, pair = self.item(), self.pair()
        with ThreadPoolExecutor(max_workers=6) as pool:
            submissions = list(pool.map(lambda _: self.submit(sample), range(8)))
            exports = list(pool.map(lambda _: self.export(pair), range(8)))
        self.assertEqual(sum(r["copied"] for r in submissions), 1)
        self.assertEqual(sum(r["reused"] for r in submissions), 7)
        self.assertEqual(self.inventory()[0], 1)
        self.assertEqual(len(list(self.results.iterdir())), 1)
        self.assertTrue(all(paths == exports[0] for paths in exports))


if __name__ == "__main__":
    unittest.main()
