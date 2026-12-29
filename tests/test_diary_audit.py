"""电子日记核查使用本文件自行构造的表和本地锚点。"""

from pathlib import Path
import sys

import pymupdf
import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, build_units, validate_candidate
from server.ai.diary_audit import check_diary_audit
from server.ai.pipeline import ReviewPipeline
from server.docxparse import DocxParseEngine
from server.pdfparse import PDFParseEngine
from server.store import Store


CAPTION = "表 1 受试者电子日记采集记录"
HEAD = ["受试者编号", "逐次评分", "逐次作答耗时（秒）"]
SCORES = ["3", "6", "4", "5"]
DURATIONS = ["27", "39", "31", "46"]
DAYS = ["D1", "D2", "D3", "D10"]


def table(header, rows, caption=CAPTION):
    t = ParsedTable(caption, 2, "title1", list(header), [list(row) for row in rows], 1)
    t.cell_ids = {(r, c): f"cell-{r}-{c}" for r, row in enumerate([t.header, *t.rows])
                  for c, value in enumerate(row) if value}
    return t


def packed(*codes, scores=SCORES, times=DURATIONS, header=HEAD, caption=CAPTION):
    return table(header, [[code, "、".join(scores), "、".join(times)]
                          for code in codes or ("S01", "S02")], caption)


def long_form(*codes, days=DAYS):
    return table(["受试者", "研究日", "症状评分（分）", "填写用时/s"],
                 [[code, day, score, duration] for code in codes or ("S01", "S02")
                  for day, score, duration in zip(days, SCORES, DURATIONS)])


def add_column(t, column, values):
    c = len(t.header)
    t.header.append(column)
    t.cell_ids[0, c] = f"cell-0-{c}"
    for r, (row, value) in enumerate(zip(t.rows, values, strict=True), 1):
        row.append(value)
        t.cell_ids[r, c] = f"cell-{r}-{c}"


def inspect(t, note="", repeat=False):
    units = [{"text": t.caption, "unit_id": t.unit_id, "kind": "table_caption", "page": t.page}]
    if note:
        units.append({"text": note, "kind": "footnote", "page": t.page})
    result = check_diary_audit(build_units(units), [t, t] if repeat else [t])
    assert result.direction == "AI25"
    for f in result.findings:
        assert validate_candidate(f) == []
        assert f["direction"] == "AI25" and f["ruleId"] == "AI25-DIARY-REUSE"
        assert (f["category"], f["severity"], f["minTier"]) == ("数据完整性", "Warning", "standard")
        assert f["modelConsult"] == "rule-only"
        assert "请核对" in f["reason"]
        assert not any(word in f["reason"] for word in ("造假", "伪造", "抄袭", "作弊"))
        sources = [f["source"], *f["related"]]
        assert 6 <= len(sources) == len({s["locationId"] for s in sources}) <= 12
        assert f["profileCellIds"] == sorted(set(f["profileCellIds"]))
        for s in sources:
            assert s["locator"] == "table_cell" and s["tableNo"] == 1 and s["page"] == 2
            assert s["unitId"] == s["locationId"] == t.cell_ids[s["row"], s["col"]]
            assert s["locationId"] in f["profileCellIds"]
            assert s["excerpt"] == (t.rows[s["row"] - 1] if s["row"] else t.header)[s["col"]]
    return result.findings


def test_two_subjects_only_with_replay_and_no_unrelated_columns():
    t = packed("S01", "S02", "S03")
    add_column(t, "备注", ["已检查", "已填报", "待核实"])
    f, = inspect(t, repeat=True)
    assert f == inspect(t)[0]
    assert all(part in f["reason"] for part in ("S01", "S02", "4", "评分", "耗时", "27", "46"))
    assert all(part not in str(f) for part in ("S03", "已检查", "已填报", "备注"))
    assert f["source"]["locationId"] == t.cell_ids[1, 1]
    assert f["related"][0]["locationId"] == t.cell_ids[2, 1]
    assert {(s["row"], s["col"]) for s in [f["source"], *f["related"]]} >= {
        (r, c) for r in (1, 2) for c in range(3)}
    assert set(f["profileCellIds"]) == {t.cell_ids[r, c] for r in range(3) for c in range(3)}
    t.rows[1][-1] = "研究者代填"
    f, = inspect(t)
    assert "S03" in f["reason"] and "S02" not in f["reason"]


