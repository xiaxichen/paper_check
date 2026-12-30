"""内存 HTTP 覆盖桌面会话、历史轮次与只读 Office 预览。全部使用合成材料。"""
from hashlib import sha256
from io import BytesIO
import os
from pathlib import Path
import socket
import subprocess
import sys

from openpyxl import Workbook
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_archive_integration import (
    PDF, REPORT, SHARED, SHEET, api, portable, review, wire, word, workbook,
)
from chat_review_fixture import profile
from read_3033_config_fixture import claim, completion
from server import adapters
from server.locator import load_locator_index

pytestmark = pytest.mark.skipif(os.name != "posix", reason="同名归档使用 POSIX 工作目录")
ROUTE = "/api/office/preview"
IDS = ("projectId", "taskId", "documentVersion", "resultId")


def fake_profile(api, monkeypatch):
    """A fixed excerpt pair for each fixture. Preview itself must never call the model."""
    calls = []

    def answers(packet):
        api.check_public(packet)
        if packet["targets"][0]["kind"] != "relation":
            return
        units = {u["id"]: u for u in packet["units"]}
        for target in packet["targets"]:
            ref = units[target["refs"][0]]
            if "CL-101" not in ref["text"]:
                continue
            claim_row = next(u for u in packet["context"] if u["text"].startswith("本研究共纳入"))
            value = next(number for number in ("108","109") if number in ref["text"])
            yield claim(target["id"], {"id":claim_row["id"],"quote":claim_row["text"]},
                        category="入组人数", reason="请核对本轮表格与报告中的入组人数。",
                        related=[{"id":ref["id"],"column":2,"quote":value}])

    monkeypatch.setattr(adapters.LocalModelGateway, "complete", completion(answers,calls))
    return profile(), calls


@pytest.fixture(autouse=True)
def local_only(tmp_path, monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("预览期间发生外部网络或进程调用")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, blocked)
    monkeypatch.setattr(subprocess, "Popen", blocked)
    monkeypatch.setattr(os, "system", blocked)


def archive(api, items, request, model):
    view = api.commit(api.upload(items), *items)
    names = ["项目资料/" + name for name in items]
    body = review(view, *names, request=request, model=model)
    queued, = api.send(wire.SUBMIT, body, status=201)["tasks"]
    saved = api.start(queued)
    assert saved["status"] in ("completed", "partial")
    assert [f["path"] for f in saved["materials"]["files"]] == names
    return {key: saved[key] for key in IDS}


def inventory(root):
    # 同内容覆写、补建历史目录和新增导出也应被发现。
    return {p.relative_to(root): (p.stat().st_ino, p.stat().st_mtime_ns,
                                  sha256(p.read_bytes()).digest() if p.is_file() else None)
            for p in root.rglob("*")}


def preview(api, identity, **options):
    view = api.send(ROUTE, {**identity, **options})
    api.check_public(view)
    assert {k: view[k] for k in IDS} == identity
    assert view["locationId"] == options.get("locationId", "")
    if "fileIndex" in options:
        assert view["fileIndex"] == options["fileIndex"]
    assert not {"content", "path", "sha256", "modelConfigId"}.intersection(view)
    return view


def focused_cell(view, address):
    assert view["fileType"] == "xlsx" and view["focusApplied"]
    book = view["workbook"]
    cell, = [c for row in book["rows"] for c in row["cells"] if c["focus"]]
    assert cell["address"] == book["cell"] == address
    return cell


@pytest.fixture
def history(api, monkeypatch):
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    rounds = []
    for n in range(2):
        main = word("临床试验报告", ["研究编号 CL-101。", f"本研究共纳入{118+n}例受试者。"],
                    [["项目", "例数"], ["纳入", 118+n]])
        rows = [["研究编号", "纳入人数（例）"]]
        if n:
            rows.append(["PK-202", 221])
        sheet = workbook([*rows, ["CL-101", 108+n]])
        identity = archive(api, {REPORT: main, SHEET: sheet}, f"round-{n}", model)
        finding, = [f for f in api.result(identity)["findings"] if f["ruleId"] == "MODEL-MATERIAL"]
        ref, = finding["related"]
        rounds.append((identity, finding["source"], ref))
    api.restart()
    count, before = len(calls), inventory(api.root)
    assert count > 0
    yield rounds
    assert len(calls) == count
    assert inventory(api.root) == before


def test_open_revised_and_previous_snapshots_by_evidence_and_file_index(api, history):
    for n in (1, 0):
        identity, source, ref = history[n]
        prefix = "项目资料/修订版 2/" if n else "项目资料/"
        address = "B3" if n else "B2"
        excel = preview(api, identity, locationId=ref["locationId"])
        assert excel["fileName"] == ref["materialPath"] == prefix + SHEET
        assert excel["fileIndex"] == 1
        assert excel["focusLabel"] == "入组统计!" + address
        assert excel["focusLabel"] in excel["positionText"]
        assert focused_cell(excel, address)["text"] == excel["focusedText"] == str(108+n)
        listed = preview(api, identity, fileIndex=1, sheetIndex=0, cell=address)
        assert listed["workbook"] == excel["workbook"]

        doc = preview(api, identity, locationId=source["locationId"])
        assert doc["fileName"] == source["reportPath"] == prefix + REPORT
        assert doc["fileIndex"] == 0 and doc["fileType"] == "docx"
        block, = [b for b in doc["document"]["blocks"] if b["focus"]]
        assert block["paragraphNo"] == 3
        assert block["text"] == doc["focusedText"] == f"本研究共纳入{118+n}例受试者。"
        listed = preview(api, identity, fileIndex=0, paragraph=3)
        assert listed["document"] == doc["document"]

        units = load_locator_index(api.store, "alpha", identity["documentVersion"]).units
        anchor, = [u for u in units if u.kind == "table_cell" and u.excerpt == str(118+n)]
        table = preview(api, identity, locationId=anchor.locationId)
        row, = [b for b in table["document"]["blocks"] if b["focus"]]
        assert (row["kind"], row["tableNo"], row["row"], row["focusColumn"]) == ("table", 1, 2, 2)
        assert row["cells"] == ["纳入", str(118+n)]
        assert table["focusedText"] == str(118+n)


