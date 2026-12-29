"""AI15 只使用本测试构造的记录，包括 DOCX / PDF 到表格锚点的回查。"""
from pathlib import Path
import sys

import pymupdf
import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, build_units, validate_candidate
from server.ai.pipeline import ReviewPipeline
from server.ai.record_audit import check_record_audit
from server.ai.table_reuse import check_table_reuse
from server.docxparse import DocxParseEngine
from server.pdfparse import PDFParseEngine
from server.store import Store


CAPTION = "表 1 受试者实测血药浓度（ng/mL）"
HEAD = ["受试者编号", "采样时间（h）", "实测浓度（ng/mL）"]
TIMES = ["0.5", "1", "2", "4"]
VALUES = ["5.78", "8.53", "4.69", "1.41"]
PROFILE = "AI15-R01-PROFILE-REUSE"
VALUE = "AI15-R02-VALUE-CONFLICT"
ARM = "AI15-R03-ARM-CONFLICT"


def table(rows, caption=CAPTION, number=1, page=1):
    matrix = [list(row) for row in rows]
    t = ParsedTable(caption, page, f"title{number}", matrix[0], matrix[1:], number)
    t.cell_ids = {(r, c): f"loc-{number}-{r}-{c}" for r, row in enumerate(matrix)
                  for c, cell in enumerate(row) if cell}
    return t


def records(*subjects, values=VALUES):
    return [[code, time, val] for code in subjects for time, val in zip(TIMES, values)]


def inspect(*tables, note=""):
    units = [{"kind": "table_caption", "text": t.caption, "page": t.page, "unit_id": t.unit_id}
             for t in tables]
    if note:
        units.append({"kind": "footnote", "text": note, "page": tables[-1].page})
    result = check_record_audit(build_units(units), list(tables))
    assert result.direction == "AI15"
    for f in result.findings:
        assert validate_candidate(f) == []
        assert (f["category"], f["severity"], f["minTier"]) == ("数据完整性", "Warning", "standard")
        assert f["modelConsult"] == "rule-only"
        assert "请核对" in f["reason"] and not any(word in f["reason"] for word in ("造假", "伪造", "抄袭"))
        refs = [f["source"], *f["related"]]
        assert len({s["locationId"] for s in refs}) == len(refs) >= 2
        for s in refs:
            t = next(t for t in tables if t.source_table_no == s["tableNo"])
            assert s["unitId"] == s["locationId"] == t.cell_ids[s["row"], s["col"]]
            assert s["locator"] == "table_cell"
            assert s["excerpt"] == (t.rows[s["row"] - 1] if s["row"] else t.header)[s["col"]]
    return result.findings


def test_sorted_whole_profile_and_idempotent_replay():
    t = table([HEAD, *records("S001"), *reversed(records("S002"))])
    finding, = inspect(t, t)
    assert finding["ruleId"] == PROFILE
    assert finding["source"]["locationId"] == t.cell_ids[1, 2]
    assert finding["related"][0]["locationId"] == t.cell_ids[8, 2]
    assert all(x in finding["reason"] for x in ("S001", "S002", "4 个", "5.78", "1.41", "ng/mL"))
    assert finding == inspect(t)[0]
    assert not check_table_reuse(build_units([]), [t]).findings


@pytest.mark.parametrize("header", ["受试者编号", "样本ID", "Sample ID", "USUBJID"])
def test_wide_format_and_id_anchors(header):
    t = table([[header, *(x + "h" for x in TIMES)], ["P-01", *VALUES], ["P-02", *VALUES]])
    finding, = inspect(t)
    assert finding["ruleId"] == PROFILE
    assert {s["excerpt"] for s in finding["related"]} >= {"P-01", "P-02", "0.5h"}


def test_time_axis_in_rows_and_shared_time_anchor():
    t = table([["时间(h)", "S01", "S02"], *zip(TIMES, VALUES, VALUES)])
    finding, = inspect(t)
    assert finding["ruleId"] == PROFILE
    assert finding["related"][0]["locationId"] == t.cell_ids[1, 2]
    assert any(s["row"] == 0 and s["excerpt"] == "S02" for s in finding["related"])
    t.header[2] = "S02 (mg/L)"
    assert not inspect(t)


