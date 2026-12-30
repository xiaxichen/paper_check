"""Synthetic Office/PDF sources. No application, account, OCR or model is needed."""
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import sys
from zipfile import ZipFile

from docx import Document
from docx.oxml import OxmlElement
from openpyxl import Workbook
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import material_read as mr
from server.ai.pipeline import ReviewPipeline
from server.docxparse import DocxParseEngine
from server.store import Store, atomic_write_json, read_json
from server.source_coverage import preflight, reconcile, source_id
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_full_review import MAIN, REF, model, prepare, start


def workbook(tmp_path, rows, *, shared="", extra=None):
    path = tmp_path / "workbook"
    sheets = {"计数": rows, **(extra or {})}
    with ZipFile(path, "w") as package:
        titles, links = [], []
        for i, (name, data) in enumerate(sheets.items(), 1):
            titles.append(f'<sheet name="{name}" r:id="s{i}"/>')
            links.append(f'<Relationship Id="s{i}" Target="worksheets/sheet{i}.xml"/>')
            package.writestr(f"xl/worksheets/sheet{i}.xml",
                f'<worksheet xmlns="{mr._S[1:-1]}"><sheetData>{data}</sheetData></worksheet>')
        package.writestr("xl/workbook.xml",
            f'<workbook xmlns="{mr._S[1:-1]}" xmlns:r="{mr._RID[1:-3]}"><sheets>'
            + "".join(titles) + "</sheets></workbook>")
        package.writestr("xl/_rels/workbook.xml.rels",
            "<Relationships>" + "".join(links) + "</Relationships>")
        if shared:
            package.writestr("xl/sharedStrings.xml", f'<sst xmlns="{mr._S[1:-1]}">{shared}</sst>')
    return path


def test_long_rich_text_cached_zero_and_last_column_keep_original_positions(tmp_path):
    shared = "首" + "另" * 25_000 + "尾"
    inline = "行首" + "甲" * 16_000 + "行尾"
    path = workbook(tmp_path,
        '<row><c r="A420" t="s"><v>0</v></c>'
        f'<c r="DY420" t="inlineStr"><is><t>{inline}</t></is></c>'
        '<c r="XFD420"><f>SECRET_FORMULA</f><v>0</v></c></row>',
        shared=f'<si><r><t>{shared[:-1]}</t></r><r><t>{shared[-1]}</t></r></si>')
    result = mr.read_material(path, "数据.xlsx")
    row, = result["rows"]
    assert not result["issues"] and not result["limited"]
    assert row["location"] == "计数!A420:XFD420"
    assert row["text"] == shared + " | " + inline + " | 0"
    assert row["fields"][0]["location"] == "计数!XFD420"
    assert "SECRET_FORMULA" not in str(result)
    preview = mr.read_material(path, "数据.xlsx", preview=True)
    assert preview["limited"] and not preview["rows"]


def test_full_read_past_legacy_row_character_field_and_sheet_counts(tmp_path):
    rows = "".join(f'<row r="{n}"><c t="inlineStr"><is><t>{"人" * 125}</t></is></c>'
                   + '<c><v>5</v></c>' * 5 + "</row>" for n in range(1, 16_003))
    extra = {f"表{i}": '<row r="72"><c><v>0</v></c></row>' for i in range(1, 66)}
    path = workbook(tmp_path, rows, extra=extra)
    result = mr.read_material(path, "原始记录.xlsx")
    assert not result["limited"] and not result["issues"]
    assert sum(len(r["text"]) for r in result["rows"]) > 2_000_000
    assert sum(len(r["fields"]) for r in result["rows"]) > 80_000
    assert result["rows"][16_001]["location"] == "计数!A16002:F16002"
    assert result["rows"][-1]["location"] == "表65!A72"


