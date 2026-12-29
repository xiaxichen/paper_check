"""AI23 自建数据，验证语境、分析集方向、计数和每个证据格。"""
from pathlib import Path
import sys

import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, build_units, validate_candidate
from server.ai.pipeline import ReviewPipeline
from server.ai.subject_audit import check_subject_audit
from server.docxparse import DocxParseEngine
from server.store import Store


SAMPLE = "AI23-SAMPLE-BATCH-DUPLICATE"
FIT = "AI23-INDIVIDUAL-FIT-REPEAT"
SUBSET = "AI23-ANALYSIS-SUBSET"
SCREEN = "AI23-SCREENING-FLOW"
ASSAY = ["标本编号", "分析批号", "实测浓度（ng/mL）"]
PARAMS = ["编号", "CL/F (L/h)", "V/F (L)", "Ka (1/h)", "F (%)"]
VALUES = ["6.125", "74.42", "0.732", "59.71"]
OBSERVED = "每个编号代表一名受试者。根据各自实测浓度曲线独立拟合个体参数，均为自由估计。"
DEFINITION = "符合方案集（PPS）由全分析集（FAS）中无重大方案偏离的受试者组成。"
POPULATION = [["分析集", "试验组（例）", "对照组（例）"], ["FAS", "82", "91"], ["PPS", "86", "73"]]
FLOW = ["共计145名受试者接受筛选，每人只筛选一次。所有人的入组状态均已确认。",
        "筛选失败18例，主要原因为入选条件未满足。", "其余129名受试者均入组并接受给药。"]


def table(matrix, title="表 2 检测结果", *, transpose=False, page=1, no=2):
    data = [list(row) for row in (zip(*matrix) if transpose else matrix)]
    t = ParsedTable(title, page, f"caption{no}", data[0], data[1:], no)
    t.cell_ids = {(r, c): f"t{no}-{r}-{c}" for r, row in enumerate(data)
                  for c, cell in enumerate(row) if cell}
    return t


def checked(t=None, *paragraphs, note=None):
    units = [dict(text=s, line=i+1, unit_id=f"p{i}") for i, s in enumerate(paragraphs)]
    if t:
        units.append(dict(text=t.caption, kind="table_caption", unit_id=t.unit_id, page=t.page))
    if note:
        units.append(dict(text=note, kind="footnote", unit_id="footnote"))
    doc = build_units(units)
    result = check_subject_audit(doc, [t] if t else [])
    assert result.direction == "AI23" and len({f["localId"] for f in result.findings}) == len(result.findings)
    for f in result.findings:
        assert validate_candidate(f) == [] and f["direction"] == "AI23"
        assert f["modelConsult"] == "rule-only" and "请核对" in f["reason"]
        assert not any(word in f["reason"] for word in ("造假", "伪造", "篡改", "抄袭"))
        if f["ruleId"] in (SAMPLE, FIT):
            assert (f["category"], f["severity"], f["minTier"]) == ("数据完整性", "Warning", "standard")
        else:
            assert (f["severity"], f["minTier"]) == ("Error", "relaxed")
        for ref in [f["source"], *f["related"]]:
            if ref["locator"] == "table_cell":
                row, col = ref["row"], ref["col"]
                assert ref["unitId"] == ref["locationId"] == t.cell_ids[row, col]
                assert (row, col) not in t.merged_cells
                assert (ref["tableNo"], ref["page"]) == (t.source_table_no, t.page)
                assert ref["excerpt"] == (t.rows[row-1] if row else t.header)[col]
            else:
                unit = next(u for u in doc.units if u.unit_id == ref["unitId"])
                assert ref["excerpt"] in unit.text and 0 <= ref["offset"] < len(unit.text)
    return result.findings


def duplicate():
    return table([ASSAY, ["T07-9", "L11", "7.294"], ["T07-9", "L12", "7.294"],
                  ["T07-9", "L11", "7.294"], ["T07-9", "L11", "7.294"]])


def parameters(*subjects, transpose=False):
    return table([PARAMS, *[[code, *VALUES] for code in subjects]], "表 2 个体药动学参数", transpose=transpose)


