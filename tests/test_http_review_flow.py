"""浏览器 → 内核 → 清单/回看/下载。仅用临时库、合成稿与回环模型响应桩。"""
from __future__ import annotations

from contextlib import contextmanager
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
from pathlib import Path
import sys
from threading import Thread
from urllib.parse import quote, urlencode

from docx import Document
from openpyxl import load_workbook
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.app import make_handler
from server import adapters
sys.path.insert(0, str(Path(__file__).resolve().parent))
import chat_review_fixture as fixed
from server.exporter import SEVEN_COLUMNS
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


PROJECT = "test-browser"
NAME = "合成稿 甲.docx"
SECRET = "simulated-key-never-persist"


@contextmanager
def listen(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            thread.join(timeout=3)


@pytest.fixture
def request_local(tmp_path):
    store = Store(tmp_path / "store")
    results = ResultService(store)
    handler = make_handler(
        SnapshotService(store), Orchestrator(store, result_service=results), result_service=results
    )
    with listen(handler) as port:
        def send(path, data=None, headers=None, expect=200, download=False):
            meta = {"Origin": f"http://127.0.0.1:{port}"}
            if isinstance(data, dict):
                data = json.dumps(data).encode()
                meta["Content-Type"] = "application/json"
            conn = HTTPConnection("127.0.0.1", port, timeout=15)
            try:
                conn.request("POST" if data is not None else "GET", path,
                             body=data, headers={**meta, **(headers or {})})
                response = conn.getresponse()
                body = response.read()
                assert SECRET.encode() not in body
                assert response.status == expect, (path, response.status, body[:300])
                assert response.getheader("Cache-Control") == "no-store"
                return (response.headers, body) if download else json.loads(body)
            finally:
                conn.close()
        send("/api/projects", {"projectId": PROJECT, "name": "交付验证"}, expect=201)
        yield send


def upload(send, text, req, model="", expect=201):
    buf = BytesIO()
    doc = Document()
    doc.add_paragraph(text)
    doc.save(buf)
    return send("/api/reviews/upload", buf.getvalue(), {
        "Content-Type": "application/octet-stream",
        "X-Papercheck-Name": quote(NAME),
        "X-Papercheck-Project": PROJECT,
        "X-Papercheck-Request": req,
        "X-Papercheck-Model": model,
    }, expect=expect)


def review(send, text, req, model=""):
    queued = upload(send, text, req, model)
    assert queued["originalName"] == NAME
    task_id = queued["taskId"]
    task = send("/api/reviews/start", {"projectId": PROJECT, "taskId": task_id})
    assert task["status"] in ("completed", "partial")
    base = f"/api/reviews/{task_id}"
    result = send(f"{base}/results/{task['resultId']}?projectId={PROJECT}&tier=standard")
    assert result["documentVersion"] == queued["documentVersion"]
    assert result["header"]["originalName"] == NAME
    assert result["header"]["tier"] == "standard"
    return base, result


def verify_downloads(send, base, result):
    expected = [(f["id"], f["source"]["excerpt"]) for f in result["findings"]]
    for fmt in ("docx", "xlsx"):
        headers, data = send(base + "/download", {
            "projectId": PROJECT, "resultId": result["resultId"],
            "tier": "standard", "format": fmt,
        }, download=True)
        assert headers.get_content_disposition() == "attachment"
        assert headers.get_filename() == "review." + fmt
        assert int(headers["X-Papercheck-Count"]) == len(expected)
        if fmt == "docx":
            tables = Document(BytesIO(data)).tables
            table, = [t for t in tables if [c.text for c in t.rows[0].cells] == list(SEVEN_COLUMNS)]
            rows = [[cell.text for cell in row.cells] for row in table.rows]
        else:
            workbook = load_workbook(BytesIO(data), read_only=True)
            records = workbook.active.iter_rows(values_only=True)
            rows = [next(r for r in records if r[0] == SEVEN_COLUMNS[0]), *records]
            workbook.close()
        assert list(rows[0]) == list(SEVEN_COLUMNS)
        assert [(r[0], r[4]) for r in rows[1:]] == expected


def test_upload_review_evidence_same_name_revision_and_exports(request_local,monkeypatch):
    send = request_local
    monkeypatch.setattr(adapters,"_profiles",{})
    model = fixed.profile()
    calls = []
    def complete(gateway,config,payload):
        assert config == model
        packet = fixed.read_packet(payload)
        calls.append(packet["targets"][0]["kind"])
        if len(calls) == 1:
            first = packet["units"][0]
            assert first["text"]=="本次复核通过。。"
            item = {"targetId":first["id"],"category":"标点","severity":"Error","minTier":"standard",
                    "source":{"id":first["id"],"quote":"。。"},"related":[],"reason":"连续句号。"}
            return fixed.reply(packet,issues=[first["id"]],findings=[item])
        return fixed.reply(packet)
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",complete)
    base, result = review(send, "本次复核通过。。", "r1",model)
    error = next(f for f in result["findings"] if f["category"] == "标点")
    assert error["severity"] == "Error" and "。。" in error["source"]["excerpt"]
    query = {"projectId": PROJECT, "documentVersion": result["documentVersion"],
             "resultId": result["resultId"], "findingId": error["id"]}
    verify_downloads(send, base, result)

    clean_base, clean = review(send, "本次复核通过。", "r2",model)
    assert clean["findings"] == []
    verify_downloads(send, clean_base, clean)
    assert clean["documentVersion"] != result["documentVersion"]
    history = send(f"/api/projects/{PROJECT}/history")["history"]
    assert {entry["taskId"]: entry["resultId"] for entry in history} == {
        item["taskId"]: item["resultId"] for item in (result, clean)
    }
    ref = send(base + "/evidence?" + urlencode(query))
    assert ref["source"]["found"] and "。。" in ref["source"]["excerpt"]
    assert ref["documentVersion"] == result["documentVersion"]
    bad = dict(query, documentVersion=clean["documentVersion"])
    send(base + "/evidence?" + urlencode(bad), expect=400)
    assert calls==["main","synthesis","main","synthesis"]


def test_same_origin_and_unavailable_session(request_local):
    send = request_local
    rejected = send("/api/model/session", {"model": "test"}, {"Origin": "https://else.invalid"},
                    expect=403)
    assert rejected["error"]["code"] == "origin_denied"
    send("/api/health", headers={"Sec-Fetch-Site": "cross-site"}, expect=403)
    assert send("/api/health")["status"] == "ok"
    for config in ("","rules-only","session-expired"):
        upload(send, "合成文本。", "expired", config,expect=400)
    assert send(f"/api/projects/{PROJECT}/history")["history"] == []


def test_server_session_calls_only_loopback_and_keeps_secret_in_memory(request_local, tmp_path, capsys):
    calls = []

    class Stub(BaseHTTPRequestHandler):
        def do_GET(self):
            assert self.path == "/v1/models"
            assert self.headers["Authorization"] == "Bearer " + SECRET
            data = json.dumps({"data": [{"id": "demo"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            messages = request["messages"]
            if messages == [{"role":"user", "content":"Reply OK."}]:
                response = json.dumps({"choices":[{"message":{"content":"OK"}}]}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)
                return
            packet = json.loads(messages[1]["content"])
            units, target = packet["units"], packet["targets"][0]
            calls.append((self.path,self.headers.get("Authorization"),request["model"],units,target["kind"]))
            item = {"targetId":target["id"],"category":"词语误用","severity":"Warning","minTier":"standard",
                    "source":{"id":units[0]["id"],"quote":"代谢样本"},
                    "related":[], "reason":"该处术语可能与所述采集对象不一致，请核实。"}
            response_data = fixed.answer(packet,issues=[target["id"]],findings=[item]) if target["kind"]=="main" else fixed.answer(packet)
            content = json.dumps(response_data, ensure_ascii=False)
            response = json.dumps({"choices": [{"message": {"content": content}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    send = request_local
    with listen(Stub) as port:
        cfg = send("/api/model/session", {"endpoint": f"http://127.0.0.1:{port}/v1",
                  "model": "demo", "apiKey": SECRET}, expect=201)
        assert cfg["configured"] and cfg["modelConfigId"].startswith("session-")
        assert "apiKey" not in cfg
        base, result = review(send, "本次计划采集代谢样本。", "model", cfg["modelConfigId"])
        assert any("采集对象" in row["reason"] and row["severity"] == "Warning"
                   for row in result["findings"])
        verify_downloads(send, base, result)
        send(f"{base}/results/{result['resultId']}?projectId={PROJECT}&tier=strict")
        assert [c[-1] for c in calls] == ["main","synthesis"]
        assert calls[0][:3] == ("/v1/chat/completions", "Bearer " + SECRET, "demo")
        assert "代谢样本" in str(calls[0][3]) and NAME not in str(calls[0][3])
    captured = capsys.readouterr()
    assert SECRET not in captured.out + captured.err
    for file in tmp_path.rglob("*"):
        if file.is_file():
            assert SECRET.encode() not in file.read_bytes()
