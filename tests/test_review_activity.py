"""临时项目与合成稿，真实回环 HTTP、结果文件、提醒日志和进程重开顺序。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import re
import sys
from threading import Barrier, Event, Thread

from docx import Document
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import activity, adapters, model_settings
from server.activity import ReviewActivity
from server.app import make_handler
from server.models import ApiError
from server.orchestrator import Orchestrator
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store, atomic_write_json, read_json


API = "/api/reviews"
INBOX = API + "/activity"
NATIVE = INBOX + "?native=1"
SESSION = "a2" * 32
NAME = "内部巡查样稿.docx"
TEXT = "第六号巡查站已归档。"
PRIVATE = (NAME, "内部项目", "第六号巡查站", "private.invalid", "synthetic-key", SESSION)
IDENTITY = ("projectId", "taskId", "documentVersion")


class PowerLoss(BaseException):
    """模拟进程在任务保存后退出，留下真实的恢复标记。"""


@pytest.fixture
def store(tmp_path, monkeypatch):
    def offline(*args, **kwargs):
        pytest.fail("提醒流程只使用临时项目和固定模型回复")

    monkeypatch.setattr(adapters, "_profiles", {})
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", offline)
    monkeypatch.setattr(adapters.LocalModelGateway, "complete", fixed.clear)
    monkeypatch.setattr(model_settings.Keychain, "_load", offline)
    store = Store(tmp_path / "state")
    SnapshotService(store).create_project("demo", name="内部项目")
    return store


@contextmanager
def desktop(store, on_progress=None):
    # 与 app.main 一致。先让编排器恢复上次退出的检查点，再接入提醒。
    results = ResultService(store)
    runner = Orchestrator(store, results, on_progress=on_progress)
    handler = make_handler(SnapshotService(store), runner, result_service=results,
                           desktop_session=SESSION)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()

        def send(path=INBOX, body=None, *, expect=200, headers=None):
            meta = {"Cookie": "pc_session=" + SESSION, "Content-Type": "application/json"}
            if body is not None and not isinstance(body, bytes):
                body = json.dumps(body).encode()
            conn = HTTPConnection("127.0.0.1", server.server_port, timeout=12)
            try:
                conn.request("GET" if body is None else "POST", path, body, {**meta, **(headers or {})})
                response = conn.getresponse()
                raw = response.read()
                assert response.status == expect, (path, response.status, raw[:300])
                assert response.getheader("Cache-Control") == "no-store"
                assert SESSION.encode() not in raw
                return json.loads(raw)
            finally:
                conn.close()

        try:
            yield runner, send
        finally:
            server.shutdown()
            thread.join(timeout=3)
            assert not thread.is_alive()


def draft(store, text=TEXT):
    source = store.root.parent / NAME
    doc = Document()
    doc.add_paragraph(text)
    doc.save(source)
    snapshots = SnapshotService(store)
    task, created = snapshots.create_review("demo", "round1", str(source), fixed.profile())
    assert created
    snapshots.record_doc_history(task)
    return {"projectId": "demo", "taskId": task["taskId"]}


def assert_private(payload):
    raw = json.dumps(payload, ensure_ascii=False)
    for marker in PRIVATE:
        assert marker not in raw


def assert_idle(snapshot):
    assert snapshot["active"] == snapshot["unread"] == []


def staged_result(store, inbox, number=1, project="demo"):
    """预置已固化的零条清单，把终态回调留给测试控制。"""
    task = {"projectId": project, "taskId": f"t-{number}", "documentVersion": f"v-{number}",
            "status": "aggregating", "sequence": 2, "originalName": NAME,
            "modelIdentity": {"model": "offline", "host": "private.invalid", "remote": True},
            "coverage": {"reason": "synthetic-key", "excerpt": TEXT}, "findings": []}
    with store.edit_tasks(project) as tasks:
        tasks.append(task)
    if inbox is not None:
        inbox.observe(task)
        assert_private(inbox.list(native=True))
    rid = f"r-{number}"
    ResultService(store).finalize(project, task["documentVersion"], task["taskId"], rid, [])
    task.update(sequence=3, status="completed", resultId=rid)
    store.replace_task(project, task)
    return task, store.results_dir(project) / f"{rid}.json"


def deliver(store, inbox, number=1, project="demo"):
    task, _ = staged_result(store, inbox, number, project)
    inbox.observe(task)
    event, = [e for e in inbox.list()["unread"] if all(e[k] == task[k] for k in IDENTITY)]
    return event["eventId"]


@pytest.mark.parametrize("damage", [
    "missing_list", "wrong_total", "wrong_summary", "invalid_row", "status", "documentVersion", "resultId",
])
def test_damaged_saved_list_never_becomes_an_empty_success_in_any_tier(store, damage):
    with desktop(store) as (runner, send):
        task, path = staged_result(store, runner.activity)
        expected = read_json(path)
        broken = dict(expected)
        if damage == "missing_list":
            broken.pop("findings")
        elif damage == "wrong_total":
            broken["findingsCount"] = 4
        elif damage == "wrong_summary":
            broken["warningCount"] = 4
        elif damage == "invalid_row":
            broken.update(findings=[None], findingsCount=1)
        elif damage == "status":
            broken["status"] = "partial"
        else:
            broken[damage] = "other"
        atomic_write_json(path, broken)
        runner.activity.observe(task)
        assert_idle(send())
        route = f"{API}/{task['taskId']}/results/{task['resultId']}?projectId=demo&tier="
        for tier in ("relaxed", "standard", "strict"):
            error = send(route + tier, expect=409)
            assert "重新读取" in error["error"]["message"]
        atomic_write_json(path, expected)
        assert send(route + "strict")["findings"] == []
        assert len(send()["unread"]) == 1


def test_drafts_are_idle_and_waiting_starts_are_removed_on_rejection(store):
    with desktop(store) as (runner, send):
        initial = send()
        assert_idle(initial)
        assert initial["notifyOnFinish"] is True
        assert initial["guideDismissed"] is initial["detailsOpen"] is initial["tourSeen"] is False
        ids = draft(store)
        assert_idle(send())
        with pytest.raises(RuntimeError, match="rejected"):
            with runner.activity.submitting("demo", ids["taskId"]):
                waiting, = send()["active"]
                assert waiting["taskId"] == ids["taskId"] and waiting["status"] == "queued"
                assert_private(send(NATIVE))
                raise RuntimeError("rejected")
        assert_idle(send())
        assert store.load_tasks("demo")[0]["status"] == "queued"


@pytest.mark.parametrize("case,expected", [
    ("findings", "completed"), ("clean", "completed"), ("restricted", "partial"), ("save_error", "failed"),
])
def test_real_review_waits_for_readable_result_and_terminal_commit(store, monkeypatch, case, expected):
    ids = draft(store, TEXT + "。" if case == "findings" else TEXT)
    seen, retries = [], []
    with desktop(store) as (runner, send):
        save = runner.result_service.finalize

        def check(gateway, config, payload):
            packet = fixed.read_packet(payload)
            target = packet["targets"][0]
            if target["kind"] == "main":
                if case == "restricted":
                    retries.append((send()["unread"], send(NATIVE)["unread"]))
                    return fixed.reply(packet, omitted=[target["id"]])
                if case == "findings":
                    return fixed.reply(packet,issues=[target["id"]],findings=[{
                        "targetId":target["id"],"category":"标点","severity":"Warning","minTier":"standard",
                        "source":{"id":target["refs"][0],"quote":TEXT+"。"},"related":[],
                        "reason":"末尾两个句号重复。"}])
            return fixed.reply(packet)

        def finalize(**kwargs):
            if case == "save_error":
                raise OSError("synthetic-key private.invalid")
            result = save(**kwargs)
            # 结果文件与任务指针已提交，此时尚在汇总，必须等最终状态保存。
            owner = store.verify_task_ownership("demo", ids["taskId"])
            seen.append((owner["status"], owner["resultId"], send(), send(NATIVE)))
            return result

        monkeypatch.setattr(adapters.LocalModelGateway, "complete", check)
        monkeypatch.setattr(runner.result_service, "finalize", finalize)
        done = send(API + "/start", ids)
        assert done["status"] == expected
        assert done["coverage"]["modelReview"]["calls"] == (4 if case == "restricted" else 2)
        if case == "restricted":
            assert retries == [([], [])] * 3 and done["restrictedNote"]
        if case == "save_error":
            assert not done.get("resultId") and done["coverage"]["failedAt"] == "aggregating"
        else:
            (status, rid, front, native), = seen
            assert status == "aggregating" and rid == done["resultId"]
            for view in (front, native):
                job, = view["active"]
                assert job["status"] == status and not view["unread"]
            assert_private(native)
            result = send(f"{API}/{ids['taskId']}/results/{rid}?projectId=demo&tier=standard")
            assert bool(result["findingsCount"]) == (case == "findings")
            assert result["progress"] == done["progress"]
        before = store.tasks_path("demo").read_bytes()
        for _ in range(2):
            runner.activity.observe(done)
        snapshot = send()
        assert not snapshot["active"]
        notice, = snapshot["unread"]
        assert re.fullmatch(r"notice-[0-9a-f]{32}", notice["eventId"])
        assert notice["originalName"] == NAME and notice["claimed"] is False
        for field in (*IDENTITY, "status", "resultId"):
            assert notice[field] == done.get(field)
        system, = send(NATIVE)["unread"]
        assert_private(system)
        assert set(system) <= {*IDENTITY, "eventId", "resultId", "status", "claimed"}
        assert system["eventId"] == notice["eventId"] and system["status"] == expected
        assert system.get("resultId") == notice["resultId"]
        assert_private(read_json(runner.activity.path))
        opened = send(INBOX + "?eventId=" + notice["eventId"])["event"]
        assert opened == {**notice, "read": False}
        assert store.tasks_path("demo").read_bytes() == before


@pytest.mark.parametrize("kind", ["manual", "exit"])
def test_accepted_pause_is_visible_until_saved_then_silent_even_after_restart(store, kind):
    ids = draft(store)
    entered, release = Event(), Event()

    def hold(task):
        if task["status"] == "indexing":
            entered.set()
            assert release.wait(10)

    with desktop(store, hold) as (_, send), ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(send, API + "/start", ids)
        try:
            assert entered.wait(8)
            job, = send()["active"]
            assert job["status"] == "indexing" and not job["progress"]["pauseRequested"]
            ack = send(API + "/interrupt", {**ids, "interruptKind": kind}, expect=202)
            assert ack["accepted"] and ack["progress"]["pauseRequested"]
            native = send(NATIVE)
            assert_private(native)
            pending, = native["active"]
            assert pending["progress"] == {"pauseRequested": True}
            assert all(job[k] == pending[k] == ack[k] for k in IDENTITY)
            assert not native["unread"] and not send()["unread"]
        finally:
            release.set()
        paused = work.result(timeout=10)
        assert paused["status"] == "interrupted" and paused["progress"]["interruptKind"] == kind
        assert_idle(send())
        assert_idle(send(NATIVE))
    with desktop(Store(store.root)) as (_, send):
        assert_idle(send())
        assert_idle(send(NATIVE))
        resumed = send(API + "/resume", ids)
        assert resumed["status"] == "completed"
        event, = send()["unread"]
        assert event["resultId"] == resumed["resultId"] and event["status"] == "completed"


def test_unexpected_exits_recover_once_per_transition_and_only_on_explicit_resume(store, monkeypatch):
    ids = draft(store)

    def stop_after_commit(task):
        if task["status"] == "reviewing":
            raise PowerLoss

    with desktop(store, stop_after_commit) as (runner, _):
        with pytest.raises(PowerLoss):
            runner.start_review("demo", ids["taskId"])
    with desktop(Store(store.root)) as (_, send):
        first, = send()["unread"]
        assert first["status"] == "interrupted" and first["resultId"] is None
        assert_idle(send(NATIVE))
        progress = send(f"{API}/{ids['taskId']}/progress?projectId=demo")
        assert progress["progress"]["interruptKind"] == "unexpected"
        assert progress["executionSummary"]["completed"] == 0

    with desktop(Store(store.root)) as (runner, send):
        assert send()["unread"] == [first]
        assert_idle(send(NATIVE))
        assert not send(INBOX + "/claim", {"eventId": first["eventId"], "channel": "system"})["claimed"]
        source = store.verify_task_ownership("demo", ids["taskId"])
        store.replace_task("demo", {**source, "sourceSha256": "0" * 64})
        send(API + "/resume", ids, expect=400)
        assert send()["unread"] == [first]
        # 保留拒绝恢复的事件序号，仅修复合成的快照校验值。
        with store.edit_tasks("demo") as tasks:
            tasks[0]["sourceSha256"] = source["sourceSha256"]

        def fail_again(*args):
            raise RuntimeError("synthetic-key private.invalid")

        with monkeypatch.context() as patch:
            patch.setattr(runner, "_phase_reviewing", fail_again)
            send(API + "/resume", ids, expect=500)
        second, = send()["unread"]
        assert second["status"] == "interrupted" and second["eventId"] != first["eventId"]
        system, = send(NATIVE)["unread"]
        assert system["eventId"] == second["eventId"]
        assert_private(system)
        send(INBOX + "?eventId=" + first["eventId"], expect=404)
        done = send(API + "/resume", ids)
        assert done["status"] == "completed"
        event, = send()["unread"]
        assert event["resultId"] == done["resultId"]
        send(INBOX + "/read", {"eventId": second["eventId"]}, expect=404)


def test_power_loss_between_result_pointer_and_final_status_recovers_silently_until_user_resumes(store, monkeypatch):
    ids = draft(store, TEXT + "。")
    with desktop(store) as (runner, _):
        save = runner.result_service.finalize

        def exit_after_pointer(**kwargs):
            save(**kwargs)
            raise PowerLoss

        monkeypatch.setattr(runner.result_service, "finalize", exit_after_pointer)
        with pytest.raises(PowerLoss):
            runner.start_review("demo", ids["taskId"])
        checkpoint, = store.load_tasks("demo")
        assert checkpoint["status"] == "aggregating"
        rid = checkpoint["pendingResultId"]
        result = store.results_dir("demo") / (rid + ".json")
        before = result.read_bytes()
    with desktop(Store(store.root)) as (runner, send):
        interrupted, = send()["unread"]
        assert interrupted["status"] == "interrupted" and interrupted["resultId"] is None
        assert_idle(send(NATIVE))
        assert send(INBOX + "?eventId=" + interrupted["eventId"])["event"]["status"] == "interrupted"
        done = send(API + "/resume", ids)
        assert done["status"] == "completed" and done["resultId"] == rid
        assert result.read_bytes() == before
        app, = send()["unread"]
        native, = send(NATIVE)["unread"]
        assert app["eventId"] == native["eventId"] and app["resultId"] == rid
        assert app["status"] == "completed" and app["eventId"] != interrupted["eventId"]


@pytest.mark.parametrize("damage", [
    "truncated", "array", "object_id", "directory", "linked_marker", "linked_tasks",
    "broken_tasks", "wrong_version",
])
def test_bad_recovery_checkpoint_preserves_prior_history_without_touching_another_task(store, damage):
    with desktop(store) as (_, send):
        done = send(API + "/start", draft(store))
        notice, = send()["unread"]
    SnapshotService(store).create_project("other")
    ids = {"projectId": "other", "taskId": "running", "documentVersion": "v-other"}
    store.save_tasks("other", [{**ids, "status": "reviewing", "sequence": 5, "coverage": {}}])
    tasks = store.tasks_path("other")
    marker = store.root / ".active-review.json"
    # 链接目标也在 pytest 临时目录内，装入匹配任务的有效标识以检验是否误恢复。
    target = store.root.parent / "external.json"
    if damage == "truncated":
        marker.write_bytes(b'{"taskId":')
    elif damage == "array":
        atomic_write_json(marker, [ids])
    elif damage == "object_id":
        atomic_write_json(marker, {**ids, "projectId": {"name": "other"}})
    elif damage == "directory":
        marker.mkdir()
    elif damage == "linked_marker":
        atomic_write_json(target, ids)
        marker.symlink_to(target)
    elif damage == "wrong_version":
        atomic_write_json(marker, {**ids, "documentVersion": "different"})
    else:
        atomic_write_json(marker, ids)
        if damage == "linked_tasks":
            tasks.rename(target)
            tasks.symlink_to(target)
        else:
            tasks.write_bytes(b"[null]")
    original = tasks.read_bytes()
    with desktop(Store(store.root)) as (_, send):
        assert send()["unread"] == [notice]
        assert_idle(send(NATIVE))
        row, = send("/api/projects/demo/history")["history"]
        assert row["status"] == "completed" and row["resultId"] == done["resultId"]
        saved = send(f"{API}/{done['taskId']}/results/{done['resultId']}?projectId=demo")
        assert saved["documentVersion"] == done["documentVersion"]
        assert saved["status"] == "completed" and saved["findings"] == []
    assert tasks.read_bytes() == original
    if damage == "linked_tasks":
        assert tasks.is_symlink() and target.read_bytes() == original
    if damage == "linked_marker":
        assert read_json(target) == ids


def test_foreground_and_desktop_compete_for_one_banner_then_read_separately(store):
    with desktop(store) as (runner, send):
        eid = deliver(store, runner.activity)
        barrier = Barrier(4, timeout=8)

        def claim(channel):
            barrier.wait()
            return send(INBOX + "/claim", {"eventId": eid, "channel": channel})["claimed"]

        with ThreadPoolExecutor(max_workers=4) as pool:
            assert sorted(pool.map(claim, ["app", "system"] * 2)) == [False, False, False, True]
        notice, = send()["unread"]
        assert notice["eventId"] == eid and notice["claimed"] is True

    with desktop(Store(store.root)) as (_, send):
        assert send()["unread"] == [notice]
        assert_idle(send(NATIVE))
        for channel in ("app", "system"):
            assert send(INBOX + "/claim", {"eventId": eid, "channel": channel}) == {"claimed": False}
        for _ in range(2):
            assert send(INBOX + "/read", {"eventId": eid}) == {"read": True}
        assert_idle(send())
    fresh = ReviewActivity(Store(store.root))
    assert_idle(fresh.list())
    assert fresh.list(event_id=eid)["event"] == {**notice, "read": True}


@pytest.mark.parametrize("extra", [{}, {"tourSeen": 1}, {"tourSeen": "true"}])
def test_tour_seen_upgrades_legacy_preferences_independently_of_wait_tip(store, extra):
    path = store.root / "review-activity.json"
    legacy = {"schema": 1, "revision": 5, "guideDismissed": True, "detailsOpen": True,
              "notifyOnFinish": False, "tracked": [], "notices": [], **extra}
    atomic_write_json(path, legacy)
    with desktop(store) as (_, send):
        assert send()["tourSeen"] is False
        assert read_json(path) == legacy
        saved = send(INBOX + "/preferences", {"tourSeen": True})
        assert saved == {"revision": 6, "tourSeen": True, "guideDismissed": True,
                         "detailsOpen": True, "notifyOnFinish": False}
        assert send(NATIVE) == {"active": [], "unread": [], "notifyOnFinish": False}
        assert send(INBOX + "/preferences", {"guideDismissed": False})["tourSeen"] is True

    with desktop(Store(store.root)) as (_, send):
        restored = send()
        assert restored["tourSeen"] is True and restored["guideDismissed"] is False
        assert restored["detailsOpen"] is True and restored["notifyOnFinish"] is False


def test_concurrent_tour_and_progress_preferences_preserve_private_unread_notice(store):
    with desktop(store) as (runner, send):
        eid = deliver(store, runner.activity)
        before = send()
        assert before["unread"][0]["originalName"] == NAME
        native = send(NATIVE)
        assert_private(native)
        barrier = Barrier(3, timeout=8)

        def save(field):
            barrier.wait()
            return send(INBOX + "/preferences", {field: True})

        fields = ("tourSeen", "guideDismissed", "detailsOpen")
        with ThreadPoolExecutor(max_workers=3) as pool:
            replies = list(pool.map(save, fields))
        assert sorted(r["revision"] for r in replies) == [before["revision"] + i for i in (1, 2, 3)]
        assert_private(replies)
        saved = send()
        assert all(saved[k] is True for k in fields)
        assert saved["unread"] == before["unread"]
        assert send(NATIVE) == native
        assert_private(read_json(runner.activity.path))
        assert send(INBOX + "?eventId=" + eid) == {"event": {**saved["unread"][0], "read": False}}
    assert ReviewActivity(Store(store.root)).list() == saved


def test_read_before_claim_and_preferences_do_not_replay_older_rounds(store):
    with desktop(store) as (runner, send):
        first = deliver(store, runner.activity)
        opts = {"notifyOnFinish": False, "detailsOpen": True, "guideDismissed": True}
        send(INBOX + "/preferences", opts)
        second = deliver(store, runner.activity, 2)
        assert_idle(send(NATIVE))
        assert {e["eventId"] for e in send()["unread"]} == {first, second}
        for eid in (first, second):
            assert not send(INBOX + "/claim", {"eventId": eid, "channel": "system"})["claimed"]
        assert send(INBOX + "/claim", {"eventId": first, "channel": "app"})["claimed"]
        send(INBOX + "/read", {"eventId": second})
        assert not send(INBOX + "/claim", {"eventId": second, "channel": "app"})["claimed"]

    with desktop(Store(store.root)) as (runner, send):
        view = send()
        assert all(view[k] is v for k, v in opts.items())
        assert [e["eventId"] for e in view["unread"]] == [first]
        changed = send(INBOX + "/preferences", {"notifyOnFinish": True})
        assert changed["detailsOpen"] is changed["guideDismissed"] is True
        assert_idle(send(NATIVE))
        assert not send(INBOX + "/claim", {"eventId": first, "channel": "system"})["claimed"]
        third = deliver(store, runner.activity, 3)
        assert [e["eventId"] for e in send(NATIVE)["unread"]] == [third]
        assert send(INBOX + "/claim", {"eventId": third, "channel": "system"})["claimed"]
        assert {e["eventId"] for e in send()["unread"]} == {first, third}
        assert_private(read_json(runner.activity.path))


@pytest.mark.parametrize("damage", [
    "no_pointer", "missing", "truncated", "symlink", *IDENTITY, "resultId", "status",
    "wrong_count", "boolean_count", "row_type", "invalid_tier",
])
def test_deferred_delivery_requires_a_queryable_owned_result_and_recovers_by_reading(store, damage):
    inbox = ReviewActivity(store)
    task, path = staged_result(store, inbox)
    good = read_json(path)
    if damage == "no_pointer":
        task["resultId"] = None
        store.replace_task("demo", task)
    elif damage in ("missing", "symlink"):
        other = path.rename(store.root.parent / "copy.json")
        if damage == "symlink":
            path.symlink_to(other)
    elif damage == "truncated":
        path.write_bytes(b'{"resultId":')
    else:
        changed = {
            "wrong_count": {"findingsCount": 1},
            "boolean_count": {"findingsCount": False},
            "row_type": {"findings": [None], "findingsCount": 1},
            "invalid_tier": {"findings": [{"id": "01", "category": "标点", "severity": "Warning",
                                            "source": {"locationId": "a"}, "reason": "复核", "minTier": []}],
                             "findingsCount": 1},
        }.get(damage, {damage: "foreign"})
        atomic_write_json(path, {**good, **changed})
    inbox.observe(task)
    assert not inbox.list()["unread"] and not inbox.list(native=True)["unread"]
    task["resultId"] = good["resultId"]
    store.replace_task("demo", task)
    atomic_write_json(path, good)
    before = store.tasks_path("demo").read_bytes()
    app, = inbox.list()["unread"]
    native, = inbox.list(native=True)["unread"]
    assert app["resultId"] == task["resultId"] and app["eventId"] == native["eventId"]
    assert_private(native)
    inbox.observe(task)
    assert inbox.list()["unread"] == [app]
    assert store.tasks_path("demo").read_bytes() == before


@pytest.mark.parametrize("tracked", [False, True])
def test_reopening_while_result_unavailable_only_restores_tracked_app_reminder(store, tracked):
    inbox = ReviewActivity(store)
    task, path = staged_result(store, inbox if tracked else None)
    saved = path.rename(path.with_suffix(".pending"))
    inbox.observe(task)
    assert not inbox.list()["unread"]
    restored = ReviewActivity(Store(store.root))
    assert not restored.list()["unread"]
    saved.rename(path)
    assert [e["taskId"] for e in restored.list()["unread"]] == ([task["taskId"]] if tracked else [])
    assert_idle(restored.list(native=True))
    if not tracked:
        assert_idle(inbox.list())
        assert_idle(inbox.list(native=True))


@pytest.mark.parametrize("field", [*IDENTITY, "resultId", "status"])
def test_stale_journal_link_cannot_open_claim_or_clear_the_wrong_result(store, field):
    inbox = ReviewActivity(store)
    eid = deliver(store, inbox)
    journal = read_json(inbox.path)
    journal["notices"][0][field] = "partial" if field == "status" else "other"
    atomic_write_json(inbox.path, journal)
    with desktop(Store(store.root)) as (_, send):
        send(INBOX + "?eventId=" + eid, expect=404)
        send(INBOX + "/claim", {"eventId": eid, "channel": "app"}, expect=404)
        send(INBOX + "/read", {"eventId": eid}, expect=404)
        assert_idle(send())
        assert_idle(send(NATIVE))


@pytest.mark.parametrize("damage", ["result", "tasks", "version", "broken_row"])
def test_isolate_unreadable_project_and_keep_same_ids_in_other_project_openable(store, damage):
    SnapshotService(store).create_project("other")
    inbox = ReviewActivity(store)
    a = deliver(store, inbox)
    b = deliver(store, inbox, project="other")
    assert a != b
    path = store.results_dir("demo") / "r-1.json" if damage == "result" else store.tasks_path("demo")
    saved = path.read_bytes()
    if damage in ("result", "tasks"):
        path.write_bytes(b"{")
    elif damage == "version":
        with store.edit_tasks("demo") as tasks:
            tasks[0]["documentVersion"] = "another"
    else:
        store.save_tasks("demo", [None])
    # 已经显示过的未读也要复验，防止已缓存的稿名遮住本轮状态的变化。
    for native in (False, True):
        assert [e["eventId"] for e in inbox.list(native=native)["unread"]] == [b]
    fresh = ReviewActivity(Store(store.root))
    assert [e["eventId"] for e in fresh.list()["unread"]] == [b]
    assert fresh.list(event_id=b)["event"]["projectId"] == "other"
    with pytest.raises(ApiError) as error:
        fresh.list(event_id=a)
    assert error.value.http_status == 404
    path.write_bytes(saved)
    assert {e["eventId"] for e in fresh.list()["unread"]} == {a, b}
    assert_idle(fresh.list(native=True))


def test_native_job_never_forwards_untrusted_metadata_in_place_of_a_sequence_number(store):
    ids = draft(store)
    with store.edit_tasks("demo") as tasks:
        task, = tasks
        task["sequence"] = {"apiKey": "synthetic-key", "snippet": TEXT, "url": "private.invalid"}
    with desktop(store) as (runner, send):
        with runner.activity.submitting("demo", ids["taskId"]):
            queued = send(NATIVE)
        runner.activity.observe(task)
        active = send(NATIVE)
        for view in (queued, active):
            assert_private(view)
            for job in view["active"]:
                assert "sequence" not in job or type(job["sequence"]) is int


@pytest.mark.parametrize("raw", [
    b"{", b"[]", b'{"schema":1,"revision":1e999}',
    b"[" * 2048 + b"]" * 2048,
    b'{"schema":1,"tracked":[null,{"projectId":"../x"}],"notices":[[],false,{}]}',
], ids=["truncated", "array", "overflow", "deep", "malformed_entries"])
def test_damaged_journal_keeps_app_available_and_settings_recoverable(store, raw):
    path = store.root / "review-activity.json"
    path.write_bytes(raw)
    inbox = ReviewActivity(store)
    assert_idle(inbox.list())
    assert_idle(inbox.list(native=True))
    inbox.update("preferences", {"guideDismissed": True, "notifyOnFinish": False})
    settings = ReviewActivity(Store(store.root)).list()
    assert settings["guideDismissed"] is True and settings["notifyOnFinish"] is False


@pytest.mark.parametrize("action", ["preferences", "claim", "read"])
def test_transient_journal_write_error_does_not_consume_banner_or_hide_unread(store, monkeypatch, action):
    inbox = ReviewActivity(store)
    eid = deliver(store, inbox)
    claim = {"eventId": eid, "channel": "system"}
    body = {"claim": claim, "read": {"eventId": eid},
            "preferences": {"notifyOnFinish": False, "tourSeen": True}}[action]
    original = inbox.path.read_bytes()
    before = inbox.list()

    def write_failed(*args, **kwargs):
        raise OSError("synthetic disk full")

    with monkeypatch.context() as patch:
        patch.setattr(activity, "atomic_write_json", write_failed)
        with pytest.raises((ApiError, OSError)):
            inbox.update(action, body)
    assert inbox.path.read_bytes() == original
    assert inbox.list() == before
    assert inbox.update("claim", claim) == {"claimed": True}
    assert ReviewActivity(store).list(event_id=eid)["event"]["claimed"] is True


def test_private_http_validation_rejects_cross_origin_and_ambiguous_actions_without_side_effects(store, capsys):
    with desktop(store) as (runner, send):
        eid = deliver(store, runner.activity)
        reference = send()
        for headers in ({"Cookie": ""}, {"Cookie": "pc_session=invalid"},
                        {"Cookie": "", "X-Papercheck-Desktop": SESSION},
                        {"Origin": "https://private.invalid"}, {"Sec-Fetch-Site": "cross-site"}):
            send(NATIVE, headers=headers, expect=403)
            send(INBOX + "/read", {"eventId": eid}, headers=headers, expect=403)
            send(INBOX + "/preferences", {"tourSeen": True}, headers=headers, expect=403)
        for query in ("native=", "native=0", "native=1&native=1", "projectId=demo", "eventId=",
                      f"eventId={eid}&native=1", f"eventId={eid}&eventId={eid}",
                      "eventId=..%2Fsynthetic-key", f"eventId={eid}%00"):
            denied = send(INBOX + "?" + query, expect=400)
            assert_private(denied)
        send(INBOX + "?eventId=notice-" + "0" * 32, expect=404)
        bad = {
            "claim": [{"eventId": eid}, {"eventId": eid, "channel": "SYSTEM"},
                      {"eventId": eid, "channel": []}, {"eventId": [], "channel": "app"},
                      {"eventId": eid, "channel": "app", "resultId": "other"}],
            "read": [{}, [], {"eventId": {}}, {"eventId": "../synthetic-key"},
                     {"eventId": eid, "projectId": "demo"}, b'{"eventId":"x","eventId":"y"}'],
            "preferences": [{}, {"notifyOnFinish": 1}, {"detailsOpen": "true"}, {"guideDismissed": None},
                            {"tourSeen": 1}, {"tourSeen": "true"}, {"tourSeen": None},
                            {"tourSeen": True, "originalName": NAME}, b'{"tourSeen":true,"tourSeen":false}',
                            {"notifyOnFinish": False, "permission": "granted"},
                            b'{"notifyOnFinish":true,"notifyOnFinish":false}'],
        }
        for action, bodies in bad.items():
            for body in bodies:
                assert_private(send(INBOX + "/" + action, body, expect=400))
        send(API + "/interrupt", {"projectId": "demo", "taskId": "t-1",
                                  "interruptKind": "unexpected"}, expect=400)
        assert send() == reference
        assert_private(send(NATIVE))
    captured = capsys.readouterr()
    assert_private(captured.err + captured.out)
    assert eid not in captured.err + captured.out


@pytest.mark.parametrize("endpoint,code", [("start", 409), ("resume", 400)])
def test_expired_model_cannot_silently_resume_an_interrupted_review(store, endpoint, code):
    # 临时会话已消失。两种入口都应在核对原模型前保留已暂停的任务。
    ids = draft(store)
    adapters._forget_profile(store.load_tasks("demo")[0]["modelConfigId"])
    with store.edit_tasks("demo") as tasks:
        tasks[0].update(status="interrupted", interruptedAtPhase="indexing", modelBinding="detached")
        tasks[0]["progress"]["interruptKind"] = "manual"
    with desktop(store) as (_, send):
        rejected = send(API + "/" + endpoint, ids, expect=code)
        assert rejected["error"]["code"] == "invalid_request"
        assert_idle(send())
        paused, = store.load_tasks("demo")
        assert paused["status"] == "interrupted" and paused["resultId"] is None
