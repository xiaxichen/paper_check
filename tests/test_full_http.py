"""Exercise actual socket and Chat Completions handling, entirely on loopback."""
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sys
from threading import Thread
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from material_cases import word
from test_full_review import MAIN, REF, answer, command, sample, start
from test_material_review import intake
from server import adapters, diagnostic_log as diag
from server.models import ApiError
from server.review_scope import disposition, scope
from server.snapshot import SnapshotService
from server.store import Store, read_json

_PRIVATE_TEXT = "合成稿内专用词脉冲甲乙"
_PRIVATE_RESPONSE = "PROVIDER_PRIVATE_MESSAGE_917"
_ROUTE = "/internal-test-route"
_MODEL = "synthetic-private-model"
_CONFIG = "session-" + "8"*32


@pytest.fixture
def upstream(tmp_path, monkeypatch):
    """Install only a keyless in-memory profile. Do not consult user configuration."""
    peer = SimpleNamespace(mode="ok", bodies=[], errors=[], tasks=[])
    root = tmp_path / "log"
    root.mkdir()
    peer.log = diag.DiagnosticLog(root)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            try:
                assert self.path == _ROUTE + "/chat/completions"
                assert not self.headers.get("Authorization")
                envelope = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                assert envelope["model"] == _MODEL and envelope["stream"] is False
                body = json.loads(envelope["messages"][1]["content"])
                peer.bodies.append(body)
                mode = peer.mode
                if mode == "omit_then_reject":
                    mode = (401 if body.get("validationFeedback") and
                            [r["id"] for r in body["targets"]] == ["R1_12"] else "omit")
                if mode == "truncate_once":
                    mode = "length" if len(peer.bodies) == 1 else "ok"
                status = mode if isinstance(mode, int) else 200
                if status != 200 or mode == "response_json":
                    raw = ("{broken " + _PRIVATE_RESPONSE).encode()
                else:
                    data = answer(body)
                    if mode == "omit":
                        data["receipts"] = [r for r in data["receipts"] if r["id"] != "R1_12"]
                    content = ("{bad " + _PRIVATE_RESPONSE if mode == "invalid_json" else
                               json.dumps(data, ensure_ascii=False))
                    # Even when content happens to parse, finish_reason=length invalidates it.
                    reply = {"choices": [{"finish_reason": "length" if mode == "length" else "stop",
                              "message": {"content": content, "reasoning_content": _PRIVATE_RESPONSE}}]}
                    raw = json.dumps(reply, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except Exception as exc:
                peer.errors.append(exc)

    with HTTPServer(("127.0.0.1", 0), Handler) as httpd:
        endpoint = f"http://127.0.0.1:{httpd.server_port}" + _ROUTE
        profile = replace(adapters._profile(endpoint, _MODEL, ""), verified=True)
        monkeypatch.setattr(adapters, "_profiles", {_CONFIG: profile})
        thread = Thread(target=httpd.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        try:
            yield peer
        finally:
            httpd.shutdown()
            thread.join(timeout=2)
    assert not thread.is_alive() and not peer.errors
    view = peer.log.recent()
    assert not view["unavailable"] and view["writeFailures"] == 0
    logs = json.dumps(view, ensure_ascii=False).encode()
    logs += b"".join(p.read_bytes() for p in peer.log.folder.rglob("*") if p.is_file())
    assert b"model.text" in logs and b"loopback" in logs
    for marker in [_PRIVATE_RESPONSE, _PRIVATE_TEXT, _CONFIG, _MODEL, _ROUTE, MAIN, REF,
                   str(tmp_path), "案例13", "A13:G13", "127.0.0.1", *peer.tasks]:
        assert marker.encode() not in logs


def _prepared(tmp_path, peer, *, with_reference=False):
    files = sample() if with_reference else {MAIN: word("合成稿", [_PRIVATE_TEXT + "。"])}
    service, (task,) = intake(tmp_path, files, [{"main": MAIN, "references": [REF] if with_reference else [],
                                                "modelCallLimit": "all"}], config=_CONFIG)
    args = {"projectId": "pilot", "taskId": task["taskId"]}
    scope_info = scope(service, args)
    with pytest.raises(ApiError):
        start(service, task)
    assert not peer.bodies
    scope(service, {**args, "fingerprint": scope_info["fingerprint"]}, authorize=True)
    assert not peer.bodies
    return service, task


def _run(peer, service, task):
    peer.tasks.append(task["taskId"])
    previous = len(peer.bodies)
    with peer.log.operation("review.start", method="POST") as span:
        result = start(service, task)
    trace = span["traceId"]
    logs = peer.log.recent(trace)["events"]
    transport = [e for e in logs if e["stage"] == "model.text" and e["outcome"] != "started"]
    transport.sort(key=lambda event: event["seq"])
    full = result["coverage"]["fullReview"]
    assert len(transport) == full["calls"] == len(peer.bodies) - previous > 0
    assert all(e["traceId"] == trace and e["provider"] == "loopback" and not e["hasKey"]
               and e["taskRef"] == diag.ref(task["taskId"]) for e in transport)
    path = service.store.cache_dir("pilot") / task["documentVersion"] / "full-receipts.json"
    record = read_json(path)
    assert record["owner"] == task["taskId"] and _PRIVATE_RESPONSE not in str(record)
    assert _PRIVATE_RESPONSE not in str(result)
    history = record["state"]["history"][-len(transport):]
    assert all(h["sent"] and h["diagnostic"] == trace for h in history)
    assert [h["ids"] for h in history] == [
        [r["id"] for r in body["targets"]] for body in peer.bodies[previous:]]
    return result, full, history, transport


@pytest.mark.parametrize("mode, code, phase", [
    (500, "http_500", "headers"), (401, "http_401", "headers"),
    (402, "http_402", "headers"), ("response_json", "response_json", "decode"),
    ("invalid_json", "invalid_json", "validate"), ("length", "truncated", "validate"),
])
def test_socket_fault_keeps_position_and_recovers_from_saved_checkpoint(tmp_path, upstream, mode, code, phase):
    service, task = _prepared(tmp_path, upstream)
    upstream.mode = mode
    result, full, history, transport = _run(upstream, service, task)
    assert result["status"] == "failed" and full["status"] == "partial"
    assert not result.get("resultId") and result["coverage"]["modelReview"]["allRequestsFailed"]
    assert full["groups"]["main"] == dict(total=2, read=2, sent=2,
        returned=0, confirmed=0)
    assert all(h["code"] == code and h["returned"] == (mode == "invalid_json") for h in history)
    assert all(event["upstreamStatus"] == (mode if isinstance(mode, int) else 200)
               and event["phase"] == phase for event in transport)
    if mode != "invalid_json":  # Inner message JSON validation follows successful HTTP decoding.
        assert all(event["code"] == code and event["outcome"] == "failed" for event in transport)
    if mode in (401, 402, 500):
        assert len(transport) == (3 if mode == 500 else 1)
    if mode == "length":
        assert [len(h["ids"]) for h in history[:2]] == [2, 1]
    assert all(item["status"] == "pending" and item["reason"] and item["location"] for item in full["items"])
    assert result["coverage"]["modelReview"]["diagnostic"]["code"] == code

    upstream.mode = "ok"
    reopened = SnapshotService(Store(tmp_path / "store"))
    selected = _CONFIG
    if mode == 401:
        # The previous in-memory model ID expired with the session. A different
        # destination needs separate permission, even if the display name matches.
        old = adapters._profiles.pop(_CONFIG)
        active = "session-" + "7" * 32
        adapters._profiles[active] = replace(old, endpoint=old.endpoint.replace(_ROUTE, "/other"))
        with pytest.raises(ApiError):
            reopened.retry_review("pilot", result["taskId"], "bad", selected, "all")
        assert len(upstream.bodies) == 1
        adapters._profiles[active] = old
        selected = active
    retry, made = reopened.retry_review("pilot", result["taskId"], "retry", selected, "all")
    assert made and retry["sourceSha256"] == result["sourceSha256"]
    # A fresh round requires its own authorization, including after a network failure.
    args = {"projectId": "pilot", "taskId": retry["taskId"]}
    before = len(upstream.bodies)
    with pytest.raises(ApiError):
        start(reopened, retry)
    assert before == len(upstream.bodies)
    scope(reopened, dict(args, fingerprint=scope(reopened, args)["fingerprint"]), authorize=True)
    fixed, review, repaired, _ = _run(upstream, reopened, retry)
    assert fixed["status"] == "completed" and review["status"] == "complete"
    assert review["groups"]["main"]["confirmed"] == 2
    assert all(h["returned"] and h["code"] == "ok" for h in repaired)
    assert reopened.store.verify_task_ownership("pilot", task["taskId"])["status"] == "failed"


def test_real_length_reason_splits_then_finishes(tmp_path, upstream):
    service, task = _prepared(tmp_path, upstream)
    upstream.mode = "truncate_once"
    result, full, history, transport = _run(upstream, service, task)
    assert result["status"] == "completed" and full["groups"]["main"]["confirmed"] == 2
    assert history[0]["code"] == transport[0]["code"] == "truncated"
    assert [h["ids"] for h in history[:3]] == [["U1", "U2"], ["U1"], ["U2"]]
    assert not history[0]["returned"] and all(h["returned"] for h in history[1:])


@pytest.mark.parametrize("mode", ["omit", "omit_then_reject"])
def test_real_http_success_missing_one_pair_never_replays_confirmed_targets(tmp_path, upstream, mode):
    service, task = _prepared(tmp_path, upstream, with_reference=True)
    upstream.mode = mode
    result, full, history, _ = _run(upstream, service, task)
    assert result["status"] == full["status"] == "partial"
    first = next(i for i, h in enumerate(history) if "R1_12" in h["ids"])
    assert history[first]["returned"] and history[first]["code"] == "receipt"
    assert all(h["code"] == "ok" for h in history[:first])
    assert full["groups"]["main"]["confirmed"] == 16
    assert full["groups"]["material"]["confirmed"] == 15
    assert full["groups"]["relation"]["confirmed"] == 14
    pair = next(item for item in full["items"] if item["id"] == "R1_12")
    assert pair["status"] == "pending" and "A13:G13" in pair["location"]
    assert any(r["id"] == "U13" and r["position"] == "表 2 第 5 行" for r in upstream.bodies[first]["context"])
    assert history[first + 1]["ids"] == ["R1_12"]
    if mode == "omit_then_reject":
        assert len(history) == first + 2 and history[-1]["code"] == "http_401"
    upstream.mode = "ok"
    reopened = SnapshotService(Store(tmp_path / "store"))
    retry = disposition(reopened, command(result, "repair"))
    fixed, review, repaired, _ = _run(upstream, reopened, retry)
    assert fixed["status"] == "completed" and review["groups"]["relation"]["confirmed"] == 15
    assert repaired[0]["ids"] == ["R1_12"]
    assert all(k == "R1_12" or (mode == "omit_then_reject" and k.startswith("S"))
               for h in repaired for k in h["ids"])
