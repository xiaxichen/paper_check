"""AI30 原创受试者矩阵。校验区段、量化差异及 Word 物理证据。"""
from itertools import product
from pathlib import Path
import sys

import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, build_units, validate_candidate
from server.ai.pipeline import ReviewPipeline
from server.ai.record_audit import check_record_audit
from server.ai.series_audit import check_series_audit
from server.docxparse import DocxParseEngine
from server.store import Store


TITLE = "表 3 受试者实测血浆浓度（ng/mL）"
DRAW = "每名受试者均独立采血，按各自的样本编号测定血浆浓度。"
TIMES = ["0.25", "0.5", "1", "2", "4", "8"]
VALUES = ["3.17", "8.46", "12.83", "9.24", "5.31"]


def matrix(*, wide=False, predose=False, extra=False):
    data = [["时间（h）", "P01", "P02"]]
    if predose:
        data.append(["给药前", "BLQ", "BLQ"])
    data.extend([t, v, v] for t, v in zip(TIMES, VALUES))
    data.append(["8", "2.13", "2.48"])
    if extra:
        for i, row in enumerate(data):
            row.insert(2, f"{i}.37" if i else "R03")
    if wide:
        data[0][0] = "受试者编号/时间（h）"
        data = list(map(list, zip(*data)))
    return data


def table(data=None, title=TITLE, number=3):
    data = data or matrix()
    t = ParsedTable(title, 1, f"caption{number}", data[0], data[1:], number)
    t.cell_ids = {(r, c): f"tab{number}-{r}-{c}" for r, row in enumerate(data)
                  for c, text in enumerate(row) if text}
    return t


def audit(t, text=DRAW, note=""):
    units = [dict(unit_id="intro", text=text, kind="paragraph"),
             dict(unit_id=t.unit_id, text=t.caption, kind="table_caption")]
    if note:
        units.append(dict(unit_id="note", text=note, kind="footnote"))
    out = check_series_audit(build_units(units), [t])
    assert out.direction == "AI30"
    for f in out.findings:
        assert not validate_candidate(f)
        assert f["ruleId"] == "AI30-MEASURED-RUN"
        assert (f["severity"], f["category"], f["minTier"]) == ("Warning", "数据完整性", "standard")
        assert f["direction"] == "AI30" and f["modelConsult"] == "rule-only"
        refs = [f["source"], *f["related"]]
        assert len(refs) == len({ref["locationId"] for ref in refs})
        for ref in refs:
            r, c = ref["row"], ref["col"]
            assert ref["excerpt"] == (t.rows[r-1] if r else t.header)[c]
            assert ref["unitId"] == ref["locationId"] == t.cell_ids[r, c]
            assert ref["unitId"] in f["profileCellIds"]
            assert ref["locator"] == "table_cell" and ref["tableNo"] == t.source_table_no
    return out.findings


@pytest.mark.parametrize("wide", [True, False])
@pytest.mark.parametrize("predose", [True, False])
@pytest.mark.parametrize("extra", [True, False])
def test_every_reading_has_a_physical_anchor(wide, predose, extra):
    t = table(matrix(wide=wide, predose=predose, extra=extra))
    f, = audit(t, note="BLQ 表示低于定量下限。")
    assert all(s in f["reason"] for s in ("P01", "P02", "0.25", "4", "5 个", "8", "2.13", "2.48",
                                          "ng/mL", "请核对"))
    assert all(s not in str(f) for s in ("BLQ", "R03", "全程一致", "造假", "篡改"))
    proof = [f["source"], *f["related"]]
    expected = {(r, c) for r, c in t.cell_ids if not extra or (r if wide else c) != 2}
    assert sorted(t.cell_ids[pos] for pos in expected) == f["profileCellIds"]
    visible = {pos for pos in expected if not predose or (pos[1] if wide else pos[0]) != 1}
    assert visible == {(r["row"], r["col"]) for r in proof}


def test_independent_sampling_tubes_and_nominal_times():
    t = table(matrix(predose=True), title="表 8 药物血浆浓度（ng/mL）")
    t.header[0] = "名义时间（h）"
    f, = audit(t, "下表列出受试者的测定结果。各人使用独立采血管，沿用实验室的报告精度。")
    assert f["ruleId"] == "AI30-MEASURED-RUN"


@pytest.mark.parametrize("text", [
    "各受试者分别采血。", "每位受试者单独采血。", "受试者的血样采集相互独立。各人使用独立血样。",
    "受试者各自采集血样。", "该批受试者均独立采血，无共用样本。",
    "Blood samples were collected independently for each participant.",
])
def test_personal_draw_statements(text):
    assert len(audit(table(), text)) == 1


