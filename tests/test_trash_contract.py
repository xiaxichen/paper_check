"""最近审查、已提交材料和项目回收站。内存 HTTP，临时项目，合成材料。"""
from concurrent.futures import ThreadPoolExecutor
import errno
import os
from pathlib import Path
import sys
from threading import Barrier, Event
from urllib.parse import quote, urlencode

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_archive_integration import (
    BASE, COMMIT, CURRENT, REPORT, SHARED, SHEET, Orchestrator, ResultService, api, contents, docs, paths,
    review, selection, wire, word,
)
import test_comparison_contract as groups
from test_comparison_recovery import wait_until
from server import comparisons, material_read
from server.comparisons import Comparisons
from server.docxparse import DocxParseEngine

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Mac 工作目录与归档")
TRASH = "/api/trash"
MOVE, RESTORE, PURGE = (TRASH + "/" + action for action in ("move", "restore", "purge"))
ACTIVITY = "/api/reviews/activity"
PROJECTS = "/api/projects"
REJECTED = (400, 403, 404, 409)
MAIN, TABLE = ("项目资料/" + path for path in (REPORT, SHEET))


def projects(api):
    return {row["projectId"]: row for row in api.send(PROJECTS)["projects"]}


def history(api, project="alpha"):
    return api.send(f"{PROJECTS}/{project}/history")["history"]


def listed(api, project="alpha"):
    result = api.send(TRASH + (f"?projectId={project}" if project else ""))
    api.check_public(result)
    assert result["projectId"] == project
    entries = result["items"]
    assert len({e["id"] for e in entries}) == len(entries)
    for item in entries:
        assert item["kind"] in ("review", "material", "project")
        assert item["kind"] == "project" or item["projectId"] == project
        assert all(item[k] for k in ("id", "name", "projectId", "deletedAt"))
        assert isinstance(item["description"], str) and type(item["restorable"]) is bool
        assert not {"snapshotPath", "sourcePath", "modelConfigId", "findings", "archivePin"} & item.keys()
    return entries


def reviews(*tasks, project="alpha"):
    return {"projectId": project, "kind": "review", "reviews": [
        {k: task[k] for k in ("taskId", "documentVersion")} for task in tasks]}


def materials(view, *chosen):
    return {"projectId": "alpha", "kind": "material", "paths": list(chosen),
            "previewId": view["previewId"], "fingerprint": view["fingerprint"]}


def project_body(api, project="alpha"):
    return {"projectId": project, "kind": "project", "createdAt": projects(api)[project]["createdAt"]}


def move(api, body):
    result = api.send(MOVE, body)
    api.check_public(result)
    count = len(body.get("reviews", body.get("paths", [body])))
    assert result["changed"] == count == len(result["items"])
    assert len({item["id"] for item in result["items"]}) == count
    for item in result["items"]:
        assert (item["kind"], item["projectId"]) == (body["kind"], body["projectId"])
    return result["items"]


def chosen(*entries, project="alpha"):
    return {"projectId": project, "ids": [entry["id"] for entry in entries]}


def apply(api, route, *entries, project="alpha"):
    body = chosen(*entries, project=project)
    if route == PURGE:
        body["confirm"] = True
    result = api.send(route, body)
    api.check_public(result)
    assert result["changed"] == len(entries) == len(result["items"])
    assert {row["id"] for row in result["items"]} == set(body["ids"])


def start(api, source, request, project="alpha"):
    body = {"projectId": project, "file": str(source), "modelConfigId": "server-env",
            "requestId": request}
    queued = api.send("/api/reviews", body, status=201)
    done = api.send("/api/reviews/start", {"projectId": project, "taskId": queued["taskId"]})
    assert done["status"] == "completed"
    return done


def assert_hidden(api, task, event):
    """检查收藏过的链接、已经发出的通知、导出和启动命令。"""
    prefix = f"/api/reviews/{task['taskId']}"
    ids = {k: task[k] for k in ("taskId", "projectId", "resultId", "documentVersion")}
    owner = {"projectId": "alpha", "taskId": task["taskId"]}
    result = {"projectId": "alpha", "resultId": task["resultId"]}
    export = {**result, "format": "docx", "tier": "strict"}
    target = api.root / "旧页面请求.docx"
    for route, body in (
        (prefix + "/progress?projectId=alpha", None),
        (prefix + f"/results/{task['resultId']}?projectId=alpha&tier=strict", None),
        (prefix + "/archive", result), (prefix + "/download", export),
        (prefix + "/export", dict(export, savePath=str(target))),
        ("/api/office/preview", ids), ("/api/reviews/start", owner),
        ("/api/reviews/resume", owner), ("/api/reviews/interrupt", owner),
        (ACTIVITY + "?eventId=" + event, None), (ACTIVITY + "/read", {"eventId": event}),
        (ACTIVITY + "/claim", {"eventId": event, "channel": "app"}),
    ):
        api.reject(route, body, codes=REJECTED)
    for route in (ACTIVITY, ACTIVITY + "?native=1"):
        state = api.send(route)
        assert all(row["taskId"] != task["taskId"] for row in state["unread"] + state["active"])
    assert not target.exists()


