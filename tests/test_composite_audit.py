"""AI27 独立构造的宽表。所有数据和定位标识都仅用于本测试。"""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, build_units, validate_candidate
from server.ai.composite_audit import check_composite_audit


CAPTION = "表 7 受试者实测尿量（mL）与药物浓度（ng/mL）"
POINTS = ["0.5 h", "2 h", "6 h"]
VALUES = ["163/3.74", "219/5.01", "148/2.36"]
CLOCKS = ["06:31/21:43/97", "06:48/22:12/86", "07:05/21:59/108"]
DAYS = ["第1天", "第2天", "第3天"]
STATS = ["6.48±1.34", "9.16±2.07", "7.85±1.46"]
GROUPS = "表 7 两个独立队列的血浆浓度（均值±标准差）"


def table(caption=CAPTION, head="受试者编号", points=POINTS, values=VALUES, ids=("P015", "P031"),
          extra=None, number=7):
    extras = extra or {}
    header = [head, *extras, *points]
    rows = [[key, *(column[i] for column in extras.values()), *values] for i, key in enumerate(ids)]
    t = ParsedTable(caption, 1, f"cap-{number}", header, rows, number)
    t.cell_ids = {(r, c): f"cell-{number}-{r}-{c}" for r, row in enumerate([header, *rows])
                  for c, v in enumerate(row) if v}
    return t


def check(t, note=""):
    units = [dict(kind="table_caption", text=t.caption, unit_id=t.unit_id)]
    if note:
        units.append(dict(kind="footnote", text=note))
    result = check_composite_audit(build_units(units), [t])
    assert result.direction == "AI27"
    for issue in result.findings:
        assert not validate_candidate(issue)
        assert issue["ruleId"] == "AI27-COMPOSITE-REUSE" and issue["direction"] == "AI27"
        assert (issue["severity"], issue["category"], issue["minTier"]) == ("Warning", "数据完整性", "standard")
        assert issue["modelConsult"] == "rule-only"
        refs = [issue["source"], *issue["related"]]
        assert len({s["unitId"] for s in refs}) == len(refs) == 8
        for s in refs:
            assert s["page"] == t.page and s["tableNo"] == t.source_table_no
            assert s["locator"] == "table_cell"
            assert s["unitId"] == s["locationId"] == t.cell_ids[s["row"], s["col"]]
            assert s["excerpt"] == t.rows[s["row"] - 1][s["col"]].strip()
        assert "请核对" in issue["reason"]
    return result.findings


def test_measured_pair_keeps_actual_pairs_and_only_evidence_headers():
    t = table(extra={"年龄": ["32", "44"], "备注": ["一号记录", "二号记录"]})
    f, = check(t)
    refs = [f["source"], *f["related"]]
    assert [(s["row"], s["col"]) for s in refs] == [(r, c) for c in (3, 0, 4, 5) for r in (1, 2)]
    assert all(x in f["reason"] for x in (*POINTS, *VALUES, "P015", "P031"))
    assert set(f["profileCellIds"]) == {t.cell_ids[r, c] for r in (0, 1, 2) for c in (0, 3, 4, 5)}
    assert "一号记录" not in str(f)
    assert check_composite_audit(build_units([]), [t, t]).findings == [f]


@pytest.mark.parametrize("points", [DAYS, ["D1", "D2", "D3"], ["第1晚", "第2晚", "第3晚"],
                                    ["访视1", "访视2", "访视3"], ["Visit 1", "Visit 2", "Visit 3"]])
def test_subject_diary_with_clocks_and_duration(points):
    t = table("表 7 受试者自填晨间时刻、晚间时刻和持续时间（秒）", "编号", points, CLOCKS)
    f, = check(t)
    assert all(x in f["reason"] for x in CLOCKS)