def test_numeric_hours_from_corner_and_long_to_wide_cross_table():
    long = table([HEAD, *records("S01")])
    wide = table([["受试者编号/时间(h)", *TIMES], ["S02", *VALUES]],
                 CAPTION.replace("表 1", "表 2"), number=2)
    f, = inspect(long, wide)
    assert f["ruleId"] == PROFILE and f["related"][0]["locationId"] == wide.cell_ids[1, 1]
    long.header[0] = "随机号"
    assert not inspect(long, wide)
    long.header[0] = HEAD[0]
    long.header[1] = "实际采样时间（h）"
    assert not inspect(long, wide)


def test_profiles_across_distinct_groups_preserve_subject_identity():
    t = table([[*HEAD, "组别"],
               *[[*row, "A组"] for row in records("P01")],
               *[[*row, "B组"] for row in records("P02")]])
    assert inspect(t)[0]["ruleId"] == PROFILE
    assert not inspect(t, note="两组共用对照。")
    for row in t.rows:
        row[0] = "P01"
    assert not inspect(t)
    assert inspect(t, note="两组互斥。")[0]["ruleId"] == ARM


def test_sample_ids_prevent_reusing_the_same_specimen_as_independent_measurements():
    t = table([[*HEAD, "样品号"], *[[*row, "X" + row[1]] for row in records("S01", "S02")]])
    assert not inspect(t)
    for row in t.rows[4:]:
        row[-1] = row[-1].replace("X", "Y")
    assert inspect(t)[0]["ruleId"] == PROFILE


def test_shared_samples_do_not_inflate_or_hide_other_independent_profiles():
    t = table([[*HEAD, "样品号"], *[[*row, "X" + row[1]] for row in records("S01", "S02")],
               *[[*row, "Y" + row[1]] for row in records("S03")]])
    finding, = inspect(t)
    assert "S01" in finding["reason"] and "S03" in finding["reason"]
    assert "S02" not in str(finding) and "3 个编号" not in finding["reason"]


@pytest.mark.parametrize("data", [
    [["时间(h)", "P01", "P01"], *zip(TIMES, VALUES, reversed(VALUES))],
    [["受试者编号", "1h", "1.0h", "2h", "4h"], ["P01", *VALUES]],
])
def test_duplicate_wide_headings_may_signal_misparsed_multilevel_header(data):
    assert not inspect(table(data))


def test_matching_caption_continuation_cross_page_and_scoped_footnote():
    a = table([HEAD, *records("S01")])
    b = table([HEAD, *records("S02")], CAPTION.replace("表 1", "表 2") + "（续）", 2, 3)
    finding, = inspect(a, b, note="表 3 为模拟数据。")
    assert finding["ruleId"] == PROFILE
    assert finding["related"][0]["page"] == 3
    assert not inspect(a, b, note="表 1 和表 2 的数据来自同一批样本。")
    b.rows = records("S01")
    assert not inspect(a, b)
    b.rows[-1][-1] = "3.89"
    conflict, = inspect(a, b)
    assert conflict["ruleId"] == VALUE
    assert all(raw in conflict["reason"] for raw in ("S01", "1.41", "3.89", "4 h"))


@pytest.mark.parametrize("change", ["period", "analyte", "unit", "matrix", "missing", "title", "dose"])
def test_cross_table_conditions_must_agree(change):
    a = table([HEAD, *records("S01")])
    b = table([HEAD, *records("S02")], CAPTION.replace("表 1", "表 2"), 2)
    if change == "title":
        a.caption, b.caption = "表 1", "表 2"
    elif change == "missing":
        a.header[1] = b.header[1] = "时间"
    elif change == "dose":
        a.caption, b.caption = "表 1 10 mg 实测值", "表 2 20 mg 实测值"
    else:
        b.caption += {"period": "周期2", "analyte": "代谢物", "unit": "mg/L", "matrix": "血清"}[change]
    assert not inspect(a, b)