def test_one_review_hides_results_proof_and_notifications_then_restores_exact_round(api, docs):
    api.bind()
    view = api.commit(api.upload(docs), REPORT, SHEET)
    body = review(view, MAIN, TABLE)
    task, = api.send(wire.SUBMIT, body, status=201)["tasks"]
    done = api.start(task)
    original, saved = history(api), api.result(done)
    event, = api.send(ACTIVITY)["unread"]
    assert event["taskId"] == task["taskId"]
    finding = next(f for f in saved["findings"] if f["ruleId"] == "MODEL-MATERIAL")
    proof = f"/api/reviews/{done['taskId']}/evidence?" + urlencode({
        "projectId": "alpha", "resultId": done["resultId"], "documentVersion": done["documentVersion"],
        "findingId": finding["id"]})
    evidence = api.send(proof)
    assert evidence["related"][0]["found"]
    external = contents(api.materials), contents(api.results)
    assert len(external[0]) == len(external[1]) == 2

    entry, = move(api, reviews(done))
    for _ in range(2):
        assert listed(api) == [entry] and entry["restorable"]
        assert history(api) == api.send(BASE + "/tasks")["tasks"] == []
        assert_hidden(api, done, event["eventId"])
        api.reject(proof, None, codes=REJECTED)
        api.reject(wire.SUBMIT, body, codes=REJECTED)
        assert paths(api.current()) == {MAIN, TABLE}
        assert (contents(api.materials), contents(api.results)) == external
        api.restart()
    apply(api, RESTORE, entry)
    api.restart()
    assert not listed(api) and history(api) == original
    assert api.result(done) == saved and api.send(proof) == evidence
    assert api.send(wire.SUBMIT, body)["tasks"][0]["taskId"] == done["taskId"]
    assert not api.send(ACTIVITY)["unread"] and not api.send(ACTIVITY + "?native=1")["unread"]
    api.reject(ACTIVITY + "?eventId=" + event["eventId"], None, codes=REJECTED)
    assert (contents(api.materials), contents(api.results)) == external


def test_batch_restore_keeps_same_name_rounds_in_order_and_purge_is_final(api, docs):
    source = api.root / "同名报告.docx"
    source.write_bytes(docs[REPORT])
    first, middle, last = [start(api, source, f"round-{n}") for n in range(3)]
    original = history(api)
    comparison = {"projectId": "alpha", "kind": "report",
                  "beforeId": first["taskId"], "afterId": middle["taskId"]}
    diff = api.send("/api/round-diff", comparison)
    # 三轮同名、同内容，选中头尾。逐项恢复时仍保持原始提交顺序。
    entries = move(api, reviews(last, first))
    assert history(api) == original[1:2]
    api.reject("/api/round-diff", comparison, codes=REJECTED)
    assert api.result(middle)["resultId"] == middle["resultId"]
    apply(api, RESTORE, entries[1])
    later = start(api, source, "round-4")
    apply(api, RESTORE, entries[0])
    assert history(api)[:-1] == original and history(api)[-1]["taskId"] == later["taskId"]
    assert api.send("/api/round-diff", comparison) == diff
    removed = move(api, reviews(middle, last))
    for stale in entries:
        api.reject(PURGE, dict(chosen(stale), confirm=True), codes=REJECTED)
    for confirm in (None, False, 1, "true"):
        key = chosen(*removed)
        if confirm is not None:
            key["confirm"] = confirm
        api.reject(PURGE, key, codes=REJECTED)
    assert {r["id"] for r in listed(api)} == {r["id"] for r in removed}
    apply(api, PURGE, *removed)
    api.restart()
    assert listed(api) == []
    api.reject(RESTORE, chosen(*removed), codes=REJECTED)
    for task in (middle, last):
        assert not Path(task["snapshotPath"]).exists()
        assert not (api.store.results_dir("alpha") / (task["resultId"] + ".json")).exists()
        api.reject(f"/api/reviews/{task['taskId']}/progress?projectId=alpha", None, codes=REJECTED)
    assert [t["taskId"] for t in history(api)] == [first["taskId"], later["taskId"]]
    assert source.read_bytes() == docs[REPORT]


@pytest.mark.parametrize("upload", [False, True], ids=["create", "upload"])
def test_queued_review_cannot_be_replayed_or_started_while_removed(api, docs, upload):
    api.bind()
    source = api.root / "迟到请求.docx"
    source.write_bytes(docs[REPORT])
    request = "queued-replay"
    if upload:
        route, data = "/api/reviews/upload", docs[REPORT]
        headers = {"X-Papercheck-Project": "alpha", "X-Papercheck-Request": request,
                   "X-Papercheck-Name": quote(source.name), "X-Papercheck-Model": "server-env"}
    else:
        route, headers = "/api/reviews", {}
        data = {"projectId": "alpha", "requestId": request, "modelConfigId": "server-env",
                "file": str(source)}
    draft = api.send(route, data, headers=headers, status=201)
    owner = {"projectId": "alpha", "taskId": draft["taskId"]}
    assert draft["status"] == "queued"
    saved = contents(api.store.snapshots_dir("alpha"))
    item, = move(api, reviews(draft))
    material, = move(api, materials(api.current(), "项目资料/" + source.name))
    api.restart()
    assert not history(api) and not paths(api.current())
    api.reject("/api/reviews/start", owner, codes=REJECTED)
    api.reject(route, data, headers=headers, codes=REJECTED)
    assert contents(api.store.snapshots_dir("alpha")) == saved
    assert not paths(api.current()) and len(listed(api)) == 2
    apply(api, RESTORE, item)
    api.restart()
    restored, = history(api)
    assert restored["status"] == "queued" and restored["taskId"] == draft["taskId"]
    assert api.send(route, data, headers=headers)["taskId"] == draft["taskId"]
    assert not api.send(ACTIVITY)["active"] and not paths(api.current())
    assert api.start(draft)["status"] == "completed" and listed(api) == [material]
    assert source.read_bytes() == docs[REPORT]


