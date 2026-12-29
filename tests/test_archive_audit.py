"""AI28 所有明细和原稿均为测试时构造，索引中的文件名只作为普通字符串。"""

from pathlib import Path
import sys

import pymupdf
import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, build_units, validate_candidate
from server.ai.archive_audit import check_archive_audit
from server.ai.pipeline import ReviewPipeline
from server.docxparse import DocxParseEngine
from server.pdfparse import PDFParseEngine
from server.store import Store


CAPTION = "表 1 受试者独立采集原始心电波形文件索引"
HEADER = ["受试者编号", "采集日期", "设备编号", "原始波形文件名"]
NAME = "ECG_20250503_083022_017.edf"
CAUTION = "只有文件名重合，各目录下可能是不同文件，建议核对完整路径与原始索引"


def table(caption=CAPTION, header=HEADER, name=NAME):
    t = ParsedTable(caption, 2, "title1", list(header), [
        ["S01", "2025-05-03", "ECG-01", name],
        ["S02", "2025-05-06", "ECG-02", name],
    ], 1)
    anchor(t)
    return t


def anchor(t):
    t.cell_ids = {(r, c): f"cell-{r}-{c}" for r, row in enumerate([t.header, *t.rows])
                  for c, value in enumerate(row) if value}


def extra(t, label, a, b):
    t.header.append(label)
    for row, value in zip(t.rows, (a, b), strict=True):
        row.append(value)
    anchor(t)


def inspect(t, note="", intro=""):
    units = []
    if intro:
        units.append(dict(text=intro, page=t.page, kind="paragraph"))
    units.append(dict(text=t.caption, page=t.page, kind="table_caption", unit_id=t.unit_id))
    if note:
        units.append(dict(text=note, page=t.page, kind="footnote"))
    result = check_archive_audit(build_units(units), [t, t])
    assert result.direction == "AI28"
    for f in result.findings:
        assert validate_candidate(f) == []
        assert (f["direction"], f["ruleId"]) == ("AI28", "AI28-ARCHIVE-NAME")
        assert (f["category"], f["severity"], f["minTier"]) == ("数据完整性", "Warning", "standard")
        assert f["modelConsult"] == "rule-only"
        assert CAUTION in f["reason"]
        assert not any(term in f["reason"] for term in ("伪造", "造假", "抄袭", "内容相同", "同一文件"))
        refs = [f["source"], *f["related"]]
        assert len(refs) == len({s["locationId"] for s in refs}) == 8
        for s in refs:
            assert s["locator"] == "table_cell" and s["tableNo"] == 1 and s["page"] == 2
            assert s["unitId"] == s["locationId"] == t.cell_ids[s["row"], s["col"]]
            assert s["excerpt"] == t.rows[s["row"] - 1][s["col"]]
            assert s["excerpt"] in f["reason"]
            assert s["locationId"] in f["profileCellIds"]
    return result.findings


def test_exact_pair_with_caution_and_mapping_only():
    t = table()
    extra(t, "备注", "常规", "已归档")
    f, = inspect(t, "本表只列文件名，目录另存。")
    assert f["source"]["locationId"] == t.cell_ids[1, 3]
    assert f["related"][0]["locationId"] == t.cell_ids[2, 3]
    assert set(f["profileCellIds"]) == {t.cell_ids[r, c] for r in range(3) for c in range(4)}
    assert "常规" not in str(f) and "已归档" not in str(f)
    assert inspect(t)[0] == f


@pytest.mark.parametrize("header,caption,name", [
    (HEADER, CAPTION, NAME),
    (["受试者", "佩戴日期", "记录仪编号", "文件名"], "附表A1 归档索引", "Holter_0503_083022_017.ecg"),
    (["患者编号", "扫描日期", "扫描仪序列号", "原始影像文件名"], "表2 影像扫描", "MR_20250503_017.dcm"),
    (["参与者ID", "记录时间", "采集设备ID", "源文件名"], "表1 原始脑电信号", "EEG_20250503_017.bdf"),
    (["Subject ID", "Acquisition date", "Device ID", "Raw filename"], "Table 1 ECG", NAME),
    (["Patient ID", "Scan date", "Scanner serial number", "Original image file"], "Table 1 MRI", "MR_20250503_017.nii.gz"),
])
def test_capture_wording(header, caption, name):
    t = table(caption, header, name)
    assert inspect(t, intro="本次采集为一人一机，逐人单独导出，目录另存。")


