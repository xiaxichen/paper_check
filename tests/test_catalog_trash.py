"""材料回收站只改临时工作目录的索引。测试使用合成内容和本地文件操作。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import project_library as library, workspace_archive as disk  # noqa: E402
from server.models import ApiError  # noqa: E402

pytestmark = pytest.mark.skipif(os.name != "posix", reason="工作目录使用 POSIX 文件夹授权")


def identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)]


@contextmanager
def rejected(status=409):
    with pytest.raises(ApiError) as caught:
        yield
    assert caught.value.http_status == status


class Catalog:
    def __init__(self, base):
        self.base = base.resolve()
        self.root = self.base / "工作目录"
        self.root.mkdir()
        self.bound = self.root, identity(self.root)
        self.args = (*self.bound, "alpha")
        self.index = self.root / ".papercheck/index.json"
        self.serial = 0

    def item(self, name, data=b"%PDF-A", **extras):
        self.serial += 1
        file = self.base / f"preview-{self.serial}"
        file.write_bytes(data)
        return dict(path=name, file=file, size=len(data), sha256=hashlib.sha256(data).hexdigest(), **extras)

    def add(self, *items, **kwargs):
        return disk.archive_materials(*self.args, list(items), kind="files", **kwargs)

    def current(self):
        return disk.active_inventory(*self.args)

    def selection(self):
        # 服务端预览还会附带临时文件、展开大小等信息。回收站只比对四个身份字段。
        return [dict(row, path=row["logicalPath"], file="ignored", expandedSize=False)
                for row in self.current()[1]]

    def move(self, *rows, revision=None):
        return disk.trash_materials(*self.args, revision=self.current()[0] if revision is None else revision,
                                    selected=list(rows) if rows else self.selection())

    def listed(self):
        return disk.list_trashed_materials(*self.args)

    def change(self, *entries, purge=False):
        return disk.change_trashed_materials(*self.args, ids=[r["id"] for r in entries], purge=purge)

    def originals(self):
        return {p.relative_to(self.root): (p.stat().st_ino, p.stat().st_mtime_ns, p.read_bytes())
                for p in self.root.rglob("*") if p.is_file() and p != self.index}


@pytest.fixture
def cat(tmp_path):
    return Catalog(tmp_path)


def test_listing_and_invalid_requests_leave_uninitialized_folder_untouched(cat):
    assert cat.listed() == []
    with rejected():
        cat.move({"path": "甲.pdf"}, revision=0)
    with rejected():
        cat.change({"id": "trash-" + "0" * 32})
    assert not list(cat.root.iterdir())


def test_round_trip_preserves_logical_name_roles_versions_exports_and_revision(cat):
    name = "子目录/报告.pdf"
    cat.add(cat.item(name), cat.item("附表.xlsx"), cat.item("保留.pdf"), roles={name: "report"})
    cat.add(cat.item(name, b"%PDF-B"))
    disk.write_result_pair(*cat.args, task_id="t", result_id="r", folder="第一轮",
                           files={"清单.xlsx": cat.item("export", b"saved")["file"]})
    before, rows = cat.current()
    original = cat.originals()
    main, sheet, keep = cat.selection()
    assert main["path"] != main["archivedPath"]
    trash = cat.move(main, sheet)
    assert len({r["id"] for r in trash}) == 2
    for item, expected in zip(trash, (main, sheet)):
        assert set(item) == {"kind", "id", "projectId", "name", "deletedAt", "description", "restorable"}
        assert re.fullmatch("trash-[0-9a-f]{32}", item["id"])
        assert item["kind"] == "material" and item["projectId"] == "alpha"
        assert item["name"] == expected["path"] and item["restorable"] is True and item["description"]
        assert datetime.fromisoformat(item["deletedAt"]).tzinfo is not None
    assert cat.listed() == trash
    assert cat.current() == (before + 1, rows[2:])
    assert disk.inactive_paths(*cat.args) == {main["path"], main["archivedPath"], sheet["path"]}
    assert keep["path"] not in disk.excluded_copies(*cat.args)
    assert cat.originals() == original
    with rejected():
        cat.move(main, revision=before)
    assert cat.change(*trash) == trash
    assert cat.current() == (before + 2, rows)
    assert cat.listed() == [] and cat.originals() == original
    assert disk.inactive_paths(*cat.args) == {main["path"]}
    with rejected():
        cat.move(main, revision=before)
    with rejected():
        cat.change(*trash)


def test_delete_validates_exact_selection_and_current_file_before_one_commit(cat):
    cat.add(cat.item("甲.pdf"), cat.item("乙.pdf", b"X"))
    a, b = cat.selection()
    before = cat.index.read_bytes()
    for delta in ({"path": "其他.pdf"}, {"archivedPath": a["archivedPath"]}, {"size": True},
                  {"size": 2}, {"sha256": "0" * 64}):
        with rejected():
            cat.move(a, {**b, **delta})
    with rejected(400):
        cat.move(a, a)
    with rejected(400):
        cat.move(a, revision=True)
    (cat.root / b["archivedPath"]).write_bytes(b"Y")
    with rejected():
        cat.move(a, b)
    assert cat.index.read_bytes() == before and cat.listed() == []


def test_purge_keeps_scan_exclusions_until_an_explicit_single_file_commit(cat):
    source = cat.item("原件.pdf")
    path = cat.root / source["path"]
    path.write_bytes(source["file"].read_bytes())
    cat.add(source, in_place=True)
    stale = library.scan(cat.bound, "alpha", cat.base / "before")
    catalog = library.latest(cat.bound, "alpha", cat.base / "catalog")
    original = cat.originals()
    item, = cat.move()
    for stage in ("removed", "purged"):
        assert not library.scan(cat.bound, "alpha", cat.base / stage)["items"]
        folder = {"kind": "folder", "items": [dict(source, path=cat.root.name + "/" + path.name)],
                  "skipped": []}
        library.filter_rescan(cat.bound, "alpha", folder)
        assert not folder["items"] and folder["skipped"]
        for preview in (stale, catalog):
            with rejected():
                library.submit(cat.bound, "alpha", preview, [path.name], {})
        if stage == "removed":
            assert cat.change(item, purge=True) == [item]
    assert not cat.listed() and cat.current() == (3, []) and cat.originals() == original
    assert item["id"] not in cat.index.read_text()
    with rejected():
        cat.change(item)
    picked = {"kind": "files", "items": [source], "skipped": []}
    library.filter_rescan(cat.bound, "alpha", picked)
    receipt = library.submit(cat.bound, "alpha", picked, [path.name], {})
    assert receipt["reused"] == receipt["materialCount"] == 1 and receipt["revision"] == 4
    assert cat.current()[1][0]["logicalPath"] == path.name and cat.originals() == original


@pytest.mark.parametrize("data", [b"%PDF-A", b"%PDF-B", b"%PDF-C"])
def test_resubmit_selected_version_expires_old_restore_id_and_preserves_copies(cat, data):
    cat.add(cat.item("报告.pdf"))
    cat.add(cat.item("报告.pdf", b"%PDF-B"))
    original = cat.originals()
    old, = cat.move()
    submitted = cat.item("报告.pdf", data)
    cat.add(submitted)
    assert cat.listed() == []
    assert cat.current()[1][0]["sha256"] == submitted["sha256"]
    assert original.items() <= cat.originals().items()
    fresh, = cat.move()
    assert fresh["id"] != old["id"]
    with rejected():
        cat.change(old)
    with rejected():
        cat.change(fresh, old, purge=True)
    with rejected(400):
        cat.change(fresh, fresh)
    assert cat.listed() == [fresh]
    cat.change(fresh)
    assert cat.current()[1][0]["sha256"] == submitted["sha256"]


@pytest.mark.parametrize("fault", ["missing", "edited", "symlink", "hardlink"])
def test_invalid_original_blocks_whole_restore_but_can_be_purged(cat, fault):
    cat.add(cat.item("甲.pdf"), cat.item("乙.pdf"))
    path = cat.root / cat.selection()[1]["archivedPath"]
    a, b = cat.move()
    before = cat.index.read_bytes()
    outside = cat.base / "outside"
    path.rename(outside)
    if fault == "edited":
        path.write_bytes(b"%PDF-B")
    elif fault == "symlink":
        path.symlink_to(outside)
    elif fault == "hardlink":
        os.link(outside, path)
    assert [r["restorable"] for r in cat.listed()] == [True, False]
    with rejected():
        cat.change(a, b)
    assert cat.index.read_bytes() == before and cat.current() == (2, [])
    cat.change(b, purge=True)
    assert cat.listed() == [a] and outside.read_bytes() == b"%PDF-A"
    assert str(path.relative_to(cat.root)) in disk.inactive_paths(*cat.args)


def test_repaired_content_can_be_restored_without_recreating_any_other_directory(cat):
    cat.add(cat.item("原稿.pdf"))
    path = cat.root / cat.selection()[0]["archivedPath"]
    original = path.read_bytes()
    entry, = cat.move()
    results = cat.root / "审查结果"
    results.rmdir()
    path.write_bytes(b"%PDF-B")
    assert not cat.listed()[0]["restorable"]
    path.write_bytes(original)
    assert cat.listed() == [entry]
    cat.change(entry)
    assert cat.current()[0] == 3 and not results.exists()


@pytest.mark.parametrize("limit", ["count", "bytes", "expanded"])
def test_only_active_materials_consume_quota_and_restore_is_atomic(cat, monkeypatch, limit):
    monkeypatch.setattr(disk.materials, "MAX_FILES", 2 if limit == "count" else 10)
    monkeypatch.setattr(disk.materials, "MAX_TOTAL_BYTES", 10)

    def sample(name):
        return cat.item(name, b"1234" if limit == "bytes" else b"A", expandedSize=4 if limit == "expanded" else 0)

    cat.add(sample("甲.pdf"), sample("乙.pdf"))
    removed = cat.move()
    cat.add(sample("丙.pdf"))
    before = cat.index.read_bytes()
    with rejected(413):
        cat.change(*removed)
    assert cat.index.read_bytes() == before and cat.listed() == removed
    cat.change(removed[1])
    assert len(cat.current()[1]) == 2 and cat.listed() == [removed[0]]


def test_full_size_batch_can_be_removed_and_restored_with_more_than_200_trash_entries(cat):
    cat.add(*(cat.item(f"{i}.pdf") for i in range(200)))
    original = cat.current()[1]
    entries = cat.move()
    cat.add(cat.item("新增.pdf"))
    with rejected(413):
        cat.change(*entries)
    extra = cat.move()
    assert len(cat.listed()) == 201 and cat.current() == (4, [])
    cat.change(*entries)
    assert cat.current() == (5, original) and cat.listed() == extra


def test_scope_check_covers_project_bound_folder_and_cloned_index(cat):
    cat.add(cat.item("报告.pdf"))
    item, = cat.move()
    other = cat.base / "副本"
    shutil.copytree(cat.root, other)
    for args in ((cat.root, cat.bound[1], "beta"), (other, cat.bound[1], "alpha"),
                 (other, identity(other), "alpha")):
        with rejected():
            disk.change_trashed_materials(*args, ids=[item["id"]], purge=False)
    assert not disk.list_trashed_materials(other, identity(other), "alpha")[0]["restorable"]
    assert cat.listed() == [item] and cat.current() == (2, [])


def test_index_replacement_failure_and_mid_batch_edits_roll_back(cat, monkeypatch):
    cat.add(cat.item("甲.pdf"), cat.item("乙.pdf"))
    before = cat.index.read_bytes()

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full")

    with monkeypatch.context() as patch, rejected(507):
        patch.setattr(os, "replace", fail)
        cat.move()
    assert cat.index.read_bytes() == before and list(cat.index.parent.iterdir()) == [cat.index]
    first, second = cat.selection()
    removed = cat.move()
    before = cat.index.read_bytes()
    matches = disk._matches

    def edit(ws, path, item):
        if path == second["archivedPath"]:
            (cat.root / first["archivedPath"]).write_bytes(b"%PDF-B")
        return matches(ws, path, item)

    monkeypatch.setattr(disk, "_matches", edit)
    with rejected():
        cat.change(*removed)
    assert cat.index.read_bytes() == before and list(cat.index.parent.iterdir()) == [cat.index]


def test_parallel_restore_or_purge_has_one_winner(cat):
    cat.add(cat.item("甲.pdf"))
    removed = cat.move()

    def attempt(purge):
        try:
            cat.change(*removed, purge=purge)
            return True
        except ApiError as exc:
            assert exc.http_status == 409
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        restored, purged = pool.map(attempt, (False, True))
    assert restored != purged and cat.listed() == []
    assert cat.current()[0] == 3 and len(cat.current()[1]) == int(restored)


@pytest.mark.parametrize("fault", ["version", "logical", "id", "date"])
def test_tampered_removal_record_is_rejected(cat, fault):
    cat.add(cat.item("甲.pdf"))
    cat.add(cat.item("甲.pdf", b"%PDF-B"))
    item, = cat.move()
    data = json.loads(cat.index.read_bytes())
    row = data["materials"][item["name"]]
    if fault == "version":
        row["active"] = item["name"]
    elif fault == "logical":
        data["materials"]["另一个报告.pdf"] = data["materials"].pop(item["name"])
    elif fault == "id":
        row["removed"]["id"] = "../outside"
    elif fault == "date":
        row["removed"]["deletedAt"] = "bad"
    cat.index.write_text(json.dumps(data))
    before = cat.index.read_bytes()
    with rejected():
        cat.change(item)
    assert cat.index.read_bytes() == before