def test_repeated_row_same_batch_only_and_bounded_evidence():
    t = duplicate()
    f, = checked(t, "同一样本在两个批次平行检测，记录全程可回查。")
    assert f["ruleId"] == SAMPLE
    assert all(s in f["reason"] for s in ["T07-9", "L11", "7.294", "3 条"])
    assert "L12" not in str(f)
    assert {(s["row"], s["col"]) for s in [f["source"], *f["related"]]} == {
        (r, c) for r in (1, 3) for c in (0, 1, 2)}
    t.rows = t.rows[:2]
    assert not checked(t, "同一样本在两个批次平行检测。")


@pytest.mark.parametrize("note", [
    "同一批次平行测定两次。", "每批每份样本进行两次检测。", "包含技术重复。", "复测清单。",
    "样本按双孔读取。", "本表数值已经舍入。", "重复进样核对。", "本表仅为模板。", "QC 质控品。",
    "Replicate measurements.", "各批次结果按预设规则插补。", "同批数据重复列示。", "ISR 样本。",
])
def test_repeat_measurement_explanations(note):
    assert not checked(duplicate(), note=note)


@pytest.mark.parametrize("note", ["每一批次另安排技术重复。", "样品均设双孔。", "批内另作复测。"])
def test_explicit_within_batch_replicates_override_parallel_batches(note):
    assert not checked(duplicate(), "同一样本在不同批次平行检测。", note=note)


def test_key_or_concentration_merges_and_ragged_rows():
    for coord in ((1, 0), (1, 1), (1, 2), (0, 1)):
        t = table([ASSAY, *duplicate().rows[:1]*2])
        t.merged_cells.add(coord)
        assert not checked(t)
    t = duplicate()
    t.rows[0].pop()
    assert not checked(t)


@pytest.mark.parametrize("field", ["编号", "批号", "结果", "单位", "分析物", "中心", "周期", "访视", "检测日期", "孔号"])
def test_each_field_including_other_design_fields_must_agree(field):
    header = [*ASSAY, "单位", "分析物", "中心", "周期", "访视", "检测日期", "孔号"]
    a = ["T07-9", "L11", "7.294", "ng/mL", "原形药", "Z1", "1", "V1", "2026年3月1日", "A1"]
    b = list(a)
    if field == "编号":
        b[0] = "T08-9"
    elif field == "批号":
        b[1] = "L12"
    elif field == "结果":
        b[2] = "7.2940"
    else:
        b[header.index(field)] += "2"
    assert not checked(table([header, a, b]))


@pytest.mark.parametrize("value", ["0", "0.00", "-", "BLQ", "NA", "低于定量下限", "<0.12", "", "未测"])
def test_missing_substitute_values_are_excluded(value):
    row = ["T07-9", "L11", value]
    assert not checked(table([ASSAY, row, row]))


@pytest.mark.parametrize("field,value", [(0, "受试者编号"), (1, "访视"), (2, "给药量（mg）"), (2, "预测浓度")])
def test_no_guessing_sample_keys_or_measurement(field, value):
    t = duplicate()
    t.header[field] = value
    assert not checked(t)


@pytest.mark.parametrize("transpose", [False, True])
def test_individual_fits_need_actual_method_and_distinct_identifiers(transpose):
    t = parameters("Z41", "Z57", "Z68", "Z74", transpose=transpose)
    f, = checked(t, OBSERVED)
    assert f["ruleId"] == FIT
    assert all(s in f["reason"] for s in ["Z41", "Z57", "4 个编号", "4 个参数", *VALUES])
    assert "Z74" not in str(f)
    assert any(s["unitId"] == "p0" and "独立拟合" in s["excerpt"] for s in f["related"])
    assert f["source"]["locationId"] == t.cell_ids[1, 1]
    assert f["related"][0]["locationId"] == t.cell_ids[(1, 2) if transpose else (2, 1)]
    assert not checked(t)
    assert not checked(parameters("Z41", "Z41", transpose=transpose), OBSERVED)