@pytest.mark.parametrize("prefix", ["观察期", "随访", "治疗", "用药后"])
def test_local_event_names_clocks_and_elapsed_time_in_study_days(prefix):
    points = [f"{prefix}第{i}日" for i in range(5, 8)]
    events = ["08:12 / 68 / 08:34", "11:19 / 82 / 11:42", "16:52 / 53 / 17:11"]
    t = table("表 7 症状日记", "参与者编号", points, events)
    doc = build_units([
        dict(kind="table_caption", text="表 6 预填模板（示例）"),
        dict(kind="footnote", text="此处使用模拟数据。"),
        dict(kind="paragraph", text="参与者直接填报。表 7 列出各次症状出现的时间、持续分钟数与首次用药时刻。"),
        dict(kind="table_caption", text=t.caption, unit_id=t.unit_id),
    ])
    f, = check_composite_audit(doc, [t]).findings
    assert all(x in f["reason"] for x in (*points, *events))
    t.rows[1][2] = "11:19 / 82 / 11:43"
    assert not check_composite_audit(doc, [t]).findings
    t.rows[1][2] = events[1]
    t.header[2] = "筛选第6日"
    assert not check_composite_audit(doc, [t]).findings


def test_clock_points_exclude_missing_labels_codes_and_changed_precision():
    t = table("表 7 患者自填早、晚时刻与时长", "患者ID", DAYS, CLOCKS)
    assert len(check(t)) == 1
    t.rows[1][1] = CLOCKS[0].lstrip("0")
    assert not check(t)
    t.rows[1][1] = CLOCKS[0] + ":00"
    assert not check(t)
    assert not check(table("表 7 患者自填的持续时间及入睡时刻", "患者ID", DAYS, CLOCKS))
    assert not check(table("表 7 患者自填早晚时刻与持续时间", "患者ID", DAYS,
                           ["605/2212/76", "623/2258/87", "630/2209/74"]))


@pytest.mark.parametrize("caption,head,values", [
    ("表 7 患者原始记录的收缩压和舒张压", "患者号", ["119/78", "128/83", "124/81"]),
    ("表 7 受试者本人填写的起床和入睡时间", "受试者", ["6:15|22:14", "7:32|21:59", "7:01|22:05"]),
    ("表 7 个体原始记录，尿液体积、浓度及排泄量", "个体ID", ["91;7.25;660", "85;6.03;513", "94;2.40;226"]),
    ("Table 7 Measured urine volume and concentration", "Subject ID", VALUES),
    ("表 7 实测体积/浓度", "样本号", ["185 mL/1.97 ng/mL", "98 mL/3.47 ng/mL", "113 mL/2.01 ng/mL"]),
])
def test_other_named_measures(caption, head, values):
    assert len(check(table(caption, head, values=values))) == 1


@pytest.mark.parametrize("points", [
    ["基线", "第 4 周", "第 8 周"], ["0–2 h", "2–6 h", "6–12 h"], ["T0", "T1", "T2"],
    ["给药后0.5h", "给药后1h", "给药后2h"], ["Day 1", "Day 2", "Day 3"],
])
def test_aligned_visit_or_timed_collection_labels(points):
    assert len(check(table(points=points))) == 1


@pytest.mark.parametrize("note,expected", [
    ("观测数据分别用于后续汇总。", True),
    ("患者测量记录纳入分组汇总。", True),
    ("本表所列均为汇总值。", False),
    ("同一份数据的双人录入。", False),
    ("结果用于汇总，记录存在共用。", False),
    ("编号为同一名患者的不同时段记录。", False),
])
def test_data_collection_windows_differ_from_intervals_in_measurement_cells(note, expected):
    t = table(points=["0～3 h", "3～5 h", "5～9 h"])
    doc = build_units([dict(kind="table_caption", text=t.caption, unit_id=t.unit_id),
                       dict(kind="paragraph", text="注　" + note)])
    assert bool(check_composite_audit(doc, [t]).findings) == expected


@pytest.mark.parametrize("clock", ["16:62", "24:13", "29:60", "11:58:64", "9:8", "07:24至7:42"])
def test_malformed_clock_rejected_even_when_both_records_match(clock):
    times = [*CLOCKS[:2], clock + "/19:47/54"]
    assert not check(table("表 7 患者自填早、晚时刻和填写用时", "受试者号", DAYS, times))