@pytest.mark.parametrize("date1,date2", [
    ("2025-05-03", "2025/5/6"), ("2025年5月3日", "2025.5.6"), ("20250503", "2025-05-04 09:30"),
    ("2024-02-29T13:30:21", "2024-03-01"), ("05/03", "05/06"), ("5月3日", "5月6日"),
])
def test_calendar(date1, date2):
    t = table()
    t.rows[0][1], t.rows[1][1] = date1, date2
    assert inspect(t, intro="同一采集期，每人一台记录仪。")


@pytest.mark.parametrize("date1,date2", [
    ("2025-05-03", "2025/5/3"), ("2025年5月3日", "20250503"), ("2025-05-03", "05/04"),
    ("2025-02-21 9:30", "2025-02-21 17:30"), ("2025-02-21T09:00:00", "2025-02-21"),
    ("2025-02-29", "2025-02-27"), ("D1", "D2"), ("未知", "2025-05-03"),
    ("5月3日", "05/03"), ("2/30", "05/03"), ("2025-02-22 25:30", "2025-02-21"),
])
def test_calendar_gaps_or_same_day(date1, date2):
    t = table()
    t.rows[0][1], t.rows[1][1] = date1, date2
    assert not inspect(t)


@pytest.mark.parametrize("note", [
    "同次采集重复读取", "同一人在不同日期重复阅片", "同一份原始文件", "同一原始记录的两个副本",
    "多名受试者共用文件", "共享一份原始波形", "共用记录仪", "共享区公共样例", "合并导出",
    "同一记录仪重导出", "集中导出", "合并压缩包", "两人数据拼接为一个文件", "同一次采集的二次读取",
    "将一份信号拆分为两次分析", "批量导出", "派生波形", "处理后结果", "缩略图", "备份",
    "默认文件名", "每个目录使用固定的文件名", "设备采用统一命名规则", "文件名固定", "每天重新计数",
    "各台记录仪均命名为同一个名字", "已核实完整路径不同", "两台仪器的实际路径有别",
    "模拟数据", "教学", "模板", "培训用", "未独立采集", "占位", "样例", "原始文件缺失", "未保存",
    "Shared file", "Fixed naming convention", "Merged export", "Repeat reading", "Template",
    "Demo records", "Different full paths", "Same session", "Synthetic data", "Processed signals",
])
def test_disqualifying_context_or_row(note):
    t = table()
    assert not inspect(t, note=note)
    assert not inspect(t, intro=note)
    extra(t, "备注", "正常", note)
    assert not inspect(t)


@pytest.mark.parametrize("note", [
    "未合并导出", "无共享文件", "未共用设备", "仅列文件名，完整目录另存", "表 11 为模拟记录",
    "本表按受试者分别存入各自目录，此处只列文件名。", "表 2 合并导出", "未使用固定文件名",
])
def test_filename_only_or_other_tables(note):
    assert inspect(table(), note=note)


@pytest.mark.parametrize("col,other", [
    (0, "S01"), (0, "S.001"), (0, "s-1"), (0, "S_1"), (0, "Ｓ００１"), (0, "受试者S1"),
    (0, "01"), (0, "患者001"), (0, "SUBJ-01"),
    (0, "TEST02"), (0, "样本02"), (0, "张某"), (0, "13500000002"), (0, "组2"), (0, "Group2"),
    (0, "NA"), (0, "unknown"), (0, "未知"), (0, ""), (0, "0"),
    (2, "ECG01"), (2, "ecg_1"), (2, "记录仪ECG-1"), (2, "ＥＣＧ．００１"), (2, "NA"),
    (2, "N/A"), (2, "N.A."), (2, "UNKNOWN"), (2, "默认"), (2, "--"), (2, "null"),
    (3, NAME.lower()), (3, NAME.upper()), (3, NAME.replace("017", "018")), (3, NAME.replace("_", "-")),
    (3, NAME.replace(".edf", ".ecg")), (3, "B/" + NAME), (3, "B\\" + NAME), (3, NAME + "*"),
])
def test_same_or_ambiguous_identity_and_inexact_filename(col, other):
    t = table()
    t.rows[1][col] = other
    assert not inspect(t)


