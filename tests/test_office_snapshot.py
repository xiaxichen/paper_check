"""Synthetic, offline previews with an explicit fixed model. No server or network."""
from email.message import Message
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from openpyxl import Workbook, load_workbook
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from material_cases import envelope, portable, word, workbook
from read_3033_config_fixture import review_model
from server.locator import load_locator_index
from server.material_batches import MaterialBatches, reference_sources
from server.models import ApiError
from server.office_snapshot import resolve_snapshot
from server.orchestrator import Orchestrator
from server.snapshot import SnapshotService
from server.store import Store, atomic_write_json, read_json


MAIN = "临床/研究报告.docx"
SHEET = "临床/附表.xlsx"
REPORT = word("研究报告", ["本研究共纳入118例受试者。"])


@pytest.fixture
def service(tmp_path):
    service = SnapshotService(Store(tmp_path / "data"))
    service.create_project("alpha")
    service.create_project("beta")
    return service


def submit(service, key, items, plans, project="alpha"):
    with review_model() as model:
        return _submit(service, key, items, plans, project, model)


def _submit(service, key, items, plans, project, model):
    data = envelope(items, "files")
    headers = Message()
    headers["Content-Type"] = "application/octet-stream"
    headers["Content-Length"] = str(len(data))
    headers["X-Papercheck-Project"] = project
    batches = MaterialBatches(service)
    try:
        preview = batches.preview(SimpleNamespace(rfile=BytesIO(data), headers=headers))
        group, _ = batches.submit(dict(projectId=project, requestId=key, modelConfigId=model,
                                      previewId=preview["previewId"], fingerprint=preview["fingerprint"],
                                      plans=plans))
    finally:
        batches.close()
    return [review(service.store, t) for t in group["tasks"]]


def review(store, task):
    saved = Orchestrator(store).start_review(task["projectId"], task["taskId"])
    assert saved["status"] in ("completed", "partial")
    return {k: saved[k] for k in ("projectId", "taskId", "documentVersion", "resultId")}


def round_with_sheet(service, key, value=108, *, shift=False, project="alpha"):
    rows = [["研究编号", "纳入人数（例）"]]
    if shift:
        rows.append(["PK-202", 221])
    sheet = workbook([*rows, ["CL-101", value]])
    main = word("研究报告", ["研究编号 CL-101。", "本研究共纳入118例受试者。"])
    request, = submit(service, key, {MAIN: main, SHEET: sheet},
                      [{"main": MAIN, "references": [SHEET]}], project)
    units = load_locator_index(service.store, project, request["documentVersion"]).units
    # An AI round indexes both a contextual row and the selected physical cell.
    anchor, = [u for u in units if u.kind == "material" and u.excerpt == str(value)
               and u.materialPosition == "入组统计!B" + ("3" if shift else "2")]
    return dict(request, locationId=anchor.locationId), sheet


@pytest.mark.skipif(os.name != "posix", reason="Mac 归档修订名")
def test_same_name_revisions_and_inserted_row(tmp_path):
    # Exercise the real archive renaming, including the agreement in the new round.
    folder = tmp_path / "project"
    folder.mkdir()
    service = SnapshotService(Store(tmp_path / "data"))
    service.create_project("alpha", directory=str(folder), bind_directory=True)
    old, old_bytes = round_with_sheet(service, "old")
    new, new_bytes = round_with_sheet(service, "new", 118)
    moved, moved_bytes = round_with_sheet(service, "moved", 118, shift=True)
    store = Store(service.store.root)
    root = store.project_root("alpha")

    def hashes():
        return {p: sha256(p.read_bytes()).digest() for p in root.rglob("*") if p.is_file()}

    before = hashes()
    names = set()
    for body, raw, cell, value in [(moved, moved_bytes, "B3", 118), (old, old_bytes, "B2", 108),
                                    (new, new_bytes, "B2", 118)]:
        found = resolve_snapshot(store, body)
        assert found["fileType"] == "xlsx" and found["fileIndex"] == 1
        assert found["locationId"] == body["locationId"]
        assert found["detail"]["materialPosition"] == "入组统计!" + cell
        assert found["detail"]["materialPath"] == found["fileName"]
        assert cell in found["positionText"] and str(value) in found["excerpt"]
        assert found["content"] == raw and found["sha256"] == sha256(raw).hexdigest()
        assert load_workbook(BytesIO(found["content"]))["入组统计"][cell].value == value
        names.add(found["fileName"])
    assert len(names) == 3
    assert before == hashes()
    with pytest.raises(ApiError):
        resolve_snapshot(store, dict(new, locationId=old["locationId"]))