def test_equal_pair_requires_the_entire_time_series():
    t = table(points=["前次", "1 小时", "2 小时", "6 小时"],
              values=["144/2.03", *VALUES])
    assert not check(t)
    t.header[1] = "0.5 小时"
    assert len(check(t)) == 1
    t.rows[-1][-1] = "148/2.360"
    assert not check(t)


def test_declaration_and_all_inline_units_agree():
    values = [v.replace("/", " mL/") + " ng/mL" for v in VALUES]
    t = table(values=values)
    assert len(check(t)) == 1
    t.rows[0][1:] = [x.replace("ng/mL", "mg/L") for x in values]
    assert not check(t)
    t.rows[1][1:] = t.rows[0][1:]
    assert not check(t)


@pytest.mark.parametrize("size", ["0", "1", "—", "3.4", "43±7", ""])
def test_invalid_sample_size_with_sd(size):
    t = table(GROUPS, "队列", POINTS, STATS, ("北区", "南区"), extra={"n": ["22", size]})
    assert not check(t)


@pytest.mark.parametrize("caption,head,ids", [
    (GROUPS, "队列", ("队列甲", "队列乙")),
    ("表 7 两组来自不同来源且相互独立，体重均数±SD", "来源", ("中心A", "中心B")),
    ("Table 7 Independent cohorts, weight (mean ± SD)", "Cohort", ("North", "South")),
])
def test_independent_populations_retain_n_as_provenance(caption, head, ids):
    t = table(caption, head, POINTS, STATS, ids, extra={"样本量（n）": ["25", "39"]})
    f, = check(t)
    assert all(x in f["reason"] for x in (*ids, *STATS, "25", "39"))
    assert set(f["profileCellIds"]) == set(t.cell_ids.values())


@pytest.mark.parametrize("intro,expected", [
    ("两项试验纳入的患者相互独立，各自的汇总表列出逐周测量结果。", True),
    ("各中心入选对象互不重叠，各自汇总测量结果。", True),
    ("两项试验独立分析各自的血压。", False),
    ("两组数据由独立研究者分别审核。", False),
    ("两队列以独立样本 t 检验比较。", False),
    ("两组入组对象互相独立，下表为合并汇总结果。", False),
    ("两队列间独立性尚待确认。", False),
    ("两个独立队列的受试者存在重叠。", False),
    ("研究对象是否独立尚在核查。", False),
])
def test_study_subject_independence_is_distinct_from_statistical_methods(intro, expected):
    t = table("表 7 收缩压（均值±SD）", "研究来源", ["1周", "2周", "6周"], STATS,
              ("North", "West"), extra={"n": ["42", "56"]})
    doc = build_units([dict(kind="paragraph", text=intro),
                       dict(kind="table_caption", text=t.caption, unit_id=t.unit_id)])
    assert bool(check_composite_audit(doc, [t]).findings) == expected


@pytest.mark.parametrize("caption", [
    "表 7 两队列的体重（均值±标准差）", "表 7 两组独立检测的浓度，均值±标准差",
    "表 7 非独立队列血浆浓度（均值±标准差）", "表 7 可能为独立队列的浓度，均值±标准差",
    "表 7 两独立队列的浓度（均值±标准误）", "表 7 两独立队列的浓度（中位数与范围）",
    "表 7 两独立队列的浓度", "表 7 两个独立队列的血药浓度（均值±95%CI）",
])
def test_group_statistics_require_group_independence_and_sd(caption):
    assert not check(table(caption, "组别", POINTS, STATS, ("甲组", "乙组")))


@pytest.mark.parametrize("caption", [
    "表 7 尿量与药物浓度", "表 7 受试者浓度实测值", "表 7 受试者实测尿量与体积",
    "表 7 受试者实测尿量与药物浓度的比值", "表 7 受试者实测浓度与尿量范围",
    "表 7 受试者实测浓度与尿量的比率", "表 7 受试者尿量和浓度（非实测）",
    "表 7 受试者尿量和浓度（计划实测）", "表 7 受试者的原始日期及日期区间",
])
def test_no_positive_declaration_or_no_distinct_observations(caption):
    assert not check(table(caption))