def test_bad_cells_are_precise_private_and_coalesced_beyond_summary(tmp_path):
    rows = "".join(f'<row r="{n}"><c><v>42</v></c><c><f>PRIVATE</f><v/></c>'
                   '<c t="e"><v>PRIVATE_ERROR</v></c><c t="s"><v>99</v></c></row>'
                   for n in [*range(4, 25), *range(100, 140, 2)])
    result = mr.read_material(workbook(tmp_path, rows), "计数.xlsx")
    assert len(result["rows"]) == 41
    assert len(result["issues"]) == 63
    issues = {i["position"]: i["reason"] for i in result["issues"]}
    assert "缓存" in issues["计数!B4:B24"] and "缓存" in issues["计数!B138"]
    assert "错误" in issues["计数!C4:C24"] and "共享" in issues["计数!D4:D24"]
    assert "PRIVATE" not in str(result)
    assert all(set(i) == {"position", "reason"} for i in result["issues"])


def test_formal_budget_names_first_unread_original_row(tmp_path, monkeypatch):
    path = workbook(tmp_path, '<row r="5"><c><v>12</v></c></row>'
                   '<row r="731"><c><v>34</v></c></row>')
    first = mr.read_material(path, "数据.xlsx")["rows"][0]
    monkeypatch.setattr(mr, "MAX_RESULT_BYTES", mr.row_bytes(first))
    result = mr.read_material(path, "数据.xlsx")
    assert result["rows"] == [first]
    issue, = result["issues"]
    assert "计数!A731" in issue["position"] and "末尾" in issue["position"]
    assert "内存" in issue["reason"]


def test_oversize_shared_or_inline_cells_do_not_hide_later_values(tmp_path, monkeypatch):
    monkeypatch.setattr(mr, "MAX_CELL_CHARS", 10)
    path = workbook(tmp_path,
        '<row r="8"><c t="s"><v>0</v></c><c t="inlineStr"><is><t>SECRET_VALUE</t></is></c>'
        '<c t="s"><v>1</v></c><c><v>23</v></c></row>',
        shared="<si><t>SECRET_TEXT</t></si><si><t>入组</t></si>")
    result = mr.read_material(path, "数据.xlsx")
    assert {i["position"] for i in result["issues"]} == {"计数!A8", "计数!B8"}
    assert result["rows"][0]["text"] == "入组 | 23"
    assert "SECRET" not in str(result)


def test_repeated_shared_text_expansion_skips_only_that_row(tmp_path, monkeypatch):
    monkeypatch.setattr(mr, "MAX_ROW_CHARS", 64)
    path = workbook(tmp_path, '<row r="60">' + '<c t="s"><v>0</v></c>' * 8
                    + '</row><row r="103"><c><v>99</v></c></row>',
                    shared="<si><t>1234567890</t></si>")
    result = mr.read_material(path, "数据.xlsx")
    assert result["issues"][0]["position"] == "计数 第 60 行"
    assert result["rows"][0]["location"] == "计数!A103"


def test_one_broken_sheet_does_not_discard_valid_later_sheets(tmp_path):
    path = workbook(tmp_path, "<row>", extra={"结论": '<row r="5"><c><v>12</v></c></row>'})
    result = mr.read_material(path, "数据.xlsx")
    assert "计数" in result["issues"][0]["position"]
    assert result["rows"][0]["location"] == "结论!A5"




def pipeline(tmp_path, doc, *, full=True, version="dv-1"):
    path = tmp_path / "book.docx"
    doc.save(path)
    store = Store(tmp_path / "work")
    index = DocxParseEngine(store).parse_document(path, "pilot", version, "task-1", full_review=full)
    task = {"projectId": "pilot", "documentVersion": version, "format": "docx",
            "sourceSha256": index.snapshotSha256, "snapshotPath": str(path), "coverage": {},
            "fullReview": full, "wordTablesVersion": index.coverage.get("wordTablesVersion", 1)}
    return ReviewPipeline(store, task), task, path


def element(tag, *children, text=None):
    node = OxmlElement(tag)
    for child in children:
        node.append(child)
    if text:
        node.text = text
    return node