@pytest.mark.parametrize("col", [0, 2])
def test_segmented_code_spelling_variants(col):
    t = table()
    t.rows[0][col], t.rows[1][col] = "A01-002", "a1.2"
    assert not inspect(t)


@pytest.mark.parametrize("name", [
    "", "NA", "NA.edf", "NULL", "未采集", "—", "record.edf", "record_000001.edf", "ECG_20250503.edf",
    "ECG_2025-05-03.edf", "RAW.ECG", "data.bin", "image001.dcm", "ECG_0000000000_001.edf",
    "匿名_缺失_20250503083022.edf", "placeholder_20250503_12345.edf", "ECG_20250503_12345_mock.edf",
    NAME + ".zip", NAME + ".exe", "//host/" + NAME, "C:\\archive\\" + NAME, "../" + NAME,
    "/archive/" + NAME, "https://invalid.example/" + NAME, NAME + "; " + NAME, NAME + "\n" + NAME,
    NAME.replace("_", "%2F"), "file:" + NAME, "<" + NAME + ">", NAME + "?v=1", "20251212_321.pdf",
])
def test_generic_or_nonliteral_names(name):
    assert not inspect(table(name=name))


@pytest.mark.parametrize("col,header", [
    (0, "组别"), (0, "样本号"), (0, "记录编号"), (0, "姓名"), (0, "设备编号"),
    (1, "导出日期"), (1, "上传时间"), (1, "复核日期"), (1, "访视日"), (1, "登记日期"),
    (2, "设备型号"), (2, "设备品牌"), (2, "中心编号"), (2, "读取仪编号"),
    (3, "结果文件名"), (3, "报告文件名"), (3, "合并导出文件"), (3, "文件路径"), (3, "备注"),
])
def test_roles_of_all_four_columns_are_required(col, header):
    t = table()
    t.header[col] = header
    assert not inspect(t)


@pytest.mark.parametrize("label", ["数据来源", "文件角色", "信号类型", "导联", "研究编号", "采集期间", "中心编号"])
def test_matching_source_role_and_acquisition_period(label):
    t = table()
    extra(t, label, "X1", "X1")
    assert inspect(t)
    t.rows[1][-1] = "X2"
    assert not inspect(t)
    t.rows[1][-1] = "X1"
    del t.cell_ids[2, 4]
    assert not inspect(t)


@pytest.mark.parametrize("label", ["原始记录编号", "文件ID", "Session ID", "采集号"])
def test_shared_source_identifier(label):
    t = table()
    extra(t, label, "X1", "X2")
    assert inspect(t)
    t.rows[1][-1] = "X-001"
    assert not inspect(t)


@pytest.mark.parametrize("label", ["目录", "所在文件夹", "完整路径", "Path", "Storage folder"])
def test_paths_remain_unexamined(label):
    t = table()
    extra(t, label, "/a", "/b")
    assert not inspect(t)


def test_table_anchors_and_non_rectangular_tables():
    for r, c in table().cell_ids:
        t = table()
        t.merged_cells.add((r, c))
        assert not inspect(t)
        t = table()
        t.cell_ids[r, c] = t.cell_ids[1 if not r else 0, c]
        assert not inspect(t)
        if r:
            t = table()
            del t.cell_ids[r, c]
            assert not inspect(t)
    t = table()
    t.rows[1].pop()
    assert not inspect(t)
    for h in HEADER:
        t = table()
        extra(t, h, "Z01", "Z02")
        assert not inspect(t)


def test_only_one_comparable_pair_and_no_cross_table_join():
    t = table()
    t.rows.insert(1, ["S03", "2025-05-03", "ECG-02", NAME])
    t.rows.append(["S04", "2025-05-10", "ECG-04", NAME])
    anchor(t)
    f, = inspect(t)
    assert {s["row"] for s in [f["source"], *f["related"]]} == {1, 3}
    assert "S03" not in str(f) and "S04" not in str(f)
    a, b = table(), table()
    a.rows.pop()
    b.rows.pop(0)
    anchor(a)
    anchor(b)
    assert not check_archive_audit(build_units([]), [a, b]).findings