def test_restored_paused_failed_and_partial_tasks_keep_their_original_actions(api, docs, monkeypatch):
    source = api.root / "不同进度.docx"
    source.write_bytes(docs[REPORT])
    submit = {"projectId": "alpha", "file": str(source), "modelConfigId": "server-env"}
    paused, failed, partial = [api.send("/api/reviews", dict(submit, requestId=key), status=201)
                               for key in ("pause", "fail", "part")]
    from chat_review_fixture import read_packet,reply
    from server import adapters
    check = Orchestrator._execute_model

    def simulate(runner, task, pipe):
        if task["taskId"] == paused["taskId"]:
            runner.request_interrupt("alpha", task["taskId"])
        return check(runner, task, pipe)

    def partial_answer(self, config, payload):
        body=read_packet(payload)
        return reply(body,uncertain=[body["targets"][0]["id"]])

    def fail(*args, **kwargs):
        raise OSError(errno.ENOSPC, "模拟清单落盘失败")

    with monkeypatch.context() as patch:
        patch.setattr(Orchestrator, "_execute_model", simulate)
        assert api.start(paused)["status"] == "interrupted"
        patch.setattr(adapters.LocalModelGateway,"complete",partial_answer)
        limited = api.start(partial)
        assert limited["status"] == "partial"
        patch.setattr(ResultService, "finalize", fail)
        assert api.start(failed)["status"] == "failed"
    original = history(api)
    removed = move(api, reviews(paused, failed, partial))
    resume = {"projectId": "alpha", "taskId": paused["taskId"]}
    retry = dict(resume, taskId=failed["taskId"], requestId="again", modelConfigId="server-env")
    api.restart()
    assert history(api) == [] and not api.send(ACTIVITY)["unread"]
    api.reject("/api/reviews/resume", resume, codes=REJECTED)
    api.reject("/api/reviews/retry", retry, codes=REJECTED)
    apply(api, RESTORE, *removed)
    assert history(api) == original and api.result(limited)["status"] == "partial"
    assert api.send("/api/reviews/resume", resume)["status"] == "completed"
    retried = api.send("/api/reviews/retry", retry, status=201)
    assert retried["taskId"] != failed["taskId"] and api.start(retried)["status"] == "completed"
    assert len(history(api)) == 4 and source.read_bytes() == docs[REPORT]


def test_material_latest_revision_and_support_restore_without_touching_originals(api, docs):
    source = api.work / SHARED
    source.parent.mkdir()
    source.write_bytes(docs[SHARED])
    api.bind()
    api.commit(api.send(wire.WORKSPACE, {}), SHARED, roles={SHARED: "support"})
    api.commit(api.upload(docs), REPORT, SHEET)
    edited = word("临床试验报告", ["合成修订稿，入组 212 例。"])
    current = api.commit(api.upload({REPORT: edited}), REPORT, roles={REPORT: "report"})
    latest = next(f["archivedPath"] for f in current["files"] if f["path"] == MAIN)
    assert latest != MAIN and (api.work / latest).read_bytes() == edited
    original = contents(api.materials)
    assert len(original) == 3 and original[REPORT] == docs[REPORT]
    assert paths(current) == {MAIN, TABLE, SHARED}

    # 删除逻辑主稿应同时隐藏历史版本，避免旧版重新成为当前版。
    one, = move(api, materials(current, MAIN))
    assert api.send(BASE)["materialCount"] == 2
    api.reject(wire.SUBMIT, review(current, MAIN, TABLE), codes=REJECTED)
    api.reject(MOVE, materials(current, SHARED), codes=REJECTED)
    reduced = api.current()
    assert paths(reduced) == {SHARED, TABLE} and reduced["revision"] > current["revision"]
    rest = move(api, materials(reduced, TABLE, SHARED))
    api.restart()
    assert paths(api.current()) == set() and projects(api)["alpha"]["materialCount"] == 0
    assert len(listed(api)) == 3 and listed(api, "beta") == []
    assert contents(api.materials) == original and source.read_bytes() == docs[SHARED]
    apply(api, RESTORE, *rest)
    assert paths(api.current()) == {SHARED, TABLE}
    apply(api, RESTORE, one)
    restored = api.current()
    assert restored["files"] == current["files"] and restored["reports"] == current["reports"]
    assert restored["revision"] > reduced["revision"]
    assert listed(api) == []

    removed = move(api, materials(restored, MAIN, SHARED))
    apply(api, PURGE, *removed)
    api.restart()
    assert paths(api.current()) == {TABLE} and api.send(BASE)["materialCount"] == 1
    assert listed(api) == [] and not history(api)
    api.reject(RESTORE, chosen(*removed), codes=REJECTED)
    assert contents(api.materials) == original and source.read_bytes() == docs[SHARED]