def image():
    pix = pymupdf.Pixmap(pymupdf.csRGB, (0, 0, 3, 3), False)
    pix.clear_with(200)
    return BytesIO(pix.tobytes("png"))


def test_word_structure_and_content_are_separate_and_exclusions_apply_to_attachments(tmp_path):
    from docx.enum.style import WD_STYLE_TYPE

    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "PRIVATE_HEADER"
    doc.sections[0].footer.paragraphs[0].text = "  "
    style = doc.styles.add_style("Secret", WD_STYLE_TYPE.CHARACTER)
    style.font.hidden = True
    p = doc.add_paragraph("可读取正文。")
    p.add_run("PRIVATE_HIDDEN").font.hidden = True
    p.add_run("PRIVATE_STYLE", style="Secret")
    p._p.append(element("w:ins", element("w:r", element("w:t", text="PRIVATE_INSERT"))))
    p._p.append(element("w:del", element("w:r", element("w:delText", text="PRIVATE_DELETE"))))
    p._p.append(element("w:hyperlink", element("w:r", element("w:t", text="PRIVATE_URL"))))
    p = doc.add_paragraph()
    box = element("w:txbxContent", element("w:p", element("w:r", element("w:t", text="PRIVATE_BOX"))))
    p._p.append(element("w:r", element("w:pict", box)))
    doc.add_picture(image())
    outer = doc.add_table(rows=1, cols=1).cell(0, 0)
    outer.text = "外层"
    inner=outer.add_table(rows=1, cols=1).cell(0,0)
    inner.text = "内表可见。"
    inner.paragraphs[0].add_run("PRIVATE_NESTED").font.hidden=True
    pipe, task, path = pipeline(tmp_path, doc)
    scope = preflight([(path, "主稿.docx")])
    assert scope["known"] and scope["files"][0]["rows"] == 3, scope
    assert scope["files"][0]["cells"] == 2
    assert "PRIVATE" not in str(scope)
    where = {(i["location"], i["reason"]) for i in scope["gaps"]}
    assert any("图片" in reason and where == "第 3 段" for where, reason in where)
    assert any("文本框" in reason and where == "第 2 段" for where, reason in where)
    assert "嵌套表格" not in str(where)
    assert scope["files"][0]["items"][-1]["location"] == "表 1 第 1 行第 1 列内表 1 第 1 行"
    assert all(s in str(scope["excluded"]) for s in ["隐藏", "修订", "链接", "页眉"])
    assert "页脚" not in str(scope)
    assert {u.text for u in pipe.doc.units} == {"可读取正文。", "外层","内表可见。"}
    assert len(reconcile(scope, pipe)) == 3 and len(scope["gaps"]) == 2
    attachment = mr.read_material(path, "附件.docx")
    assert [r["text"] for r in attachment["rows"]] == ["可读取正文。", "外层","内表可见。"]
    assert "PRIVATE" not in str(attachment)
    assert len(attachment["issues"]) == 2
    prior=preflight([(path,"主稿.docx")],word_tables_version=1)
    assert prior["files"][0]["rows"] == 2 and prior["files"][0]["cells"] == 1
    assert any("嵌套表格" in r["reason"] and r["location"]=="表 1 第 1 行" for r in prior["gaps"])
    old=mr.read_material(path,"附件.docx",word_tables_version=1)
    assert [r["text"] for r in old["rows"]] == ["可读取正文。", "外层"]
    assert "PRIVATE" not in str(old) and len(old["issues"]) == 3
    # No hidden values may migrate through an older parse cache.
    index = read_json(pipe.path)
    index["coverage"].pop("visibleTextOnly")
    atomic_write_json(pipe.path, index)
    with pytest.raises(ValueError, match="重新建立"):
        ReviewPipeline(pipe.store, task)