@pytest.mark.parametrize("prefix", ["逐次", "逐日", "逐晚", "各次", "每日", "每次"])
@pytest.mark.parametrize("sep", ["，", "；", " / ", " | ", " ", "\n"])
def test_separators_and_diary_headers(prefix, sep):
    t = packed(header=["受试者", prefix + "评分（分）", prefix + "耗时（秒）"])
    t.rows[1][1] = sep.join(SCORES)
    t.rows[1][2] = sep.join(DURATIONS)
    assert len(inspect(t)) == 1


@pytest.mark.parametrize("header, caption", [
    (["Subject ID", "Daily scores", "Completion time (seconds)"], "Table 1 Electronic patient diary"),
    (["USUBJID", "Score sequence", "Response times (s)"], "Table 1 eDiary records"),
    (["Participant ID", "Daily scores", "Duration (min)"], "Table 1 ePRO records"),
    (["患者ID", "疼痛评分序列", "作答时长序列（秒）"], "表 1 ePRO 填报明细"),
    (["编号", "日记得分", "填报用时"], CAPTION),
])
def test_alternate_headers(header, caption):
    assert inspect(packed(header=header, caption=caption))


@pytest.mark.parametrize("days", [DAYS, ["1", "2", "3", "4"], ["第1天", "第2天", "第3天", "第4天"],
                                  ["Day 1", "Day 2", "Day 3", "Day 4"],
                                  ["2026/12/01", "2026/12/02", "2026/12/03", "2026/12/10"],
                                  ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-10"]])
def test_sorted_complete_profile_in_long_table(days):
    t = long_form("S01", "S02", "S03", days=days)
    t.rows[4:8] = reversed(t.rows[4:8])
    add_column(t, "备注", ["已核"] * len(t.rows))
    f, = inspect(t)
    assert f["source"]["locationId"] == t.cell_ids[1, 2]
    assert f["related"][0]["locationId"] == t.cell_ids[8, 2]
    assert set(f["profileCellIds"]) == {t.cell_ids[r, c] for r in range(9) for c in range(4)}
    assert {(s["row"], s["col"]) for s in [f["source"], *f["related"]]} >= {
        (r, c) for r in (1, 8) for c in range(4)}
    assert all(part in f["reason"] for part in (days[0], days[-1], "27", "46"))


@pytest.mark.parametrize("column", [1, 2])
@pytest.mark.parametrize("point", range(4))
def test_either_measure_changed_at_any_point_removes_both_formats(column, point):
    t = packed()
    fields = t.rows[1][column].split("、")
    fields[point] += ".0"
    t.rows[1][column] = "、".join(fields)
    assert not inspect(t)
    fields[point] = "18"
    t.rows[1][column] = "、".join(fields)
    assert not inspect(t)
    t = long_form()
    t.rows[4 + point][column + 1] += ".0"
    assert not inspect(t)
    t.rows[4 + point][column + 1] = "18"
    assert not inspect(t)


@pytest.mark.parametrize("note", [
    "同一受试者的两个编号", "匿名编号重复列示", "两人共用平板", "共享原始记录", "均由家属代填",
    "电子日记从纸质日记补录", "沿用同一份日记", "以上数据由研究组代理录入",
    "本表未使用电子日记", "实际采用纸笔填写", "Paper diary",
    "模拟数据", "教学用", "培训记录", "模板", "示例", "演示用", "填充值", "默认值", "缺失值插补",
    "沿用前值", "四舍五入", "组汇总", "各组均值", "组中位数", "不同量表", "时长单位不同",
    "Shared device", "Mock data", "Training data", "Imputed durations", "Group means", "Same participant",
])
@pytest.mark.parametrize("builder", [packed, long_form])
def test_same_table_exclusions_in_context_and_row_notes(builder, note):
    t = builder()
    assert inspect(t)
    assert not inspect(t, note=note)
    add_column(t, "备注", [""] * (len(t.rows) - 1) + [note])
    assert not inspect(t)


@pytest.mark.parametrize("note", ["两人未共用设备", "未进行插补", "无模拟数据", "表 12 为教学用模拟数据"])
def test_negation_and_footnotes_for_other_tables(note):
    assert inspect(packed(), note=note)


@pytest.mark.parametrize("codes", [
    ("S01",), ("S01", "S01"), ("S01", "s-001"), ("S01", "S_1"), ("S01", "S01", "S02"),
    ("S01", "S002", "S2"), ("患者01", "01"), ("S01", "未知"), ("组1", "组2"),
    ("S.1", "S001"), ("TEST01", "TEST02"),
    ("Group1", "Group2"), ("13800000001", "13800000002"),
])
@pytest.mark.parametrize("builder", [packed, long_form])
def test_codes_must_be_distinct_and_unambiguous(builder, codes):
    assert not inspect(builder(*codes))


@pytest.mark.parametrize("scores, durations", [
    (SCORES[:3], DURATIONS[:3]), (SCORES, DURATIONS[:3]), (SCORES[:3], DURATIONS),
    (["1"] * 4, DURATIONS), (SCORES, ["5"] * 4), (["1", "2", "1", "2"], DURATIONS),
    (SCORES, ["10", "20", "10", "20"]), (["0", "0.0", "0.00", "1"], DURATIONS),
    (SCORES, ["0", "29", "31", "41"]), (SCORES, ["18", "31", "NA", "27"]),
    (["3", "6", "未填", "5"], DURATIONS), (["3", "", "6", "4", "5"], DURATIONS),
    (["3", "6", "4", "5*"], DURATIONS), (SCORES, ["18", "31", "27", "40分钟"]),
    (SCORES + ["5"] * 8, DURATIONS + ["46"] * 8),
])
def test_short_missing_low_variation_and_ambiguous_data(scores, durations):
    assert not inspect(packed(scores=scores, times=durations))


@pytest.mark.parametrize("heading", [
    ["组别", *HEAD[1:]], ["记录编号", *HEAD[1:]], ["受试者", "平均评分", "耗时（秒）"],
    ["受试者", "评分", "提交时间"], ["受试者", "评分", "时间戳"], ["受试者", "评分", "上传耗时"],
    ["受试者", "评分", "完成率"], ["受试者", "作答耗时（秒）", "作答耗时（秒）"],
    ["受试者", "逐日评分", "逐周耗时（秒）"], ["受试者", "逐晚评分", "逐晨耗时（秒）"],
])
def test_requires_correct_endpoints_and_matching_schedule(heading):
    assert not inspect(packed(header=heading))


@pytest.mark.parametrize("heading", ["量表", "量表版本", "访视窗", "周期", "研究编号", "评分标准"])
def test_different_scope_and_missing_scope_anchor(heading):
    t = packed()
    add_column(t, heading, ["A1", "A1"])
    assert inspect(t)
    t.rows[1][3] = "A2"
    assert not inspect(t)
    t.rows[1][3] = "A1"
    del t.cell_ids[2, 3]
    assert not inspect(t)
    t = long_form()
    add_column(t, heading, ["A1"] * 8)
    assert inspect(t)
    t.rows[3][-1] = t.rows[7][-1] = "A2"
    assert not inspect(t)


def test_consistent_units_in_heading_unit_column_and_values():
    t = packed()
    assert inspect(t, note="作答耗时以秒计。")
    assert not inspect(t, note="作答耗时以分钟计。")
    add_column(t, "耗时单位", ["秒", "秒"])
    assert inspect(t)
    t.rows[0][3] = t.rows[1][3] = "分钟"
    assert not inspect(t)
    t.header[2] = "作答耗时"
    assert "27 分钟" in inspect(t)[0]["reason"]
    t.rows[0][3] = "秒"
    assert not inspect(t)
    t = packed(times=["27 s", "39 s", "31 s", "46 s"])
    assert inspect(t)
    t.header[2] = "作答耗时（分钟）"
    assert not inspect(t)


def test_parallel_explicit_timeline_and_mixed_shapes():
    t = packed()
    add_column(t, "时点序列", ["D1、D2、D3、D4", "D1、D2、D3、D4"])
    f, = inspect(t)
    assert len(f["profileCellIds"]) == 12
    for value in ["D1、D2、D3、D3", "D1、D2、D3、D5", "D1、D2、D3"]:
        t.rows[1][-1] = value
        assert not inspect(t)
    long = long_form("S01")
    mixed = table(long.header, [*long.rows, ["S02", "、".join(DAYS), "、".join(SCORES), "、".join(DURATIONS)]])
    assert not inspect(mixed)


@pytest.mark.parametrize("heading", ["设备编号", "账号", "原始记录ID", "填报人编号"])
def test_common_source_is_not_an_independent_pair(heading):
    t = packed()
    add_column(t, heading, ["Z01", "Z02"])
    assert inspect(t)
    t.rows[1][-1] = "Z1"
    assert not inspect(t)


@pytest.mark.parametrize("change", ["missing", "repeat", "different", "invalid", "missing_id", "one_extra"])
def test_long_table_never_keeps_a_matching_subset(change):
    t = long_form()
    if change == "missing":
        t.rows[-1][3] = "NA"
    elif change == "repeat":
        t.rows[0][1] = t.rows[4][1] = "D02"
    elif change == "different":
        t.rows[6][1] = "D4"
    elif change == "invalid":
        t.rows[0][1] = t.rows[4][1] = "2026-02-30"
    elif change == "missing_id":
        t.rows[6][0] = ""
    else:
        t.rows.append(["S02", "D11", "N/A", "25"])
        for c in range(4):
            t.cell_ids[9, c] = f"cell-9-{c}"
    assert not inspect(t)


@pytest.mark.parametrize("builder", [packed, long_form])
def test_every_used_cell_needs_its_own_reliable_anchor(builder):
    original = builder()
    for r, c in original.cell_ids:
        t = builder()
        t.merged_cells.add((r, c))
        assert not inspect(t)
        if r:
            t = builder()
            del t.cell_ids[r, c]
            assert not inspect(t)
            t = builder()
            t.cell_ids[r, c] = t.cell_ids[0, 0]
            assert not inspect(t)
    original.rows[-1].pop()
    assert not inspect(original)


def test_local_diary_context_and_no_cross_table_join():
    t = packed(caption="表 1 记录明细")
    assert not inspect(t)
    t.scope_title = "随访 / 受试者电子日记"
    assert inspect(t)
    t.scope_title = ""
    assert inspect(t, "表 1 为电子日记。")
    assert not inspect(t, "表 2 为电子日记。")
    a, b = packed("S01"), packed("S02")
    assert not check_diary_audit(build_units([]), [a, b]).findings


def test_context_uses_caption_and_order_and_leaves_the_next_table_separate():
    t = packed(caption="表 8 记录明细")
    t.printed_label = "8"
    before = {"kind": "paragraph", "page": 2, "text": "研究人员核对本次电子日记。"}
    caption = {"kind": "table_caption", "page": 2, "text": t.caption, "unit_id": t.unit_id}
    next_table = {"kind": "table_caption", "page": 2, "text": "表 9 其余记录"}
    assert check_diary_audit(build_units([before, caption]), [t]).findings
    assert not check_diary_audit(build_units([caption, before, next_table]), [t]).findings
    assert not check_diary_audit(build_units([before, next_table, caption]), [t]).findings
    note = {"kind": "footnote", "page": 2, "text": "表 1 为电子日记。"}
    assert not check_diary_audit(build_units([caption, note]), [t]).findings
    note["text"] = "表 8 为电子日记。"
    assert check_diary_audit(build_units([caption, note]), [t]).findings
    t.printed_label = ""
    assert not check_diary_audit(build_units([caption, note]), [t]).findings


@pytest.mark.parametrize("title, method, section, intro, expected", [
    ("电子日记明细汇总", "请各自在手机完成症状评分。", "回传", "抽取日记。", True),
    ("随访数据", "患者自行在移动端完成问卷，系统记录耗时。", "回传", "抽取日记。", True),
    ("随访数据", "患者自行完成问卷。", "回传", "抽取日记。", False),
    ("电子日记明细汇总", "患者自行完成问卷。", "回传", "抽取其他问卷。", False),
    ("电子日记组汇总", "患者自行完成问卷。", "回传", "抽取日记。", False),
    ("电子日记统计汇总", "患者自行完成问卷。", "回传", "抽取日记。", False),
    ("电子日记明细汇总", "患者共用手机完成评分。", "回传", "抽取日记。", False),
    ("电子日记明细汇总", "培训时模拟填报。", "回传", "抽取日记。", False),
    ("电子日记明细汇总", "患者在手机上填写。", "回传", "抽取纸质日记。", False),
    ("电子日记明细汇总", "患者自行在手机上评分。", "研究乙", "抽取日记。", False),
])
def test_diary_short_name_needs_a_compatible_source(title, method, section, intro, expected):
    t = packed(caption="表 8 夜间记录")
    units = [{"kind": kind, "text": text, "page": page}
             for kind, text, page in [("heading", title, 1), ("heading", "采集流程", 1),
                                      ("paragraph", method, 1), ("heading", section, 2),
                                      ("paragraph", intro, 2), ("table_caption", t.caption, 2)]]
    assert bool(check_diary_audit(build_units(units), [t]).findings) is expected


def parsed_pipeline(path):
    fmt = path.suffix[1:]
    store = Store(path.parent / "store")
    engine = DocxParseEngine if fmt == "docx" else PDFParseEngine
    index = engine(store).parse_document(path, "test", "rev", "diary")
    task = dict(projectId="test", documentVersion="rev", sourceSha256=index.snapshotSha256,
                format=fmt, snapshotPath=str(path), coverage={})
    return ReviewPipeline(store, task)


@pytest.mark.parametrize("title_level, section_level", [(0, 1), (1, 1), (1, 2)])
@pytest.mark.parametrize("caption_first", [True, False])
def test_diary_context_across_docx_sections(tmp_path, title_level, section_level, caption_first):
    t = packed("S01", "S02", "S03", header=["受试者", "逐晚评分（分）", "逐晚耗时（秒）"],
               caption="表 8 首周晚间记录")
    t.rows[1][2] = "17、29、33、50"
    doc = Document()
    doc.add_heading("居家观察电子日记记录汇总", level=title_level)
    doc.add_heading("采集方法", level=section_level)
    doc.add_paragraph("患者在个人手机独立完成症状评分，软件以秒为单位记录作答耗时。")
    doc.add_heading("数据核查", level=section_level)
    doc.add_paragraph("在本周的记录中抽取三份日记。")
    if caption_first:
        doc.add_paragraph(t.caption)
    grid = doc.add_table(rows=4, cols=3)
    for r, row in enumerate([t.header, *t.rows]):
        for c, text in enumerate(row):
            grid.cell(r, c).text = text
    if not caption_first:
        doc.add_paragraph(t.caption)
    path = tmp_path / "context.docx"
    doc.save(path)
    pipeline = parsed_pipeline(path)
    f, = check_diary_audit(pipeline.doc, pipeline.tables).findings
    assert {s["row"] for s in [f["source"], *f["related"]]} == {1, 3}
    parsed, = pipeline.tables
    assert set(f["profileCellIds"]) == {parsed.cell_ids[r, c] for r in (0, 1, 3) for c in range(3)}
    parsed.rows[-1][2] = "27、39、31、47"
    assert not check_diary_audit(pipeline.doc, pipeline.tables).findings


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
@pytest.mark.parametrize("builder", [packed, long_form])
def test_synthetic_documents_round_trip_exact_anchors(tmp_path, fmt, builder):
    t = builder()
    add_column(t, "备注", ["常规"] * len(t.rows))
    path = tmp_path / f"diary.{fmt}"
    matrix = [t.header, *t.rows]
    if fmt == "docx":
        report = Document()
        report.add_paragraph(CAPTION)
        grid = report.add_table(rows=len(matrix), cols=len(t.header))
        for r, row in enumerate(matrix):
            for c, value in enumerate(row):
                grid.cell(r, c).text = value
        report.save(path)
    else:
        with pymupdf.open() as report:
            page = report.new_page(width=780)
            page.insert_text((30, 60), CAPTION, fontname="china-s", fontsize=10)
            for r, row in enumerate(matrix):
                for c, value in enumerate(row):
                    x, y = 30 + 140*c, 85 + 26*r
                    page.draw_rect((x, y, x + 140, y + 26), width=.4)
                    page.insert_text((x+2, y+16), value, fontname="china-s", fontsize=10)
            report.save(path)
    pipeline = parsed_pipeline(path)
    finding, = check_diary_audit(pipeline.doc, pipeline.tables).findings
    for source in [finding["source"], *finding["related"]]:
        ref = pipeline.query.locate_source(source)
        assert ref.found and ref.excerpt == source["excerpt"]
    parsed, = pipeline.tables
    assert set(finding["profileCellIds"]) == {
        parsed.cell_ids[r, c] for r in range(len(matrix)) for c in range(len(t.header)-1)
    }
    receipt = pipeline.run("AI13", {})
    audit, = [check for check in receipt["additionalChecks"] if check["direction"] == "AI25"]
    assert audit["counts"]["warning"] == 1
    public = pipeline.aggregate([receipt], {})
    visible, = [f for f in public["findings"] if f["ruleId"] == "AI25-DIARY-REUSE"]
    assert not visible.get("unverifiedEvidence") and "profileCellIds" not in visible
    assert len(visible["related"]) == len(finding["related"])
    parsed.rows[-1][-2] = "47" if builder is long_form else "27、39、31、47"
    assert not check_diary_audit(pipeline.doc, pipeline.tables).findings

# 钟点分支使用独立构造的周随访表，按编号分块，第二人日期乱序。
CLOCK_HEAD = ["终端编号", "观察日", "本机提交时刻", "滑条终值", "作答用时（秒）"]
CLOCK_ROWS = [
    ["K21", "D2", "20:11:09", "6", "12.5"],
    ["K21", "D5", "19:55:32", "8", "21.3"],
    ["K21", "D9", "20:03:46", "7", "15.9"],
    ["K64", "D9", "20:03:46", "7", "15.9"],
    ["K64", "D2", "20:11:09", "6", "12.5"],
    ["K64", "D5", "19:55:32", "8", "21.3"],
]
CLOCK_CAPTION = "表 6 电子日记原始记录"
CLOCK_SOURCE = "两名患者各自独立填写，使用不同终端和个人账户。"


def clock_table():
    return table(CLOCK_HEAD, CLOCK_ROWS, CLOCK_CAPTION)


def test_three_fields_over_three_days_have_two_complete_pairs_of_examples():
    t = clock_table()
    add_column(t, "备注", ["已收"] * 6)
    f, = inspect(t, note=CLOCK_SOURCE)
    assert f["diaryClock"] is True
    assert "K21" in f["reason"] and "K64" in f["reason"] and "3" in f["reason"]
    refs = [f["source"], *f["related"]]
    assert len(refs) == 12
    assert [(s["row"], s["col"]) for s in refs[:2]] == [(1, 2), (5, 2)]
    assert {(s["row"], s["col"]) for s in refs} == {
        (r, c) for r in (1, 2, 5, 6) for c in (2, 3, 4)}
    assert set(f["profileCellIds"]) == {t.cell_ids[r, c] for r in range(7) for c in range(5)}
    assert all(v in f["reason"] for row in CLOCK_ROWS[:2] for v in row[1:])
    for ref in refs:
        assert all(v in ref["note"] for v in t.rows[ref["row"]-1][:2])


@pytest.mark.parametrize("c, different", [(1, "D7"), (2, "22:10:58"), (3, "7.5"), (4, "14.8")])
@pytest.mark.parametrize("r", range(6))
def test_clock_profile_matches_every_point(r, c, different):
    t = clock_table()
    assert inspect(t, note=CLOCK_SOURCE)
    t.rows[r][c] = different
    assert not inspect(t, note=CLOCK_SOURCE)


@pytest.mark.parametrize("note", [
    "转存副本", "转存精度复核", "同一源键", "复核用", "重复导入", "一人多个账号", "共享账号",
    "共用设备", "服务器时间", "服务器接收时刻", "批量提交", "统一上传时间", "统一定时提交",
    "系统会自动提交", "预设限制", "预置终值", "默认评分", "每次用时均封顶", "演示账户",
    "终端ID不明", "终端编号未知", "账号不详", "先前记录的副本", "两行来自同一人",
    "本次使用测试数据", "服务器的提交时间", "按分钟取整", "每日固定时刻自动确认",
])
def test_clock_statement_overrides_independence(note):
    t = clock_table()
    assert inspect(t, note=CLOCK_SOURCE)
    assert not inspect(t, note=CLOCK_SOURCE + note)
    add_column(t, "备注", [""] * 5 + [note])
    assert not inspect(t, note=CLOCK_SOURCE)


@pytest.mark.parametrize("source", [
    "", "两个终端分别上报", "两名患者各自独立填写。", "两名患者使用不同终端和个人账号。",
    "两名患者独立使用不同终端。", "两人各自独立填写，使用不同账户。", "个人账户独立提交。",
])
def test_clock_needs_strong_independent_origins(source):
    assert not inspect(clock_table(), note=source)


@pytest.mark.parametrize("stamp", ["7:15", "27:18:26", "21:60:00", "23:59:60", "12:14:12.3", "", "缺失"])
def test_strict_clock_representation(stamp):
    t = clock_table()
    t.rows[0][2] = t.rows[4][2] = stamp
    assert not inspect(t, note=CLOCK_SOURCE)


@pytest.mark.parametrize("kind", ["paragraph", "table_caption"])
def test_local_clock_evidence_can_be_introduced_by_same_label_sentence(kind):
    t = clock_table()
    t.caption = "表 6 设备记录"
    t.header = ["记录端标识", "观察日", "提交时刻", "滑条终值", "用时（秒）"]
    intro = "表 6 将两名参与者的本地原始记录逐日排列。两人独立作答，分别使用不同终端和个人账号。"
    units = [
        {"kind": "heading", "page": 1, "text": "电子日记随访"},
        {"kind": "paragraph", "page": 1, "text": "培训使用练习账号，导出前已剔除。实际录入没有预置终值。"},
        {"kind": "paragraph", "page": 1, "text": "设备保留原始提交时刻。服务器接收时刻另行保存。"},
        {"kind": "heading", "page": 2, "text": "随访数据"},
        {"kind": kind, "page": 2, "text": intro},
        {"kind": "table_caption", "page": 2, "text": t.caption, "unit_id": t.unit_id},
        {"kind": "paragraph", "page": 2, "text": "记录中未用服务器接收时间替换提交时刻。"},
    ]
    f, = check_diary_audit(build_units(units), [t]).findings
    assert f["diaryClock"] and len(f["profileCellIds"]) == 35
    for other in [intro.replace("表 6", "表 5"), "表 6 把一个账号的数据与迁移副本放在一起复核。"]:
        units[4]["text"] = other
        assert not check_diary_audit(build_units(units), [t]).findings
    units[4]["text"] = intro
    for other in ["转存复核的第二条记录来自第一条。", "实际用服务器时间替换提交时刻。"]:
        units[-1]["text"] = other
        assert not check_diary_audit(build_units(units), [t]).findings


@pytest.mark.parametrize("c, label", [
    (0, "来源"), (0, "记录序号"), (1, "发药编号"), (2, "服务器接收时间"), (2, "上传时刻"),
    (2, "提交时刻"), (2, "计划提交时刻"), (3, "调整终值"), (4, "作答用时（分钟）"), (4, "总计"),
])
def test_cannot_infer_clock_unit_source_or_observation_from_a_wrong_header(c, label):
    t = clock_table()
    t.header[c] = label
    assert not inspect(t, note=CLOCK_SOURCE)


@pytest.mark.parametrize("change", ["short", "extra", "duplicate", "stamp", "score", "duration",
                                   "precision", "minute", "mismatch", "no_anchor", "merged", "reused_anchor"])
def test_clock_requires_complete_unique_variable_profiles(change):
    t = clock_table()
    if change == "short":
        t = table(t.header, [row for row in t.rows if row[1] != "D5"], t.caption)
    elif change == "extra":
        t = table(t.header, [*t.rows, ["K21", "D15", "20:25:50", "5", "22.5"]], t.caption)
    elif change == "duplicate":
        t.rows[1][1] = t.rows[5][1] = "D02"
    elif change in {"stamp", "score", "duration"}:
        c = {"stamp": 2, "score": 3, "duration": 4}[change]
        t.rows[1][c] = t.rows[5][c] = t.rows[0][c]
    elif change == "precision":
        t.rows[4][4] += "0"
    elif change == "minute":
        for row in t.rows:
            row[2] = row[2][:-2] + "00"
    elif change == "mismatch":
        t.rows[0][2], t.rows[1][2] = t.rows[1][2], t.rows[0][2]
    elif change == "no_anchor":
        del t.cell_ids[3, 2]
    elif change == "merged":
        t.merged_cells.add((6, 1))
    else:
        t.cell_ids[3, 2] = t.cell_ids[4, 2]
    assert not inspect(t, note=CLOCK_SOURCE)


def independent_dates():
    header = ["患者ID", "作答耗时/s", "研究日", "设备ID", "症状评分", "本机提交时间", "账号", "备注"]
    dates = {"D2": "2026-01-03", "D5": "2026-01-06", "D9": "2026-01-10"}
    identities = {"K21": ("P13", "A09"), "K64": ("P75", "A11")}
    rows = []
    for terminal, day, stamp, score, duration in CLOCK_ROWS:
        patient, account = identities[terminal]
        rows.append([patient, duration, dates[day], terminal, score, stamp, account, "已收"])
    return table(header, rows, "表 8 电子日记。两名患者独立填写。")


@pytest.mark.parametrize("column", [0, 3, 6])
@pytest.mark.parametrize("value", ["shared", "missing", "alias", "switch", "unknown"])
def test_clock_direct_patient_terminal_account_mapping(column, value):
    t = independent_dates()
    f, = inspect(t)
    assert all(part in f["reason"] for part in ("P13", "P75", "2026-01-03", "2026-01-06"))
    assert all(part not in str(f) for part in ("A09", "A11", "已收"))
    assert set(f["profileCellIds"]) == {t.cell_ids[r, c] for r in range(7) for c in range(7)}
    first = t.rows[0][column]
    if value == "switch":
        t.rows[5][column] = "Y62"
    else:
        replacement = {"missing": "", "shared": first, "alias": first[0] + "-0" + first[1:],
                       "unknown": "unknown1"}[value]
        for row in t.rows[3:]:
            row[column] = replacement
    assert not inspect(t)


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
def test_clock_hits_in_full_pipeline_and_keeps_join_metadata_private(tmp_path, fmt):
    t = independent_dates()
    path = tmp_path / f"clock.{fmt}"
    matrix = [t.header, *t.rows]
    if fmt == "docx":
        report = Document()
        report.add_paragraph(t.caption)
        grid = report.add_table(rows=len(matrix), cols=len(t.header))
        for r, row in enumerate(matrix):
            for c, value in enumerate(row):
                grid.cell(r, c).text = value
        report.save(path)
    else:
        with pymupdf.open() as report:
            page = report.new_page(width=1000)
            page.insert_text((30, 60), t.caption, fontname="china-s", fontsize=10)
            for r, row in enumerate(matrix):
                for c, value in enumerate(row):
                    x, y = 30 + 110*c, 85 + 26*r
                    page.draw_rect((x, y, x + 110, y + 26), width=.4)
                    page.insert_text((x+2, y+16), value, fontname="china-s", fontsize=10)
            report.save(path)
    pipeline = parsed_pipeline(path)
    receipt = pipeline.run("AI13", {})
    audit, = [check for check in receipt["additionalChecks"] if check["direction"] == "AI25"]
    f, = audit["findings"]
    assert f["diaryClock"] is True and len(f["profileCellIds"]) == 49
    public = pipeline.aggregate([receipt], {})
    visible, = [f for f in public["findings"] if f["ruleId"] == "AI25-DIARY-REUSE"]
    assert not visible.get("unverifiedEvidence")
    assert "profileCellIds" not in visible and "diaryClock" not in visible
    assert len(visible["related"]) == 11
    for s in [visible["source"], *visible["related"]]:
        ref = pipeline.query.locate_source(s)
        assert ref.found and ref.excerpt == s["excerpt"]