def test_material_removal_checks_the_actual_catalog_and_keeps_review_snapshot(api, docs):
    api.bind()
    view = api.commit(api.upload(docs), REPORT, SHEET)
    job, = api.send(wire.SUBMIT, review(view, MAIN, TABLE), status=201)["tasks"]
    done = api.start(job)
    result = api.result(done)
    before = contents(api.materials), contents(api.results)
    draft = api.upload({REPORT: docs[REPORT]})
    current = api.current()
    body = materials(current, TABLE)
    for invalid in (
        materials(draft, REPORT), dict(body, fingerprint="wrong"), dict(body, projectId="beta"),
        dict(body, paths=[]), dict(body, paths=[TABLE, TABLE]), dict(body, paths=[MAIN, "../其他.docx"]),
        dict(body, paths=[TABLE, "项目资料/错误.xlsx"]), dict(body, directory=str(api.other)),
    ):
        api.reject(MOVE, invalid, codes=REJECTED)
    assert paths(api.current()) == {MAIN, TABLE} and listed(api) == []
    removed = move(api, materials(api.current(), MAIN, TABLE))
    apply(api, PURGE, *removed)
    api.restart()
    assert not paths(api.current()) and api.result(done) == result
    archive_ids = {k: done[k] for k in ("projectId", "taskId", "documentVersion", "resultId")}
    assert api.send("/api/office/preview", dict(archive_ids, fileIndex=1))["fileType"] == "xlsx"
    assert (contents(api.materials), contents(api.results)) == before


def test_project_round_trip_includes_nested_trash_and_preserves_external_files(api, docs):
    api.bind()
    source = api.root / "报告.docx"
    source.write_bytes(docs[REPORT])
    private = api.root / "仅甲项目可见的旧记录.docx"
    private.write_bytes(docs[SHARED])
    previous = start(api, private, "private")
    hidden, = move(api, reviews(previous))
    done = start(api, source, "shared-id")
    beta = start(api, source, "shared-id", "beta")
    event = next(x["eventId"] for x in api.send(ACTIVITY)["unread"] if x["projectId"] == "alpha")
    result, original = api.result(done), history(api)
    saved_beta = history(api, "beta"), contents(api.other)
    pending = api.upload({SHEET: docs[SHEET]})
    api.commit(pending, SHEET)
    nested, = move(api, materials(api.current(), TABLE))
    archived = contents(api.materials), contents(api.results)
    project = project_body(api)
    api.reject(MOVE, dict(project, createdAt="2000-01-01T00:00:00Z"), codes=REJECTED)
    item, = move(api, project)
    assert projects(api).keys() == {"beta"}
    assert listed(api, "beta") == [item]
    assert private.name not in str(item) and private.name not in str(api.send(ACTIVITY))
    api.reject(TRASH + "?projectId=alpha", None, codes=REJECTED)
    for entry in (nested, hidden):
        api.reject(PURGE, dict(chosen(item, entry, project="beta"), confirm=True), codes=REJECTED)
    assert listed(api, "beta") == [item]
    api.reject(PROJECTS, {"projectId": "alpha"}, codes=REJECTED)
    # 默认 Mac 卷上的 ALPHA 与 alpha 指向同一目录。避免覆盖回收站中项目的元数据。
    if (api.store.root / "projects" / "ALPHA").exists():
        api.reject(PROJECTS, {"projectId": "ALPHA"}, codes=REJECTED)
    for _ in range(2):
        for route, body in ((BASE, None), (BASE + "/history", None), (BASE + "/tasks", None),
                            (CURRENT, {}), (wire.WORKSPACE, {}), (COMMIT, selection(pending, SHEET))):
            api.reject(route, body, codes=REJECTED)
        assert_hidden(api, done, event)
        assert (history(api, "beta"), contents(api.other)) == saved_beta
        assert beta["taskId"] in {r["taskId"] for r in api.send(ACTIVITY)["unread"]}
        api.restart()
    apply(api, RESTORE, item, project="beta")
    api.restart()
    assert list(projects(api)) == ["alpha", "beta"]
    assert api.send(BASE)["directory"] == str(api.work)
    assert history(api) == original and api.result(done) == result
    assert {e["id"] for e in listed(api)} == {nested["id"], hidden["id"]}
    assert TABLE not in paths(api.current())
    assert listed(api, "beta") == []

    item, = move(api, project_body(api))
    apply(api, PURGE, item, project="beta")
    api.restart()
    assert projects(api).keys() == {"beta"} and not listed(api, "beta")
    api.reject(RESTORE, chosen(item, project="beta"), codes=REJECTED)
    api.reject(RESTORE, chosen(nested, project="beta"), codes=REJECTED)
    api.reject(RESTORE, chosen(hidden, project="beta"), codes=REJECTED)
    assert_hidden(api, done, event)
    assert not Path(done["snapshotPath"]).exists()
    assert source.read_bytes() == docs[REPORT]
    assert (contents(api.materials), contents(api.results)) == archived
    assert (history(api, "beta"), contents(api.other)) == saved_beta


