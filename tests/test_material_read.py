"""材料预检与读取。所有快照和研究编号均在测试中合成。"""
import hashlib
import json
from pathlib import Path
import sys
from zipfile import ZipFile

from docx import Document
from openpyxl import Workbook
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import material_read
from server.material_read import plan_materials, read_material


def _file(tmp_path, name, *rows, sheet=None):
    # The snapshot deliberately has no extension and a name unrelated to the original.
    snapshot = tmp_path / f"private-copy-{len(list(tmp_path.iterdir()))}"
    if name.lower().endswith(".docx"):
        doc = Document()
        for row in rows:
            if isinstance(row, str):
                doc.add_paragraph(row)
            else:
                table = doc.add_table(rows=0, cols=len(row[0]))
                for values in row:
                    for cell, value in zip(table.add_row().cells, values):
                        cell.text = str(value)
        doc.save(snapshot)
    elif name.lower().endswith(".pdf"):
        with pymupdf.open() as doc:
            page = doc.new_page()
            for i, row in enumerate(rows):
                page.insert_text((72, 72 + 20 * i), row)
            doc.save(snapshot)
    else:
        book = Workbook()
        book.active.title = sheet or "汇总"
        for row in rows:
            book.active.append(row)
        book.save(snapshot)
    return {"file": snapshot, "path": name, "size": snapshot.stat().st_size,
            "sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest()}


def _refs(plan):
    return {report["path"]: {ref["path"] for ref in report["references"]} for report in plan["reports"]}


def _fields(read):
    return [field for row in read["rows"] for field in row["fields"]]


def test_docx_paragraph_and_table_order_preserves_locations_and_source(tmp_path):
    item = _file(tmp_path, "项目/分析报告.DOCX", "", "本研究共纳入118例。", "表 14.1.1",
                 [("指标", "数量", "单位"), ("纳入", 108, "例"), ("退出", 0, "例")],
                 "研究结论", [("筛选人数", "130")])
    result = read_material(item["file"], item["path"])
    assert not result["limited"]
    assert [r["location"] for r in result["rows"]] == [
        "第 2 段", "第 3 段", "表 1 第 1 行", "表 1 第 2 行", "表 1 第 3 行", "第 4 段", "表 2 第 1 行"]
    assert result["rows"][0]["text"] == "本研究共纳入118例。"
    assert _fields(result) == [
        {"label": "纳入 数量（例）", "value": "108", "location": "表 1 第 2 行 第 2 列"},
        {"label": "退出 数量（例）", "value": "0", "location": "表 1 第 3 行 第 2 列"},
        {"label": "筛选人数", "value": "130", "location": "表 2 第 1 行 第 2 列"}]
    assert item["sha256"] == hashlib.sha256(item["file"].read_bytes()).hexdigest()
    assert str(tmp_path) not in json.dumps(result, ensure_ascii=False)


def test_xlsx_metadata_then_headers_sparse_addresses_and_units(tmp_path):
    item = _file(tmp_path, "来源/入组.xlsx", ["试验编号", "ST-081"],
                 ["人群", None, "入组人数（例）", "退出人数（例）"], ["全体", None, 108, 0], sheet="统计 表")
    read = read_material(item["file"], item["path"])
    assert read["sheets"] == ["统计 表"]
    assert read["rows"][-1]["location"] == "统计 表!A3:D3"
    assert _fields(read) == [
        {"label": "全体 入组人数（例）", "value": "108", "location": "统计 表!C3"},
        {"label": "全体 退出人数（例）", "value": "0", "location": "统计 表!D3"}]


def test_xlsx_formula_uses_only_original_cache_and_omits_empty_cache(tmp_path):
    book = Workbook()
    book.active.title = "样本"
    book.active.append(["项目", "数值", "单位"])
    book.active.append(["入组", "=12+7", "例"])
    book.active.append(["完成", "=SUM(B2:B2)", "例"])
    book.active.append(["退出", 0, "例"])
    book.create_sheet("其他").append(["观察值", 0.23])
    original = tmp_path / "example.xlsx"
    book.save(original)
    # Stub a deliberately stale formula result, distinct from a recalculation.
    snapshot = tmp_path / "copy"
    with ZipFile(original) as src, ZipFile(snapshot, "w") as dst:
        for part in src.namelist():
            raw = src.read(part)
            if part == "xl/worksheets/sheet1.xml":
                raw = raw.replace(b"<f>12+7</f><v></v>", b"<f>12+7</f><v>108</v>")
            dst.writestr(part, raw)
    read = read_material(snapshot, "数据.xlsx")
    assert {f["location"]: f["value"] for f in _fields(read)} == {
        "样本!B2": "108", "样本!B4": "0", "其他!B1": "0.23"}
    assert any("样本!B3" in note and "缓存" in note for note in read["limited"])
    assert "SUM" not in str(read) and "12+7" not in str(read)


def test_shared_strings_rich_text_and_external_worksheet_are_not_followed(tmp_path):
    file = tmp_path / "copy"
    ns = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    with ZipFile(file, "w") as pkg:
        pkg.writestr("xl/workbook.xml",
                     f'<workbook xmlns="{ns}" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
                     '<sheets><sheet name="样本" r:id="a"/><sheet name="外部" r:id="b"/></sheets></workbook>')
        pkg.writestr("xl/_rels/workbook.xml.rels",
                     '<Relationships><Relationship Id="a" Target="worksheets/sheet1.xml"/>'
                     '<Relationship Id="b" TargetMode="External" Target="worksheets/sheet2.xml"/></Relationships>')
        pkg.writestr("xl/sharedStrings.xml", f'<sst xmlns="{ns}"><si><r><t>纳入</t></r><r><t>人数</t></r></si></sst>')
        for no in (1, 2):
            pkg.writestr(f"xl/worksheets/sheet{no}.xml",
                         f'<worksheet xmlns="{ns}"><sheetData><row r="42"><c r="Z42" t="s"><v>0</v></c>'
                         '<c r="AA42"><v>108.00</v></c></row></sheetData></worksheet>')
    result = read_material(file, "数据.xlsx")
    assert _fields(result) == [{"label": "纳入人数", "value": "108.00", "location": "样本!AA42"}]
    assert any("外部" in note for note in result["limited"])


def test_pdf_native_lines_tables_and_image_only_page(tmp_path):
    snapshot = tmp_path / "copy"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "Clinical study report")
        page.insert_text((72, 92), "Table 14.1.2. Participant counts")
        for i in range(4):
            page.draw_line((72, 110 + i * 25), (372, 110 + i * 25))
            page.draw_line((72 + i * 100, 110), (72 + i * 100, 185))
        for i, row in enumerate([("Metric", "Count", "Unit"), ("Enrolled", "108", "subjects"),
                                 ("Dropped", "0", "subjects")]):
            for j, v in enumerate(row):
                page.insert_text((78 + j * 100, 128 + i * 25), v)
        doc.new_page().draw_rect((30, 30, 400, 300))
        doc.save(snapshot)
    read = read_material(snapshot, "总结.pdf")
    assert read["rows"][0]["location"] == "第 1 页 第 1 行"
    assert sum("108" in row["text"] for row in read["rows"]) == 1
    assert _fields(read)[0] == {"label": "Enrolled Count（subjects）", "value": "108",
                                "location": "第 1 页 表 1 第 2 行 第 2 列"}
    assert any("第 2 页" in note for note in read["limited"])