@pytest.mark.parametrize("note", [
    "同一受试者的两个编码。", "两组共享原始记录。", "同源数据。", "来自同一批患者。",
    "使用配对设计。", "交叉试验。", "两列为配对样本。", "表中为模拟数据。", "采用模板预填。",
    "默认编码。", "数据为示例。", "近似值。", "均经四舍五入。", "沿用前一次观测。",
    "本表仅供培训。", "编号为别名。", "计划值。", "统一赋值。", "单位不同。", "替代值。", "占位符。",
    "Matched pairs.", "Reused data.", "Common control.", "Imputed values.", "Placeholder values.",
])
def test_explanations_and_non_observations(note):
    assert not check(table(), note)


@pytest.mark.parametrize("ids", [
    ("P015", "P015"), ("p1", "P-001"), ("S.123", "S123"), ("患者09", "9"), ("P01", "P_1"),
    ("受试者001", "受试者01"), ("甲某", "乙某"), ("17345678910", "17345678911"), ("-", "P01"),
    ("Group1", "Group2"), ("TEST01", "TEST02"),
])
def test_aliases_and_non_codes(ids):
    assert not check(table(ids=ids))


@pytest.mark.parametrize("ids", [("A组", "组 A"), ("来源A", "来源A"), ("队列 01", "队列1"), ("总计", "乙组")])
def test_group_aliases(ids):
    assert not check(table(GROUPS, "来源", POINTS, STATS, ids))


@pytest.mark.parametrize("extra", [
    {"周期": ["1", "2"]}, {"记录编号": ["R02", "R-2"]}, {"备注": ["实测", "复测"]},
    {"检测单位": ["ng/mL", "mg/mL"]}, {"备注": ["模板", "实际"]}, {"来源ID": ["Z03", "Z3"]},
])
def test_hidden_scope_or_shared_source(extra):
    assert not check(table(extra=extra))


@pytest.mark.parametrize("values", [
    ["0/0", "1/1", "2/2"], ["1/2", "2/3", "3/4"], ["120/3.01"] * 3,
    ["170/3.01", "170/2.54", "170/1.53"], ["140/3.01", "112/3.01", "158/3.01"],
    ["120–134", "148–168", "114–125"], ["1.49", "2.31", "3.18"],
    ["03/17/2023", "04/19/2023", "05/21/2023"], ["2024/1/25", "2024/2/23", "2024/3/24"],
    ["122/0", "145/4", "170/5"], ["108/BLQ", "102/3.01", "122/5.07"],
    ["122/3.0", "134/4.1", "~149/5.1"], ["98/3.44", "110/2.50/3.41", "147/1.44"],
    ["131/3.11", "113/2.97", "122/4.65 mg/mL"], ["11/12", "12/23", "10/19"],
    ["15:40/22:00", "14:41/23:00", "15:42/24:00"], CLOCKS,
])
def test_incomplete_ambiguous_or_low_information_profiles(values):
    assert not check(table(values=values))


@pytest.mark.parametrize("replace", ["219/5.010", "219.0/5.01", "219/5.02", "219|5.01", "219/5.01/8", ""])
def test_complete_exact_representation_required(replace):
    t = table()
    t.rows[1][2] = replace
    assert not check(t)


@pytest.mark.parametrize("points", [
    ["甲", "乙", "丙"], ["1", "2", "3"], ["访视1", "访视2", "访视4"], ["D1", "D3", "D4"],
    ["1h", "1.0 h", "3h"], ["1h", "2h", "3min"], ["2h", "1h", "4h"], ["0h", "1h", "随访"],
    ["第1天", "第2天", "第3天", "第4天"], ["0-4h", "2-6h", "6-10h"],
])
def test_unreliable_or_incomplete_headers(points):
    assert not check(table(points=points))


