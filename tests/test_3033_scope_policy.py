"""Authorization, material intake and exclusion tests for 3033. All inputs synthetic."""
from io import BytesIO
import json
from pathlib import Path
import sys
from threading import Event
from concurrent.futures import ThreadPoolExecutor

import pymupdf
import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]/"papercheck"), str(Path(__file__).resolve().parent)]
from material_cases import envelope, word
from test_material_review import Wire
from server import adapters
from server.material_batches import MaterialBatches
from server.material_read import read_material
from server.models import ApiError
from server.snapshot import SnapshotService
from server.store import Store
from server.review_scope import scope

PROFILE = "session-" + "6"*32
A = "甲组保密/同名报告.docx"
B = "乙组保密/同名报告.docx"
C = "甲组保密/统计.xlsx"
D = "乙组保密/未选附件.docx"


def _sheet():
    from openpyxl import Workbook
    book = Workbook()
    s = book.active
    s.append(["研究", "人数", "HIDDEN_COL"])
    s.append(["甲项目", 108, "HIDDEN_COL"])
    s.append(["HIDDEN_ROW", 777, "HIDDEN_COL"])
    s.row_dimensions[3].hidden = True
    s.column_dimensions["C"].hidden = True
    other = book.create_sheet("HIDDEN_SHEET")
    other["A1"] = "HIDDEN_SHEET_VALUE"
    other.sheet_state = "hidden"
    blob = BytesIO()
    book.save(blob)
    book.close()
    return blob.getvalue()


@pytest.fixture
def preview(tmp_path, monkeypatch):
    from docx import Document
    doc = Document()
    para = doc.add_paragraph("乙项目临床报告")
    para.add_run("HIDDEN_WORD").font.hidden = True
    data = BytesIO()
    doc.save(data)
    monkeypatch.setitem(adapters._profiles, PROFILE,
        adapters._Profile("https://api.deepseek.com/v1/chat/completions", "deepseek-flash", "", True, True))
    batches = MaterialBatches(SnapshotService(Store(tmp_path/"store")))
    files = {A:word("甲项目临床报告", ["研究说明。" * 190, "PAST_600"]),
             B:data.getvalue(), C:_sheet(), D:word("NEVER_SELECTED")}
    view = batches.preview(Wire(envelope(files,"zip")))
    assert "甲项目" not in str(view) and "NEVER_SELECTED" not in str(view)
    assert len(view["reports"]) == 3 and not any(r["references"] for r in view["reports"])
    opts = dict(previewId=view["previewId"], fingerprint=view["fingerprint"], confirmed=True,
                included=[B,C,A], roles={B:"report"}, projectId="", modelConfigId=PROFILE)
    try:
        yield batches, opts
    finally:
        batches.close()


def model_answer(packet):
    return dict(batch=packet["batch"],files=[
        dict(id="F3",role="report",reason="含临床报告正文",references=[dict(id="F2",reason="研究对象一致")]),
        dict(id="F2",role="support",reason="人数表"),
        dict(id="F1",role="report",reason="用户已指定用途")])


def transport(monkeypatch, change=lambda x:None):
    sent = []
    def respond(profile, request, timeout, **_kwargs):
        sent.append(request)
        body = json.loads(request["messages"][1]["content"])
        data = model_answer(body)
        change(data)
        return {"content":json.dumps(data,ensure_ascii=False),
                "usage":{"total_tokens":72, "unsafe":"private", "prompt_tokens":-2}}
    monkeypatch.setattr(adapters.LocalModelGateway,"_post",staticmethod(respond))
    return sent


def test_ai_assignment_is_opt_in_excerpt_only_draft(preview, monkeypatch):
    batches, opts = preview
    sent = transport(monkeypatch)
    outcome = batches.suggest(opts)
    msg, = sent
    assert msg["thinking"] == {"type":"enabled"} and not any("effort" in k for k in msg)
    body = json.loads(msg["messages"][1]["content"])
    assert body["task"] == "suggest_materials"
    assert [i["name"] for i in body["files"]] == ["同名报告.docx","统计.xlsx","同名报告.docx"]
    assert len(body["files"][2]["text"]) == 600 and body["files"][0]["role"] == "report"
    assert "108" in str(body) and "乙项目" in str(body)
    for token in ("甲组保密","乙组保密","未选附件","NEVER_SELECTED","PAST_600","HIDDEN_",str(batches.store.root)):
        assert token not in str(msg)
    assert outcome["reports"][0]["path"] == B and not outcome["reports"][0]["references"]
    assert outcome["reports"][1] == {"path":A, "references":[{"path":C,"reason":"研究对象一致"}]}
    assert outcome["calls"] == 1 and outcome["usage"] == {"total_tokens":72}
    assert opts["previewId"] in batches.previews and not batches.committed
    assert "roles" not in batches.previews[opts["previewId"]].data


