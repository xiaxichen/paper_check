"""Synthetic reviews only. Stub model responses and advance a monotonic test clock."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import sys
import threading

import pymupdf
import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, progress
from server.ai.chapters import Assignment, ChapterReview
from server.ai.pipeline import DIRECTIONS, ReviewPipeline
from server.docxparse import DocxParseEngine
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store, read_json


@pytest.fixture
def setup(tmp_path, monkeypatch):
    store = Store(tmp_path / "state")
    snapshots = SnapshotService(store)
    snapshots.create_project("demo")
    runner = Orchestrator(store, ResultService(store))
    now = [10_000]
    monkeypatch.setattr(progress, "_now_ms", lambda: now[0])
    monkeypatch.setattr(adapters, "_profiles", {})
    model = adapters.register_session_model("http://localhost:45111/v1", "offline", "")

    def no_transport(*args, **kwargs):
        pytest.fail("Offline tests must stub the model")
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", no_transport)

    def create(count=1, *, rules=False, source=None, vision=False):
        if source is None:
            doc = Document()
            for i in range(count):
                doc.add_paragraph(f"第 {i+1} 号巡查站按编号归档。")
            source = tmp_path / "sample.docx"
            doc.save(source)
        task, _ = snapshots.create_review("demo", "once", str(source),
                                          "rules-only" if rules else model, pdf_vision=vision)
        snapshots.record_doc_history(task)
        return task["taskId"]

    return create, runner, snapshots, now


@pytest.mark.parametrize("kind", ["manual", "exit"])
def test_parallel_elapsed_pause_and_reuse(setup, monkeypatch, kind):
    """Three simultaneous requests cost 20 seconds, two minutes paused cost zero."""
    create, runner, snapshots, now = setup
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "3")
    task_id = create(320)
    arrived = threading.Barrier(4, timeout=8)
    release = threading.Event()
    calls, events = [], []
    runner.on_progress = lambda t: events.append((t["sequence"], progress.snapshot(t)))

    def current():
        return runner.get_progress("demo", task_id)["progress"]

    def complete(self, config, payload):
        calls.append(json.loads(payload["messages"][1]["content"])["units"][0]["id"])
        if len(calls) <= 3:
            arrived.wait()
            assert release.wait(8)
        else:
            now[0] += 1_000
        return {"content": '{"findings":[]}'}
    monkeypatch.setattr(adapters.LocalModelGateway, "complete", complete)
    queued = current()
    assert queued["phase"] == "queued" and queued["elapsedMs"] == 0
    with ThreadPoolExecutor(max_workers=1) as pool:
        work = pool.submit(runner.start_review, "demo", task_id)
        try:
            arrived.wait()
            start = current()
            assert start["phase"] == "ai" and start["step"] == "semantic"
            assert start["inFlight"] == 3 and start["processed"] == 0 and start["total"] == 4
            now[0] += 20_000
            live = current()
            assert live["elapsedMs"] == live["stageMs"]["ai"] == 20_000
            assert live["lastProgressAt"] == start["lastProgressAt"]
            assert snapshots.get_doc_history("demo")[0]["progress"] == live
            accepted = runner.request_interrupt("demo", task_id, kind)
            assert accepted["progress"]["pauseRequested"] and current()["pauseRequested"]
            assert current()["revision"] > live["revision"]
        finally:
            release.set()
        saved = work.result(timeout=8)
    paused = current()
    assert saved["status"] == "interrupted" and paused["interruptKind"] == kind
    assert paused["inFlight"] == 0 and not paused["pauseRequested"]
    assert paused["processed"] == paused["completed"] == 3 and paused["total"] == 4
    now[0] += 120_000
    assert current() == paused == snapshots.get_doc_history("demo")[0]["progress"]
    resumed = Orchestrator(Store(runner.store.root), on_progress=runner.on_progress)
    done = resumed.resume_review("demo", task_id)
    assert sorted(calls) == ["U1", "U101", "U201", "U301"]
    assert done["status"] == "completed" and done["progress"] == current()
    assert current()["phase"] == "finished" and current()["interruptKind"] is None
    assert current()["elapsedMs"] == current()["stepMs"]["semantic"] == 21_000
    assert any(p["phase"] == "ai" and p["reused"] == p["processed"] == 3 for _, p in events)
    assert all(p["total"] == len(DIRECTIONS) for _, p in events if p["phase"] == "local")
    assert all(p["total"] is None for _, p in events if p["phase"] == "saving")
    assert [seq for seq, _ in events] == sorted(seq for seq, _ in events)
    assert [p["revision"] for _, p in events] == sorted(p["revision"] for _, p in events)


def test_short_request_retry_and_failure_stay_indeterminate(setup, monkeypatch):
    create, runner, _, now = setup
    task_id = create()
    observed = []

    def timeout(*args):
        now[0] += 32_000
        observed.append(runner.get_progress("demo", task_id)["progress"])
        raise TimeoutError()
    monkeypatch.setattr(adapters.LocalModelGateway, "complete", timeout)
    failed = runner.start_review("demo", task_id)
    assert failed["status"] == "failed" and not failed.get("resultId")
    assert [p["retrying"] for p in observed] == [0, 1, 1]
    assert [p["elapsedMs"] for p in observed] == [32_000, 64_000, 96_000]
    assert all(p["inFlight"] == 1 and p["processed"] is p["total"] is None for p in observed)
    assert failed["progress"]["phase"] == "ai" and not failed["progress"]["inFlight"]
    now[0] += 40_000
    assert runner.get_progress("demo", task_id)["progress"] == failed["progress"]


def test_failed_save_preserves_stage_times_and_no_early_success(setup, monkeypatch):
    create, runner, snapshots, now = setup
    task_id = create(rules=True)
    seen = []
    original_parse = DocxParseEngine.parse_document
    original_run = ReviewPipeline.run

    def parse(*args, **kwargs):
        now[0] += 200
        return original_parse(*args, **kwargs)

    def check(*args, **kwargs):
        now[0] += 100
        return original_run(*args, **kwargs)

    def fail(**kwargs):
        now[0] += 800
        raise OSError("synthetic")

    def observe(task):
        seen.append(task["progress"])
        raise OSError("synthetic observer failure")

    runner.on_progress = observe
    monkeypatch.setattr(DocxParseEngine, "parse_document", parse)
    monkeypatch.setattr(ReviewPipeline, "run", check)
    monkeypatch.setattr(runner.result_service, "finalize", fail)
    task = runner.start_review("demo", task_id)
    p = task["progress"]
    assert task["status"] == "failed" and p["phase"] == "saving" and p["total"] is None
    assert p["stageMs"] == {"reading": 200, "local": 900, "ai": 0, "saving": 800}
    assert p["elapsedMs"] == 1900 and snapshots.get_doc_history("demo")[0]["progress"] == p
    assert seen and not any(s["phase"] == "finished" for s in seen)
    assert {s["processed"] for s in seen if s["phase"] == "local"} == set(range(10))
    assert all(s["unit"] is None for s in seen if s["phase"] == "reading")


def test_power_loss_only_recovers_same_checkpoint(setup, monkeypatch):
    create, runner, snapshots, now = setup
    task_id = create(rules=True)
    monkeypatch.setattr(progress, "_HEARTBEAT_SECONDS", .01)
    heartbeat = threading.Event()
    original_write = progress.atomic_write_json

    def write(path, payload):
        original_write(path, payload)
        if payload["stageMs"]["reading"] == 14_000:
            heartbeat.set()
    monkeypatch.setattr(progress, "atomic_write_json", write)

    class PowerLoss(BaseException):
        pass

    def simulate(task):
        if task["status"] == "indexing":
            now[0] += 14_000
            assert heartbeat.wait(4)
            raise PowerLoss
    runner.on_progress = simulate
    with pytest.raises(PowerLoss):
        runner.start_review("demo", task_id)
    marker = read_json(runner._active_file)
    assert marker["stageMs"]["reading"] == 14_000
    for key in ("sequence", "documentVersion", "projectId", "taskId"):
        task = snapshots.load_tasks("demo")[0]
        progress.recover_time(task, {**marker, key: "other"})
        assert task["progress"]["elapsedMs"] == 0
    now[0] += 3_600_000
    seen = []
    fresh = Orchestrator(Store(runner.store.root), on_progress=lambda t: seen.append(t["progress"]))
    p = fresh.get_progress("demo", task_id)["progress"]
    assert seen == [p] and p["interruptKind"] == "unexpected" and p["elapsedMs"] == 14_000
    result = fresh.resume_review("demo", task_id)
    assert result["status"] == "completed" and result["progress"]["elapsedMs"] == 14_000


def test_skipped_is_separate_from_restricted_and_reused(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "1")
    task = {"projectId": "p", "taskId": "t", "documentVersion": "v", "coverage": {}}
    jobs = [Assignment(i, i, i, None, str(i)) for i in range(1, 5)]
    calls = []

    def inspect(job):
        calls.append(job.number)
        if job.number == 1:
            return {"status": "completed"}
        if job.number == 2:
            return {"status": "partial"}
        return {"status": "failed", "stop": True}

    for reused in (0, 1):
        dispatcher = ChapterReview(task, tmp_path, lambda *a: None)
        dispatcher.execute("semantic", jobs, inspect, planned_total=6)
        row = task["coverage"]["chapterReview"]["semantic"]
        assert row["total"] == 6 and row["completed"] == 1 and row["reused"] == reused
        assert row["restricted"] == 2 and row["skipped"] == 3
    assert calls == [1, 2, 3]


def test_pdf_read_counts_are_physical_pages(setup, tmp_path):
    create, runner, _, _ = setup
    path = tmp_path / "synthetic.pdf"
    with pymupdf.open() as pdf:
        for n in range(3):
            page = pdf.new_page()
            if n != 1:
                page.insert_text((72, 72), "Equipment station log.")
        pdf.save(path)
    task_id = create(rules=True, source=path)
    seen = []
    runner.on_progress = lambda t: seen.append(t["progress"])
    result = runner.start_review("demo", task_id)
    pages = [p for p in seen if p["unit"] == "pages"]
    assert [p["processed"] for p in pages] == [0, 1, 2, 3]
    assert all(p["total"] == 3 and p["phase"] == "reading" for p in pages)
    assert pages[-1]["completed"] == 2 and pages[-1]["restricted"] == 1
    assert result["status"] == "partial" and result["progress"]["phase"] == "finished"


def test_snapshot_filters_unknown_fields_and_historical_time():
    old = progress.snapshot({"status": "completed"})
    assert old["phase"] == "finished" and old["timingAvailable"] is False
    assert old["elapsedMs"] == 0 and old["lastProgressAt"] is None
    task = {"status": "interrupted", "progress": {
        "phase": "ai", "step": "semantic", "unit": "batches", "total": 5,
        "completed": 3, "restricted": 1, "skipped": 1, "reused": 2,
        "stageMs": {"reading": 1000, "local": -2, "private": "hidden"}, "elapsedMs": 42,
        "inFlight": 7, "retrying": 2, "lastProgressAt": "hidden", "interruptKind": "hidden",
        "credentials": "hidden", "reason": "hidden", "pauseRequested": True,
    }}
    p = progress.snapshot(task)
    assert p["elapsedMs"] == 1000 and "hidden" not in json.dumps(p)
    assert not p["pauseRequested"] and not p["inFlight"] and not p["retrying"]
    assert p["processed"] == 4 and p["skipped"] == 1


def test_pdf_replans_text_after_transcription_and_has_separate_step_timers(setup, tmp_path, monkeypatch):
    create, runner, _, now = setup
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "1")
    model = next(iter(adapters._profiles))
    adapters._profiles[model] = adapters._Profile(
        "https://api.deepseek.com/v1/chat/completions", "deepseek-flash", "offline-only",
        remote=True, verified=True,
    )
    path = tmp_path / "synthetic.pdf"
    # 60–100 lines fit in one preliminary text batch. The visual plan splits
    # the same page after transcription, keeping independent anchored receipts.
    table = {"kind": "table", "label": "Table 1. Stations", "columns": ["Zone", "Count"],
             "rows": [["North", "11"], ["South", "31"]]}
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=420, height=1650)
        for n in range(70):
            page.insert_text((50, 100 + n * 18), f"第 {n+1} 站巡查记录。", fontname="china-s")
        page.insert_text((50, 1430), table["label"])
        for x in (50, 190, 330):
            page.draw_line((x, 1440), (x, 1530))
        for y in (1440, 1470, 1500, 1530):
            page.draw_line((50, y), (330, y))
        for i, row in enumerate([table["columns"], *table["rows"]]):
            for j, value in enumerate(row):
                page.insert_text((55 + 140 * j, 1459 + 30 * i), value)
        pdf.save(path)
    task_id = create(source=path, vision=True)
    observed = []

    def reply(profile, request, timeout, *, pdf_vision=False):
        view = runner.get_progress("demo", task_id)["progress"]
        observed.append(view)
        if pdf_vision and "checkedPages 应为" not in request["messages"][0]["content"]:
            now[0] += 64_000
            result = {"pages": [{"id": "U1", "status": "ok", "blocks": [table]}]}
        else:
            now[0] += 8_000
            result = {"findings": [], "checkedPages": [1]}
        return {"content": json.dumps(result)}
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", staticmethod(reply))
    task = runner.start_review("demo", task_id)
    assert [(p["step"], p["processed"], p["total"]) for p in observed] == [
        ("vision", 0, 1), ("semantic", 0, 2), ("semantic", 1, 2),
    ]
    assert all(p["inFlight"] == 1 for p in observed)
    assert observed[1]["planAdjusted"] and task["coverage"]["modelReview"]["calls"] == 3
    assert task["progress"]["stepMs"] == {"vision": 64_000, "semantic": 16_000}
    assert task["progress"]["stageMs"]["ai"] == task["progress"]["elapsedMs"] == 80_000


def test_pause_write_failure_keeps_recovery_marker(setup, monkeypatch):
    from server.models import ApiError
    create, runner, _, _ = setup
    task_id = create(rules=True)
    original = runner.store.replace_task

    def pause(task):
        if task["status"] == "indexing":
            runner.request_interrupt("demo", task_id, "exit")

    def save(project, task):
        if task["status"] == "interrupted":
            raise OSError("disk full")
        original(project, task)

    runner.on_progress = pause
    monkeypatch.setattr(runner.store, "replace_task", save)
    with pytest.raises(ApiError, match="进度保存失败"):
        runner.start_review("demo", task_id)
    assert runner._active_file.exists()
    recovered = Orchestrator(Store(runner.store.root)).get_progress("demo", task_id)
    assert recovered["status"] == "interrupted" and recovered["progress"]["interruptKind"] == "unexpected"


@pytest.mark.parametrize("failure", ["timeout", "denied"])
def test_group_progress_one_receipt_per_batch_during_retry_and_stop(setup, monkeypatch, failure):
    create, runner, _, _ = setup
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "1")
    task_id = create(320)
    calls, observed, saved = [], [], []
    runner.on_progress = lambda t: saved.append(t["progress"])

    def complete(self, config, payload):
        calls.append(json.loads(payload["messages"][1]["content"])["units"][0]["id"])
        observed.append(runner.get_progress("demo", task_id)["progress"])
        if len(calls) == 2:
            if failure == "timeout":
                raise TimeoutError
            raise adapters.ModelRequestError("HTTP 401")
        return {"content": '{"findings":[]}'}

    monkeypatch.setattr(adapters.LocalModelGateway, "complete", complete)
    done = runner.start_review("demo", task_id)
    final = [p for p in saved if p["phase"] == "ai"][-1]
    assert final["total"] == 4 and final["processed"] == final["completed"] + final["restricted"]
    if failure == "timeout":
        assert calls == ["U1", "U101", "U201", "U301", "U101"]
        assert [p["processed"] for p in observed] == [0, 1, 1, 2, 3]
        assert [p["retrying"] for p in observed] == [0, 0, 0, 0, 1]
        assert final["processed"] == final["completed"] == 4
    else:
        assert calls == ["U1", "U101"]
        assert final["processed"] == final["skipped"] == 2
        assert final["completed"] == final["restricted"] == 1
        assert done["status"] == "partial"
    assert done["coverage"]["modelReview"]["calls"] == len(calls)


def test_legacy_pause_only_trusts_version_bound_unique_batches():
    ids = {"projectId": "p", "taskId": "t", "documentVersion": "v"}
    rows = [{**ids, "agentId": f"semantic-{i:05d}", "status": state}
            for i, state in enumerate(("completed", "completed", "partial", "retry_pending"), 1)]
    task = {**ids, "status": "interrupted", "interruptedAtPhase": "reviewing",
            "coverage": {"chapterReview": {"semantic": {"receipts": rows, "total": 4}}}}
    p = progress.snapshot(task)
    assert p["phase"] == "ai" and p["processed"] == 3 and p["total"] == 4
    assert not p["timingAvailable"]
    rows[-1]["documentVersion"] = "other"
    assert progress.snapshot(task)["total"] is None
    rows[-1] = rows[0]
    assert progress.snapshot(task)["total"] is None


def test_interrupted_round_requires_explicit_resume_and_original_model(setup, monkeypatch):
    from server.models import ApiError
    create, runner, snapshots, _ = setup
    task_id = create()
    calls = []

    def complete(self, config, payload):
        calls.append(config)
        return {"content": '{"findings":[]}'}

    def pause(task):
        if task["status"] == "indexing":
            runner.request_interrupt("demo", task_id)

    monkeypatch.setattr(adapters.LocalModelGateway, "complete", complete)
    runner.on_progress = pause
    paused = runner.start_review("demo", task_id)
    runner.on_progress = None
    assert paused["status"] == "interrupted" and not calls
    with pytest.raises(ApiError, match="继续审查") as duplicate:
        runner.start_review("demo", task_id)
    assert duplicate.value.http_status == 409
    adapters._forget_profile(paused["modelConfigId"])
    other = adapters.register_session_model("http://localhost:45112/v1", "offline", "")
    with pytest.raises(ApiError, match="继续审查"):
        runner.start_review("demo", task_id)
    for selected in (None, other):
        with pytest.raises(ApiError, match="原有"):
            runner.resume_review("demo", task_id, selected)
    assert not calls and snapshots.load_tasks("demo") == [paused]
    restored = adapters.register_session_model("http://localhost:45111/v1", "offline", "")
    done = runner.resume_review("demo", task_id, restored)
    assert done["status"] == "completed" and calls == [restored]
    assert done["documentVersion"] == paused["documentVersion"] and done["taskId"] == task_id


@pytest.mark.parametrize(("replies", "pause_at", "status"), [
    (["timeout", "ok"], [1], "completed"),
    (["timeout", "timeout", "ok"], [1, 2], "completed"),
    (["timeout", "timeout", "timeout"], [1, 2], "failed"),
    (["timeout", "ok"], [2], "completed"),
    (["ok"], [1], "completed"),
    (["denied"], [1], "failed"),
])
def test_short_text_pauses_before_repairs_and_keeps_attempts_across_restarts(
        setup, monkeypatch, replies, pause_at, status):
    create, runner, snapshots, now = setup
    task_id = create()
    attempts, views = [], []

    def respond(self, model, payload):
        attempts.append(runner._pause.is_set())
        views.append(runner.get_progress("demo", task_id)["progress"])
        now[0] += 2000
        if len(attempts) in pause_at:
            runner.request_interrupt("demo", task_id, "exit")
        reply = replies[len(attempts) - 1]
        if reply == "timeout":
            raise TimeoutError
        if reply == "denied":
            raise adapters.ModelRequestError("HTTP 401")
        return {"content": '{"findings":[]}'}

    monkeypatch.setattr(adapters.LocalModelGateway, "complete", respond)
    task = runner.start_review("demo", task_id)
    for number in pause_at:
        assert task["status"] == "interrupted" and task["progress"]["interruptKind"] == "exit"
        assert not task.get("resultId") and attempts == [False] * number
        assert task["coverage"]["modelReview"]["calls"] == number
        assert snapshots.get_doc_history("demo")[0]["coverage"]["modelReview"]["calls"] == number
        assert task["coverage"]["chapterReview"]["semantic"]["attempts"] == number
        now[0] += 120_000
        runner = Orchestrator(Store(runner.store.root))
        task = runner.resume_review("demo", task_id)
    assert attempts == [False] * len(replies)
    assert all(p["inFlight"] == 1 and p["total"] is p["processed"] is p["unit"] is None for p in views)
    assert [p["retrying"] for p in views] == [0] + [1] * (len(attempts) - 1)
    assert task["status"] == status and task["coverage"]["modelReview"]["calls"] == len(attempts)
    assert task["progress"]["elapsedMs"] == len(attempts) * 2000
    if replies[-1] == "ok" and len(attempts) in pause_at:
        assert task["coverage"]["chapterReview"]["semantic"]["reused"] == 1


@pytest.mark.parametrize("step", ["vision", "semantic"])
@pytest.mark.parametrize("point", ["render", "reserving", "reserved"])
def test_pdf_pause_before_gateway_defers_unsent_request(setup, tmp_path, monkeypatch, step, point):
    from server.ai import pdf_review
    from server.ai.pdf_review import PDFReview, RequestMeter
    create, runner, _, _ = setup
    model = next(iter(adapters._profiles))
    adapters._profiles[model] = adapters._Profile(
        "https://api.deepseek.com/v1/chat/completions", "deepseek-flash", "offline-only",
        remote=True, verified=True,
    )
    source = tmp_path / "pause-render.pdf"
    table = {"kind": "table", "label": "Table 1. Stations", "columns": ["Zone", "Count"],
             "rows": [["North", "11"], ["South", "31"]]}
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=420, height=500)
        page.insert_text((50, 65), "There were 11 stations in the north.")
        page.insert_text((50, 120), table["label"])
        for x in (50, 190, 330):
            page.draw_line((x, 130), (x, 220))
        for y in (130, 160, 190, 220):
            page.draw_line((50, y), (330, y))
        for i, row in enumerate([table["columns"], *table["rows"]]):
            for j, value in enumerate(row):
                page.insert_text((55 + 140 * j, 149 + 30 * i), value)
        pdf.save(source)
    task_id = create(source=source, vision=True)
    render = PDFReview._images
    save = pdf_review.atomic_write_json
    reserve = RequestMeter.reserve
    sent, accepted = [], []

    def maybe_pause(stage):
        if stage == step and not accepted:
            accepted.append(runner.request_interrupt("demo", task_id)["accepted"])

    def pause_render(self, *args):
        images = render(self, *args)
        if point == "render":
            maybe_pause(runner.get_progress("demo", task_id)["progress"]["step"])
        return images

    def pause_reserving(path, data):
        save(path, data)
        if point == "reserving" and data.get("items"):
            maybe_pause(data["items"][-1]["role"])

    def pause_reserved(self, role, *args, **kwargs):
        granted = reserve(self, role, *args, **kwargs)
        if point == "reserved" and granted:
            maybe_pause(role)
        return granted

    def reply(profile, request, timeout, *, pdf_vision=False):
        if pdf_vision and "checkedPages 应为" not in request["messages"][0]["content"]:
            sent.append("vision")
            result = {"pages": [{"id": "U1", "status": "ok", "blocks": [table]}]}
        else:
            sent.append("semantic")
            result = {"findings": [], "checkedPages": [1]}
        return {"content": json.dumps(result)}

    monkeypatch.setattr(PDFReview, "_images", pause_render)
    monkeypatch.setattr(pdf_review, "atomic_write_json", pause_reserving)
    monkeypatch.setattr(RequestMeter, "reserve", pause_reserved)
    monkeypatch.setattr(adapters.LocalModelGateway, "_post", staticmethod(reply))
    task = runner.start_review("demo", task_id)
    assert accepted == [True] and task["status"] == "interrupted"
    assert sent == ([] if step == "vision" else ["vision"])
    retained_reservation = int(point == "reserved")
    assert task["coverage"]["modelReview"]["calls"] == len(sent) + retained_reservation
    assert task["coverage"]["chapterReview"][step]["attempts"] == 0
    assert task["progress"]["step"] == step and task["progress"]["processed"] == 0
    runner = Orchestrator(Store(runner.store.root))
    done = runner.resume_review("demo", task_id)
    assert sent == ["vision", "semantic"]
    assert done["coverage"]["modelReview"]["calls"] == 2 + retained_reservation
    assert done["coverage"]["pdfVision"]["reviewedPages"] == [1]


@pytest.mark.parametrize("role", ["vision", "semantic"])
def test_pause_drains_sent_neighbor_while_deferring_prepared_batch(tmp_path, monkeypatch, role):
    from server.ai.chapters import ReviewPaused, pause_before_request
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "2")
    pause = threading.Event()
    waiting = threading.Barrier(2, timeout=8)
    task = {"projectId": "p", "taskId": "t", "documentVersion": "v", "coverage": {}}
    jobs = [Assignment(n, n, n, None, str(n)) for n in (1, 2)]
    sent = []

    def prepare(item):
        if item.number == 1:
            sent.append(1)
            waiting.wait()
            assert pause.wait(8)
        else:
            waiting.wait()
            pause.set()
            pause_before_request()
            sent.append(2)
        return {"status": "completed", "findings": []}

    dispatcher = ChapterReview(task, tmp_path, lambda *a: None, pause.is_set)
    with pytest.raises(ReviewPaused):
        dispatcher.execute(role, jobs, prepare)
    assert sent == [1] and task["coverage"]["chapterReview"][role]["attempts"] == 1
    pause.clear()

    def resume(item):
        sent.append(item.number)
        return {"status": "completed", "findings": []}

    dispatcher.execute(role, jobs, resume)
    assert sent == [1, 2] and task["coverage"]["chapterReview"][role]["reused"] == 1