def scoped_pair():
    def part(n, code, measurement, arm):
        caption = f"表 {n} 平行组试验受试者实测血药浓度"
        return table([[*HEAD, "组别"], *[[*row, "A"] for row in records(code)],
                      ["S31", "1", measurement, "A"], ["S41", "1", "3.87", arm]], caption, n, n)
    return part(1, "S01", "2.14", "A"), part(2, "S02", "6.39", "B")


@pytest.mark.parametrize("left,right", [
    ("研究 A", "研究 B"), ("试验 102", "试验 202"), ("Study ABC-10", "Study ABC-11"),
    ("研究 X / 低剂量组", "研究 X / 高剂量组"), ("1.5 mg", "5 mg"), ("10 mg组", "20 mg组"),
    ("研究 X / 第 1 周期", "研究 X / 第 2 周期"), ("分析物甲", "分析物乙"), ("母药", "代谢物 M1"),
    ("餐后", "空腹"), ("全血", "血浆"), ("Study A / Period I", "Study A / Period II"),
    ("研究 A", "附录"),
])
def test_distinct_study_scopes_separate_all_three_rules(left, right):
    a, b = scoped_pair()
    a.scope_title, b.scope_title = left, right
    assert not inspect(a, b)


@pytest.mark.parametrize("left,right", [
    ("研究 A / 结果", "研究 A / 附录"),
    ("1.1 研究 A / 试验结果", "2.2 研究 A （续） / 附录 A"),
    ("正文", "附录"),
])
def test_generic_subsections_and_heading_numbers_keep_cross_table_comparison(left, right):
    a, b = scoped_pair()
    a.scope_title, b.scope_title = left, right
    assert {f["ruleId"] for f in inspect(a, b)} == {PROFILE, VALUE, ARM}


@pytest.mark.parametrize("caption_section", [True, False])
def test_caption_section_or_preceding_heading_can_supply_scope(caption_section):
    tables = scoped_pair()
    units = []
    for t, study in zip(tables, ("研究 A", "研究 B")):
        if not caption_section:
            units.append(dict(kind="heading", text=study, page=t.page))
        units.append(dict(kind="table_caption", text=t.caption, page=t.page, unit_id=t.unit_id,
                          section=study if caption_section else None))
    assert not check_record_audit(build_units(units), list(tables)).findings


def test_same_table_number_footnote_in_another_study_is_isolated():
    t = table([HEAD, *records("S01", "S02")])
    t.scope_title = "研究 A / 结果"
    doc = build_units([dict(kind="table_caption", text=t.caption, unit_id=t.unit_id, section="结果"),
                       dict(kind="footnote", text="表 1 共用对照。", section="研究 B")])
    assert check_record_audit(doc, [t]).findings[0]["ruleId"] == PROFILE
    doc.units[-1].section = "研究 A"
    assert not check_record_audit(doc, [t]).findings


def test_caption_lookup_by_page_and_text_when_table_has_no_caption_id():
    tables = scoped_pair()
    doc = build_units([dict(kind="table_caption", text=t.caption, page=t.page, section=scope)
                       for t, scope in zip(tables, ("研究 A", "研究 B"))])
    assert not check_record_audit(doc, list(tables)).findings
    doc.units[-1].section = "研究 A"
    assert len(check_record_audit(doc, list(tables)).findings) == 3


def test_merged_observation_columns_are_not_independent_and_other_columns_are_preserved():
    t = table([["时间(h)", "S01", "S02", "S03", "S04"], *zip(TIMES, VALUES, VALUES, VALUES, VALUES)])
    t.merged_cells = {(r, c) for r in range(1, 5) for c in (1, 2)}
    result = check_record_audit(build_units([]), [t, t])
    finding, = result.findings
    assert finding["ruleId"] == PROFILE and "S03" in finding["reason"] and "S04" in finding["reason"]
    assert "S01" not in str(finding) and "S02" not in str(finding)
    assert len(result.notes) == 1 and "1 张表" in result.notes[0] and "合并单元格" in result.notes[0]


@pytest.mark.parametrize("merged", [
    {(1, 0), (2, 0)}, {(1, 1), (2, 1)}, {(1, 2), (2, 2)}, {(0, 1), (0, 2)}, {(1, 3), (2, 3)},
])
def test_merged_keys_time_value_header_or_period_prevent_key_conflicts(merged):
    t = table([[*HEAD, "周期"], ["S1", "1", "2.15", "1"], ["S1", "1", "3.87", "1"]])
    assert inspect(t)[0]["ruleId"] == VALUE
    t.merged_cells = merged
    assert not inspect(t)