def test_preview_and_full_read_have_separate_explicit_limits(tmp_path, monkeypatch):
    item = _file(tmp_path, "附表.xlsx", ["指标", "数值"], *[["入组", i] for i in range(30)])
    sample = read_material(item["file"], item["path"], preview=True)
    assert len(sample["rows"]) == 20 and sample["limited"]
    full = read_material(item["file"], item["path"])
    assert len(full["rows"]) == 31 and not full["limited"]
    monkeypatch.setattr(material_read, "MAX_ROWS", 10)
    bounded = read_material(item["file"], item["path"])
    assert len(bounded["rows"]) == 10 and any("10 行" in note for note in bounded["limited"])
    monkeypatch.setattr(material_read, "MAX_FILE_BYTES", 5)
    skipped = read_material(item["file"], item["path"])
    assert not skipped["rows"] and "跳过" in skipped["limited"][0]


@pytest.mark.parametrize("name", ["加密.pdf", "损坏.docx", "错误.xlsx", "其他.xls"])
def test_invalid_or_missing_snapshot_only_returns_safe_limit(tmp_path, name):
    snapshot = tmp_path / "private-real-path"
    snapshot.write_bytes(b"broken")
    for file in (snapshot, tmp_path / "absent"):
        result = read_material(file, name)
        assert not result["rows"] and result["limited"]
        assert str(tmp_path) not in str(result) and "private-real-path" not in str(result)