def test_appendix_reference_needs_matching_printed_label():
    t = table(title="附表 B.7 受试者实测血浆浓度（ng/mL）")
    t.printed_label = "B.7"
    assert not audit(t, "附表 B.8 所列受试者均单独采血。")
    assert len(audit(t, "附表 B.7 所列受试者均单独采血。")) == 1


def test_table_specific_scope_and_readability():
    t = table()
    for barrier in (dict(kind="heading", text="另一节"), dict(kind="table_caption", text="表 2 样本清单"),
                    dict(kind="paragraph", text="缺页", unread=True)):
        units = [dict(text=DRAW, kind="paragraph", unit_id="sampling"), dict(barrier, unit_id="barrier"),
                 dict(kind="table_caption", text=t.caption, unit_id=t.unit_id)]
        assert not check_series_audit(build_units(units), [t]).findings


def test_inline_units_and_interior_run():
    data = matrix(wide=True)
    data[0] = ["受试者编号", *(s + " h" for s in TIMES)]
    for row, x in zip(data, ("0 h", "1.23", "1.74")):
        row.insert(1, x)
    f, = audit(table(data))
    assert "5 个" in f["reason"] and "0.25" in f["reason"]


@pytest.mark.parametrize("value", ["BLQ", "—", "", "未测", "0.00", "-0.5", "N/A", "<0.11", "LLOQ", "1",
                                   "5.0", "6.00", "9.40", "0.000", "8.46*", "8.46¹", "1.23（插补）", "8.46 ng/mL"])
def test_unquantifiable_or_padded_readings_break_the_run(value):
    data = matrix()
    data[3][1:] = [value, value]
    assert not audit(table(data))


def test_ai15_covers_whole_profile_and_blq_alone_is_no_difference():
    t = table()
    t.rows[-1][2] = t.rows[-1][1]
    assert not audit(t)
    assert [f["ruleId"] for f in check_record_audit(build_units([]), [t]).findings] == ["AI15-R01-PROFILE-REUSE"]
    for same_or_missing in ["BLQ", "N/A", "0.00", "2.130", "2.1", "2", "未采样", "3.00", "8.30"]:
        t.rows[-1][2] = same_or_missing
        assert not audit(t)


@pytest.mark.parametrize("index", range(5))
def test_every_interruption_or_precision_change_is_material(index):
    t = table()
    t.rows[index][2] += "0"
    assert not audit(t)
    t.rows[index][2] = "3.38"
    assert not audit(t)


@pytest.mark.parametrize("note", [
    "本表采用模拟数据。", "各列为模型预测结果。", "两人共用样本。", "两列为同一人的数据。", "该表列示平均值。",
    "表中重复编号。", "同一套数据转存后重新编号。", "一份样品分装。", "两列使用不同单位。", "两列的采血时点不同。",
    "本表有插补值。", "缺失处用前值填充。", "小数点后补零。", "按统一规则四舍五入。", "浓度单位为 mg/L。",
    "原样重复进样。", "部分时点共用对照。", "采用同一份受试者样本。", "采用虚拟受试者。", "模板数据。",
    "部分时点为共同的血样。", "浓度使用不同的计量单位。", "同一份留样。", "第二列展示了数据的历史版本。",
    "小数点后填0。", "多次采用默认值。",
])
def test_confounding_context(note):
    assert not audit(table(), note=note)


@pytest.mark.parametrize("text", ["", "本表列出受试者实测值。", "受试者并未独立采血。", "计划独立采血。",
                                  "受试者独立完成问卷，统一采血。", "表 5 的受试者各自独立采血。",
                                  "在不同时间分别采血。", "受试者如需独立采血，请核对条码。", "另一试验的受试者独立采血。"])
def test_requires_explicit_local_independence(text):
    assert not audit(table(), text=text)


@pytest.mark.parametrize("id2", ["P01", "P-001", "p1", "P_1", "P.01", "组2", "Group2", "受试者P01",
                                "Subject-P001", "P02（mg/L）"])
def test_identity_or_unit_uncertainty(id2):
    t = table()
    t.header[2] = id2
    assert not audit(t)


@pytest.mark.parametrize("row", ["1.0", "0.9", "0.5 min", "序号", "给药前"])
def test_invalid_chronology(row):
    t = table()
    t.rows[3][0] = row
    assert not audit(t)


@pytest.mark.parametrize("coord", [(0, 0), (0, 1), (2, 0), (3, 2), (6, 1), (6, 0)])
def test_merge_missing_anchor_or_reused_anchor(coord):
    t = table()
    t.merged_cells.add(coord)
    assert not audit(t)
    t.merged_cells.clear()
    t.cell_ids.pop(coord)
    assert not audit(t)
    t.cell_ids[coord] = t.cell_ids[5, 2]
    assert not audit(t)