def test_merging_irrelevant_metadata_leaves_checks_and_notes_unchanged():
    t = table([[*HEAD, "年龄", "性别"], ["S1", "1", "2.15", "25", "女"], ["S1", "1", "3.87", "25", "女"]])
    t.merged_cells = {(1, 3), (2, 3)}
    result = check_record_audit(build_units([]), [t])
    assert result.findings[0]["ruleId"] == VALUE
    assert not result.notes


@pytest.mark.parametrize("note", [
    "两组共用对照。", "样本数据复用。", "BQL 以 LLOQ 的一半填补。", "均经四舍五入。",
    "数值保留两位小数。", "交叉设计。", "原始样品再分析 ISR。", "模拟试验。", "重测值。", "合并单元格。",
    "Predicted concentrations.", "Shared control.", "Imputed.", "Sample re-analysis.", "Crossover trial.",
])
def test_local_qualifications(note):
    t = table([HEAD, *records("S01", "S02"), ["S03", "1", "4.89"], ["S03", "1", "2.45"]])
    assert not inspect(t, note=note)


@pytest.mark.parametrize("note", ["两组未共用对照。", "数据未经四舍五入。", "未采用交叉设计。", "No shared control."])
def test_negated_explanations(note):
    assert inspect(table([HEAD, *records("S01", "S02")]), note=note)[0]["ruleId"] == PROFILE


@pytest.mark.parametrize("note", ["非互斥组", "两组不互斥", "本研究未采用平行设计", "终点事件互斥", "Not mutually exclusive."])
def test_negated_and_unrelated_exclusivity(note):
    t = table([["受试者编号", "组别"], ["P01", "A组"], ["P01", "B组"]], "表 1 分组情况")
    assert not inspect(t, note=note)


def test_row_notes_and_missing_qualifier_anchors():
    t = table([[*HEAD, "备注", "周期"], ["P1", "2", "1.32", "初始", "1"], ["P1", "2", "4.67", "复测", "1"]])
    assert not inspect(t)
    t.rows[-1][-2] = "原始"
    assert inspect(t)[0]["ruleId"] == VALUE
    del t.cell_ids[1, 4]
    assert not inspect(t)


def test_missing_identifier_anchor_and_long_contact_like_codes_are_suppressed():
    t = table([HEAD, *records("P01", "P02")])
    for i in range(4):
        del t.cell_ids[i+1, 0]
    assert not inspect(t)
    assert not inspect(table([HEAD, *records("123-1234-5601", "123-1234-5602")]))


@pytest.mark.parametrize("values", [
    ["BLQ", "NA", "0.00", "—"], ["6.00"] * 4, ["2.54"] * 4, ["1", "2", "3", "4"],
    ["8.10", "7.10", "5.20", "4.10"], ["5.78", "2.40", "1.23", "ND"], ["5.78", "8.53", "4.69"],
    ["5.78", "0.00", "8.53", "1.41"], ["1.1", "1.0", "1.2", "1.4"],
])
def test_low_information_profiles(values):
    assert not inspect(table([HEAD, *records("S01", "S02", values=values)]))


@pytest.mark.parametrize("change", ["value", "id", "display", "time", "anchor", "missing", "merged", "ragged"])
def test_exact_reliable_profiles_only(change):
    t = table([HEAD, *records("P1", "P2")])
    if change == "value":
        t.rows[-1][2] = "1.42"
    elif change == "display":
        t.rows[-1][2] = "1.410"
    elif change == "time":
        t.rows[-1][1] = "5"
    elif change == "id":
        t.rows = records("P1", "P1")
    elif change == "anchor":
        del t.cell_ids[2, 0]
    elif change == "missing":
        del t.cell_ids[3, 2]
    elif change == "merged":
        t.cell_ids[7, 2] = t.cell_ids[3, 2]
    else:
        t.rows[-1].pop()
    assert not inspect(t)