@pytest.mark.parametrize("note", [
    "部分参数使用固定值。", "共用同一组参数。", "基于同一条曲线估计。", "各参数已四舍五入。",
    "高收缩导致个体估计向典型值集中。", "经验贝叶斯估计。", "包含拟合失败的记录。", "有统一初始值。",
    "以上为模拟场景。", "These are fixed values.", "Data were rounded.", "High shrinkage.",
])
def test_explained_identical_parameters(note):
    assert not checked(parameters("Z41", "Z57"), OBSERVED, note=note)


@pytest.mark.parametrize("text", [
    "各编号的受试者均有实测浓度，未独立拟合参数。", "实测数据仅用于整体拟合，参数未按个体独立拟合。",
    "各个体基于同一条实测浓度曲线分别估计。", "各受试者实测浓度曲线用于联合拟合。",
    "受试者按独立拟合方式分组，各编号仅代表场景。", "受试者采用独立拟合，全部使用群体均值。",
])
def test_absence_of_independent_measurements(text):
    assert not checked(parameters("A1", "A2"), text)


def test_simulations_and_estimates_differing_in_one_value_or_precision():
    t = parameters("Z41", "Z57")
    assert not checked(t, "各编号为模拟情景，采用固定的群体典型参数。")
    for value in ["0.733", "0.7320", "0", "NA"]:
        t.rows[1][3] = value
        assert not checked(t, OBSERVED)
    t.rows = [[code, "2.00", "60.00", "1.00", "70.00"] for code in ("Z41", "Z57")]
    assert not checked(t, OBSERVED)


def test_parameters_same_study_subgroups_and_merged_ids():
    t = table([[*PARAMS, "分组"], ["Z41", *VALUES, "甲组"], ["Z57", *VALUES, "乙组"]])
    assert not checked(t, OBSERVED)
    t.rows[1][-1] = "甲组"
    assert checked(t, OBSERVED)[0]["ruleId"] == FIT
    t.merged_cells = {(1, 0), (2, 0)}
    assert not checked(t, OBSERVED)


@pytest.mark.parametrize("transpose", [False, True])
@pytest.mark.parametrize("definition", [
    DEFINITION, "PPS为FAS的子集。", "所有PPS受试者均属于FAS。", "FAS包含全部PPS受试者。", "PPS⊆FAS。",
])
def test_subset_same_arm_only_with_anchored_definition(transpose, definition):
    t = table(POPULATION, "表2 各分析集人数", transpose=transpose)
    f, = checked(t, definition)
    assert f["ruleId"] == SUBSET and f["category"] == "计算错误"
    assert f["source"]["excerpt"] == "86" and f["related"][0]["excerpt"] == "82"
    assert f["source"]["locationId"] == t.cell_ids[(1, 2) if transpose else (2, 1)]
    assert all(x in f["reason"] for x in ("PPS", "FAS", "试验组", "86", "82", "4 人"))
    assert any(s["unitId"] == "p0" for s in f["related"])
    t.rows[0 if transpose else 1][2 if transpose else 1] = "82"
    assert not checked(t, definition)


@pytest.mark.parametrize("text", [
    "", "FAS 和 PPS 均为疗效评价集。", "PPS未必是FAS子集。", "PPS通常为FAS的子集。",
    "PPS与FAS部分重叠。", "PPS与FAS分别按实际治疗、随机组别划分。", "FAS为PPS子集。仅限试验组。",
    "对照组中，PPS是FAS的子集。", "PPS由FAS及其他人群组成。", "PPS由FAS中合格者和其他人群组成。",
])
def test_do_not_infer_nesting_or_apply_a_definition_to_a_different_arm(text):
    t = table(POPULATION, "表2 各分析集人数")
    assert not checked(t, text)


def test_long_analysis_table_keeps_periods_and_groups_separate():
    t = table([["组别", "分析集", "人数", "周期"], ["甲组", "ITT", "52", "1"],
               ["甲组", "FAS", "55", "2"], ["乙组", "FAS", "60", "1"]], "表 2 分析集人数")
    assert not checked(t, "FAS是ITT的子集。")
    t.rows[1][-1] = "1"
    f, = checked(t, "FAS是ITT的子集。")
    assert f["ruleId"] == SUBSET and "甲组" in f["reason"] and "乙组" not in str(f)
    assert not checked(t, "FAS是ITT的子集。", note="按实际治疗划分组别。")


