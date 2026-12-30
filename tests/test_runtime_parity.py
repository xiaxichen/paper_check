"""Production runtime regressions. No optional PDF layout model or non-local connection."""
from http.server import ThreadingHTTPServer
import http.client
import json
from pathlib import Path
import secrets
import sys
import threading

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.adapters import LocalToolPermissionBroker, ModelRequestError
from server.app import make_handler
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.pdfparse import PDFParseEngine, PageIndex
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def test_both_horizontal_rule_tables_without_optional_layout(tmp_path,monkeypatch):
    path = Path(__file__).resolve().parents[1]/"tests/fixtures/lighting/园区照明跟踪报告-A.pdf"
    store=Store(tmp_path)
    engine=PDFParseEngine(store)
    with pymupdf.open(path) as pdf:
        page=pdf[1]
        record=PageIndex(pageNo=2,width=page.rect.width,height=page.rect.height)
        record.textLines=engine._extract_page_text(page,2)
        assert not record.tables and not record.ocr
        engine._layout(page,record)
        assert [t.tableLabel for t in record.tables]==["1","2"]
        assert [t.data[-1] for t in record.tables]==[["合计","108","84"],["合计","10,800","9,000"]]
        assert record.lineNumbersReliable
        assert next(l for l in record.textLines if "108 台" in l.text).bodyLineNo==5
        table=record.tables[0]
        bbox=table.cellBboxes[4][1]
        assert "108" in page.get_textbox(pymupdf.Rect(*[bbox[k] for k in ("x0","y0","x1","y1")]))
        # Repeating the layout pass must never duplicate the same two tables.
        engine._layout(page,record)
        assert len(record.tables)==2


def test_desktop_rejects_unrelated_clients_and_never_returns_session_in_body(tmp_path):
    app=Path(__file__).resolve().parents[1]/"papercheck/frontend"
    secret=secrets.token_hex(32)
    store=Store(tmp_path)
    handler=make_handler(SnapshotService(store),Orchestrator(store),app,ResultService(store),desktop_session=secret)
    with ThreadingHTTPServer(("127.0.0.1",0),handler) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True)
        thread.start()
        def get(path,expected,headers=None):
            client=http.client.HTTPConnection("127.0.0.1",server.server_port,timeout=4)
            try:
                client.request("GET",path,headers=headers or {})
                response=client.getresponse()
                assert response.status==expected
                assert secret.encode() not in response.read()
                return response.headers
            finally:
                client.close()
        try:
            get("/api/health",200)
            get("/api/projects",403)
            get("/api/model/profiles",403)
            get("/",403)
            get("/",403,{"X-Papercheck-Desktop":"incorrect"})
            h=get("/",200,{"X-Papercheck-Desktop":secret})
            assert "SameSite=Strict" in h["Set-Cookie"] and "HttpOnly" in h["Set-Cookie"]
            session={"Cookie":h["Set-Cookie"].split(";")[0]}
            get("/api/projects",200,session)
            get("/api/projects",403,{**session,"Origin":"http://localhost:9999"})
            get("/api/projects",403,{**session,"Sec-Fetch-Site":"cross-site"})
            get("/app.js",200,session)
            get("/api/model/profiles",403,{"Cookie":"pc_session="+secrets.token_hex(32)})
        finally:
            server.shutdown()
            thread.join(5)


@pytest.mark.parametrize("row",[
    {"id":"U1","text":"本文","path":"/unexpected"},
    {"id":"other-task","text":"本文"},
    {"id":"U1","text":"a"*12001},
    {"id":"U1","text":["file"]},
])
def test_inference_accepts_only_local_text_ids(row):
    data={"units":[row]}
    message={"messages":[{"role":"system","content":"审稿"},{"role":"user","content":json.dumps(data)}]}
    with pytest.raises(ModelRequestError):
        LocalToolPermissionBroker.check_inference(message)
    message["messages"][1]["content"]=json.dumps({"units":[{"id":"U11","text":"本文"}]})
    LocalToolPermissionBroker.check_inference(message)
    with pytest.raises(ModelRequestError):
        LocalToolPermissionBroker.check_inference({**message,"tools":[]})


def test_decline_nonmatching_snapshot_before_parse_or_inference(tmp_path,monkeypatch):
    w=Document()
    w.add_paragraph("已授权的合成稿。")
    path=tmp_path/"original.docx"
    w.save(path)
    store=Store(tmp_path/"store")
    svc=SnapshotService(store)
    svc.create_project("local")
    from chat_review_fixture import profile
    task,_=svc.create_review("local","one",str(path),profile())
    snap=Path(task["snapshotPath"])
    snap.chmod(0o600)
    snap.write_bytes(b"test changed file")
    with pytest.raises(ApiError,match="不匹配"):
        Orchestrator(store).start_review("local",task["taskId"])
    latest=svc.load_tasks("local")[0]
    assert latest["status"]=="failed" and not latest.get("resultId")
    assert not list(store.cache_dir("local").rglob("parse-index.json"))