def test_ai13_group_labels_and_prediction_only_table_are_outside_record_audit():
    groups = table([["实测时间(h)", "队列 A", "队列 B"], *zip(TIMES, VALUES, VALUES)],
                   "表 1 两个独立队列的实测浓度")
    assert not inspect(groups)
    assert check_table_reuse(build_units([]), [groups]).findings
    for header in ("PRED", "IPRED", "预测浓度(ng/mL)", "剂量(mg)", "采样时间"):
        assert not inspect(table([[*HEAD[:2], header], *records("S1", "S2")]))


def test_ppk_dv_uses_only_observations_and_sdtm_pc_retains_analyte_and_unit():
    ppk = table([["ID", "TIME (h)", "DV", "PRED", "MDV", "EVID"],
                 *[[*row, str(n), "0", "0"] for n, row in enumerate(records("S01", "S02"))]])
    assert inspect(ppk)[0]["ruleId"] == PROFILE
    ppk.rows[0][-1] = "1"
    assert not inspect(ppk)
    ppk.rows[0][-2:] = ["1", "0"]
    assert not inspect(ppk)
    pc = table([["USUBJID", "PCTPT", "PCORRES", "PCORRESU", "PCTESTCD", "PCSEQ"],
                *[[code, when + " h", value, "ng/mL", "DRUG1", str(i)]
                  for i, (code, when, value) in enumerate(records("P01", "P02"))]],
               "表 4 PC")
    assert inspect(pc)[0]["ruleId"] == PROFILE
    pc.rows[-1][-2] = "DRUG2"
    assert not inspect(pc)


@pytest.mark.parametrize("key", ["周期", "分析物", "基质", "访视", "给药日", "研究中心", "组别", "样本编号",
                                 "药物名称", "采样部位", "检测方法", "给药剂量", "批号", "DVID", "STUDYID"])
def test_conflict_requires_full_keys(key):
    rows = [[*HEAD, key], ["S001", "1", "3.98", "A1"], ["S001", "1.0", "2.87", "A2"]]
    assert not inspect(table(rows))
    rows[-1][-1] = "A1"
    finding, = inspect(table(rows))
    assert finding["ruleId"] == VALUE
    assert {finding["source"]["excerpt"], finding["related"][0]["excerpt"]} == {"3.98", "2.87"}
    assert all(x in finding["reason"] for x in ("S001", "3.98", "2.87", "ng/mL"))


@pytest.mark.parametrize("value", ["2.1", "2.10", "2.14", "2.15", "2.2", "BLQ", "<2.0", "", "0", "NA", "-"])
def test_rounding_interval_overlap_or_non_quantitative(value):
    assert not inspect(table([HEAD, ["S01", "2", "2.1"], ["S01", "2.0", value]]))


def test_same_time_values_are_compared_pairwise_even_when_first_is_coarse():
    t = table([HEAD, ["S1", "2", "2"], ["S1", "2", "1.98"], ["S1", "2", "2.03"],
               ["S1", "2", "2.03"], ["S1", "3", "4.78"], ["S1", "3", "6.78"]])
    f, = inspect(t)
    assert f["ruleId"] == VALUE
    assert "1.98" in f["reason"] and "2.03" in f["reason"] and "另有 1 处" in f["reason"]


def test_concentration_and_time_unit_columns():
    t = table([["样本编号", "时间", "实测浓度", "单位", "时间单位"],
               ["P1", "1", "3.56", "ng/mL", "h"], ["P1", "1", "8.76", "mg/L", "h"]], "表 1 实测值")
    assert not inspect(t)
    t.rows[-1][-2:] = ["ng/mL", "min"]
    assert not inspect(t)
    t.rows[-1][-1] = "小时"
    assert inspect(t)[0]["ruleId"] == VALUE
    t.rows[-1][-2] = "μmol/L"
    t.rows[0][-2] = "umol/L"
    assert "μmol/L" in inspect(t)[0]["reason"]