def test_standalone_paragraph_and_table_are_from_original(service, tmp_path):
    path = tmp_path / "正文.docx"
    raw = word("标题", ["", "本研究共纳入118例受试者。"], [["名称", "例数"], ["总计", 118]])
    path.write_bytes(raw)
    with review_model() as model:
        job, _ = service.create_review("alpha", "start", str(path), model)
        body = review(service.store, job)
    path.write_bytes(REPORT)
    found = resolve_snapshot(service.store, body)
    assert found == {"content": raw, "sha256": sha256(raw).hexdigest(), "fileType": "docx",
                     "fileName": path.name, "fileIndex": 0, "locationId": "", "positionText": "",
                     "excerpt": "", "detail": {}}
    assert resolve_snapshot(service.store, dict(body, fileIndex=0)) == found
    units = load_locator_index(service.store, "alpha", body["documentVersion"]).units
    text = next(u for u in units if "受试者" in u.excerpt)
    cell = next(u for u in units if u.kind == "table_cell" and u.excerpt == "118")
    paragraph = resolve_snapshot(service.store, dict(body, locationId=text.locationId))
    table = resolve_snapshot(service.store, dict(body, locationId=cell.locationId))
    assert paragraph["detail"]["paragraphNo"] == 3
    assert {k: table["detail"][k] for k in ("tableNo", "row", "col")} == {"tableNo": 1, "row": 1, "col": 1}
    assert paragraph["content"] == table["content"] == raw
    index = service.store.cache_dir("alpha") / body["documentVersion"] / "locator-index.json"
    saved = read_json(index)
    next(u for u in saved["units"] if u["locationId"] == cell.locationId)["row"] = 0
    atomic_write_json(index, saved)
    with pytest.raises(ApiError):
        resolve_snapshot(service.store, dict(body, locationId=cell.locationId))


def test_word_material_paragraph_and_table_locations_and_unsupported_pdf(service):
    note = word("摘要", ["本研究共纳入108例受试者。"])
    table = word("统计", [], [["指标", "人数"], ["纳入", 109]])
    items = {MAIN: REPORT, "摘要.docx": note, "表格.docx": table, "附录.pdf": portable(["no. 1"])}
    request, = submit(service, "notes", items,
                      [{"main": MAIN, "references": ["摘要.docx", "表格.docx", "附录.pdf"]}])
    units = load_locator_index(service.store, "alpha", request["documentVersion"]).units
    anchors = {(u.materialPath,u.materialPosition): u for u in units if u.kind == "material"}
    for number, name, position in [(1, "摘要.docx", "第 2 段"), (2, "表格.docx", "表 1 第 2 行 第 2 列")]:
        found = resolve_snapshot(service.store, dict(request, locationId=anchors[name,position].locationId))
        assert found["fileIndex"] == number and found["content"] == items[name]
        assert found["detail"] == {"materialPath": name, "materialPosition": position}
    with pytest.raises(ApiError, match="DOCX"):
        resolve_snapshot(service.store, dict(request, fileIndex=3))


def test_original_xlsx_can_be_read_for_pdf_report_without_recalculation(service):
    book = Workbook()
    book.active.title = "首页"
    sheet = book.create_sheet("入组统计")
    sheet.append(["指标", "人数"])
    sheet.append(["纳入", 108])
    sheet.append(["汇总", "=SUM(B2:B2)"])
    sheet.row_dimensions[2].hidden = True
    sheet.merge_cells("A4:B4")
    sheet["A4"].hyperlink = "https://example.invalid/fixture"
    output = BytesIO()
    book.save(output)
    raw = output.getvalue()
    pdf = portable(["研究报告", "研究结果", "本研究共纳入118例受试者。", "研究结论", "合成材料"])
    request, = submit(service, "pdf-support", {"主稿.pdf": pdf, SHEET: raw},
                      [{"main": "主稿.pdf", "references": [SHEET]}])
    with pytest.raises(ApiError, match="DOCX"):
        resolve_snapshot(service.store, request)
    found = resolve_snapshot(service.store, dict(request, fileIndex=1))
    assert found["content"] == raw and found["fileName"] == SHEET
    assert found["detail"] == {} and found["positionText"] == ""