def test_excel_authorized_visibility_cache_and_independent_original_count(tmp_path):
    doc = Document()
    doc.add_paragraph("主稿。")
    pipe, _, main = pipeline(tmp_path, doc)
    book = Workbook()
    sheet = book.active
    sheet.title = "数据"
    sheet.append(["编号", "数值", "PRIVATE_HEAD", "备注"])
    sheet.append(["A01", "=SUM(D4)", "PRIVATE_COL", "公开"])
    sheet.append(["A02", "PRIVATE_ROW"])
    sheet.append([None, "=11+22"])
    sheet.append([None, None, None, None])
    sheet.append(["A03", 0, None, "末行"])
    sheet.row_dimensions[3].hidden = True
    sheet.column_dimensions["C"].hidden = True
    for state in ("hidden", "veryHidden"):
        hidden = book.create_sheet(state)
        hidden.append(["PRIVATE_SHEET"])
        hidden.sheet_state = state
    path = tmp_path / "checked.xlsx"
    book.save(path)
    sources = [(main, "主稿.docx"), (path, "附件.xlsx")]
    scope = preflight(sources)
    assert scope["known"] and scope["files"][1]["rows"] == 4
    assert scope["files"][1]["sheets"] == ["数据"]
    assert [i["location"] for i in scope["files"][1]["items"]] == [
        "数据!A1:D1", "数据!A2:D2", "数据!B4", "数据!A6:D6"]
    assert {g["location"] for g in scope["gaps"]} == {"数据!B2", "数据!B4"}
    assert all(k in str(scope["excluded"]) for k in ["隐藏工作表", "隐藏列", "隐藏行", "空白"])
    rows = mr.read_material(path, "附件.xlsx")
    assert "PRIVATE" not in str(rows) and "SUM" not in str(rows) and "11+22" not in str(scope)
    assert len(rows["rows"]) == 3
    assert rows["rows"][1]["cells"] == [
        {"location":"数据!A2", "value":"A01", "column":1},
        {"location":"数据!D2", "value":"公开", "column":4}]
    assert rows["rows"][1]["headerLocation"] == "数据!A1:D1"
    assert rows["rows"][1]["headers"] == {1:"编号", 2:"数值", 4:"备注"}
    assert source_id("附件.xlsx", "数据!A2:D2") == source_id("附件.xlsx", "数据!A2")
    # Simulate a silently lost row and a silently lost cell.
    rows["rows"][0]["cells"].pop()
    pipe.materials = SimpleNamespace(row_map={i: ("附件.xlsx", r)
                                    for i,r in enumerate(rows["rows"][:-1])}, stats={})
    reconcile(scope, pipe)
    assert {g["location"] for g in scope["gaps"]} == {"数据!B2", "数据!B4", "数据!D1", "数据!A6:D6"}
    selected = preflight(sources, include_hidden=True)
    assert selected["files"][1]["rows"] == 7
    assert selected["files"][1]["sheets"] == ["数据", "hidden", "veryHidden"]
    included = mr.read_material(path, "附件.xlsx", include_hidden=True)
    assert all(k in str(included) for k in ["PRIVATE_COL", "PRIVATE_ROW", "PRIVATE_SHEET"])
    assert "PRIVATE" not in str(mr.read_material(path, "附件.xlsx", legacy=True, include_hidden=True))


def test_word_fifteen_rows_with_independent_keys_and_cell_positions(tmp_path):
    doc = Document()
    doc.add_heading("合成标题", 1)
    for n in [7, 8]:
        table = doc.add_table(rows=n, cols=7)
        for i, row in enumerate(table.rows):
            for c, cell in enumerate(row.cells):
                cell.text = f"T{n}R{i+1}C{c+1}"
    pipe, _, path = pipeline(tmp_path, doc)
    scope = preflight([(path, "主稿.docx")])
    info, = scope["files"]
    assert len(info["items"]) == info["rows"] == 16 and info["cells"] == 105 and scope["known"]
    assert info["tables"] == ["表 1", "表 2"]
    assert info["items"][12]["location"] == "表 2 第 5 行"
    mapping = reconcile(scope, pipe)
    assert len(mapping) == len(set(mapping.values())) == 16
    assert not scope["gaps"]
    del pipe.doc.units[12]
    reconcile(scope, pipe)
    assert [i["location"] for i in scope["gaps"]] == ["表 2 第 5 行"]