def test_five_diverse_values_only_and_no_crossover_between_tables():
    data = matrix()
    for i in range(1, 6):
        data[i][1:] = [VALUES[i % 2]] * 2
    assert not audit(table(data))
    data = matrix()
    a = table(data[:4], number=1)
    b = table([data[0], *data[4:]], number=2)
    assert not check_series_audit(build_units([dict(text=DRAW)]), [a, b]).findings


def test_same_values_at_shifted_times_are_not_a_run():
    data = matrix()
    for row, value in zip(data[1:], ["1.56", *VALUES]):
        row[2] = value
    assert not audit(table(data))


def test_pair_requires_same_assay_and_unique_identity_axes():
    data = matrix()
    data[0].append("单位")
    for row in data[1:]:
        row.append("mg/L")
    assert not audit(table(data))
    data = matrix(extra=True)
    data[0][2] = "P-01"
    assert not audit(table(data))


def test_separate_matching_blocks_report_longest_with_actual_difference():
    data = matrix()
    for t, v in zip((9, 10, 12, 16, 24, 36), ("4.27", "3.77", "3.19", "1.18", "0.64", "0.28")):
        data.append([str(t), v, v])
    f, = audit(table(data))
    assert all(s in f["reason"] for s in ("9 h", "36 h", "6 个", "2.13", "2.48"))
    assert len(f["profileCellIds"]) == 39


def test_repeating_same_section_across_many_subjects_reports_one_pair():
    data = matrix(wide=True)
    for i in range(3, 40):
        data.append([f"P{i:02}", *VALUES, f"{i}.12"])
    f, = audit(table(data))
    assert "P01" in f["reason"] and "P02" in f["reason"] and len(f["profileCellIds"]) == 21


def test_all_short_patterns_of_equal_different_and_blq():
    """穷举 9,720 张表。用字符子串判据交叉检验窗口算法。"""
    doc = build_units([dict(text=DRAW), dict(text=TITLE, unit_id="caption3", kind="table_caption")])
    for n in range(5, 9):
        for states in product("=?!", repeat=n):
            rows = [["时间（h）", "P01", "P02"]]
            for i, state in enumerate(states):
                value = VALUES[i % len(VALUES)]
                rows.append([str(i + 1), value, {"=": value, "?": "BLQ", "!": "4.19"}[state]])
            expected = "!" in states and "=====" in "".join(states)
            assert len(check_series_audit(doc, [table(rows)]).findings) == int(expected), states


def test_one_report_for_overlapping_windows_with_longer_run():
    data = matrix()
    data.insert(-1, ["5", "4.75", "4.75"])
    data.insert(-1, ["6", "3.11", "3.11"])
    t = table(data)
    f, = audit(t)
    assert "7 个" in f["reason"]
    assert set(t.cell_ids.values()) == set(f["profileCellIds"])


@pytest.mark.parametrize("wide", [False, True])
@pytest.mark.parametrize("merge,reference", [(False, ""), (True, ""), (False, "3"), (False, "4")])
def test_native_docx_cell_round_trip(tmp_path, wide, merge, reference):
    doc = Document()
    doc.add_paragraph(DRAW + (f"实测浓度见表 {reference}。" if reference else ""))
    doc.add_paragraph(TITLE, style="Caption")
    rows = matrix(wide=wide, predose=True, extra=True)
    cells = doc.add_table(rows=len(rows), cols=len(rows[0]))
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            cells.cell(r, c).text = value
    if merge:
        if wide:
            cells.cell(1, 3).merge(cells.cell(1, 4))
        else:
            cells.cell(3, 1).merge(cells.cell(4, 1))
    doc.add_paragraph("注  BLQ 表示低于定量下限。")
    path = tmp_path / "synthetic.docx"
    doc.save(path)
    store = Store(tmp_path / "data")
    index = DocxParseEngine(store).parse_document(path, "demo", "rev", "check")
    pipeline = ReviewPipeline(store, dict(projectId="demo", documentVersion="rev",
                                         sourceSha256=index.snapshotSha256, format="docx",
                                         snapshotPath=str(path), coverage={}))
    out = check_series_audit(pipeline.doc, pipeline.tables)
    assert pipeline.tables[0].printed_label == "3"
    if merge or reference == "4":
        assert not out.findings
        return
    f, = out.findings
    assert len(f["profileCellIds"]) == 24
    native = Document(path).tables[0]
    for ref in [f["source"], *f["related"]]:
        assert ref["excerpt"] == native.cell(ref["row"], ref["col"]).text
        located = pipeline.query.locate_source(ref)
        assert located.found and ref["excerpt"] in located.excerpt