def test_explicit_parallel_arms_only_and_single_issue_per_subject():
    t = table([["受试者编号", "组别"], ["S1", "A组"], ["S1", "B组"], ["S1", "B组"]], "表 1 随机分组")
    assert not inspect(t)
    f, = inspect(t, note="各组互斥。")
    assert f["ruleId"] == ARM
    assert all(x in f["reason"] for x in ("S1", "A组", "B组"))
    assert f["source"]["locationId"] == t.cell_ids[1, 1]
    assert f["related"][0]["locationId"] == t.cell_ids[2, 1]
    t.header[0] = "样本编号"
    assert not inspect(t, note="各组互斥。")


def test_short_identifier_header_needs_subject_caption_and_does_not_mix_numbering_systems():
    a = table([["编号", "组别"], ["P01", "A组"]], "表 1 受试者平行分组")
    b = table([["随机号", "组别"], ["P01", "B组"]], "表 2 受试者平行分组", 2)
    assert not inspect(a, b)
    b.header[0] = "受试者编号"
    assert inspect(a, b)[0]["ruleId"] == ARM


def test_assignment_declaration_in_caption():
    t = table([["受试者编号", "组别"], ["S1", "安慰剂组"], ["S1", "Placebo"], ["S1", "治疗组"]],
              "表 1 每名受试者只能进入一个组别")
    finding, = inspect(t)
    assert finding["ruleId"] == ARM
    assert finding["related"][0]["excerpt"] == "治疗组"


@pytest.mark.parametrize("note", ["交叉试验", "研究过程中转组", "重新随机", "共用对照", "二次随机"])
def test_design_exclusions_take_priority(note):
    t = table([["受试者编号", "随机分组"], ["S1", "A组"], ["S1", "B组"]], "表 1 平行组试验")
    assert not inspect(t, note=note)


def test_arm_differences_due_to_period_site_or_planned_vs_actual():
    caption = "表 1 平行组试验"
    t = table([["USUBJID", "ARM", "ACTARM", "周期", "中心编号"],
               ["S01", "A", "B", "1", "中心一"], ["S01", "B", "A", "2", "中心一"],
               ["S01", "B", "B", "1", "中心二"]], caption)
    assert not inspect(t)
    t.rows[1][-2] = "1"
    assert inspect(t)[0]["ruleId"] == ARM
    t.rows[1][1] = "A组"
    assert not inspect(t)


def test_large_duplicate_collection_collapses_and_keeps_nonessential_fields_private():
    header = [*HEAD, "姓名", "电话"]
    rows = records(*(f"T{x:04d}" for x in range(2000)))
    t = table([header, *[[*row, "测试姓名", "10000000000"] for row in rows]])
    finding, = inspect(t)
    assert "2000 个编号" in finding["reason"] and "T1999" not in str(finding)
    assert "测试姓名" not in str(finding) and "10000000000" not in str(finding)
    assert len(finding["related"]) <= 7
    assert not inspect(table([HEAD, *records("测试姓名", "10000000000")]))


def parsed_pipeline(path):
    fmt = path.suffix[1:]
    store = Store(path.parent / "db")
    engine = DocxParseEngine if fmt == "docx" else PDFParseEngine
    index = engine(store).parse_document(path, "test", "rev", "audit")
    task = dict(projectId="test", documentVersion="rev", sourceSha256=index.snapshotSha256,
                format=fmt, snapshotPath=str(path), coverage={})
    return ReviewPipeline(store, task)


def add_docx_table(report, caption, matrix):
    report.add_paragraph(caption)
    cells = report.add_table(rows=len(matrix), cols=len(matrix[0]))
    for r, row in enumerate(matrix):
        for c, value in enumerate(row):
            cells.cell(r, c).text = value
    return cells


@pytest.mark.parametrize("study,expected", [("研究 B", set()), ("研究 A", {PROFILE, VALUE, ARM})])
def test_docx_study_hierarchy_controls_cross_table_comparison(tmp_path, study, expected):
    report = Document()
    for t, heading, subheading in zip(scoped_pair(), ("研究 A", study), ("结果", "附录")):
        report.add_heading(heading, level=1)
        report.add_heading(subheading, level=2)
        add_docx_table(report, t.caption, [t.header, *t.rows])
    path = tmp_path / "studies.docx"
    report.save(path)
    pipeline = parsed_pipeline(path)
    assert [t.scope_title for t in pipeline.tables] == ["研究 A / 结果", f"{study} / 附录"]
    receipt = pipeline.run("AI13", {})
    audit, = [item for item in receipt["additionalChecks"] if item["direction"] == "AI15"]
    assert not audit.get("failed") and {f["ruleId"] for f in audit["findings"]} == expected