def test_standalone_appendix_heading_and_body_enter_review_once(tmp_path):
    doc = Document()
    doc.add_paragraph("引言。")
    doc.add_paragraph("附录 A 人数为 123 人。")
    doc.add_heading("附录 B 原始数据", 1)
    doc.add_paragraph("记录行。")
    pipe, task, path = pipeline(tmp_path, doc)
    assert [u.text for u in pipe.doc.units] == [p.text for p in doc.paragraphs]
    scope = preflight([(path, "主稿.docx")])
    assert len(reconcile(scope, pipe)) == 4
    assert not scope["gaps"]


def test_unreadable_snapshot_and_memory_protection_leave_explicit_range(tmp_path, monkeypatch):
    corrupt = tmp_path / "bad"
    corrupt.write_bytes(b"PRIVATE_BROKEN")
    scope = preflight([(corrupt, "主稿.docx")])
    assert not scope["known"] and len(scope["gaps"]) == 1
    assert "PRIVATE" not in str(scope) and str(tmp_path) not in str(scope)
    path = workbook(tmp_path, '<row r="8"><c><v>1</v></c></row>')
    monkeypatch.setattr(mr, "MAX_FILE_BYTES", 2)
    scope = preflight([(path, "报表.xlsx")])
    assert not scope["known"] and "保护上限" in str(scope["gaps"])


def test_pdf_reference_picture_only_and_legacy_limits(tmp_path):
    path = tmp_path / "pic"
    with pymupdf.open() as pdf:
        pdf.new_page().insert_image((30, 30, 300, 300), stream=image().getvalue())
        pdf.save(path)
    scope = preflight([(path, "主稿.pdf"), (path, "佐证.pdf")])
    assert scope["files"][1]["rows"] == 1
    assert scope["gaps"][0]["location"] == "第 1 页"
    assert "图片" in scope["gaps"][0]["reason"]
    assert mr.read_material(path, "佐证.pdf")["issues"][0]["position"] == "第 1 页"
    file = workbook(tmp_path, '<row><c t="inlineStr"><is><t>' + "人" * 3000 + '</t></is></c></row>')
    assert mr.read_material(file, "附件.xlsx", legacy=True)["rows"] == []
    assert len(mr.read_material(file, "附件.xlsx")["rows"][0]["text"]) == 3000