def test_matrix_counts_respect_additional_scope_columns_and_declared_metric():
    t = table([["分析集", "周期", "试验组（例）"], ["FAS", "1", "66"], ["PPS", "2", "68"]])
    assert not checked(t, DEFINITION)
    t.rows[-1][1] = "1"
    assert checked(t, DEFINITION)[0]["ruleId"] == SUBSET
    t.header[-1] = "试验组"
    t.caption = "表2 分析人群"
    assert not checked(t, DEFINITION)


@pytest.mark.parametrize("definition", [
    "FAS包含PPS中的若干成员。", "PPS来自FAS之外的一组人。", "部分PPS患者属于FAS。",
    "PPS是FAS的子集这一说法是否合适？", "PPS是FAS的子集。FAS是PPS的子集。",
])
def test_partial_or_conflicting_subset_claims(definition):
    assert not checked(table(POPULATION, "表2 分析集人数"), definition)


def test_in_prose_counts_and_explicit_definition():
    sentence = "试验组 FAS 纳入 57 例，PPS 纳入 60 例。"
    for paragraphs in ([DEFINITION, sentence], [DEFINITION + sentence]):
        f, = checked(None, *paragraphs)
        assert f["ruleId"] == SUBSET and "60" in f["source"]["excerpt"]
        assert "57" in f["related"][0]["excerpt"]
        assert "组成" in f["related"][1]["excerpt"]
    assert not checked(None, sentence)
    assert not checked(None, DEFINITION, sentence.replace("PPS", "对照组PPS"))
    assert not checked(None, DEFINITION, sentence.replace("60", "54"))


@pytest.mark.parametrize("statement", [
    "试验组 FAS 有 57 例，对照组 PPS 有 60 例。", "FAS 有 57 例，第二期 PPS 有 60 例。",
    "FAS 有 57 例，试验组 PPS 有 60 例。", "FAS 有 57 例，PPS 预计 60 例。",
    "FAS 有 57 例，PPS 有 60 人次。", "FAS 有 57 例，PPS 有 60 例，SS 有 66 例。",
])
def test_subset_prose_qualifiers(statement):
    assert not checked(None, DEFINITION, statement)


@pytest.mark.parametrize("statement", [
    "截至2025-01-01，FAS 100人，截至2025-02-01，PPS 110人。",
    "试验组FAS 50人，全体PPS 90人。",
    "原计划FAS 50人，实际PPS 90人。",
    "截至2025年1月1日，FAS有100例，截至2025年1月2日，PPS有110例。",
    "2025/01/01 FAS 100人，2025/02/01 PPS 110人。",
    "FAS 100人，截至2025-02-01，PPS 110人。",
    "全体FAS 50人，对照组PPS 90人。",
    "治疗组FAS 50人，合并各组PPS 90人。",
    "FAS 50人，总体PPS 90人。",
    "预计FAS有50人，PPS有90人。",
    "实际FAS 50人，计划PPS 90人。",
    "约有FAS 50人，PPS 90人。",
    "FAS 50人左右，PPS 90人。",
])
def test_incomparable_subset_counts(statement):
    assert not checked(None, "PPS是FAS的子集。", statement)


@pytest.mark.parametrize("statement", [
    "截至2025-01-01，试验组FAS 50人，PPS 60人。",
    "截至2025-01-01，FAS 50人，截至2025年1月1日，PPS 60人。",
    "全体FAS 50人，全体PPS 60人。",
    "试验组实际FAS 50人，试验组实际PPS 60人。",
])
def test_matching_cutoff_and_population_keep_subset_check(statement):
    f, = checked(None, "统计分析计划规定PPS是FAS的子集。", statement)
    assert f["ruleId"] == SUBSET