def test_shared_group_and_project_isolation(service):
    note = word("摘要", ["本研究共纳入108例受试者。"])
    extra = workbook([["指标", "人数"], ["纳入", 111]])
    a, b = submit(service, "group", {MAIN: REPORT, "附件.docx": note, "另一报告.docx": REPORT,
                                    SHEET: extra, "未选.docx": note},
                  [{"main": MAIN, "references": ["附件.docx"]},
                   {"main": "另一报告.docx", "references": [SHEET]}])
    store = service.store
    assert resolve_snapshot(store, dict(a, fileIndex=1))["content"] == note
    assert resolve_snapshot(store, dict(b, fileIndex=1))["content"] == extra
    anchors = load_locator_index(store, "alpha", b["documentVersion"]).units
    key = next(u.locationId for u in anchors if u.kind == "material")
    for change in [dict(projectId="beta"), dict(resultId=b["resultId"]), dict(taskId=b["taskId"]),
                   dict(documentVersion=b["documentVersion"]), dict(locationId=key),
                   dict(locationId="../../a"), dict(locationId=key, fileIndex=1),
                   dict(path="未选.docx"), dict(fileName=SHEET), dict(fileIndex=-1),
                   dict(fileIndex=2), dict(fileIndex=True), dict(fileIndex=1.0), dict(fileIndex="1")]:
        with pytest.raises(ApiError):
            resolve_snapshot(store, dict(a, **change))
    for key in a:
        with pytest.raises(ApiError):
            resolve_snapshot(store, {k: v for k, v in a.items() if k != key})


def test_reject_modified_index_manifest_and_same_size_snapshot(service):
    body, raw = round_with_sheet(service, "original")
    store = service.store
    task = store.verify_task_ownership("alpha", body["taskId"])
    ref, _ = next(reference_sources(store, task))
    index = store.cache_dir("alpha") / body["documentVersion"] / "locator-index.json"
    result = store.results_dir("alpha") / (body["resultId"] + ".json")
    for path in (index, result):
        original = read_json(path)
        changed = read_json(path)
        if path == index:
            next(u for u in changed["units"] if u["locationId"] == body["locationId"])["materialPosition"] = "入组统计!B6"
        else:
            changed["materials"]["files"][1]["path"] = "替换.xlsx"
        atomic_write_json(path, changed)
        with pytest.raises(ApiError):
            resolve_snapshot(store, body)
        atomic_write_json(path, original)
    assert resolve_snapshot(store, body)["content"] == raw
    for snapshot in (Path(task["snapshotPath"]), ref):
        saved = snapshot.read_bytes()
        snapshot.chmod(0o600)
        snapshot.write_bytes(b"!" + saved[1:])
        with pytest.raises(ApiError):
            resolve_snapshot(store, body)
        snapshot.write_bytes(saved)
        snapshot.chmod(0o444)


@pytest.mark.skipif(os.name != "posix", reason="Mac 符号链接")
def test_same_bytes_from_an_unowned_link_are_rejected(service, tmp_path):
    body, raw = round_with_sheet(service, "links")
    task = service.store.verify_task_ownership("alpha", body["taskId"])
    ref, _ = next(reference_sources(service.store, task))
    external = tmp_path / "同名副本.xlsx"
    external.write_bytes(raw)
    ref.rename(ref.with_suffix(".original"))
    ref.symlink_to(external)
    with pytest.raises(ApiError):
        resolve_snapshot(service.store, body)
    ref.rename(ref.with_suffix(".symlink"))
    ref.hardlink_to(external)
    with pytest.raises(ApiError):
        resolve_snapshot(service.store, body)