def test_names_and_content_do_not_assign_roles_or_relationships(tmp_path):
    items = [
        _file(tmp_path, "结果一.docx", "群体药代动力学分析报告", "研究编号 SY-101", "分析结果汇总见表14.2.1。"),
        _file(tmp_path, "模拟.pdf", "PBPK study report", "Study No. SY-102", "See Table 14.2.1."),
        _file(tmp_path, "临床/定稿.docx", "临床试验总结报告", "研究编号 SY-103", "本研究共纳入118例。"),
        _file(tmp_path, "表格/协变量.xlsx", ["研究编号", "SY-101"], ["参数", "值"], ["协变量", 4]),
        _file(tmp_path, "表格/参数.xlsx", ["研究编号", "SY-102"], ["虚拟人群", 50]),
        _file(tmp_path, "附件/表14.2.1.docx", "PPK 协变量筛选清单"),
        _file(tmp_path, "附件/表14.2.10.docx", "PPK 补充清单"),
        _file(tmp_path, "附件/附表.pdf", "PBPK Table 14.2.1"),
        _file(tmp_path, "表格/数据.xlsx", ["试验编号", "SY-103"], ["纳入人数", 108]),
        _file(tmp_path, "临床/方案.docx", "临床试验方案", "试验编号 SY-103"),
        _file(tmp_path, "临床/病例报告表.docx", "试验编号 SY-404"),
        _file(tmp_path, "表格/其他.xlsx", ["试验编号", "SY-404"], ["纳入人数", 118]),
        _file(tmp_path, "备忘录.docx", "交接时间待定。"),
    ]
    plan = plan_materials(items)
    expected = {f["path"]: set() for f in items if not f["path"].endswith(".xlsx")}
    assert _refs(plan) == expected == _refs(plan_materials(list(reversed(items))))
    assert [f["path"] for f in plan["files"]] == [item["path"] for item in items]
    for info in plan["files"]:
        assert info["role"] == ("support" if info["path"].endswith(".xlsx") else "report")
        assert not info["studyIds"] and not info["roleLocked"]
        assert "格式" in info["reason"] and "待确认" in info["reason"]
    public = json.dumps(plan, ensure_ascii=False)
    assert all(token not in public for token in ("private-copy-", "SY-101", "SY-102", "SY-103", "SY-404"))


def test_one_candidate_can_preselect_all_selected_excel_files_by_format(tmp_path):
    report = _file(tmp_path, "工作稿.docx", "本研究共纳入118例，详见附件“随机数据.xlsx”。")
    evidence = _file(tmp_path, "来源/随机数据.xlsx", ["人数", 108])
    unrelated = _file(tmp_path, "数据.xlsx", ["项目预算", 1000])
    plan = plan_materials([report, evidence, unrelated])
    assert _refs(plan) == {"工作稿.docx": {"来源/随机数据.xlsx", "数据.xlsx"}}
    assert all("按 Excel 格式" in r["reason"] and "待确认" in r["reason"]
               for r in plan["reports"][0]["references"])


def test_cited_relative_path_never_hides_another_selected_file(tmp_path):
    report = _file(tmp_path, "研究/初稿/主报告.docx", "详见 ../终稿/数据.xlsx。")
    a = _file(tmp_path, "研究/初稿/数据.xlsx", ["入组人数", 118])
    b = _file(tmp_path, "研究/终稿/数据.xlsx", ["入组人数", 108])
    plan = plan_materials([report, a, b])
    assert _refs(plan) == {report["path"]: {a["path"], b["path"]}}
    assert all("引用" not in v["reason"] for v in plan["reports"][0]["references"])


def test_identical_basenames_keep_both_paths_and_no_guessed_links(tmp_path):
    first = _file(tmp_path, "甲/报告.docx", "试验编号 XG-001。参见观察.xlsx。")
    second = _file(tmp_path, "乙/报告.docx", "试验编号 XG-002。参见观察.xlsx。")
    a = _file(tmp_path, "甲/观察.xlsx", ["试验编号", "XG-001"])
    b = _file(tmp_path, "乙/观察.xlsx", ["试验编号", "XG-002"])
    plan = plan_materials([first, second, a, b])
    assert _refs(plan) == {first["path"]: set(), second["path"]: set()}
    assert {r["path"] for r in plan["files"]} == {first["path"], second["path"], a["path"], b["path"]}