def test_project_recovery_when_no_active_project_remains(api):
    first, = move(api, project_body(api))
    second, = move(api, project_body(api, "beta"))
    api.restart()
    assert projects(api) == {}
    assert api.send(PROJECTS)["trashedProjectCount"] == 2
    assert {item["id"] for item in listed(api, "")} == {first["id"], second["id"]}
    apply(api, RESTORE, first, project="")
    assert projects(api).keys() == {"alpha"}
    apply(api, RESTORE, second)
    assert list(projects(api)) == ["alpha", "beta"]
    assert listed(api) == []


def test_purge_all_uses_only_the_confirmed_selection_across_kinds(api, docs, monkeypatch):
    api.bind()
    source = api.root / "待清理.docx"
    source.write_bytes(docs[REPORT])
    task = start(api, source, "remove")
    foreign = start(api, source, "foreign", "beta")
    move(api, reviews(task))
    logical = "项目资料/" + source.name
    material, = move(api, materials(api.current(), logical))
    move(api, project_body(api, "beta"))
    shown = listed(api)
    assert sorted(row["kind"] for row in shown) == ["material", "project", "review"]

    # 确认框显示期间，有一项已从别处恢复。整批旧请求应拒绝处理。
    apply(api, RESTORE, material)
    api.reject(PURGE, dict(chosen(*shown), confirm=True), codes=REJECTED)
    assert {row["kind"] for row in listed(api)} == {"review", "project"}
    assert paths(api.current()) == {logical}
    move(api, materials(api.current(), logical))
    confirmed = listed(api)
    newer = api.root / "确认后新删除.docx"
    newer.write_bytes(docs[SHARED])
    keep = start(api, newer, "later")
    retained, = move(api, reviews(keep))
    external = contents(api.materials), contents(api.results), contents(api.other)
    # 清空的最后一步是工作目录索引。写入失败时，已暂存的任务和整个项目都应回到原位。
    reject_index_write(api, monkeypatch, "index.json", PURGE, dict(chosen(*confirmed), confirm=True))
    api.restart()
    assert {item["id"] for item in listed(api)} == {item["id"] for item in [*confirmed, retained]}
    assert Path(task["snapshotPath"]).read_bytes() == Path(foreign["snapshotPath"]).read_bytes()
    assert (contents(api.materials), contents(api.results), contents(api.other)) == external
    apply(api, PURGE, *confirmed)
    api.restart()
    assert listed(api) == [retained] and projects(api).keys() == {"alpha"}
    assert api.send(PROJECTS)["trashedProjectCount"] == 0
    assert not history(api) and paths(api.current()) == {"项目资料/" + newer.name}
    assert not Path(task["snapshotPath"]).exists() and not Path(foreign["snapshotPath"]).exists()
    assert (contents(api.materials), contents(api.results), contents(api.other)) == external
    apply(api, RESTORE, retained)
    assert api.result(keep)["resultId"] == keep["resultId"]


def test_purged_project_identifier_cannot_replay_an_older_deletion(api, docs):
    old = project_body(api)
    draft = api.upload({REPORT: docs[REPORT]})
    removed, = move(api, old)
    apply(api, PURGE, removed, project="beta")
    # 旧预览仍在客户端手中。允许同名项目重新开始，拒绝沿用旧项目标识。
    for pid in ("alpha", "ALPHA"):
        api.reject(PROJECTS, {"projectId": pid}, codes=(409,))
    created = api.send(PROJECTS, {"name": "alpha"}, status=201)
    new = created["projectId"]
    assert new != old["projectId"] and created["name"] == "alpha"
    assert project_body(api, new)["createdAt"] == api.send(PROJECTS + "/" + new)["createdAt"]
    api.reject(MOVE, old, codes=REJECTED)
    api.reject(wire.SUBMIT, review(draft, REPORT), codes=REJECTED)
    api.reject(wire.SUBMIT, dict(review(draft, REPORT), projectId=new), codes=REJECTED)
    assert not history(api, new) and not listed(api, new)
    assert project_body(api, new)["createdAt"] == created["createdAt"]


def test_reusing_a_purged_project_folder_does_not_restore_its_old_trash(api, docs):
    api.bind()
    current = api.commit(api.upload(docs), REPORT, SHEET)
    old, = move(api, materials(current, MAIN))
    contents_before = contents(api.materials)
    entry, = move(api, project_body(api))
    apply(api, PURGE, entry, project="beta")
    api.restart()
    api.reject(PROJECTS, {"projectId": "alpha", "directory": str(api.work)}, codes=(409,))
    api.reject(PROJECTS, {"name": "alpha", "directory": str(api.work)}, codes=(409,))
    api.reject(RESTORE, chosen(old, project="beta"), codes=REJECTED)
    assert projects(api).keys() == {"beta"} and listed(api, "beta") == []
    assert len(api.store.retired_projects()) == 1
    assert all(value not in api.store.retired_file.read_text() for value in
               ("alpha", str(api.work), old["name"], old["id"], entry["id"]))
    assert contents(api.materials) == contents_before