def test_reject_foreign_identity_paths_and_incompatible_controls(api, history):
    (old, _, ref), (new, _, current_ref) = history
    for headers in ({"Cookie": ""}, {"Origin": "https://example.invalid"}):
        api.reject(ROUTE, new, headers=headers, codes=(403,))
    for key in IDS:
        api.reject(ROUTE, {k: v for k, v in new.items() if k != key})
    for changes in (
        {"projectId": "beta"}, {"taskId": old["taskId"]}, {"resultId": old["resultId"]},
        {"documentVersion": old["documentVersion"]}, {"locationId": ref["locationId"]},
        {"projectId": "../alpha"}, {"locationId": "../../secret"}, {"path": "../报告.docx"},
        {"fileName": SHEET}, {"snapshotPath": str(api.work)}, {"fileIndex": -1},
        {"fileIndex": True}, {"fileIndex": "1"}, {"fileIndex": 2},
        {"locationId": current_ref["locationId"], "fileIndex": 1},
        {"fileIndex": 0, "cell": "B2"}, {"fileIndex": 1, "paragraph": 1},
        {"page": 1, "paragraph": 2}, {"paragraph": True}, {"page": 0},
        {"paragraph": 4}, {"page": 2},
        {"fileIndex": 1, "sheetIndex": 8}, {"fileIndex": 1, "cell": "XFE1"},
        {"fileIndex": 1, "cell": "B4"},
    ):
        api.reject(ROUTE, {**new, **changes}, codes=(400, 404, 409))
    assert preview(api, new)["fileIndex"] == 0


def hidden_sheet():
    book = Workbook()
    book.active.title = "封面"
    book.active["A1"] = "见附录"
    book.active["A1"].hyperlink = "https://example.invalid/no-outbound"
    sheet = book.create_sheet("附录")
    sheet.sheet_state = "hidden"
    sheet.append(["术语", "数值"])
    sheet.append(["样本", 108])
    sheet["B3"] = "=SUM(B2:B2)"
    sheet.row_dimensions[2].hidden = True
    sheet.column_dimensions["B"].hidden = True
    sheet.merge_cells("A4:B4")
    sheet["A4"] = "合并说明"
    sheet["Z85"] = "范围末尾"
    raw = BytesIO()
    book.save(raw)
    book.close()
    return raw.getvalue()


def test_directory_members_paging_hidden_values_and_unsupported_pdf(api, monkeypatch):
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    items = {REPORT: word("临床试验报告", ["本研究共纳入118例受试者。"]),
             SHEET: hidden_sheet(), SHARED: word("说明", [f"材料段落 {i}" for i in range(2, 132)]),
             PDF: portable(["本地 PDF"])}
    identity = archive(api, items, "directory", model)
    # 工作目录已移走，回看仍应从审查快照读取，且无需重建工作目录。
    api.work.rename(api.root / "已移走的工作目录")
    api.restart()
    count, before = len(calls), inventory(api.root)
    cover = preview(api, identity, fileIndex=1)
    assert focused_cell(cover, "A1")["text"] == "见附录"
    assert "example.invalid" not in str(cover)
    formula = preview(api, identity, fileIndex=1, sheetIndex=1, cell="B3")
    book = formula["workbook"]
    assert book["sheets"][1] == {"index": 1, "name": "附录", "hidden": True}
    assert len(book["rows"]) == 40 and len(book["columns"]) == 12
    assert book["rows"][1]["hidden"] and book["columns"][1]["hidden"]
    assert book["rows"][1]["cells"][1]["text"] == "108"
    cell = focused_cell(formula, "B3")
    assert cell["formula"] == "=SUM(B2:B2)" and cell["uncached"] is True
    assert cell["text"] == "未保存计算值"
    merged = focused_cell(preview(api, identity, fileIndex=1, sheetIndex=1, cell="B4"), "B4")
    assert merged["merged"] == "A4:B4" and merged["text"] == "合并说明"
    far = preview(api, identity, fileIndex=1, sheetIndex=1, cell="Z85")
    assert focused_cell(far, "Z85")["text"] == "范围末尾"
    window = far["workbook"]
    assert 1 < window["firstRow"] <= window["lastRow"] == window["maxRow"] == 85
    assert 1 < window["firstColumn"] <= window["lastColumn"] == window["maxColumn"] == 26

    doc = preview(api, identity, fileIndex=2, paragraph=95)
    assert doc["fileName"].endswith(SHARED) and doc["focusedText"] == "材料段落 95"
    page = doc["document"]
    assert 1 < page["page"] <= page["pageCount"] and page["paragraphCount"] == 131
    again = preview(api, identity, fileIndex=2, page=page["page"])
    assert [b["text"] for b in again["document"]["blocks"]] == [b["text"] for b in page["blocks"]]
    error = api.send(ROUTE, dict(identity, fileIndex=3), status=400)
    api.check_public(error)
    assert error["error"]["code"] == "unsupported_format"
    assert len(calls) == count
    assert inventory(api.root) == before