def test_spreadsheet_headers_or_study_codes_never_gate_manual_selection(tmp_path):
    report = _file(tmp_path, "甲/临床报告.docx", "试验编号 XG-002。参见观察.xlsx。")
    wrong = _file(tmp_path, "甲/观察.xlsx", ["试验编号", "XG-001"])
    correct = _file(tmp_path, "乙/观察.xlsx", ["试验编号", "XG-002"])
    assert _refs(plan_materials([report, wrong, correct])) == {report["path"]: {wrong["path"], correct["path"]}}
    assert _refs(plan_materials([report, wrong])) == {report["path"]: {wrong["path"]}}


def test_adjacent_supports_remain_unassigned_with_multiple_reports(tmp_path):
    first = _file(tmp_path, "甲/报告.docx", "方法和结果")
    second = _file(tmp_path, "乙/报告.docx", "方法和结果")
    first_attachment = _file(tmp_path, "甲/佐证/数据.xlsx", ["指标", 123])
    second_attachment = _file(tmp_path, "乙/佐证/数据.xlsx", ["指标", 77])
    common = _file(tmp_path, "附件/数据.xlsx", ["指标", 88])
    assert _refs(plan_materials([first, second, first_attachment, second_attachment, common])) == {
        first["path"]: set(), second["path"]: set()}


def test_sheet_and_text_citations_never_override_explicit_roles(tmp_path):
    a = _file(tmp_path, "甲/报告.docx", "详见工作表“随机序列表”，参照独立说明.docx。")
    b = _file(tmp_path, "乙/报告.docx", "见独立说明.docx。")
    xlsx = _file(tmp_path, "材料/源表.xlsx", ["序号", "分组"], [1, "A"], sheet="随机序列表")
    shared = _file(tmp_path, "材料/独立说明.docx", "模拟数据来源记录。")
    roles = {a["path"]: "support", shared["path"]: "report", xlsx["path"]: "uncertain"}
    plan = plan_materials([a, b, xlsx, shared], roles=roles)
    assert _refs(plan) == {b["path"]: set(), shared["path"]: set()}
    for row in plan["files"]:
        assert row["roleLocked"] == (row["path"] in roles)
        if row["roleLocked"]:
            assert row["role"] == roles[row["path"]] and "手动" in row["reason"]


def test_cited_word_record_remains_an_adjustable_candidate_until_confirmed(tmp_path):
    report = _file(tmp_path, "主报告.docx", "本研究共纳入118例。详见原始核对.docx。")
    record = _file(tmp_path, "原始核对.docx", "本研究共纳入108例受试者。")
    plan = plan_materials([report, record])
    assert _refs(plan) == {report["path"]: set(), record["path"]: set()}
    manual = plan_materials([report, record], roles={record["path"]: "support"})
    assert _refs(manual) == {report["path"]: set()}
    assert manual["files"][1]["role"] == "support" and manual["files"][1]["roleLocked"]


def test_packaging_suffixes_do_not_choose_between_spreadsheets(tmp_path):
    report = _file(tmp_path, "AB-101-PPK报告.docx", "群体药代动力学报告")
    evidence = _file(tmp_path, "数据/AB_101-v2.xlsx", ["受试者人数", 108])
    wrong = _file(tmp_path, "数据/AB_102-v2.xlsx", ["受试者人数", 118])
    plan = plan_materials([report, evidence, wrong])
    assert _refs(plan) == {report["path"]: {evidence["path"], wrong["path"]}}
    assert "AB-101" not in plan["reports"][0]["references"][0]["reason"]


def test_all_explicit_supports_remain_without_a_report(tmp_path):
    items = [_file(tmp_path, "附表1.xlsx", ["人数", 108]),
             _file(tmp_path, "研究方案.docx", "研究目的", "研究方法", "试验方案"),
             _file(tmp_path, "附件.pdf", "Table 14.1")]
    plan = plan_materials(items, roles={row["path"]: "support" for row in items})
    assert not plan["reports"] and all(f["role"] == "support" and f["roleLocked"] for f in plan["files"])


def test_empty_or_corrupt_file_keeps_its_format_choice_and_an_extraction_gap(tmp_path):
    doc = _file(tmp_path, "研究方案.docx", "")
    book = _file(tmp_path, "明细.XLSX")
    bad = _file(tmp_path, "演练.pdf", "empty")
    bad["file"].write_bytes(b"broken")
    plan = plan_materials([doc, book, bad])
    assert all(f["limited"] for f in plan["files"])
    assert _refs(plan) == {doc["path"]: set(), bad["path"]: set()}
    assert "private-copy-" not in str(plan)