@pytest.mark.parametrize("request_type", ["preview", "upload"])
@pytest.mark.parametrize("action", [RESTORE, PURGE], ids=["restore", "purge"])
def test_inflight_upload_must_not_cross_project_recreation(api, docs, monkeypatch, request_type, action):
    """清空或恢复项目后，删除前尚在接收的文件需要重新提交。"""
    prepared, resume = Event(), Event()
    if request_type == "preview":
        owner, method = material_read, "plan_materials"
        route, data = wire.PREVIEW, wire.payload({REPORT: docs[REPORT]})
        headers = {"X-Papercheck-Project": "alpha"}
    else:
        owner, method = DocxParseEngine, "validate_snapshot"
        route, data = "/api/reviews/upload", docs[REPORT]
        headers = {"X-Papercheck-Project": "alpha", "X-Papercheck-Request": "inflight",
                   "X-Papercheck-Name": quote("仅旧项目.docx"), "X-Papercheck-Model": "server-env"}
    original = getattr(owner, method)

    def suspend(*args, **kwargs):
        result = original(*args, **kwargs)
        prepared.set()
        if not resume.wait(10):
            pytest.fail("删除请求被文件解析阻塞")
        return result

    monkeypatch.setattr(owner, method, suspend)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(api.send, route, data, headers=headers, status=None)
        try:
            assert prepared.wait(10)
            entry, = move(api, project_body(api))
            apply(api, action, entry, project="beta")
            if action == PURGE:
                api.reject(PROJECTS, {"projectId": "alpha"}, codes=(409,))
        finally:
            resume.set()
        status, response = pending.result(timeout=10)
    if request_type == "preview" and status == 200:
        api.reject(wire.SUBMIT, review(response, REPORT), codes=REJECTED)
    else:
        assert status in REJECTED, (route, status)
    if action == RESTORE:
        assert not history(api) and not list(api.store.snapshots_dir("alpha").iterdir())
    else:
        assert projects(api).keys() == {"beta"}


@pytest.mark.parametrize("kind", ["review", "project"])
def test_purge_never_follows_a_link_to_another_projects_directory(api, docs, kind):
    source = api.root / "保留原稿.docx"
    source.write_bytes(docs[REPORT])
    task = start(api, source, "to-remove")
    start(api, source, "to-keep", "beta")
    preserved = contents(api.other), history(api, "beta")
    entry, = move(api, reviews(task) if kind == "review" else project_body(api))
    scope = "alpha" if kind == "review" else "beta"
    link = Path(task["snapshotPath"]).parent / "用户目录"
    link.symlink_to(api.other, target_is_directory=True)
    status, result = api.send(PURGE, dict(chosen(entry, project=scope), confirm=True), status=None)
    # 可以直接移除链接，也可在发现意外文件时保留原条目，请用户先处理。
    if status != 200:
        assert status in REJECTED and result["error"]["message"]
        assert [e["id"] for e in listed(api, scope)] == [entry["id"]]
        link.unlink()
        apply(api, PURGE, entry, project=scope)
    api.restart()
    assert not listed(api, scope) and not link.exists() and not Path(task["snapshotPath"]).exists()
    assert source.read_bytes() == docs[REPORT] and (contents(api.other), history(api, "beta")) == preserved


def test_missing_comparison_member_disables_joint_views_and_keeps_shared_snapshots(api, docs):
    api.bind()
    mains = groups.MAIN[:2]
    files = {mains[0]: groups.report(118, "ORCHID"), mains[1]: groups.report(108, "WILLOW"),
             SHARED: docs[SHARED]}
    body = groups.request(api.upload(files), mains, mains)
    for plan in body["plans"]:
        plan["references"] = [SHARED]
    batch = api.send(wire.SUBMIT, body, status=201)
    tasks, result = groups.finish(api, batch, archive="saved")
    wait_until(lambda: not Comparisons(api.store).busy())
    first, second = tasks
    original = history(api)
    archived = contents(api.materials), contents(api.results)
    assert len(archived[1]) == 6
    shared = api.store.snapshots_dir("alpha") / batch["groupId"]
    assert list(contents(shared).values()) == [docs[SHARED]]
    cid = result["comparisonId"]
    lookup = groups.route(cid)
    receipt = groups.identity(result)
    finding, = result["findings"]
    proof = groups.evidence(result, finding, 0)
    assert api.send(proof)["found"]
    ids = {k: second[k] for k in ("projectId", "taskId", "resultId", "documentVersion")}
    other = api.result(second)
    preview = api.send("/api/office/preview", dict(ids, fileIndex=1))

    removed, = move(api, reviews(first))
    api.restart()
    survivor, = history(api)
    assert survivor["taskId"] == second["taskId"]
    assert "comparisonId" not in survivor and survivor["comparisonUnavailable"] is True
    for route, request in (
        (lookup + "?projectId=alpha", None), (proof, None),
        (lookup + "/download", dict(receipt, format="docx")), (lookup + "/archive", receipt),
        (lookup + "/resume", {"projectId": "alpha"}), (wire.SUBMIT, body),
    ):
        api.reject(route, request, codes=REJECTED)
    visible = api.result(second)
    assert visible["findings"] == other["findings"]
    assert "comparisonId" not in visible and "comparisonId" not in visible["header"]
    assert api.send("/api/office/preview", dict(ids, fileIndex=1)) == preview
    apply(api, RESTORE, removed)
    assert history(api) == original and groups.group(api, cid) == result and api.send(proof)["found"]
    assert api.send(wire.SUBMIT, body)["groupId"] == batch["groupId"]

    # 第二稿也在回收站时，清空第一稿仍需保留第二稿恢复所需的共用附件。
    removed, = move(api, reviews(first))
    retained, = move(api, reviews(second))
    apply(api, PURGE, removed)
    api.restart()
    assert listed(api) == [retained]
    assert list(contents(shared).values()) == [docs[SHARED]]
    apply(api, RESTORE, retained)
    survivor, = history(api)
    assert survivor["comparisonUnavailable"] and "comparisonId" not in survivor
    assert api.send("/api/office/preview", dict(ids, fileIndex=1)) == preview
    api.reject(proof, None, codes=REJECTED)
    retained, = move(api, reviews(second))
    apply(api, PURGE, retained)
    assert not contents(shared) and not history(api)
    assert (contents(api.materials), contents(api.results)) == archived