def test_scope_title_and_only_local_context_may_support_independent_acquisition():
    t = table("附表 A1 归档索引", ["受试者", "佩戴日期", "记录仪编号", "文件名"])
    t.printed_label = ""
    assert not inspect(t)
    assert inspect(t, intro="本次为一人一机分别导出，详见附表 A1。")
    assert not inspect(t, intro="一人一机分别导出，详见附表 A2。")
    t.scope_title = "心电记录 / 原始波形"
    assert inspect(t)
    assert not inspect(t, note="附表 A1 为教学用模拟数据。")
    t.scope_title = ""
    intro = dict(kind="paragraph", page=t.page, text="一人一机单独导出。")
    caption = dict(kind="table_caption", page=t.page, text=t.caption, unit_id=t.unit_id)
    other = dict(kind="table_caption", page=t.page, text="附表 A2 影像资料")
    for docs in ([intro, other, caption], [caption, intro, other]):
        assert not check_archive_audit(build_units(docs), [t]).findings


@pytest.mark.parametrize("fmt, caption", [
    ("docx", CAPTION), ("pdf", CAPTION), ("docx", "附表 A1 归档索引"), ("docx", ""),
])
def test_synthetic_report_anchors_round_trip(tmp_path, fmt, caption):
    t = table(caption=caption, name="ECG_0503_083022_017.ecg")
    if caption != CAPTION:
        t.header = ["受试者编号", "佩戴日期（月/日）", "记录仪编号", "文件名（.ecg）"]
        t.rows[0][1], t.rows[1][1] = "05/03", "05/06"
    extra(t, "备注", "正常", "正常")
    path = tmp_path / f"index.{fmt}"
    matrix = [t.header, *t.rows]
    if fmt == "docx":
        document = Document()
        if caption != CAPTION:
            document.add_heading("心电监测", level=1)
            document.add_paragraph("本期采用一人一机，按受试者单独导出。各自的目录另存，这里只列文件名。")
        if t.caption:
            document.add_paragraph(t.caption)
        grid = document.add_table(rows=len(matrix), cols=len(t.header))
        for r, row in enumerate(matrix):
            for c, value in enumerate(row):
                grid.cell(r, c).text = value
        document.save(path)
    else:
        with pymupdf.open() as document:
            page = document.new_page(width=930)
            page.insert_text((30, 60), t.caption, fontname="china-s", fontsize=10)
            for r, row in enumerate(matrix):
                for c, value in enumerate(row):
                    x, y = 30 + 170*c, 85 + 26*r
                    page.draw_rect((x, y, x + 170, y + 26), width=.4)
                    page.insert_text((x+2, y+16), value, fontname="helv" if value.isascii() else "china-s", fontsize=10)
            document.save(path)
    store = Store(tmp_path / "store")
    engine = DocxParseEngine if fmt == "docx" else PDFParseEngine
    index = engine(store).parse_document(path, "test", "rev", "archive")
    task = dict(projectId="test", documentVersion="rev", sourceSha256=index.snapshotSha256,
                format=fmt, snapshotPath=str(path), coverage={})
    pipeline = ReviewPipeline(store, task)
    f, = check_archive_audit(pipeline.doc, pipeline.tables).findings
    for source in [f["source"], *f["related"]]:
        ref = pipeline.query.locate_source(source)
        assert ref.found and ref.excerpt == source["excerpt"]
    parsed, = pipeline.tables
    assert set(f["profileCellIds"]) == {parsed.cell_ids[r, c] for r in range(3) for c in range(4)}
    receipt = pipeline.run("AI13", {})
    audit, = [check for check in receipt["additionalChecks"] if check["direction"] == "AI28"]
    assert audit["counts"] == {"total": 1, "warning": 1, "error": 0}
    public = pipeline.aggregate([receipt], {})
    visible, = [f for f in public["findings"] if f["ruleId"] == "AI28-ARCHIVE-NAME"]
    assert not visible.get("unverifiedEvidence") and "profileCellIds" not in visible
    assert len(visible["related"]) == 7 and CAUTION in visible["reason"]
    parsed.rows[1][3] = "ECG_0503_083022_018.ecg"
    assert not check_archive_audit(pipeline.doc, pipeline.tables).findings