@pytest.mark.parametrize("kind", ["merged", "header", "location", "duplicate", "missing", "count"])
def test_set_evidence_must_be_complete_and_unambiguous(kind):
    t = table(POPULATION, "表2 各分析集人数")
    if kind == "merged":
        t.merged_cells.add((1, 1))
    elif kind == "header":
        t.merged_cells.add((0, 1))
    elif kind == "location":
        t.cell_ids[2, 1] = t.cell_ids[1, 1]
    elif kind == "missing":
        del t.cell_ids[1, 0]
    elif kind == "duplicate":
        t = table([*POPULATION, ["PPS", "43", "18"]], "表 2 分析集人数")
    else:
        t.rows[1][1] = "86%"
    assert not checked(t, DEFINITION)


def test_definition_ignores_unrelated_table_number_and_unprinted_labels():
    t = table(POPULATION, "表 2 分析集人数")
    assert not checked(t, "表 1 中" + DEFINITION)
    t.printed_label = ""
    assert not checked(t, "表 2 中" + DEFINITION)
    t.printed_label = "表 2"
    assert checked(t, "表 2 中" + DEFINITION)[0]["ruleId"] == SUBSET


def test_scope_and_caption_specific_definition():
    a = table(POPULATION, "表 2 分析集人数")
    b = table(POPULATION, "表 3 分析集人数", no=3)
    a.scope_title = "研究 A"
    b.scope_title = "研究 B"
    doc = build_units([dict(text=DEFINITION, section="研究 A"),
                       dict(kind="table_caption", unit_id=a.unit_id, text=a.caption, section="研究 A"),
                       dict(kind="table_caption", unit_id=b.unit_id, text=b.caption, section="研究 B")])
    f, = check_subject_audit(doc, [a, b]).findings
    assert f["source"]["tableNo"] == 2


@pytest.mark.parametrize("parts", [
    FLOW, ["".join(FLOW)], ["共筛选145人。", "其中18人筛选失败，余下129人全部入组。"],
    ["共筛查145例，每名受试者仅一次，筛选结局均已确认。未通过筛查18例，实际入组129例。"],
])
def test_screened_failed_plus_accepted_with_numeric_offsets(parts):
    f, = checked(None, *parts)
    assert f["ruleId"] == SCREEN and f["category"] == "人数去向"
    assert all(s in f["reason"] for s in ["18 + 129 = 147", "145", "2 人"])
    refs = [f["source"], *f["related"]]
    for ref, expected in zip(refs, ("129", "145", "18")):
        assert parts[int(ref["unitId"][1:])][ref["offset"]:].startswith(expected)
    assert not checked(None, *(p.replace("129", "127") for p in parts))


@pytest.mark.parametrize("extra", [
    "允许重新筛选。", "期间有重复筛选记录。", "其余仍在等待确认。", "另有受试者撤回。", "部分中心单独纳入。",
    "按人次计算。", "本节提供计划人数。", "数据截至期中。", "可重筛。", "来自不同亚组。",
])
def test_uncertain_or_incomplete_screening_flows(extra):
    assert not checked(None, FLOW[0], extra, *FLOW[1:])


@pytest.mark.parametrize("line", [
    "约筛选100人，筛选失败10人，其余89人均入组。",
    "大约接受筛查100人，筛选失败10人，其余89人均入组。",
    "近100人接受筛选，筛选失败10人，其余89人均入组。",
    "筛选100人左右，筛选失败10人，其余89人均入组。",
    "筛选100人，约筛选失败10人，其余89人均入组。",
    "筛选100人，筛选失败10人，其余89人左右均入组。",
    "计划筛选100人，实际筛选失败10人，其余89人均入组。",
    "试验组筛选100人，全体筛选失败10人，其余89人均入组。",
    "2025-01-01筛选100人，2025-02-01筛选失败10人，其余89人均入组。",
])
def test_approximate_planned_or_mixed_screening_counts(line):
    assert not checked(None, line)


def test_exact_screening_count_keeps_numeric_difference():
    f, = checked(None, "共筛选100人，筛选失败10人，其余89人均入组。")
    assert f["ruleId"] == SCREEN and "相差 1 人" in f["reason"]