def test_whole_comparison_is_busy_until_complete_and_purge_keeps_unselected_report(api, docs, monkeypatch):
    files = {name: groups.report(n, marker) for name, n, marker in zip(
        groups.MAIN, (118, 108, 105), groups.MARKS)}
    files[SHARED] = docs[SHARED]
    body = groups.request(api.upload(files), groups.MAIN, groups.MAIN[:2])
    for plan in body["plans"]:
        plan["references"] = [SHARED]
    batch = api.send(wire.SUBMIT, body, status=201)
    first, second, sibling = batch["tasks"]
    cid = first["comparisonId"]
    entered, resume = Event(), Event()
    run = comparisons._Group.run

    def hold(group, stop, *args):
        entered.set()
        if not resume.wait(10):
            pytest.fail("删除请求被互查锁阻塞")
        return run(group, stop, *args)

    monkeypatch.setattr(comparisons._Group, "run", hold)
    api.start(first)
    try:
        assert entered.wait(10)
        wait_until(lambda: len(api.send(ACTIVITY)["unread"]) == 3)
        assert groups.group(api, cid)["status"] == "running"
        api.reject(MOVE, reviews(first, second), codes=(409,))
        api.reject(MOVE, project_body(api), codes=(409,))
        assert not listed(api)
    finally:
        resume.set()
    wait_until(lambda: not Comparisons(api.store).busy())
    original = groups.group(api, cid)
    assert original["status"] == "completed"
    independent = next(t for t in history(api) if t["taskId"] == sibling["taskId"])
    shared = api.store.snapshots_dir("alpha") / batch["groupId"]
    comparison = api.store.results_dir("alpha") / cid
    assert contents(shared) and contents(comparison)
    removed = move(api, reviews(first, second))
    api.restart()
    assert history(api) == [independent]
    api.reject(groups.route(cid) + "?projectId=alpha", None, codes=REJECTED)
    apply(api, RESTORE, *removed)
    assert groups.group(api, cid) == original
    apply(api, PURGE, *move(api, reviews(first, second)))
    api.restart()
    assert history(api) == [independent] and not listed(api)
    assert not contents(comparison) and list(contents(shared).values()) == [docs[SHARED]]
    ids = {k: independent[k] for k in ("taskId", "documentVersion", "resultId")}
    assert api.send("/api/office/preview", dict(ids, projectId="alpha", fileIndex=1))["fileType"] == "docx"


def test_session_foreign_ownership_and_mixed_batches_fail_without_partial_mutation(api, docs):
    source = api.root / "两项目同名.docx"
    source.write_bytes(docs[REPORT])
    current = start(api, source, "one")
    foreign = start(api, source, "one", "beta")
    snapshot = history(api), history(api, "beta")
    body = reviews(current)
    for headers in ({"Cookie": ""}, {"Origin": "https://example.invalid"}):
        api.reject(TRASH + "?projectId=alpha", None, headers=headers, codes=(403,))
        api.reject(MOVE, body, headers=headers, codes=(403,))
    changed = dict(current, documentVersion=foreign["documentVersion"])
    for invalid in (
        reviews(current, foreign), reviews(changed), reviews(current, current), reviews(),
        reviews(current, project="beta"), dict(body, projectId="../alpha"), dict(body, kind="unknown"),
        dict(body, force=True), dict(body, reviews=[{"taskId": current["taskId"]}]),
    ):
        api.reject(MOVE, invalid, codes=REJECTED)
    assert (history(api), history(api, "beta")) == snapshot and listed(api) == []

    own, = move(api, body)
    other, = move(api, reviews(foreign, project="beta"))
    for route in (RESTORE, PURGE):
        extra = {"confirm": True} if route == PURGE else {}
        api.reject(route, dict(chosen(own), **extra), headers={"Cookie": ""}, codes=(403,))
        for invalid in (chosen(own, other), chosen(own, own), chosen(own, project="beta"), chosen(other),
                        chosen(own, project=""), chosen(), dict(chosen(own), ids=[own["id"], "../beta"])):
            api.reject(route, dict(invalid, **extra), codes=REJECTED)
        assert listed(api) == [own] and listed(api, "beta") == [other] and listed(api, "") == []
    apply(api, RESTORE, own)
    assert history(api) == snapshot[0] and history(api, "beta") == []
    apply(api, RESTORE, other, project="beta")
    assert history(api, "beta") == snapshot[1]


