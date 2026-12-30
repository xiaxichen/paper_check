"""Recover from interruption between task commit and history indexing on each creation route."""
from pathlib import Path
import sys
from urllib.parse import quote

from docx import Document
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters
from server.store import Store
from test_http_review_flow import PROJECT, request_local


@pytest.mark.parametrize("route", ["upload", "create", "retry"])
def test_http_replay_repairs_only_missing_history(route, tmp_path, request_local, monkeypatch):
    send = request_local
    store = Store(tmp_path / "store")
    source = tmp_path / "合成稿.docx"
    doc = Document()
    doc.add_paragraph("合成记录供历史索引恢复测试。")
    doc.save(source)
    data = source.read_bytes()
    monkeypatch.setattr(adapters, "_profiles", {})
    from chat_review_fixture import profile,clear
    model=profile("http://127.0.0.1:48100/v1","isolated")
    calls = []
    def simulated(gateway, config, body):
        calls.append(config)
        return clear(gateway,config,body)
    monkeypatch.setattr(adapters.LocalModelGateway, "complete", simulated)
    # A failed predecessor and a later task must keep their own states and ordering.
    draft = {"projectId": PROJECT, "file": str(source), "modelConfigId": model}
    previous = send("/api/reviews", {**draft, "requestId": "earlier"}, expect=201)
    previous.update(status="failed", failureReason="合成失败回执")
    store.replace_task(PROJECT, previous)
    prior_history = store.load_doc_history(PROJECT)
    body = {"projectId": PROJECT, "requestId": "interrupted-write", "modelConfigId": model}

    def submit(expect):
        if route == "upload":
            return send("/api/reviews/upload", data, {
                "Content-Type": "application/octet-stream", "X-Papercheck-Project": PROJECT,
                "X-Papercheck-Name": quote(source.name), "X-Papercheck-Request": body["requestId"],
                "X-Papercheck-Model": model,
            }, expect=expect)
        if route == "create":
            return send("/api/reviews", {**body, "file": str(source)}, expect=expect)
        return send("/api/reviews/retry", {**body, "taskId": previous["taskId"]}, expect=expect)

    committed = []
    def fail_index(self, project, history):
        # The task and snapshot must already be durable when the index is attempted.
        row = next(t for t in self.load_tasks(project) if t["requestId"] == body["requestId"])
        assert row["taskId"] == history[-1]["taskId"]
        assert row["status"] == "queued" and Path(row["snapshotPath"]).read_bytes() == data
        committed.append(row)
        raise OSError("synthetic interrupted history write")

    with monkeypatch.context() as patch:
        patch.setattr(Store, "save_doc_history", fail_index)
        error = submit(500)["error"]
        assert error["code"] == "io_error" and "历史索引" in error["message"]
    task, = committed
    assert store.load_doc_history(PROJECT) == prior_history
    assert not calls
    # The task may have progressed since the interrupted response.
    finished = send("/api/reviews/start", {"projectId": PROJECT, "taskId": task["taskId"]})
    assert finished["status"] == "completed" and calls == [model,model]
    later = send("/api/reviews", {**draft, "requestId": "later"}, expect=201)
    original_tasks = store.tasks_path(PROJECT).read_bytes()
    original_snapshots = set(store.snapshots_dir(PROJECT).iterdir())
    for _ in range(2):
        assert submit(200) == finished
        rows = send(f"/api/projects/{PROJECT}/history")["history"]
        assert [r["taskId"] for r in rows] == [previous["taskId"], task["taskId"], later["taskId"]]
        assert [r["status"] for r in rows] == ["failed", "completed", "queued"]
        assert rows[1]["resultId"] == finished["resultId"]
        assert rows[1]["modelConfigId"] == model and rows[1]["modelIdentity"]["model"] == "isolated"
    assert store.tasks_path(PROJECT).read_bytes() == original_tasks
    assert set(store.snapshots_dir(PROJECT).iterdir()) == original_snapshots
    assert store.load_doc_history(PROJECT)[0] == prior_history[0]
    assert len(store.load_doc_history(PROJECT)) == 3
    assert source.read_bytes() == data and calls == [model,model]
