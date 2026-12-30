"""Local vocabulary import, draft merge and template round trip with synthetic files."""
import base64
from io import BytesIO
import json
from pathlib import Path
import socket
import sys
from zipfile import ZipFile

from openpyxl import load_workbook, Workbook
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.models import ApiError
from server.review_terms import load_terms, preview_import, save_terms, term_template
from server.snapshot import SnapshotService
from server.store import Store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(socket.socket, "connect", lambda *_: pytest.fail("External connection"))
    result = Store(tmp_path / "isolated")
    service = SnapshotService(result)
    service.create_project("one")
    service.create_project("two")
    return result


def inspect(store, raw, fmt="csv", **options):
    return preview_import(store, {"format": fmt, "scope": "project", "projectId": "one", "revision": "0",
                                  "content": base64.b64encode(raw).decode(), **options})


def bytes_of(book):
    out = BytesIO()
    book.save(out)
    return out.getvalue()


def additions(view):
    assert view["total"] == sum(view["counts"].values()) == len(view["rows"])
    assert len({x["row"] for x in view["rows"]}) == view["total"]
    return [row["value"] for row in view["rows"] if row["status"] == "new"]


@pytest.mark.parametrize("codec,actual", [("utf-8-sig","utf-8"), ("utf-8","utf-8"),
                                         ("gb18030","gb18030"), ("utf-16","utf-16")])
def test_csv_encodings_physical_lines_exact_deduplication_and_cancel(store,codec,actual):
    raw = ('编号,词条,备注\r\n1,"  IPRED ",do-not-include\r\n2,ipred,K\r\n3,IPRED,K\r\n'
           '4,"乙, ""中"" ",K\r\n5,"含换行\r\n的词条",K\r\n6,,K\r\n7,123,K\r\n8,CL/F,K\r\n'
           '9,术语   带空格,K\r\n10,=SUM(A1),K\r\n11,' + "长"*101 + ',K\r\n').encode(codec)
    result = inspect(store,raw,terms=["CL/F"])
    assert result["column"] == 2 and result["encoding"] == actual and result["hasHeader"]
    assert result["counts"] == {"new":4,"existing":1,"duplicate":1,"invalid":5}
    assert additions(result) == ["IPRED","ipred",'乙, "中"',"术语   带空格"]
    assert result["rows"][4]["row"] == 6 and result["rows"][5]["row"] == 8
    assert "第 2 行" in result["rows"][2]["reason"]
    assert "do-not-include" not in json.dumps(result)
    assert load_terms(store,"one","project")["terms"] == []
    assert not list(store.root.rglob("review-terms.json"))
    assert inspect(store,raw,encoding=actual,terms=["CL/F"]) == result
    if codec == "gb18030":
        with pytest.raises(ApiError, match="编码"):
            inspect(store,raw,encoding="utf-8")


def test_no_header_and_manual_column(store):
    csv = b'CL/F,IPRED\r\nWGT,THETA(1)\r\n'
    assert additions(inspect(store,csv)) == ["CL/F","WGT"]
    assert additions(inspect(store,csv,column=2,hasHeader=True)) == ["THETA(1)"]
    assert additions(inspect(store,csv,column=2,hasHeader=False)) == ["IPRED","THETA(1)"]


def test_workbook_exact_column_blank_row_formula_and_closed_links(store):
    book = Workbook()
    book.active.title = "说明"
    book.active.append(["说明内容"])
    sheet = book.create_sheet("附录")
    sheet.append(["说明","词条","其他列"])
    sheet.append(["URL","THETA(1)","private-unused"])
    sheet["B2"].hyperlink = "https://example.invalid/never-open"
    sheet.append(["", '=HYPERLINK("https://example.invalid", "外链")', "=NOW()"])
    sheet["B5"] = "CL/F"
    sheet["B6"] = "CL/F"
    sheet["B7"] = 1.7
    sheet["B8"] = "保持  空格"
    sheet["B9"] = "临"*100
    sheet["B10"] = "禁"*101
    sheet["B2020"].number_format = "@"
    book.create_sheet("隐藏表").sheet_state = "hidden"
    data = bytes_of(book)
    view = inspect(store, data, "xlsx", sheet="附录",terms=["THETA(1)"])
    assert view["sheets"] == ["说明","附录"] and view["column"] == 2
    assert view["counts"] == {"new":3, "existing":1, "invalid":4, "duplicate":1}
    assert additions(view) == ["CL/F","保持  空格","临"*100]
    assert "公式" in view["rows"][1]["reason"] and view["rows"][2]["row"] == 4
    assert all(value not in str(view) for value in ("HYPERLINK","example.invalid","private-unused"))
    with pytest.raises(ApiError):
        inspect(store,data,"xlsx",sheet="隐藏表")
    with pytest.raises(ApiError):
        inspect(store,data,"xlsx",sheet="../xl/worksheets/sheet1.xml")