def test_docx_real_horizontal_and_vertical_merges_suppress_expanded_anchor_pairs(tmp_path):
    report = Document()
    horizontal = add_docx_table(report, CAPTION,
                                [["时间(h)", "S01", "S02"], *zip(TIMES, VALUES, VALUES)])
    for r, value in enumerate(VALUES, 1):
        horizontal.cell(r, 1).merge(horizontal.cell(r, 2)).text = value
    vertical = add_docx_table(report, "表 2 平行组试验受试者实测血药浓度", [
        [*HEAD, "组别"], ["S03", "1", "3.14", "A"], ["S03", "1", "9.56", "A"],
        ["S03", "2", "8.12", "B"], ["S04", "3", "1.25", "B"], ["S04", "3", "4.13", "B"],
    ])
    vertical.cell(1, 0).merge(vertical.cell(3, 0)).text = "S03"
    path = tmp_path / "merged.docx"
    report.save(path)
    pipeline = parsed_pipeline(path)
    a, b = pipeline.tables
    assert a.merged_cells == {(r, c) for r in range(1, 5) for c in (1, 2)}
    assert a.cell_ids[1, 1] != a.cell_ids[1, 2]
    assert b.merged_cells == {(1, 0), (2, 0), (3, 0)}
    receipt = pipeline.run("AI13", {})
    audit, = [item for item in receipt["additionalChecks"] if item["direction"] == "AI15"]
    assert not audit.get("failed") and "2 张表" in audit["notes"][0]
    f, = audit["findings"]
    assert f["ruleId"] == VALUE and "S04" in f["reason"]
    assert not any(code in str(f) for code in ("S01", "S02", "S03"))
    normal = pipeline.aggregate([receipt], {})
    assert normal["coverage"]["directions"]["AI15"]["notes"] == audit["notes"]


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
def test_synthetic_parsed_documents_locate_both_actual_cells(tmp_path, fmt):
    path = tmp_path / f"records.{fmt}"
    caption = "表 1 平行组试验受试者实测血药浓度"
    matrix = [[*HEAD, "组别"], *[[*row, "A"] for row in records("S01", "S02")],
              ["S03", "1", "4.12", "A"], ["S03", "1", "7.23", "A"],
              ["S04", "1", "2.31", "A"], ["S04", "1", "2.31", "B"]]
    if fmt == "docx":
        report = Document()
        add_docx_table(report, caption, matrix)
        report.save(path)
    else:
        with pymupdf.open() as report:
            page = report.new_page()
            page.insert_text((60, 85), caption, fontname="china-s", fontsize=10)
            for r, row in enumerate(matrix):
                for c, value in enumerate(row):
                    x, y = 60 + 124*c, 110 + 27*r
                    page.draw_rect((x, y, x + 124, y + 27), width=.4)
                    page.insert_text((x+2, y+15), value, fontname="china-s", fontsize=10)
            report.save(path)
    pipeline = parsed_pipeline(path)
    receipt = pipeline.run("AI13", {})
    audit, = [item for item in receipt["additionalChecks"] if item["direction"] == "AI15"]
    assert audit["counts"]["warning"] == 3 and not receipt["findings"]
    summary = pipeline.aggregate([receipt], {})
    assert summary["coverage"]["directions"]["AI15"]["candidateCount"] == 3
    expected = {PROFILE: ["5.78", "5.78"], VALUE: ["4.12", "7.23"], ARM: ["A", "B"]}
    assert {f["ruleId"] for f in summary["findings"]} == set(expected)
    for finding in summary["findings"]:
        assert not finding.get("unverifiedEvidence")
        for source in [finding["source"], *finding["related"]]:
            ref = pipeline.query.locate_source(source)
            assert ref.found and ref.excerpt == source["excerpt"]
        left, right = finding["source"], finding["related"][0]
        assert [left["excerpt"], right["excerpt"]] == expected[finding["ruleId"]]
        assert left["locationId"] != right["locationId"]
