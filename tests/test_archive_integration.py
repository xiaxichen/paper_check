"""Mac 工作目录归档联测。请求走内存 HTTP 通道，材料、项目及模型响应均为合成数据。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import errno
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from threading import Event
from time import monotonic, sleep
from unicodedata import normalize
from urllib.parse import quote
from zipfile import ZipFile

from docx import Document
from openpyxl import load_workbook
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_workspace_intake as wire
from material_cases import envelope, examples, portable, word, workbook
from server import adapters, exporter, materials, model_settings, workspace
from server.app import make_handler
from server.exporter import SEVEN_COLUMNS
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store

pytestmark = pytest.mark.skipif(os.name != "posix", reason="桌面工作目录使用 POSIX 文件夹授权")
BASE = "/api/projects/alpha"
COMMIT = BASE + "/materials/commit"
CURRENT = BASE + "/materials/current"
HEADERS = {"X-Papercheck-Project": "alpha"}
REPORT = "01-临床/临床试验报告.docx"
SHEET = "01-临床/附表.xlsx"
PDF = "02-药理/群体药代动力学报告.pdf"
OTHER = "02-药理/附表.xlsx"
SHARED = "共用/共用说明.docx"


def contents(folder):
    return {f.relative_to(folder).as_posix(): f.read_bytes() for f in folder.rglob("*") if f.is_file()}


def paths(preview):
    return {row["path"] for row in preview["files"]}


def selection(preview, *included, **extra):
    return {"previewId": preview["previewId"], "fingerprint": preview["fingerprint"],
            "included": list(included), **extra}


def review(preview, main, *refs, request="review-1", model="server-env"):
    return {"projectId": "alpha", "requestId": request, "modelConfigId": model,
            "previewId": preview["previewId"], "fingerprint": preview["fingerprint"],
            "plans": [{"main": main, "references": list(refs)}]}


class Client:
    def __init__(self, root):
        self.root = root.resolve()
        self.work = self.root / "工作目录 甲"
        self.work.mkdir()
        self.materials = self.work / "项目资料"
        self.results = self.work / "审查结果"
        self.index = self.work / ".papercheck"
        self.other = self.root / "工作目录 乙"
        self.other.mkdir()
        # 复用 1021 的请求行、会话校验和 HTTP 响应解析，项目和服务均由本测试独立创建。
        self.http = wire.WorkspaceIntakeTest()
        self.send = self.http.send
        self.restart()
        self.send("/api/projects", {"projectId": "alpha"}, status=201)
        self.send("/api/projects", {"projectId": "beta", "directory": str(self.other)}, status=201)

    def restart(self):
        if hasattr(self.http, "handler"):
            self.close()
        self.store = Store(self.root / "store")
        results = ResultService(self.store)
        self.http.handler = make_handler(SnapshotService(self.store), Orchestrator(self.store, results),
                                         result_service=results, desktop_session=wire.TOKEN)
        self.http.handler.log_request = lambda *args, **kwargs: None

    def close(self):
        self.http.handler.material_batches.close()

    def bind(self, folder=None):
        self.send(wire.DIRECTORY, {"directory": str(self.work if folder is None else folder)})

    def check_public(self, value):
        raw = json.dumps(value, ensure_ascii=False)
        for marker in (str(self.root), wire.TOKEN, "papercheck-materials-", "snapshotPath"):
            assert marker not in raw

    def reject(self, path, body, *, headers=None, codes=(400, 409)):
        status, response = self.send(path, body, headers=headers, status=None)
        assert status in codes, (path, status, response.get("error"))
        assert response["error"]["message"]
        self.check_public(response)

    def upload(self, items, kind="files"):
        view = self.send(wire.PREVIEW, envelope(items, kind), headers=HEADERS)
        self.check_public(view)
        return view

    def commit(self, view, *included, **extra):
        current = self.send(COMMIT, selection(view, *included, **extra))
        self.check_public(current)
        assert current["catalog"] is True and current["revision"] >= 1
        return current

    def current(self):
        view = self.send(CURRENT, {})
        self.check_public(view)
        assert view["catalog"] is True
        return view

    def start(self, queued):
        return self.send("/api/reviews/start", {"projectId": "alpha", "taskId": queued["taskId"]})

    def result(self, task, tier="strict"):
        route = f"/api/reviews/{task['taskId']}/results/{task['resultId']}?projectId=alpha&tier={tier}"
        return self.send(route)


@pytest.fixture
def api(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("归档测试仅使用合成材料和模拟模型响应")

    monkeypatch.setattr(adapters, "_profiles", {})
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", offline)
    monkeypatch.setattr(model_settings.Keychain, "_load", offline)
    from records_3033 import configure
    configure(monkeypatch)
    client = Client(tmp_path)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(scope="module")
def docs():
    return examples()


def test_project_bind_conflicts_leave_existing_projects_and_user_files_untouched(api):
    api.bind()
    registered = api.store.load_registry()
    for target in (api.work, api.materials):
        api.reject("/api/projects", {"projectId": "gamma", "directory": str(target)}, codes=(409,))
        assert api.store.load_registry() == registered
        assert {p["projectId"] for p in api.send("/api/projects")["projects"]} == {"alpha", "beta"}
    user = api.root / "另一个目录"
    user.mkdir()
    marker = user / "审查结果"
    marker.write_bytes(b"existing")
    api.reject(wire.DIRECTORY, {"directory": str(user)})
    assert contents(user) == {"审查结果": b"existing"}
    assert api.store.load_registry() == registered
    assert api.send(BASE)["directory"] == str(api.work)


def test_project_summary_does_not_recreate_a_removed_folder(api):
    api.bind()
    api.results.rmdir()
    api.send(BASE)
    api.send("/api/projects")
    assert not api.results.exists()


def test_1021_folder_is_only_initialized_on_first_commit(api, docs):
    source = api.work / "原报告.docx"
    source.write_bytes(docs[REPORT])
    # 旧版已授权的目录只有注册信息和用户文件。
    _, identity = workspace._folder(api.store, str(api.work))
    api.store.bind_workspace("alpha", str(api.work), identity)
    api.restart()
    api.send("/api/projects")
    api.send(BASE)
    scan = api.send(wire.WORKSPACE, {})
    assert set(api.work.iterdir()) == {source}
    current = api.commit(scan, source.name)
    assert paths(current) == {source.name}
    assert all(p.is_dir() for p in (api.materials, api.results, api.index))
    assert not contents(api.materials) and source.read_bytes() == docs[REPORT]


@pytest.mark.parametrize("kind", ["files", "folder", "zip"])
def test_only_confirmed_files_are_archived_and_repeated_import_reuses_them(api, docs, kind):
    api.bind()
    assert all(p.is_dir() for p in (api.materials, api.results, api.index))
    assert all((api.other / name).is_dir() for name in ("项目资料", "审查结果", ".papercheck"))
    original = api.root / "外部原件"
    for name, data in docs.items():
        target = original / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    before = contents(api.work)
    draft = api.upload(contents(original), kind)
    assert {row["path"] for row in draft["skipped"]} == {"说明.txt"}
    api.send(wire.RELEASE, {"previewId": draft["previewId"]})
    assert contents(api.work) == before
    api.reject(COMMIT, selection(draft, REPORT))
    draft = api.upload(contents(original), kind)
    assert contents(api.work) == before
    first = api.commit(draft, REPORT, SHEET)
    folder = "项目材料/" if kind == "zip" else ""
    expected = {folder + name: docs[name] for name in (REPORT, SHEET)}
    assert contents(api.materials) == expected
    assert paths(first) == {"项目资料/" + name for name in expected}
    info = first["archive"]
    assert (info["copied"], info["reused"], info["versioned"]) == (2, 0, 0)
    assert len(info["files"]) == 2
    for row in info["files"]:
        data = (api.work / row["archivedPath"]).read_bytes()
        assert row["archivedPath"] in paths(first)
        assert row["size"] == len(data) and row["sha256"] == sha256(data).hexdigest()
        assert row["disposition"] == "copied"
    saved = {p: p.stat().st_ino for p in api.materials.rglob("*") if p.is_file()}
    api.send(wire.RELEASE, {"previewId": first["previewId"]})
    again = api.commit(api.upload(contents(original), kind), REPORT, SHEET)
    assert again["archive"]["reused"] == 2 and again["archive"]["copied"] == 0
    assert paths(again) == paths(first)
    assert {p: p.stat().st_ino for p in api.materials.rglob("*") if p.is_file()} == saved
    assert contents(api.materials) == expected and contents(original) == docs
    assert api.store.load_tasks("alpha") == [] and not contents(api.results)


def test_support_first_then_reports_after_restart_and_explicit_roles(api, docs):
    api.bind()
    sheet, main, other = ["项目资料/" + f for f in (SHEET, REPORT, SHARED)]
    first = api.commit(api.upload({SHEET: docs[SHEET]}), SHEET)
    assert paths(first) == {sheet} and first["reports"] == []
    api.restart()
    assert paths(api.current()) == {sheet}
    second = api.commit(api.upload({REPORT: docs[REPORT], SHARED: docs[SHARED]}),
                        REPORT, SHARED, roles={REPORT: "support", SHARED: "report"})
    assert second["revision"] > first["revision"]
    assert paths(second) == {main, sheet, other}
    api.restart()
    current = api.current()
    assert current["revision"] == second["revision"] and paths(current) == paths(second)
    assert {f["path"]: f["role"] for f in current["files"]} == {
        main: "support", other: "report", sheet: "support",
    }
    assert [r["path"] for r in current["reports"]] == [other]
    assert {f["path"] for f in current["files"] if f["roleLocked"]} == {main, other}
    assert [f["path"] for f in current["reports"][0]["references"]] == [sheet]
    assert api.store.load_tasks("alpha") == [] and api.store.load_doc_history("alpha") == []
    assert not contents(api.results)


def test_commit_validation_cancel_and_project_or_directory_change(api, docs):
    api.bind()
    before = contents(api.work)
    view = api.upload({REPORT: docs[REPORT], SHEET: docs[SHEET]})
    chosen = selection(view, REPORT, SHEET)
    for change in ({"included": []}, {"included": [REPORT, REPORT]}, {"included": ["../假稿.docx"]},
                   {"fingerprint": "changed"}, {"directory": str(api.other)},
                   {"roles": {SHEET: "report"}}, {"roles": {REPORT: "bad"}},
                   {"roles": {SHARED: "support"}}):
        api.reject(COMMIT, {**chosen, **change})
    api.reject(COMMIT, chosen, headers={"Cookie": ""}, codes=(403,))
    api.reject(COMMIT.replace("/alpha/", "/beta/"), chosen, codes=(409,))
    api.reject(wire.DIRECTORY, {"directory": str(api.other)})
    assert api.send(BASE)["directory"] == str(api.work)
    assert contents(api.work) == before
    new = api.root / "新目录"
    new.mkdir()
    api.bind(new)
    api.reject(COMMIT, chosen)
    api.reject(wire.SUBMIT, review(view, REPORT, SHEET))
    for root in (api.other, api.work, new):
        assert not contents(root / "项目资料")
    assert not api.store.load_tasks("alpha")


def test_commit_replay_returns_original_receipt_with_current_catalog(api, docs):
    api.bind()
    draft = api.upload({REPORT: docs[REPORT], SHEET: docs[SHEET]})
    first = api.commit(draft, REPORT)
    later = api.commit(api.upload({SHEET: docs[SHEET]}), SHEET)
    before = contents(api.work)
    replay = api.commit(draft, REPORT)
    assert replay["archive"] == first["archive"]
    assert paths(replay) == paths(later) and replay["revision"] == later["revision"]
    assert api.send(BASE)["materialCount"] == 2
    api.reject(COMMIT, selection(draft, SHEET), codes=(409,))
    api.reject(CURRENT, {"directory": str(api.other)})
    api.reject(CURRENT, {}, headers={"Cookie": ""}, codes=(403,))
    assert contents(api.work) == before
    api.bind("")
    api.reject(CURRENT, {})
    api.bind()
    assert paths(api.current()) == paths(later)
    assert contents(api.work) == before


def test_damaged_index_leaves_originals_and_blocks_stale_catalog(api, docs):
    api.bind()
    first = api.commit(api.upload({REPORT: docs[REPORT]}), REPORT)
    draft = api.upload({SHEET: docs[SHEET]})
    index = api.index / "index.json"
    intact = index.read_bytes()
    index.write_bytes(b"broken")
    api.reject(CURRENT, {}, codes=(409,))
    api.reject(COMMIT, selection(draft, SHEET), codes=(409,))
    api.reject(wire.SUBMIT, review(first, next(iter(paths(first)))), codes=(409,))
    assert not api.store.load_tasks("alpha")
    assert not list(api.store.snapshots_dir("alpha").iterdir())
    assert contents(api.materials) == {REPORT: docs[REPORT]} and index.read_bytes() == b"broken"
    index.write_bytes(intact)
    assert paths(api.current()) == paths(first)


def test_directory_files_are_reused_and_uncommitted_or_changed_files_stay_out(api, docs):
    original = {}
    for name in (REPORT, SHEET, SHARED):
        source = api.work / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(docs[name])
        original[source] = source.stat().st_ino
    api.bind()
    scan = api.send(wire.WORKSPACE, {})
    current = api.commit(scan, REPORT, SHEET)
    assert paths(current) == {REPORT, SHEET}
    assert current["archive"]["reused"] == 2 and not contents(api.materials)
    assert all(f.stat().st_ino == n for f, n in original.items())
    (api.work / SHEET).write_bytes(workbook([["指标", "人数"], ["入组", 901]]))
    api.reject(wire.SUBMIT, review(current, REPORT, SHEET))
    api.restart()
    check = api.current()
    assert paths(check) == {REPORT}
    assert any(s["path"] == SHEET and s["reason"] for s in check["skipped"])
    repaired = api.commit(api.send(wire.WORKSPACE, {}), SHEET)
    assert paths(repaired) == {REPORT, SHEET} and not contents(api.materials)
    (api.work / REPORT).unlink()
    api.reject(wire.SUBMIT, review(repaired, REPORT, SHEET))
    check = api.current()
    assert paths(check) == {SHEET}
    assert any(s["path"] == REPORT and s["reason"] for s in check["skipped"])
    assert not api.store.load_tasks("alpha")


def test_same_name_revisions_preserve_bytes_and_only_latest_enters_scan(api, docs):
    api.bind()
    old = api.commit(api.upload({REPORT: docs[REPORT]}), REPORT)
    original = old["files"][0]["archivedPath"]
    revision = word("临床试验报告", ["本研究共纳入209例受试者。"])
    new = api.commit(api.upload({REPORT: revision}), REPORT)
    latest = new["files"][0]["archivedPath"]
    assert paths(new) == paths(old) == {original}
    assert new["archive"]["versioned"] == 1 and latest != original
    assert (api.work / original).read_bytes() == docs[REPORT]
    assert (api.work / latest).read_bytes() == revision
    api.reject(wire.SUBMIT, review(old, original))
    again = api.commit(api.upload({REPORT: revision}), REPORT)
    assert again["files"][0]["archivedPath"] == latest and again["archive"]["reused"] == 1
    historical = api.commit(api.upload({REPORT: docs[REPORT]}), REPORT, roles={REPORT: "support"})
    assert historical["files"][0]["archivedPath"] == latest
    assert historical["reports"][0]["path"] == original
    assert historical["revision"] == new["revision"]
    assert len(contents(api.materials)) == 2
    api.restart()
    assert api.current()["files"][0]["archivedPath"] == latest
    assert paths(api.send(wire.WORKSPACE, {})) == {latest}


def test_reselecting_workspace_folder_excludes_old_and_generated_files_but_single_pick_is_explicit(api, docs):
    api.bind()
    old = api.commit(api.upload({REPORT: docs[REPORT]}), REPORT)
    final = word("临床试验报告", ["合成第二稿。"])
    latest = api.commit(api.upload({REPORT: final}), REPORT)
    active = latest["files"][0]["archivedPath"]
    queued, = api.send(wire.SUBMIT, review(latest, next(iter(paths(latest)))), status=201)["tasks"]
    assert api.start(queued)["archive"]["results"]["status"] == "saved"
    assert paths(api.send(wire.WORKSPACE, {})) == {active}
    for folder in (api.work, api.materials):
        # WebKit 提交相对文件名时包含选择器中选中的顶层目录名称。
        names = {folder.name + "/" + path: data for path, data in contents(folder).items()
                 if path.endswith((".docx", ".xlsx"))}
        preview = api.upload(names, "folder")
        expected = active if folder == api.materials else folder.name + "/" + active
        assert paths(preview) == {expected}
        assert {r["path"] for r in preview["skipped"]} == set(names) - {expected}
    name = Path(REPORT).name
    picked = api.upload({name: docs[REPORT]})
    job, = api.send(wire.SUBMIT, review(picked, name, request="single-old"), status=201)["tasks"]
    assert Path(job["snapshotPath"]).read_bytes() == docs[REPORT]
    assert job["archive"]["materials"]["files"][0]["archivedPath"] == old["files"][0]["archivedPath"]
    assert api.current()["files"][0]["archivedPath"] == active
    assert len(contents(api.materials)) == 2


def test_same_contents_preserve_distinct_subfolders_and_case_aliases_do_not_duplicate(api, docs):
    api.bind()
    names = ("Study A/附表.xlsx", "Study B/附表.xlsx")
    files = {name: docs[SHEET] for name in names}
    first = api.commit(api.upload(files), *names)
    assert paths(first) == {"项目资料/" + name for name in names}
    assert contents(api.materials) == files
    alias = names[0].lower()
    if (api.materials / alias).exists():
        repeated = api.commit(api.upload({alias: docs[SHEET]}), alias)
        assert repeated["revision"] == first["revision"]
        assert paths(api.current()) == paths(first) and contents(api.materials) == files


def verify_export(file, result, tier="严格"):
    if file.suffix == ".docx":
        summary, table, *other = Document(file).tables
        fields = {k.text: v.text for k, v in (row.cells for row in summary.rows)}
        rows = [[cell.text for cell in row.cells] for row in table.rows]
    else:
        book = load_workbook(file, read_only=True)
        try:
            values = list(book.active.values)
        finally:
            book.close()
        start = next(n for n, row in enumerate(values) if row[0] == SEVEN_COLUMNS[0])
        fields = {row[0]: row[1] for row in values[:start]}
        rows = values[start:]
    assert fields["版本"] == result["documentVersion"]
    assert fields["文件名"] == result["header"]["originalName"]
    assert fields["档位"] == tier
    assert list(rows[0]) == list(SEVEN_COLUMNS)
    assert [(r[0], r[4]) for r in rows[1:]] == [
        (f["id"], f["source"]["excerpt"]) for f in result["findings"]]
    return str(rows[1:])


def verify_saved(api, task, status="completed"):
    result = api.result(task)
    assert task["status"] == result["status"] == status
    info = task["archive"]
    api.check_public(info)
    assert info == result["archive"] == result["header"]["archive"]
    receipt = info["results"]
    assert receipt["status"] == "saved" and isinstance(receipt["message"], str)
    pair = [api.work / name for name in receipt["paths"]]
    assert len(pair) == 2 and {p.suffix for p in pair} == {".docx", ".xlsx"}
    index = json.loads((api.index / "index.json").read_bytes())
    api.check_public(index)
    assert "http://" not in str(index) and "modelConfigId" not in str(index)
    meta = index["results"][task["taskId"] + "/" + task["resultId"]]["metadata"]
    assert meta["documentVersion"] == task["documentVersion"] and meta["tier"] == "strict"
    assert meta["report"] in {f["archivedPath"] for f in info["materials"]["files"]}
    for name, p in zip(receipt["paths"], pair):
        assert not Path(name).is_absolute() and p.resolve().is_relative_to(api.results)
        api.check_public(verify_export(p, result))
    return pair


def verify_manual_export(api, task):
    standard = api.result(task, "standard")
    for fmt in ("docx", "xlsx"):
        dest = api.root / ("手动另存." + fmt)
        body = {"projectId": "alpha", "resultId": task["resultId"], "format": fmt,
                "tier": "standard", "savePath": str(dest)}
        route = f"/api/reviews/{task['taskId']}/export"
        exported = api.send(route, body)
        assert exported["findingsCount"] == standard["findingsCount"]
        verify_export(dest, standard, "标准")
        api.send(route, body, status=409)


def test_catalog_review_each_report_has_own_strict_exports_and_replay_is_stable(api, docs):
    api.bind()
    original = (REPORT, SHEET, PDF, OTHER, SHARED)
    current = api.commit(api.upload(docs), *original)
    main, sheet, pdf, other, shared = ["项目资料/" + name for name in original]
    assert {r["path"] for r in current["reports"]} == {main, pdf, shared}
    assert all(not r["references"] for r in current["reports"])
    body = review(current, main, sheet, shared)
    body["plans"].append({"main": pdf, "references": [other, shared]})
    batch = api.send(wire.SUBMIT, body, status=201)
    for item, plan in zip(batch["tasks"], body["plans"], strict=True):
        assert item["archive"]["results"]["status"] == "pending"
        files = item["archive"]["materials"]["files"]
        assert {f["archivedPath"] for f in files} == {plan["main"], *plan["references"]}
    api.start(batch["tasks"][0])
    end = monotonic() + 15
    while monotonic() < end:
        saved = api.store.load_tasks("alpha")
        if all(t["status"] in ("completed", "failed", "partial") and
               t["archive"]["results"]["status"] != "pending" for t in saved):
            break
        sleep(.01)
    first, second = saved
    assert first["findings"] and not second["findings"]
    pair = verify_saved(api, first)
    for path in pair:
        text = verify_export(path, api.result(first))
        assert "118" in text and "108" in text and "附表.xlsx" in text and "PK-202" not in text
    assert set(pair).isdisjoint(verify_saved(api, second))
    published = contents(api.results)
    assert len(published) == 4
    assert paths(api.send(wire.WORKSPACE, {})) == paths(current)
    verify_manual_export(api, first)
    api.restart()
    replayed = api.send(wire.SUBMIT, body)
    assert replayed["tasks"] == saved and replayed["groupId"] == batch["groupId"]
    assert contents(api.results) == published and len(api.store.load_doc_history("alpha")) == 2
    assert api.result(first)["archive"] == first["archive"]


def test_revised_spreadsheet_evidence_and_exports_identify_physical_copies_in_each_round(api, docs):
    api.bind()
    logical_main, logical_sheet = ("项目资料/" + name for name in (REPORT, SHEET))
    tasks = []
    for n, items in enumerate((
        {REPORT: docs[REPORT], SHEET: docs[SHEET]},
        {REPORT: word("临床试验报告", ["研究编号 CL-101。", "本研究共纳入119例受试者。", "入组统计见附表.xlsx。"]),
         SHEET: workbook([["研究编号", "纳入人数（例）"], ["CL-101", 109]])},
    ), 1):
        view = api.commit(api.upload(items), *items)
        suggested, = view["reports"]
        assert suggested["path"] == logical_main
        assert [ref["path"] for ref in suggested["references"]] == [logical_sheet]
        assert "按 Excel 格式" in suggested["references"][0]["reason"]
        body = review(view, logical_main, logical_sheet, request=f"round-{n}")
        queued, = api.send(wire.SUBMIT, body, status=201)["tasks"]
        tasks.append(api.start(queued))
    api.restart()
    assert len(contents(api.results)) == 4
    for n, task in enumerate(tasks):
        prefix = "项目资料/" + ("修订版 2/" if n else "")
        main, sheet = prefix + REPORT, prefix + SHEET
        result = api.result(task)
        hit, = [f for f in result["findings"] if f["ruleId"] == "MODEL-MATERIAL"]
        assert hit["source"]["reportPath"] == main and str(118 + n) in hit["source"]["excerpt"]
        ref, = hit["related"]
        assert ref["materialPath"] == sheet and str(108 + n) in ref["excerpt"]
        route = (f"/api/reviews/{task['taskId']}/evidence?projectId=alpha&resultId={task['resultId']}"
                 f"&documentVersion={task['documentVersion']}&findingId={hit['id']}")
        proof, = api.send(route)["related"]
        position = sheet + " · 入组统计!B2"
        assert proof["found"] and proof["displayText"] == position
        assert proof["detail"]["materialPath"] == sheet and str(108 + n) in proof["excerpt"]
        for file in verify_saved(api, task):
            rows = verify_export(file, result)
            assert main in rows and position in rows and str(108 + n) in rows
            if n:
                assert logical_sheet not in rows and "纳入人数（例）=108" not in rows


@pytest.mark.parametrize("bound", [False, True])
def test_legacy_confirm_and_start_preserves_selection_and_manual_export(api, docs, bound):
    if bound:
        api.bind()
    view = api.upload(docs)
    body = review(view, REPORT, SHEET)
    task, = api.send(wire.SUBMIT, body, status=201)["tasks"]
    assert not contents(api.results)
    assert contents(api.materials) == ({REPORT: docs[REPORT], SHEET: docs[SHEET]} if bound else {})
    assert Path(task["snapshotPath"]).read_bytes() == docs[REPORT]
    if bound:
        # 修改发生在确认之后。已排队的本轮使用确认时保存的快照。
        (api.materials / REPORT).write_bytes(word("新稿", ["本研究共纳入321例。"]))
    done = api.start(task)
    assert done["status"] == "completed" and "118" in str(done["findings"])
    verify_manual_export(api, done)
    if bound:
        verify_saved(api, done)
        assert contents(api.materials)[REPORT] != docs[REPORT]
    else:
        assert not contents(api.work) and not done.get("archive")
    assert not contents(api.other / "项目资料") and not contents(api.other / "审查结果")


def test_single_file_uppercase_suffix_and_partial_result(api, docs, monkeypatch):
    api.bind()
    source = api.root / "合成报告.DOCX"
    source.write_bytes(docs[REPORT])
    body = {"projectId": "alpha", "requestId": "single", "file": str(source), "modelConfigId": "server-env"}
    queued = api.send("/api/reviews", body, status=201)
    from chat_review_fixture import read_packet,reply
    def partial(self,config,payload):
        body=read_packet(payload)
        return reply(body,uncertain=[body["targets"][0]["id"]])
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",partial)
    finished = api.start(queued)
    assert finished["restrictedNote"]
    verify_saved(api, finished, "partial")
    assert contents(api.materials) == {source.name: docs[REPORT]} and source.read_bytes() == docs[REPORT]
    assert api.send("/api/reviews", body)["taskId"] == queued["taskId"]


def test_mac_decomposed_single_filename_matches_its_normalized_archive_entry(api, docs):
    api.bind()
    name = "Étude 报告.docx"
    headers = {**HEADERS, "X-Papercheck-Name": quote(normalize("NFD", name)),
               "X-Papercheck-Request": "upload", "X-Papercheck-Model": "server-env"}
    queued = api.send("/api/reviews/upload", docs[REPORT], status=201, headers=headers)
    verify_saved(api, api.start(queued))
    assert paths(api.current()) == {"项目资料/" + name}
    assert (api.materials / name).read_bytes() == docs[REPORT]


def test_retrying_failed_single_upload_keeps_the_original_directory(api, docs, monkeypatch):
    api.bind()
    headers = {**HEADERS, "X-Papercheck-Name": quote("报告.docx"),
               "X-Papercheck-Request": "upload", "X-Papercheck-Model": "server-env"}
    queued = api.send("/api/reviews/upload", docs[REPORT], status=201, headers=headers)

    def fail_save(*args, **kwargs):
        raise OSError(errno.ENOSPC, "合成写入失败")

    with monkeypatch.context() as patch:
        patch.setattr(ResultService, "finalize", fail_save)
        failed = api.start(queued)
    assert failed["status"] == "failed" and not contents(api.results)
    other = api.root / "另选目录"
    other.mkdir()
    api.bind(other)
    body = {"projectId": "alpha", "requestId": "retry", "taskId": failed["taskId"],
            "modelConfigId": "server-env"}
    retry = api.send("/api/reviews/retry", body, status=201)
    assert retry["archivePin"] == queued["archivePin"] and not contents(other / "项目资料")
    api.bind()
    verify_saved(api, api.start(retry))
    assert contents(api.materials) == {"报告.docx": docs[REPORT]} and not contents(other / "审查结果")


def fake_profile(api, monkeypatch):
    token = "session-" + "a" * 32
    calls = []
    profile = adapters._Profile("http://127.0.0.1:51999/v1", "stand-in", "", False, verified=True)
    monkeypatch.setitem(adapters._profiles, token, profile)

    def reply(gateway, config, payload):
        from records_3033 import complete
        assert config in (token, "server-env")
        api.check_public(payload)
        calls.append(payload)
        return complete(gateway, config, payload)

    monkeypatch.setattr(adapters.LocalModelGateway, "complete", reply)
    return token, calls


def test_recheck_from_snapshot_keeps_both_rounds_and_never_overwrites(api, docs, monkeypatch):
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    view = api.upload({REPORT: docs[REPORT]})
    task, = api.send(wire.SUBMIT, review(view, REPORT), status=201)["tasks"]
    first = api.start(task)
    pair = verify_saved(api, first)
    saved = contents(api.results)
    body = {k: first[k] for k in ("projectId", "taskId", "resultId", "documentVersion")}
    body.update(requestId="again", modelConfigId=model)
    fresh = api.send("/api/reviews/recheck", body, status=201)
    assert fresh["archive"]["results"]["status"] == "pending"
    second = api.start(fresh)
    assert calls and first["documentVersion"] != second["documentVersion"]
    assert set(pair).isdisjoint(verify_saved(api, second))
    assert len(contents(api.results)) == 4
    assert all((api.results / name).read_bytes() == data for name, data in saved.items())
    assert api.result(first)["archive"] == first["archive"]


def test_republishing_after_user_edits_preserves_edited_files(api, docs):
    api.bind()
    draft = api.upload({REPORT: docs[REPORT]})
    queued, = api.send(wire.SUBMIT, review(draft, REPORT), status=201)["tasks"]
    first = api.start(queued)
    pair = verify_saved(api, first)
    word_file = next(p for p in pair if p.suffix == ".docx")
    word_file.write_bytes(word("人工复核记录", ["保留我的批注。"]))
    edited = {p: p.read_bytes() for p in pair}
    body = {"projectId": "alpha", "resultId": first["resultId"]}
    api.send(f"/api/reviews/{first['taskId']}/archive", body)
    refreshed, = api.store.load_tasks("alpha")
    assert set(pair).isdisjoint(verify_saved(api, refreshed))
    assert {p: p.read_bytes() for p in pair} == edited
    assert refreshed["resultId"] == first["resultId"]


def test_late_retry_after_rebinding_keeps_the_existing_success_receipt(api, docs):
    api.bind()
    view = api.upload({REPORT: docs[REPORT]})
    queued, = api.send(wire.SUBMIT, review(view, REPORT), status=201)["tasks"]
    done = api.start(queued)
    saved = contents(api.results)
    assert len(saved) == 2
    new = api.root / "新项目位置"
    new.mkdir()
    api.bind(new)
    assert api.result(done)["archive"]["available"] is False
    assert api.send(BASE + "/history")["history"][0]["archive"]["available"] is False
    api.reject(f"/api/reviews/{done['taskId']}/archive",
               {"projectId": "alpha", "resultId": done["resultId"]}, codes=(409,))
    api.bind()
    api.restart()
    assert api.result(done)["archive"] == done["archive"]
    assert contents(api.results) == saved and not contents(new / "审查结果")


def test_switch_during_export_and_parallel_retries_publish_one_pair(api, docs, monkeypatch):
    api.bind()
    draft = api.upload({REPORT: docs[REPORT]})
    queued, = api.send(wire.SUBMIT, review(draft, REPORT), status=201)["tasks"]
    writing, resume = Event(), Event()
    build = exporter._build_docx

    def pause(data):
        writing.set()
        assert resume.wait(10)
        return build(data)

    other = api.root / "编写清单时另选"
    other.mkdir()
    with ThreadPoolExecutor(max_workers=2) as pool:
        with monkeypatch.context() as patch:
            patch.setattr(exporter, "_build_docx", pause)
            future = pool.submit(api.start, queued)
            try:
                assert writing.wait(10)
                api.bind(other)
            finally:
                resume.set()
            done = future.result(timeout=10)
        assert done["status"] == "completed" and done["archive"]["results"]["status"] == "failed"
        assert not contents(api.results) and not contents(other / "审查结果")
        api.bind()
        route = f"/api/reviews/{done['taskId']}/archive"
        body = {"projectId": "alpha", "resultId": done["resultId"]}
        a, b = list(pool.map(lambda _: api.send(route, body), range(2)))
    assert a == b and len(contents(api.results)) == 2
    stored, = api.store.load_tasks("alpha")
    assert stored["archive"] == a["archive"]
    verify_saved(api, stored)


@pytest.mark.parametrize("fault", ["replaced", "moved", "switched", "read-only", "link"])
def test_archive_failure_keeps_results_and_retries_only_in_original_workspace(api, docs, monkeypatch, fault):
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    view = api.upload({REPORT: docs[REPORT]})
    task, = api.send(wire.SUBMIT, review(view, REPORT, model=model), status=201)["tasks"]
    another = api.root / "临时目录"
    another.mkdir()
    moved = api.root / "原目录"
    if fault in ("moved", "replaced"):
        api.work.rename(moved)
        if fault == "replaced":
            api.work.mkdir()
    elif fault == "switched":
        api.bind(another)
    elif fault == "link":
        api.results.rename(moved)
        api.results.symlink_to(another, target_is_directory=True)
    else:
        if os.geteuid() == 0:
            pytest.skip("root 可以绕过普通目录写权限")
        api.results.chmod(0o500)
    try:
        finished = api.start(task)
        assert finished["status"] == "completed" and calls
        count = len(calls)
        result = api.result(finished)
        assert result["archive"] == result["header"]["archive"] == finished["archive"]
        receipt = result["archive"]["results"]
        assert receipt["status"] == "failed" and receipt["message"] and receipt["paths"] == []
        api.check_public(receipt)
        verify_manual_export(api, finished)
        api.restart()
        route = f"/api/reviews/{task['taskId']}/archive"
        data = {"projectId": "alpha", "resultId": finished["resultId"]}
        api.reject(route, data, headers={"Cookie": ""}, codes=(403,))
        api.reject(route, dict(data, projectId="beta"), codes=(400, 404, 409))
        api.reject(route, dict(data, resultId="wrong"), codes=(400, 404, 409))
        api.reject(route, dict(data, savePath=str(another)))
        status, _ = api.send(route, data, status=None)
        assert status in (200, 400, 403, 409)
        assert api.result(finished)["archive"]["results"]["status"] == "failed"
        assert not contents(api.results) and not contents(another / "审查结果")
        assert not contents(api.other / "审查结果") and not contents(moved / "审查结果")
        if fault in ("replaced", "moved"):
            assert not contents(api.work) and not contents(another)
        elif fault == "link":
            assert not contents(another)
    finally:
        if fault == "read-only":
            api.results.chmod(0o700)
        elif fault == "link":
            api.results.unlink()
            moved.rename(api.results)
        elif fault in ("moved", "replaced"):
            if api.work.exists():
                api.work.rename(api.root / "替代目录")
            moved.rename(api.work)
        else:
            api.bind()
    api.send(route, data)
    recovered, = api.store.load_tasks("alpha")
    verify_saved(api, recovered)
    for key in ("taskId", "documentVersion", "resultId", "findings", "finalizedAt", "coverage"):
        assert recovered[key] == finished[key]
    before = contents(api.results)
    api.send(route, data)
    assert contents(api.results) == before and len(calls) == count
    assert len(api.store.load_doc_history("alpha")) == 1


def test_commit_rolls_back_on_disk_full_and_retry_has_no_duplicates(api, docs, monkeypatch):
    api.bind()
    api.commit(api.upload({SHARED: docs[SHARED]}), SHARED)
    before = contents(api.work)
    draft = api.upload({REPORT: docs[REPORT], SHEET: docs[SHEET]})
    replace = os.replace

    def fail_index(src, dst, *args, **kwargs):
        if Path(dst).name == "index.json":
            raise OSError(errno.ENOSPC, str(api.work))
        return replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_index)
        api.reject(COMMIT, selection(draft, REPORT, SHEET), codes=(507,))
    assert contents(api.work) == before
    again = api.commit(draft, REPORT, SHEET)
    assert len(paths(again)) == 3 and len(contents(api.materials)) == 3
    assert not api.store.load_tasks("alpha")


@pytest.mark.parametrize("limit", ["MAX_FILES", "MAX_TOTAL_BYTES"])
def test_cumulative_limit_only_counts_active_files_and_rejects_whole_batch(api, monkeypatch, limit):
    api.bind()
    # 仅缩小测试阈值。每批单独都在限额内，合并后才会越界。
    old, new, supplement, extra = [portable([s]) for s in ("A", "B", "C", "D")]
    cap = 2 if limit == "MAX_FILES" else 2 * max(map(len, (old, new, supplement, extra)))
    monkeypatch.setattr(materials, limit, cap)
    main, ref, last = "报告.pdf", "附表.pdf", "附录.pdf"
    for data in (old, new, new):
        latest = api.commit(api.upload({main: data}), main)
    assert latest["materialCount"] == 1 and len(contents(api.materials)) == 2
    before = contents(api.work)
    both = api.upload({ref: supplement, last: extra})
    api.reject(COMMIT, selection(both, ref, last), codes=(413,))
    assert contents(api.work) == before and paths(api.current()) == paths(latest)
    full = api.commit(both, ref)
    assert len(paths(full)) == 2 and not full["skipped"]
    before = contents(api.work)
    over = api.upload({last: extra})
    api.reject(COMMIT, selection(over, last), codes=(413,))
    assert contents(api.work) == before
    assert paths(api.current()) == paths(full) and api.send(BASE)["materialCount"] == 2


def test_office_expansion_limit_also_applies_across_separate_submissions(api, docs, monkeypatch):
    api.bind()
    sizes = []
    for name in (REPORT, SHARED):
        with ZipFile(BytesIO(docs[name])) as package:
            sizes.append(sum(entry.file_size for entry in package.infolist()))
    cap = max(sizes) + 64
    assert len(docs[REPORT]) + len(docs[SHARED]) < cap < sum(sizes)
    monkeypatch.setattr(materials, "MAX_TOTAL_BYTES", cap)
    first = api.commit(api.upload({REPORT: docs[REPORT]}), REPORT)
    before = contents(api.work)
    draft = api.upload({SHARED: docs[SHARED]})
    api.reject(COMMIT, selection(draft, SHARED), codes=(413,))
    assert contents(api.work) == before and paths(api.current()) == paths(first)


def test_parallel_uploads_do_not_duplicate_or_lose_pending_materials(api, docs):
    api.bind()
    drafts = [api.upload({name: docs[name]}) for name in (REPORT, SHEET)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        committed = list(pool.map(lambda v: api.commit(v, *paths(v)), drafts))
    assert len({r["revision"] for r in committed}) == 2
    assert contents(api.materials) == {name: docs[name] for name in (REPORT, SHEET)}
    assert paths(api.current()) == {"项目资料/" + path for path in (REPORT, SHEET)}