@pytest.mark.parametrize("fmt",["csv","xlsx"])
def test_template_blank_then_filled_and_reloaded(store,fmt):
    template = term_template(fmt)
    raw = base64.b64decode(template["content"])
    view = inspect(store,raw,fmt)
    assert view["total"] == 0 and view["hasHeader"]
    expected = ["IPRED", "THETA(1)", "CL/F", "基线 体重", "ipred"]
    if fmt == "csv":
        assert raw.decode("utf-8-sig") == "词条\r\n"
        raw += "\r\n".join(expected).encode()
    else:
        book = load_workbook(BytesIO(raw))
        assert book.sheetnames == ["词条","填写说明"]
        assert book.active["A2"].number_format == "@" and book.active.column_dimensions["A"].number_format == "@"
        assert any(row[0]=="THETA(1)" for row in book["填写说明"].values)
        for i, word in enumerate(expected, 2):
            book.active.cell(i,1,word)
        raw = bytes_of(book)
        with pytest.raises(ApiError):
            inspect(store,raw,fmt,sheet="填写说明")
    view = inspect(store,raw,fmt)
    assert additions(view) == expected and view["over"] == 0
    assert load_terms(store,"one","project")["terms"] == []
    saved = save_terms(store,"one","project",additions(view),"0")
    assert load_terms(Store(store.root),"one","project") == saved
    repeat = inspect(store,raw,fmt,revision=saved["revision"])
    assert additions(repeat) == [] and repeat["counts"]["existing"] == len(expected)
    assert load_terms(store,"","personal")["terms"] == load_terms(store,"two","project")["terms"] == []
    with pytest.raises(ApiError,match="其他窗口"):
        inspect(store,raw,fmt)
    with pytest.raises(ApiError,match="其他窗口"):
        save_terms(store,"one","project",["WGT"],"0")
    assert load_terms(store,"one","project") == saved


def test_each_scope_has_its_own_capacity(store):
    full = [f"test{i}" for i in range(2000)]
    save_terms(store,"","personal",full,"0")
    data = b"CL/F\nIPRED\ntest0\n"
    view = inspect(store,data,terms=full[:-1])
    assert view["capacity"] == 1 and view["over"] == 1 and additions(view) == ["CL/F","IPRED"]
    assert inspect(store,data,terms=full[:-2])["over"] == 0
    with pytest.raises(ApiError):
        save_terms(store,"one","project",full[:-1] + additions(view),"0")
    assert load_terms(store,"one","project")["terms"] == []
    assert load_terms(store,"","personal")["terms"] == full


@pytest.mark.parametrize("options", [
    {"projectId":"two","scope":"personal"}, {"scope":"foreign"}, {"projectId":"missing"},
    {"scope":"project","projectId":".."}, {"format":"xlsm"}, {"content":"!"}, {"content":""},
    {"encoding":"utf-7"}, {"encoding":{}}, {"hasHeader":"yes"}, {"column":0}, {"column":True},
    {"column":3}, {"sheet":".."}, {"path":"/tmp/example.csv"}, {"terms":["42"]},
])
def test_wrong_scope_path_options_and_malformed_data_rejected(store,options):
    with pytest.raises(ApiError):
        inspect(store,b"name\nWGT\n",**options)
    assert not list(store.root.rglob("review-terms.json"))


def test_excessive_or_broken_import_does_not_write(store):
    for raw, fmt in [(b"PK\x03", "xlsx"), (b"bad"*1_500_000, "csv"), (b'abc,"unclosed', "csv"),
                     (b"A\n"*20002,"csv")]:
        with pytest.raises(ApiError):
            inspect(store,raw,fmt)
    book = Workbook()
    book.active["A1048576"] = "lost"
    with pytest.raises(ApiError,match="20,000"):
        inspect(store,bytes_of(book),"xlsx")
    out = BytesIO()
    with ZipFile(BytesIO(bytes_of(book))) as source, ZipFile(out, "w") as tar:
        for path in source.namelist():
            data = source.read(path)
            if path == "xl/workbook.xml":
                data = b"<!DOCTYPE workbook>" + data
            tar.writestr(path, data)
    with pytest.raises(ApiError,match="DTD"):
        inspect(store,out.getvalue(),"xlsx")
    assert not list(store.root.rglob("review-terms.json"))