def test_send_authority_and_unmodified_file_required(preview, monkeypatch):
    batches, opts = preview
    sent = transport(monkeypatch)
    for wrong in [dict(confirmed=False),dict(confirmed=1),dict(projectId="another"),dict(previewId="unknown"),
                  dict(roles={C:"report"}),dict(roles={D:"support"}),dict(fingerprint="changed"),
                  dict(included=[A,"unseen"]),dict(included=[C,C]),dict(modelConfigId="server-env"),
                  dict(modelConfigId="session-lost")]:
        with pytest.raises(ApiError):
            batches.suggest({**opts, **wrong})
    obj = next(i for i in batches.previews[opts["previewId"]].data["items"] if i["path"] == A)
    Path(obj["file"]).write_bytes(b"changed")
    with pytest.raises(ApiError):
        batches.suggest(opts)
    assert not sent


def unsafe_data(kind, reply):
    if kind=="stale": reply["batch"]="unrelated"
    if kind=="extra": reply["files"][0]["references"][0]["id"] = "F4"
    if kind=="self": reply["files"][0]["references"][0]["id"] = "F3"
    if kind=="wrong-format": reply["files"][1]["role"] = "report"
    if kind=="missing": reply["files"].pop()
    if kind=="duplicate": reply["files"][0]["id"] = "F2"
    if kind=="locked": reply["files"][2]["role"] = "support"
    if kind=="unsafe": reply["files"][2]["reason"] = "<script>PRIVATE</script>"


@pytest.mark.parametrize("kind",["stale","extra","self","wrong-format","missing","duplicate","locked","unsafe"])
def test_untrusted_assignments_are_never_accepted(preview, monkeypatch, kind):
    batches, opts = preview
    sent = transport(monkeypatch,lambda reply:unsafe_data(kind,reply))
    with pytest.raises(ApiError) as exc:
        batches.suggest(opts)
    assert "PRIVATE" not in str(exc.value)
    assert len(sent)==1 and not batches.committed
    assert not batches.previews[opts["previewId"]].suggesting


def test_switching_away_is_nonblocking_and_invalidates_reply(preview,monkeypatch):
    batches,opts = preview
    started,release = Event(),Event()
    def suspend(_):
        started.set()
        assert release.wait(10)
    sent=transport(monkeypatch,suspend)
    with ThreadPoolExecutor(max_workers=1) as workers:
        later=workers.submit(batches.suggest,opts)
        try:
            assert started.wait(5)
            with pytest.raises(ApiError):
                batches.suggest(opts)
            batches.release(opts["previewId"])
        finally:
            release.set()
        with pytest.raises(ApiError):
            later.result()
    assert len(sent)==1 and not batches.previews


@pytest.mark.parametrize("reverse",[True,False])
@pytest.mark.parametrize("other",[{},{"modelCallLimit":24},{"modelCallLimit":96},{"modelCallLimit":240}])
def test_mixed_authorization_never_creates_an_unstartable_group(preview,reverse,other):
    batches,opts=preview
    batches.service.create_project("pilot")
    payload = {k:opts[k] for k in ("previewId","fingerprint","modelConfigId")}
    plans = [{"main":A,"modelCallLimit":"all"},{"main":B,**other}]
    if reverse:
        plans.reverse()
    payload.update(projectId="pilot",requestId="first",plans=plans)
    with pytest.raises(ApiError, match="分两次提交"):
        batches.submit(payload)
    assert not batches.store.load_tasks("pilot") and not batches.committed
    assert opts["previewId"] in batches.previews
    # Reuse the same preview and request ID immediately. Both grants now agree.
    for plan in plans:
        plan["modelCallLimit"]="all"
    result,created=batches.submit(payload)
    assert created and len(result["tasks"])==2


def test_same_report_name_uses_relative_paths_at_consent(preview):
    batches,opts=preview
    batches.service.create_project("pilot")
    payload = {k:opts[k] for k in ("previewId","fingerprint","modelConfigId")}
    payload.update(projectId="pilot",requestId="first",
                   plans=[{"main":p,"references":[C] if p==A else [],"modelCallLimit":"all"} for p in (A,B)])
    result,created=batches.submit(payload)
    assert created
    view=scope(batches.service,dict(projectId="pilot",taskId=result["tasks"][0]["taskId"]))
    assert [f["report"] for f in view["files"]]==[A,A,B]


def test_freetext_not_shown_as_body_in_model_or_raster(tmp_path):
    from server.pdfvision import render_png
    from server.pdf_visible import has_annotations
    from server.source_coverage import preflight
    from chat_review_fixture import exercise
    f=tmp_path/"visible.pdf"
    clean=tmp_path/"clean.pdf"
    with pymupdf.open() as doc:
        page=doc.new_page(width=420,height=500)
        page.insert_text((22,48),"Public report: 108 persons completed the study.")
        doc.save(clean)
        a=page.add_freetext_annot((50,100,390,160),"PRIVATE_ANNOT_3033",fontsize=20)
        a.update()
        doc.save(f)
    original=f.read_bytes()
    assert has_annotations(f) and not has_annotations(clean)
    assert preflight([(f,f.name)])["excluded"]
    assert pymupdf.Pixmap(render_png(f,1)).samples == pymupdf.Pixmap(render_png(clean,1)).samples
    for short in (True,False):
        body=read_material(f,f.name,preview=short)["rows"]
        assert "108" in str(body) and "PRIVATE_ANNOT" not in str(body)
    _,task,packets=exercise(tmp_path,f)
    assert "108" in str(packets) and "PRIVATE_ANNOT" not in str(packets)
    assert task["coverage"]["fullReview"]["excluded"] and f.read_bytes()==original
