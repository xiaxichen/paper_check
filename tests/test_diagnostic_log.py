"""Exercise the rotating journal, request attribution, safe reader and desktop access."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import http.client
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sys
import threading
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import app, diagnostic_log as diag, model_settings
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


SECRET = "sk-synthetic-private-credential"
HIDDEN = "只有模拟文稿和接口消息才有的标记"


def test_readback_is_bounded_and_filters_unknown_fields_again(tmp_path):
    journal = diag.DiagnosticLog(tmp_path)
    with journal.operation("model.test", method="POST") as op:
        with diag.step("model.catalog", url=HIDDEN, model=SECRET, count=5, code=HIDDEN,
                       storage=SECRET, hasKey=True, profileRef=SECRET) as info:
            info.update(apiKey=SECRET, body=HIDDEN, headers={"Authorization": SECRET})
    path = journal.folder / "events.jsonl"
    data = path.read_text()
    assert HIDDEN not in data and SECRET not in data and "Authorization" not in data
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600
        assert journal.folder.stat().st_mode & 0o777 == 0o700
    events = journal.recent()["events"]
    assert len(events) == 4 and [e["seq"] for e in events] == [4, 3, 2, 1]
    assert events[1]["hasKey"] and events[1]["count"] == 5
    assert events[1]["spanId"] == events[2]["spanId"]
    assert all(e["traceId"] == op["traceId"] for e in events)
    with path.open("ab") as f:
        f.write(json.dumps({**events[0], "model": SECRET, "extra": HIDDEN, "code":SECRET}).encode()+b"\n")
        f.write(b'{"key":"'+SECRET.encode()+b'"}\n\xff\xfe\n{"unfinished":')
    read = diag.DiagnosticLog(tmp_path).recent()
    assert len(read["events"]) == 5
    assert SECRET not in json.dumps(read) and HIDDEN not in json.dumps(read,ensure_ascii=False)
    assert all(e["version"] and e["timestamp"].endswith("Z") for e in read["events"])
    after_crash = diag.DiagnosticLog(tmp_path)
    with after_crash.operation("service.start") as op:
        pass
    assert [e["outcome"] for e in after_crash.recent(op["traceId"])["events"]] == ["ok","started"]


def test_short_cross_process_contention_is_retried(tmp_path,monkeypatch):
    log = diag.DiagnosticLog(tmp_path)
    real_lock = diag.file_lock
    calls = []

    @contextmanager
    def busy_then_available(path):
        calls.append(path)
        if len(calls) in (1,2,5):
            raise BlockingIOError()
        with real_lock(path):
            yield

    monkeypatch.setattr(diag,"file_lock",busy_then_available)
    with log.operation("model.test"):
        pass
    history = log.recent()
    assert len(calls) == 6 and not history["unavailable"] and not history["writeFailures"]
    assert len(diag.DiagnosticLog(tmp_path).recent()["events"]) == 2


@pytest.mark.skipif(os.name != "posix",reason="POSIX permissions")
@pytest.mark.parametrize("name",["events.jsonl","events.3.jsonl"])
def test_public_files_rejected_before_rotation_or_read(tmp_path,name):
    log = diag.DiagnosticLog(tmp_path,max_bytes=600)
    log.folder.mkdir(mode=0o700)
    paths = [log.folder / n for n in ("events.jsonl","events.3.jsonl")]
    for p in paths:
        p.write_bytes(b"old"*180)
        p.chmod(0o644 if p.name==name else 0o600)
    with log.operation("model.session"):
        pass
    report = log.recent()
    assert report["writeFailures"] == 2 and report["unavailable"]
    assert all(p.read_bytes() == b"old"*180 for p in paths)
    assert not (log.folder / "events.1.jsonl").exists()


def test_rotation_and_restart_across_files(tmp_path):
    log = diag.DiagnosticLog(tmp_path,max_bytes=1100)
    ids = []
    for _ in range(20):
        with log.operation("model.session", method="POST") as operation:
            ids.append(operation["traceId"])
            with diag.step("profile.index"):
                pass
    files = list(log.folder.glob("*.jsonl"))
    assert len(files) == diag.FILE_COUNT and all(f.stat().st_size <= log.max_bytes for f in files)
    assert not log.recent(ids[0])["events"]
    restored = diag.DiagnosticLog(tmp_path,max_bytes=1100)
    last = restored.recent(ids[-1])
    assert len(last["events"]) == 4 and not last["truncated"]
    assert all(e["traceId"] == ids[-1] for e in last["events"])
    short = restored.recent(limit=3)
    assert short["truncated"] and len(short["events"]) == 3
    assert short["events"] == last["events"][:3]


def test_threads_and_same_root_instances_do_not_mix_traces(tmp_path):
    journals = [diag.DiagnosticLog(tmp_path),diag.DiagnosticLog(tmp_path)]
    def operation(number):
        with journals[number % 2].operation("review.start", method="POST") as request:
            with diag.context(batch=number), diag.step("review.batch"):
                pass
        return request["traceId"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        ids = list(pool.map(operation,range(1,31)))
    assert len(set(ids)) == 30
    events = journals[0].recent()["events"]
    assert len(events) == 120
    assert not any(j.recent()["writeFailures"] for j in journals)
    for n,trace in enumerate(ids,1):
        assert [e["batch"] for e in events if e["traceId"] == trace and e.get("batch")] == [n,n]


def test_no_logging_failure_masks_the_original_exception(tmp_path, monkeypatch):
    log = diag.DiagnosticLog(tmp_path)
    monkeypatch.setattr(log,"_append",Mock(side_effect=PermissionError(SECRET)))
    with pytest.raises(ValueError,match=HIDDEN), log.operation("model.test"):
        with diag.step("credential.read",storage="keychain"):
            raise ValueError(HIDDEN)
    data = log.recent()
    assert data["writeFailures"] == 4
    assert [e["outcome"] for e in data["events"]] == ["failed","failed","started","started"]
    assert SECRET not in str(data) and HIDDEN not in str(data)
    assert not list(log.folder.glob("*.jsonl"))


@pytest.mark.skipif(os.name != "posix", reason="macOS filesystem links and modes")
@pytest.mark.parametrize("kind",["directory","file","archive","hardlink","lock","public"])
def test_journal_refuses_unsafe_destinations(tmp_path,kind):
    log = diag.DiagnosticLog(tmp_path)
    other = tmp_path / "elsewhere"
    other.mkdir()
    original = other / "private.txt"
    original.write_text(HIDDEN)
    if kind == "directory":
        log.folder.symlink_to(other, target_is_directory=True)
    else:
        log.folder.mkdir(mode=0o700)
        if kind == "hardlink":
            os.link(original,log.folder/"events.jsonl")
        elif kind == "public":
            log.folder.chmod(0o755)
        else:
            name = {"lock":"journal.lock","archive":"events.2.jsonl","file":"events.jsonl"}[kind]
            (log.folder/name).symlink_to(original)
    with log.operation("model.test"):
        pass
    data = log.recent()
    assert data["writeFailures"] == 2 and len(data["events"]) == 2
    assert HIDDEN not in str(data) and original.read_text() == HIDDEN
    assert list(other.iterdir()) == [original]


@contextmanager
def desktop(tmp_path):
    store = Store(tmp_path)
    snapshot,results = SnapshotService(store),ResultService(store)
    token = secrets.token_hex(32)
    handler = app.make_handler(snapshot,Orchestrator(store,results),result_service=results,desktop_session=token)
    with ThreadingHTTPServer(("127.0.0.1",0),handler) as server:
        thread = threading.Thread(target=server.serve_forever,args=(0.01,),daemon=True)
        thread.start()
        def send(path,body=None,auth=True,**extra):
            headers = {"Cookie":"pc_session="+token} if auth else {}
            conn = http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=3)
            try:
                conn.request("GET" if body is None else "POST",path,
                             None if body is None else json.dumps(body),{**headers,**extra})
                r = conn.getresponse()
                return r.status,r.headers,json.loads(r.read())
            finally:
                conn.close()
        try:
            yield send,token
        finally:
            server.shutdown()
            thread.join()
            handler.material_batches.close()


def test_private_access_trace_filter_and_local_failure(tmp_path,monkeypatch):
    with desktop(tmp_path) as (send, token):
        assert send("/api/diagnostics",auth=False)[0] == 403
        assert send("/api/diagnostics",Origin="https://else.invalid")[0] == 403
        assert send("/api/health",auth=False)[0] == 200
        assert send("/api/diagnostics")[2]["events"] == []
        for key in ("?traceId=", "?traceId=../../private", "?file=events.jsonl",
                    "?traceId="+"a"*16+"&traceId="+"b"*16):
            assert send("/api/diagnostics"+key)[0] == 400
        monkeypatch.setattr(model_settings.SavedModels,"configure",Mock(side_effect=RuntimeError(SECRET+HIDDEN)))
        status,headers,error = send("/api/model/test?key="+SECRET,{"apiKey":SECRET},
                                    **{"X-Papercheck-Trace": "a"*16})
        trace = headers["X-Papercheck-Trace"]
        assert status==500 and error["error"]["code"]=="internal_error" and trace!="a"*16
        assert re.fullmatch(r"[0-9a-f]{16}",trace)
        assert send("/api/"+SECRET)[0]==404
        status,headers,data = send("/api/diagnostics?traceId="+trace)
        assert status==200 and headers["Cache-Control"]=="no-store"
        assert len(data["events"])==2 and all(e["traceId"]==trace for e in data["events"])
        end = data["events"][0]
        assert end["errorType"]=="RuntimeError" and end["localStatus"]==500
        assert end["outcome"]=="failed" and end["code"]=="internal_error"
        assert "upstreamStatus" not in end and end["component"]=="app"
        before = send("/api/diagnostics")[2]
        assert len(before["events"])==4 and before==send("/api/diagnostics")[2]
        raw = (tmp_path/"diagnostics/events.jsonl").read_text()
        for value in (str(tmp_path),token,SECRET,HIDDEN,"apiKey","Cookie"):
            assert value not in raw+str(before)


@pytest.mark.parametrize("catalog_status,probe_status",[(500,None),(200,500),(200,200)])
def test_persisted_trace_distinguishes_the_two_upstream_steps(tmp_path,monkeypatch,catalog_status,probe_status):
    # Fake the upstream HTTPS transport only. Keep the real desktop HTTP server.
    replies = []
    for status in (catalog_status,probe_status):
        if status is None:
            continue
        r = Mock(status=status,length=None)
        r.read.return_value = json.dumps({"data":[{"id":"deepseek-flash"}]} if not replies else
            {"choices":[{"message":{"content":HIDDEN}}]}).encode()
        replies.append(r)
    provider = Mock()
    provider.getresponse.side_effect = replies
    monkeypatch.setattr(http.client,"HTTPSConnection",Mock(return_value=provider))
    with desktop(tmp_path) as (send, token):
        status,headers,body = send("/api/model/test",dict(endpoint="https://api.deepseek.com/v1",
                                  apiKey=SECRET,model="deepseek-flash"))
        trace = headers["X-Papercheck-Trace"]
        assert status == (200 if probe_status==200 else 400)
        status2,_,data = send("/api/diagnostics?traceId="+trace)
        assert status2==200 and provider.request.call_count == len(replies)
        for value in (SECRET,HIDDEN,token,"Reply OK."):
            assert value not in str(data)
    after = diag.DiagnosticLog(tmp_path).recent(trace)
    assert after["events"] == data["events"]
    steps = {e["stage"]:e for e in data["events"] if e["outcome"]!="started"}
    assert steps["request"]["localStatus"]==status
    assert steps["model.catalog"]["upstreamStatus"] == catalog_status
    if probe_status is None:
        assert "model.probe" not in steps and "读取模型列表" in body["error"]["message"]
    else:
        assert steps["model.probe"]["upstreamStatus"] == probe_status
        if probe_status==500:
            assert "测试模型回复" in body["error"]["message"]