@pytest.mark.parametrize("kind", ["missing", "merge", "repeated"])
@pytest.mark.parametrize("cell", [(1, 0), (2, 2), (0, 3), (0, 0), (1, 1)])
def test_evidence_anchors_must_be_present_and_unique(kind, cell):
    t = table(GROUPS, "队列", POINTS, STATS, ("甲", "乙"), extra={"n": ["13", "12"]})
    if kind == "missing":
        del t.cell_ids[cell]
    elif kind == "merge":
        t.merged_cells.add(cell)
    else:
        t.cell_ids[cell] = t.cell_ids[2, 4]
    assert not check(t)


def test_all_timepoints_compared_but_three_pairs_presented_and_duplicate_rows_collapsed():
    points = [*POINTS, "10 h", "12 h"]
    values = [*VALUES, "254/1.63", "106/0.94"]
    t = table(points=points, values=values, ids=[f"F{i:04d}" for i in range(1, 501)])
    f, = check(t)
    assert "5 个" in f["reason"] and "F0500" not in str(f)
    assert set(f["profileCellIds"]) == {t.cell_ids[r, c] for r in range(3) for c in range(6)}
    pair = table(points=points, values=values)
    pair.rows[1][4] = "254/1.64"
    assert not check(pair)


def test_context_from_local_reference_and_no_cross_table_or_unread_leakage():
    t = table("表 7 尿量与药物浓度")
    other = table("表 8 受试者实测血药浓度", number=8)
    units = [dict(kind="table_caption", text=u.caption, unit_id=u.unit_id) for u in (t, other)]
    units.append(dict(kind="paragraph", text="表 7 列出各受试者实测记录。", page=4))
    assert len(check_composite_audit(build_units(units), [t, other]).findings) == 1
    units[-1]["unread"] = True
    assert not check_composite_audit(build_units(units), [t, other]).findings
    units[-1].update(unread=False, text="表 8 列出各受试者实测记录。")
    assert not check_composite_audit(build_units(units), [t, other]).findings
    assert not check_composite_audit(build_units([]), [table(ids=("F01",)), table(ids=("F02",), number=9)]).findings


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
def test_generated_documents_resolve_every_original_cell(tmp_path, fmt):
    import pymupdf
    from docx import Document

    from server.ai.pipeline import ReviewPipeline
    from server.docxparse import DocxParseEngine
    from server.pdfparse import PDFParseEngine
    from server.store import Store

    t = table()
    path = tmp_path / f"paired.{fmt}"
    if fmt == "docx":
        report = Document()
        report.add_paragraph(t.caption)
        grid = report.add_table(3, 4)
        for r, row in enumerate([t.header, *t.rows]):
            for c, text in enumerate(row):
                grid.cell(r, c).text = text
        report.save(path)
    else:
        with pymupdf.open() as report:
            page = report.new_page()
            page.insert_text((40, 85), t.caption, fontname="china-s", fontsize=10)
            for r, row in enumerate([t.header, *t.rows]):
                for c, text in enumerate(row):
                    x, y = 40 + 126 * c, 105 + 28 * r
                    page.draw_rect((x, y, x + 126, y + 28), width=.4)
                    page.insert_text((x + 3, y + 17), text, fontname="china-s", fontsize=10)
            report.save(path)
    store = Store(tmp_path / "db")
    engine = DocxParseEngine if fmt == "docx" else PDFParseEngine
    parsed = engine(store).parse_document(path, "synthetic", "rev", "audit")
    pipeline = ReviewPipeline(store, dict(projectId="synthetic", documentVersion="rev", format=fmt,
                                         snapshotPath=str(path), sourceSha256=parsed.snapshotSha256, coverage={}))
    finding, = check_composite_audit(pipeline.doc, pipeline.tables).findings
    assert len(finding["profileCellIds"]) == 12
    for source in [finding["source"], *finding["related"]]:
        ref = pipeline.query.locate_source(source)
        assert ref.found and ref.excerpt == source["excerpt"]