def test_no_screening_comparison_across_headings_studies_or_distinct_arms():
    for first, last in [("中心01", "中心02"), ("研究甲", "研究乙"), ("试验组", "对照组"), ("", "A组")]:
        assert not checked(None, first + FLOW[0], FLOW[1], last + FLOW[2])
    doc = build_units([dict(text=FLOW[0]), dict(text=FLOW[1]), dict(kind="heading", text="另一项研究"),
                       dict(text=FLOW[2])])
    assert not check_subject_audit(doc, []).findings
    assert not checked(None, "筛选145人，筛选失败18人，入组129人。")


@pytest.mark.parametrize("line", [
    "第二阶段其余129人均入组。", "男性中其余129例均入组。", "其余129例未能入组。",
    "其余129例均入组，结局仍未确认。", "其余129例均入组，另有患者转出。", "其余129例均入组，已知有重筛。",
])
def test_incomplete_or_changed_population_after_screening(line):
    assert not checked(None, *FLOW[:2], line)


def test_screening_counts_table_requires_explicit_closure():
    t = table([["中心", "筛选人数", "筛选失败人数", "入组人数"], ["01", "110", "17", "91"],
               ["02", "84", "13", "71"]], "表 2 筛选流转")
    assert not checked(t)
    f, = checked(t, "每人只筛选一次，全部入组状态已确认，所有受试者均已确定去向。")
    assert f["ruleId"] == SCREEN and f["source"]["locationId"] == t.cell_ids[1, 3]
    assert [s["excerpt"] for s in f["related"][:2]] == ["110", "17"]


def test_many_duplicates_share_one_observation_without_private_columns():
    rows = [ASSAY + ["姓名", "电话"], *[["M1", "L8", "3.125", "测试姓名", "00000000000"]] * 2000]
    t = table(rows)
    f, = checked(t)
    assert f["ruleId"] == SAMPLE and "2000 条" in f["reason"]
    assert len(f["related"]) == 5 and "测试姓名" not in str(f) and "00000000000" not in str(f)
    t.rows[0][0] = "10000000000"
    assert not checked(table([rows[0], t.rows[0], t.rows[0]]))


def test_docx_synthetic_review_all_four_rules_and_actual_cell_lookup(tmp_path):
    report = Document()
    report.add_heading("参加者流转", level=1)
    for para in FLOW:
        report.add_paragraph(para)
    for i, (heading, text, title, matrix) in enumerate([
        ("检测清单", "同一样本在不同批次平行检测。", "血浆样本检测结果", [ASSAY, *duplicate().rows]),
        ("拟合说明", OBSERVED, "个体参数", [PARAMS, *parameters("Q01", "Q02", "Q04").rows]),
        ("分析人群", DEFINITION, "各分析集人数", POPULATION),
    ], 1):
        report.add_heading(heading, level=1)
        report.add_paragraph(text)
        report.add_paragraph(f"表 {i} {title}")
        cells = report.add_table(rows=len(matrix), cols=len(matrix[0]))
        for r, row in enumerate(matrix):
            for c, value in enumerate(row):
                cells.cell(r, c).text = value
    path = tmp_path / "subjects.docx"
    report.save(path)
    store = Store(tmp_path / "data")
    index = DocxParseEngine(store).parse_document(path, "demo", "rev", "check")
    pipeline = ReviewPipeline(store, dict(projectId="demo", documentVersion="rev",
                                         sourceSha256=index.snapshotSha256, format="docx",
                                         snapshotPath=str(path), coverage={}))
    receipt = pipeline.run("AI13", {})
    subject, = [item for item in receipt["additionalChecks"] if item["direction"] == "AI23"]
    assert not subject.get("failed") and subject["counts"]["total"] == 4
    summary = pipeline.aggregate([receipt], {})
    assert {f["ruleId"] for f in summary["findings"]} == {SAMPLE, FIT, SUBSET, SCREEN}
    assert summary["counts"]["error"] == summary["counts"]["warning"] == 2
    for f in summary["findings"]:
        assert not f.get("unverifiedEvidence")
        for source in [f["source"], *f["related"]]:
            ref = pipeline.query.locate_source(source)
            assert ref.found and source["excerpt"] in ref.excerpt
            if source["locator"] == "table_cell":
                assert "row" in source and "col" in source and source["tableLabel"]