@pytest.mark.parametrize("include_hidden", [False, True])
def test_confirmed_outbound_contains_only_visible_word_and_authorized_sheets(tmp_path, model, include_hidden):
    from docx.enum.style import WD_STYLE_TYPE
    from docx.oxml.ns import qn
    from openpyxl.comments import Comment

    doc = Document()
    p = doc.add_paragraph("公开主稿。")
    hidden = doc.styles.add_style("HiddenParent", WD_STYLE_TYPE.CHARACTER)
    hidden.font.hidden = True
    child = doc.styles.add_style("HiddenChild", WD_STYLE_TYPE.CHARACTER)
    child.base_style = hidden
    p.add_run("PRIVATE_HIDDEN").font.hidden = True
    p.add_run("PRIVATE_STYLE", style=child)
    p._p.append(element("w:ins", element("w:r", element("w:t", text="PRIVATE_INSERT"))))
    p._p.append(element("w:hyperlink", element("w:r", element("w:t", text="PRIVATE_LINK"))))
    p = doc.add_paragraph()
    begin, end = element("w:fldChar"), element("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    end.set(qn("w:fldCharType"), "end")
    p._p.extend([element("w:r", begin), element("w:r", element("w:instrText", text="PRIVATE_DOMAIN")),
                 element("w:r", element("w:t", text="PRIVATE_DYNAMIC")), element("w:r", end)])
    p._p.append(element("w:r", element("w:pict", element("w:txbxContent", element("w:p",
                     element("w:r", element("w:t", text="PRIVATE_BOX")))))))
    doc.add_picture(image())
    t = doc.add_table(rows=2, cols=1)
    t.cell(0, 0).text = "公开行"
    t.cell(1, 0).text = "PRIVATE_TABLE_ROW"
    t.rows[1]._tr.get_or_add_trPr().append(element("w:hidden"))
    t.cell(0, 0).add_table(rows=1,cols=1).cell(0, 0).text = "可读内表"
    t.cell(1, 0).add_table(rows=1,cols=1).cell(0, 0).text = "PRIVATE_NESTED"
    doc.sections[0].header.paragraphs[0].text = "PRIVATE_HEADER"
    word = BytesIO()
    doc.save(word)

    book = Workbook()
    sheet = book.active
    sheet.title = "明细"
    sheet.append(["公开数据", "=PRIVATE_EXPRESSION()", "SELECTED_COLUMN"])
    sheet["A1"].comment = Comment("PRIVATE_COMMENT", "PRIVATE_AUTHOR")
    sheet.append(["SELECTED_ROW"])
    sheet.row_dimensions[2].hidden = True
    sheet.column_dimensions["C"].hidden = True
    other = book.create_sheet("隐藏来源")
    other.sheet_state = "veryHidden"
    other.append(["SELECTED_SHEET"])
    excel = BytesIO()
    book.save(excel)
    service, task, check = prepare(
        tmp_path, {MAIN: word.getvalue(), REF: excel.getvalue()}, hidden=include_hidden)
    assert not model.requests
    assert check["known"] and "PRIVATE" not in str(check) and "SELECTED" not in str(check)
    assert check["includeHidden"] is include_hidden
    assert any(g["location"] == "明细!B1" and "缓存" in g["reason"] for g in check["gaps"])
    assert all(term in str(check["gaps"]) for term in ("图片", "文本框"))
    assert check["files"][0]["tables"]==["表 1","表 1 第 1 行第 1 列内表 1"]
    assert all(term in str(check["excluded"]) for term in ("链接", "修订", "隐藏", "批注", "域代码"))
    assert "隐藏工作表" in str(check["warnings" if include_hidden else "excluded"])
    task = start(service, task)
    assert model.requests, task.get("coverage", {}).get("modelReview")
    assert "PRIVATE" not in str(model.requests)
    text = " ".join(row["text"] for request in model.requests for row in request["units"])
    assert all(s in text for s in ("公开主稿", "公开行", "可读内表","公开数据"))
    for value in ("SELECTED_ROW", "SELECTED_COLUMN", "SELECTED_SHEET"):
        assert (value in text) is include_hidden
    full = task["coverage"]["fullReview"]
    assert task["status"] == full["status"] == "partial"
    assert "PRIVATE" not in str(full)
    assert all(term in str(full["gaps"]) for term in ("图片", "文本框", "明细!B1"))
    assert "嵌套表格" not in str(full["gaps"])


def test_pdf_support_has_page_identity_and_out_of_scope_rows_are_blocked(tmp_path):
    doc = Document()
    doc.add_paragraph("主稿。")
    pipe, _, main = pipeline(tmp_path, doc)
    path = tmp_path / "a.pdf"
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((80,80), "One line")
        page.insert_text((80,110), "Two lines")
        pdf.save(path)
    scope = preflight([(main, "主稿.docx"), (path, "附件.pdf")])
    first = scope["files"][1]["items"][0]
    rows = mr.read_material(path, "附件.pdf")["rows"]
    assert len(rows) == 2
    rows.append(dict(rows[0], location="第 2 页 第 1 行", text="PRIVATE_UNEXPECTED"))
    pipe.materials = SimpleNamespace(row_map={i: ("附件.pdf",r) for i,r in enumerate(rows)}, stats={})
    reconcile(scope, pipe)
    assert [row["sourceId"] for row in rows] == [first["id"], first["id"], ""]
    assert "第 2 页" in str(scope["gaps"]) and "PRIVATE" not in str(scope["gaps"])
