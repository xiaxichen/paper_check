"""Exercise the actual review pipeline with temporary data and synthetic HTTP replies."""
from collections import Counter
from dataclasses import replace
import json
from pathlib import Path
import socket
import sys
import threading
from unittest.mock import Mock

import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from material_cases import examples
from test_chapters import workspace
import test_http_review_flow as http_flow
from test_material_review import intake, queue, await_idle
from server import adapters, diagnostic_log as diag
from server.ai.chapters import ReviewPaused


SECRET = "sk-synthetic-never-record"
PRIVATE = "仅用于断言日志脱敏"
RESPONSE = json.dumps({"choices": [{"message": {"content": '{"findings":[]}',
                                              "reasoning_content": PRIVATE}}]}).encode()
request_local = http_flow.request_local


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setattr(adapters, "_profiles", {})
    for name in ("PAPERCHECK_BASE_URL", "PAPERCHECK_API_KEY", "PAPERCHECK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "logs"
    folder.mkdir()
    journal = diag.DiagnosticLog(folder)
    yield journal
    report = journal.recent()
    assert report["writeFailures"] == 0 and not report["unavailable"]
    exposed = json.dumps(report, ensure_ascii=False).encode()
    exposed += b"".join(p.read_bytes() for p in folder.rglob("*") if p.is_file())
    for value in (SECRET, PRIVATE, str(tmp_path), "CL-101", "PK-202", "本次研究最终纳入",
                  "data:image/png", "device.docx", "附表.xlsx", "private-path"):
        assert value.encode() not in exposed


def events(log, stage):
    return [e for e in log.recent()["events"] if e.get("stage") == stage
            and e.get("outcome") in ("ok", "failed", "partial", "skipped", "cancelled")]


def verified_transport_profile():
    # Synthetic responses never leave the patched in-memory HTTP transport.
    identifier = fixed.profile()
    adapters._activate_profile(identifier, adapters._Profile(
        "https://example.invalid/private-path/chat/completions", "example", "", remote=True, verified=True))
    return identifier


def fake_transport(monkeypatch, respond):
    class Connection:
        def __init__(self, *args, **kwargs):
            self.response = Mock(status=200, length=None)
            self.response.read.return_value = RESPONSE

        def request(self, verb, path, *, body, headers):
            assert verb == "POST"
            request = json.loads(body)
            content = request["messages"][-1]["content"]
            packet = json.loads(content) if isinstance(content, str) else {}
            if packet.get("targets"):
                self.response.read.return_value = json.dumps({"choices":[{"message":{
                    **fixed.reply(packet),"reasoning_content":PRIVATE}}]}).encode()
            respond(self.response, request)

        def getresponse(self):
            return self.response

        def close(self):
            pass

    monkeypatch.setattr(adapters.http.client, "HTTPSConnection", Connection)


def test_review_retries_have_independent_batch_context(log, tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "3")
    profile = verified_transport_profile()
    task, runner, _ = workspace(tmp_path, profile, 230)
    lock = threading.Lock()
    counts = Counter()

    def reply(response, body):
        packet = json.loads(body["messages"][1]["content"])
        first = packet["targets"][0]["id"]
        with lock:
            counts[first] += 1
            attempt = counts[first]
        if attempt == 1 and first == "U65":
            response.status = 500

    fake_transport(monkeypatch, reply)
    with log.operation("review.start", method="POST"):
        finished = runner.start_review("local", task["taskId"])
    assert finished["status"] == "completed", finished.get("failureReason")
    assert {k:v for k,v in counts.items() if k.startswith("U")} == {"U1":1,"U65":2,"U129":1,"U193":1}
    assert any(k.startswith("S1") for k in counts)
    task_event, = events(log, "review.task")
    requests = events(log, "model.text")
    batches = [e for e in events(log, "review.batch") if e["role"] == "semantic"]
    expected = [(n,2 if n==3 else 1,"failed" if n==2 else "ok") for n in range(1, sum(counts.values())+1)]
    for rows in (requests, batches):
        assert sorted((e["batch"], e["attempt"], e["outcome"]) for e in rows) == expected
        assert all(e["unit"] == "semantic" and e.get("workers",1) == 1 for e in rows)
        assert all(e["traceId"] == task_event["traceId"] and e["taskRef"] == diag.ref(task["taskId"])
                   and e["profileRef"] == diag.ref(profile) and e["durationMs"] >= 0 for e in rows)
        error, = (e for e in rows if e["outcome"] == "failed")
        assert error.get("code") == "http_500", error
    assert all(e["timeoutMs"] == adapters._PDF_TIMEOUT_SECONDS * 1000 for e in requests)
    assert [(e["phase"], e["upstreamStatus"]) for e in requests if e["outcome"] == "failed"] == [("headers", 500)]
    assert task_event["status"] == "completed" and task_event["count"] == len(finished["findings"])
    assert {e["unit"] for e in events(log, "review.unit")} == {"semantic"}
    assert task["taskId"] not in str(log.recent()) and profile not in str(log.recent())


def test_multi_report_handoff_keeps_trace_after_start_response(log, tmp_path, monkeypatch):
    profile = verified_transport_profile()
    release = threading.Event()

    def reply(response, body):
        if "PK-202" in body["messages"][1]["content"]:
            assert release.wait(8)

    fake_transport(monkeypatch, reply)
    selection = [
        {"main":"01-临床/临床试验报告.docx","references":["01-临床/附表.xlsx","共用/共用说明.docx"]},
        {"main":"02-药理/群体药代动力学报告.pdf","references":["02-药理/附表.xlsx","共用/共用说明.docx"]},
    ]
    service, tasks = intake(tmp_path, examples(), selection, config=profile)
    assert [r["materials"]["main"] for r in tasks] == [r["main"] for r in selection]
    reports = queue(service)
    try:
        with log.operation("review.start", method="POST"):
            reports.invoke("pilot", tasks[0]["taskId"])
    finally:
        release.set()
        await_idle(reports)
    task_rows = events(log, "review.task")
    assert len(task_rows) == 2 and all(e["outcome"] == "ok" for e in task_rows)
    assert len({e["traceId"] for e in task_rows}) == 1
    refs = {diag.ref(task["taskId"]) for task in tasks}
    assert {e["taskRef"] for e in task_rows} == refs
    assert {e["taskRef"] for e in events(log, "model.text")} == refs


@pytest.mark.parametrize("status,code,attempts", [(500, "http_500", 3), (200, "invalid_json", 3)])
def test_distinguish_http_failure_from_unusable_model_text(log, tmp_path, monkeypatch, status, code, attempts):
    config = verified_transport_profile()
    task, runner, _ = workspace(tmp_path, config)
    responses = []

    def reply(response, body):
        response.status = status
        response.read.return_value = json.dumps({"choices": [{"message": {"content": PRIVATE}}]}).encode()
        responses.append(response)

    fake_transport(monkeypatch, reply)
    with log.operation("review.start", method="POST"):
        result = runner.start_review("local", task["taskId"])
    assert result["status"] == "failed" and len(responses) == attempts
    assert all(r.read.call_count == (1 if status == 200 else 0) for r in responses)
    requests = events(log, "model.text")
    assert len(requests) == attempts
    assert all(e["upstreamStatus"] == status and e["outcome"] == ("ok" if status == 200 else "failed")
               for e in requests)
    assert sorted(e["attempt"] for e in requests) == list(range(1, attempts + 1))
    for stage in ("review.task", "review.unit", "review.batch"):
        rows = [e for e in events(log, stage) if e.get("unit", "semantic") == "semantic"]
        assert len(rows) == (attempts if stage == "review.batch" else 1)
        assert all(e["outcome"] == "failed" and e.get("code") == code for e in rows), (stage, rows)


def test_http_review_log_can_revisit_just_one_failed_attempt_chain(request_local, monkeypatch):
    monkeypatch.setattr(adapters, "_profiles", {})
    profile = verified_transport_profile()
    fake_transport(monkeypatch, lambda response, _: setattr(response, "status", 500))
    queued = http_flow.upload(request_local, PRIVATE, "log-review", profile)
    ids = {key: queued[key] for key in ("taskId", "projectId")}
    result = request_local("/api/reviews/start", ids)
    assert result["status"] == "failed"
    rows = request_local("/api/diagnostics")["events"]
    task, = (e for e in rows if e["stage"] == "review.task" and e["outcome"] == "failed")
    trace = request_local("/api/diagnostics?traceId=" + task["traceId"])["events"]
    assert {e["action"] for e in trace} == {"review.start"}
    assert {e["traceId"] for e in trace} == {task["traceId"]}
    upstream = [e for e in trace if e["stage"] == "model.text" and e["outcome"] == "failed"]
    assert sorted(e["attempt"] for e in upstream) == [1, 2, 3]
    assert all(e["upstreamStatus"] == 500 for e in upstream)
    for secret in (PRIVATE, SECRET, "private-path", http_flow.NAME, profile, ids["taskId"], ids["projectId"]):
        assert secret not in repr(rows)


def envelope():
    return {"messages": [{"role": "system", "content": PRIVATE},
                         {"role": "user", "content": json.dumps({"units": [{"id": "U1", "text": PRIVATE}]})}]}


@pytest.mark.parametrize("payload,phase,code", [
    (TimeoutError(PRIVATE), "read", "timeout"),
    (ConnectionResetError(PRIVATE), "read", "disconnected"),
    (PRIVATE.encode(), "decode", "response_json"),
    (b'{"choices":[]}', "validate", "missing_choices"),
])
def test_review_response_failure_phase(log, monkeypatch, payload, phase, code):
    config = verified_transport_profile()

    def reply(response, body):
        if isinstance(payload, Exception):
            response.read.side_effect = payload
        else:
            response.read.return_value = payload

    fake_transport(monkeypatch, reply)
    with pytest.raises(adapters.ModelRequestError), log.operation("review.start", method="POST"):
        adapters.LocalModelGateway().complete(config, envelope())
    row, = events(log, "model.text")
    assert (row["outcome"], row["upstreamStatus"], row["phase"], row["code"]) == ("failed", 200, phase, code)


def test_lazy_socket_error_precedes_http_response(log, monkeypatch):
    config = verified_transport_profile()

    def reject(response, body):
        raise socket.gaierror(PRIVATE)

    fake_transport(monkeypatch, reject)
    with pytest.raises(adapters.ModelRequestError), log.operation("review.start", method="POST"):
        adapters.LocalModelGateway().complete(config, envelope())
    row, = events(log, "model.text")
    assert (row["phase"], row["errorType"], row["code"]) == ("connect", "gaierror", "connection")
    assert "upstreamStatus" not in row


def test_review_vision_only_records_image_count(log, monkeypatch):
    config = adapters.register_session_model("https://api.deepseek.com/v1", "deepseek-flash", SECRET)
    adapters._activate_profile(config, replace(adapters._resolve(config), verified=True))
    fake_transport(monkeypatch, lambda response, body: None)
    with pymupdf.open() as doc:
        image = doc.new_page(width=160, height=160).get_pixmap().tobytes("png")
    with log.operation("review.start", method="POST"):
        adapters.LocalModelGateway().complete_pdf(config, envelope(), [image, image])
    row, = events(log, "model.vision")
    assert row["profileRef"] == diag.ref(config)
    assert row["imageCount"] == 2 and row["timeoutMs"] == adapters._PDF_TIMEOUT_SECONDS * 1000
    assert row["outcome"] == "ok" and row["upstreamStatus"] == 200
    assert not events(log, "model.text")


def test_pause_checkpoint_and_normal_resume_are_distinguishable(log, tmp_path, monkeypatch):
    task, runner, _ = workspace(tmp_path, fixed.profile())

    def pause(gateway, config, payload):
        raise ReviewPaused()

    monkeypatch.setattr(adapters.LocalModelGateway, "complete", pause)
    with log.operation("review.start", method="POST"):
        stopped = runner.start_review("local", task["taskId"])
    assert stopped["status"] == "interrupted"
    paused, = events(log, "review.pause")
    first, = events(log, "review.task")
    assert paused["taskRef"] == first["taskRef"] == diag.ref(task["taskId"])
    assert paused["outcome"] == "ok" and first["outcome"] == "cancelled"
    monkeypatch.setattr(adapters.LocalModelGateway, "complete", fixed.clear)
    with log.operation("review.resume", method="POST"):
        resumed = runner.resume_review("local", task["taskId"])
    assert resumed["status"] == "completed"
    latest, prior = events(log, "review.task")
    assert latest["outcome"] == "ok" and prior["outcome"] == "cancelled"
    assert latest["taskRef"] == prior["taskRef"] and latest["traceId"] != prior["traceId"]