def test_running_review_and_announced_sibling_block_removal_until_finished(api, docs, monkeypatch):
    api.bind()
    view = api.upload({REPORT: docs[REPORT], SHARED: docs[SHARED]})
    body = review(view, REPORT)
    body["plans"].append({"main": SHARED, "references": []})
    batch = api.send(wire.SUBMIT, body, status=201)
    first, waiting = batch["tasks"]
    entered, resume = Event(), Event()
    run = Orchestrator._execute_model

    def hold(runner, task, unit):
        if task["taskId"] == first["taskId"]:
            entered.set()
            if not resume.wait(10):
                pytest.fail("删除请求等待运行中的审查锁，未及时返回冲突")
        return run(runner, task, unit)

    monkeypatch.setattr(Orchestrator, "_execute_model", hold)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(api.start, first)
        try:
            assert entered.wait(10)
            assert len(api.send(ACTIVITY)["active"]) == 2
            for request in (reviews(first), reviews(waiting), reviews(waiting, first), project_body(api)):
                api.reject(MOVE, request, codes=(409,))
            api.reject(MOVE, materials(api.current(), MAIN), codes=(409,))
            assert listed(api) == [] and len(history(api)) == 2
        finally:
            resume.set()
        assert running.result(timeout=10)["status"] == "completed"
    wait_until(lambda: len(api.send(ACTIVITY)["unread"]) == 2)
    assert all(t["status"] == "completed" for t in history(api))
    entries = move(api, reviews(first, waiting))
    assert not history(api) and not api.send(ACTIVITY)["unread"]
    apply(api, RESTORE, *entries)
    assert [row["taskId"] for row in history(api)] == [first["taskId"], waiting["taskId"]]


def test_duplicate_move_and_competing_restore_purge_have_one_winner(api, docs):
    source = api.root / "并发请求.docx"
    source.write_bytes(docs[REPORT])
    task = start(api, source, "concurrent")

    def race(left, right):
        gate = Barrier(2)

        def request(pair):
            gate.wait(timeout=10)
            code, response = api.send(*pair, status=None)
            assert code in (200, 400, 404, 409), (code, response)
            return code

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = list(pool.map(request, (left, right)))
        assert statuses.count(200) == 1
        return statuses.index(200)

    race((MOVE, reviews(task)), (MOVE, reviews(task)))
    item, = listed(api)
    winner = race((RESTORE, chosen(item)), (PURGE, dict(chosen(item), confirm=True)))
    api.restart()
    assert not listed(api)
    if winner == 0:
        assert [t["taskId"] for t in history(api)] == [task["taskId"]]
        assert api.result(task)["resultId"] == task["resultId"]
    else:
        assert history(api) == [] and not Path(task["snapshotPath"]).exists()
    assert source.read_bytes() == docs[REPORT]


def reject_index_write(api, monkeypatch, filename, route, body):
    replace = os.replace
    attempts = []

    def fail_index(src, dst, *args, **kwargs):
        if Path(dst).name == filename and not attempts:
            attempts.append(dst)
            raise OSError(errno.ENOSPC, "模拟空间不足")
        return replace(src, dst, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_index)
        api.reject(route, body, codes=(500, 507))
    assert attempts


@pytest.mark.parametrize(("kind", "index"), [("review", "tasks.json"), ("project", "projects.json")])
def test_failed_index_write_leaves_the_old_state_recoverable(api, docs, monkeypatch, kind, index):
    source = api.root / "保留进度.docx"
    source.write_bytes(docs[REPORT])
    task = start(api, source, "safe")
    original, result = history(api), api.result(task)
    body = reviews(task) if kind == "review" else project_body(api)
    scope = "alpha" if kind == "review" else "beta"
    reject_index_write(api, monkeypatch, index, MOVE, body)
    assert history(api) == original and not listed(api)
    item, = move(api, body)
    for route in (RESTORE, PURGE):
        change = chosen(item, project=scope)
        if route == PURGE:
            change["confirm"] = True
        reject_index_write(api, monkeypatch, index, route, change)
        api.restart()
        assert listed(api, scope) == [item]
    apply(api, RESTORE, item, project=scope)
    assert history(api) == original and api.result(task) == result
    assert Path(task["snapshotPath"]).read_bytes() == source.read_bytes() == docs[REPORT]


def test_catalog_write_failure_and_changed_original_leave_the_batch_intact(api, docs, monkeypatch):
    api.bind()
    view = api.commit(api.upload(docs), REPORT, SHEET)
    saved = contents(api.work)
    reject_index_write(api, monkeypatch, "index.json", MOVE, materials(view, MAIN, TABLE))
    assert contents(api.work) == saved and not listed(api)
    assert paths(api.current()) == {MAIN, TABLE}
    stale = api.send(wire.WORKSPACE, {})
    entries = move(api, materials(api.current(), MAIN, TABLE))
    api.reject(COMMIT, selection(stale, TABLE), codes=REJECTED)
    assert not paths(api.send(wire.WORKSPACE, {}))
    edited = word("用户编辑的文件", ["修改后请重新选择。"])
    original = api.work / MAIN
    original.write_bytes(edited)
    assert sorted(item["restorable"] for item in listed(api)) == [False, True]
    api.reject(RESTORE, chosen(*entries), codes=REJECTED)
    assert not paths(api.current()) and original.read_bytes() == edited
    assert len(listed(api)) == 2
    original.write_bytes(docs[REPORT])
    apply(api, RESTORE, *entries)
    assert paths(api.current()) == {MAIN, TABLE}
