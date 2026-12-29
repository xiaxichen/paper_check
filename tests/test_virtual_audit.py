"""AI26 自建虚拟个体表，覆盖抽样语境、精度和完整的三对证据。"""
import sys
from pathlib import Path

from docx import Document
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, aggregate_review, build_units, validate_candidate
from server.ai.pipeline import ReviewPipeline
from server.ai.virtual_audit import check_virtual_audit
from server.docxparse import DocxParseEngine
from server.store import Store


CLAIM = "每批虚拟人群均重新独立随机抽取体重和肝体积。"
HEADER = ["批次", "批内序号", "体重（kg）", "肝体积（L）"]
VALUES = [["01", "62.41", "1.367"], ["02", "71.09", "1.509"], ["03", "55.12", "1.224"]]


def table(values=VALUES, header=HEADER, groups=("甲组", "乙组"), no=4, page=1):
    rows = [[group, *line] for group in groups for line in values]
    t = ParsedTable(f"表 {no} 虚拟人群的个体信息", page, f"cap-{no}", list(header), rows, no)
    t.cell_ids = {(r, c): f"{no}/{r}/{c}" for r in range(len(rows) + 1) for c in range(len(header))}
    return t


def audit(t, *paragraphs, note=""):
    units = [dict(text=s, unit_id=f"p{i}") for i, s in enumerate(paragraphs)]
    units.append(dict(text=t.caption, page=t.page, kind="table_caption", unit_id=t.unit_id))
    if note:
        units.append(dict(text=note, kind="footnote", page=t.page, unit_id="note"))
    doc = build_units(units)
    result = check_virtual_audit(doc, [t])
    assert result.direction == "AI26"
    for f in result.findings:
        assert not validate_candidate(f)
        assert f["direction"] == "AI26"
        assert f["ruleId"] == "AI26-INDEPENDENT-DRAWS"
        assert (f["severity"], f["category"], f["minTier"]) == ("Warning", "数据完整性", "standard")
        assert "请核对" in f["reason"] and "显示精度" in f["reason"]
        assert not any(s in f["reason"] for s in ("造假", "篡改", "复制", "伪造", "重复生成", "作弊"))
        assert f["source"]["locator"] != "table_cell"
        refs = [f["source"], *f["related"]]
        assert len(refs) <= 24
        for ref in refs:
            assert ref["locationId"] == ref["unitId"]
            if ref["locator"] == "table_cell":
                r, c = ref["row"], ref["col"]
                assert ref["locationId"] == t.cell_ids[r, c]
                assert ref["excerpt"] == (t.rows[r-1] if r else t.header)[c]
                assert (r, c) not in t.merged_cells
                assert ref["tableNo"] == t.source_table_no
                assert ref["locationId"] in f["profileCellIds"]
            else:
                u = next(u for u in doc.units if u.unit_id == ref["unitId"])
                assert u.text[ref["offset"]:].startswith(ref["excerpt"])
    return result.findings


def test_three_complete_pairs_and_local_provenance():
    t = table()
    f, = audit(t, "采用 PBPK 模型。" + CLAIM)
    assert f["source"]["excerpt"] == CLAIM
    assert set(f["profileCellIds"]) == set(t.cell_ids.values())
    assert {t.cell_ids[r, c] for r in range(1, 7) for c in (1, 2, 3)} <= {
        r["locationId"] for r in f["related"]}
    assert {r["excerpt"] for r in f["related"] if r.get("col") == 0} == {"甲组", "乙组"}
    for line in VALUES:
        assert all(s in f["reason"] for s in line)
    reviewed, = aggregate_review([dict(direction="AI26", findings=[f])])["findings"]
    assert "profileCellIds" not in reviewed
    assert reviewed["minTier"] == "standard" and reviewed["source"]["excerpt"] == CLAIM


@pytest.mark.parametrize("text", [
    "两个虚拟人群分别独立随机抽取体重和肝脏体积。",
    "虚拟受试者的连续生理参数按批次重新独立抽样。",
    "甲组和乙组虚拟个体的体重、肝容积各自独立重抽。",
    "两次虚拟试验均从连续分布独立随机生成体重、肝体积。",
    "每个情景下虚拟受试者的体重与肝体积均独立重新抽样，未采用共同随机数。",
    "两批虚拟人群相互独立。每批重新随机抽取身高、体重和肝体积。",
    "The body weight and liver volume were independently redrawn for each virtual cohort.",
])
def test_explicit_independent_sampling(text):
    assert audit(table(), text)


@pytest.mark.parametrize("text", [
    "两组虚拟人群中的体重和肝体积均按连续分布随机抽取。",
    "虚拟个体的肝体积和体重独立随机抽取。",
    "两次虚拟试验独立运行，体重和肝体积均随机抽取。",
    "两组虚拟个体的体重与肝体积相互独立，分别从连续分布抽取。",
    "两次虚拟试验均独立随机抽取误差，表中列出体重和肝体积。",
    "两组虚拟个体仅对体重和误差项重新独立抽样。",
    "两批虚拟受试者的体重和肝体积没有独立随机抽取。",
    "如果两组虚拟人群的体重和肝体积独立抽样，将进行验证。",
    "两组虚拟个体应独立重新随机抽取体重和肝体积。",
    "两批虚拟人群对身高和血流量重新独立抽样。",
    "丙组与丁组虚拟人群的体重、肝体积独立重抽。",
    "两组虚拟人群独立随机抽取体重，肝体积为固定值。",
    "每个虚拟队列单独模拟，残差独立，体重和肝体积重新抽样。",
    "Virtual trials were independently run. Weight and liver volume were sampled for each virtual cohort.",
])
def test_unrelated_or_insufficient_declaration(text):
    assert not audit(table(), text)


@pytest.mark.parametrize("text", [
    "两批配对使用同一套虚拟个体。",
    "两组使用共同随机数以减小方差。",
    "随机种子设置相同。",
    "按固定种子生成虚拟受试者。",
    "两批共用个体参数文件。",
    "采用交叉设计。",
    "此处为典型值。",
    "表中为模型验证示例。",
    "这里只展示四舍五入后的数字。",
    "所列各行为不同分位数。",
    "肝体积是由体重按比例推算。",
    "采用固定试验设计。",
    "Both runs used the same random seed.",
    "A common random number stream was used.",
])
def test_documented_explanation(text):
    assert not audit(table(), CLAIM, note="注：" + text)


def test_missing_context_and_splitting_scope():
    assert not audit(table())
    t = table()
    t.caption = "表 4 个体信息"
    assert not audit(t, "两批均重新独立抽取体重和肝体积。")
    f, = audit(t, "两批虚拟人群相互独立。", "每批从联合分布抽取体重和肝脏体积。")
    assert f["source"]["unitId"] == "p0" and f["related"][0]["unitId"] == "p1"
    assert len(f["related"]) == 23
    assert not audit(t, "两批虚拟人群独立运行。", "每批从联合分布抽取体重和肝脏体积。")


def test_table_caption_and_printed_reference_scope():
    t = table()
    assert not audit(t, "表 7 中" + CLAIM)
    t.printed_label = ""
    assert not audit(t, "表 4 中" + CLAIM)
    for label in ("4", "表 4"):
        t.printed_label = label
        assert audit(t, "表 4 中" + CLAIM)
    t.caption += "。" + CLAIM
    assert audit(t)[0]["source"]["locator"] == "table_caption"


def test_adjacent_tables_and_sections():
    a, b = table(no=1), table(no=2)
    doc = build_units([dict(text=CLAIM, section="第一部分"),
                       dict(text=a.caption, unit_id=a.unit_id, kind="table_caption", section="第一部分"),
                       dict(text=b.caption, unit_id=b.unit_id, kind="table_caption", section="第二部分")])
    f, = check_virtual_audit(doc, [a, b, a]).findings
    assert f["related"][0]["tableNo"] == 1
    doc.units[0].unread = True
    assert not check_virtual_audit(doc, [a, b]).findings


def test_same_order_and_exact_display_required():
    t = table()
    t.rows[-1], t.rows[-2] = t.rows[-2], t.rows[-1]
    assert audit(t, CLAIM)
    t.rows[-1][1], t.rows[-2][1] = t.rows[-2][1], t.rows[-1][1]
    assert not audit(t, CLAIM)
    t = table()
    t.rows[-1][1] = "1"  # 与同批 01 冲突。
    assert not audit(t, CLAIM)
    assert not audit(table(VALUES[:2]), CLAIM)
    assert not audit(table(groups=("同组", "同组")), CLAIM)
    assert not audit(table(groups=("一组", "二组", "三组")), CLAIM)


@pytest.mark.parametrize("replacement", [
    "1.2240", "1.2239", "~1.224", "1.224 mL", "1.224±0.2", "1.224–1.226", "1.224*", "缺失", "0", "",
])
def test_mismatch_or_uncertain_cell(replacement):
    t = table()
    t.rows[-1][3] = replacement
    assert not audit(t, CLAIM)


@pytest.mark.parametrize("weight", [
    ["60", "58", "64"], ["60.00", "58.00", "64.00"], ["68.15"] * 3, ["60.15", "60.150", "71.42"],
])
def test_constant_rounded_or_limited_information(weight):
    t = table([[s, w, v] for (s, _, v), w in zip(VALUES, weight)])
    assert not audit(t, CLAIM)


@pytest.mark.parametrize("cell", [(0, 0), (0, 1), (0, 2), (6, 3), (4, 0), (3, 1), (1, 2)])
def test_every_supporting_cell_must_have_a_unique_physical_anchor(cell):
    t = table()
    t.merged_cells.add(cell)
    assert not audit(t, CLAIM)
    t.merged_cells.clear()
    t.cell_ids[cell] = t.cell_ids[5, 2]
    assert not audit(t, CLAIM)
    del t.cell_ids[cell]
    assert not audit(t, CLAIM)


def test_incompatible_units_or_ambiguous_columns():
    t = table(header=[*HEADER, "体重单位"], values=[[*line, "kg"] for line in VALUES])
    t.rows[-1][4] = "g"
    assert not audit(t, CLAIM)
    for title in ["AUC", "年龄组", "分段", "肝体积均值", "肝体积（kg）", "体重（g）", "BW (kg)"]:
        assert not audit(table(header=[*HEADER[:3], title]), "每次虚拟试验的连续生理参数均重新独立抽样。")
    assert not audit(table(header=["批次", "受试者ID", *HEADER[2:]]), CLAIM)
    t = table()
    t.rows[-1].pop()
    assert not audit(t, CLAIM)


def test_many_individuals_with_extra_matching_fields_are_bounded():
    rows = [[str(i), f"{55+i/100:.2f}", f"{1.2+i/1000:.3f}", f"{100+i/10:.2f}", "忽略此列"]
            for i in range(1, 201)]
    t = table(values=rows, header=["情景名", "组内个体序号", "体重/kg", "肝体积 (L)", "肾血流量(mL/min)", "备注"])
    f, = audit(t, "两种情景的每组虚拟个体均独立重抽生理参数。")
    assert "200 对" in f["reason"]
    assert "忽略此列" not in str(f)
    assert set(f["profileCellIds"]) == {uid for (r, c), uid in t.cell_ids.items() if c < 5}
    f, = audit(t, CLAIM)
    assert set(f["profileCellIds"]) == {uid for (r, c), uid in t.cell_ids.items() if c < 4}


def test_different_matching_sets_are_not_joined():
    t = table(values=[*VALUES, ["04", "58.12", "1.210"]])
    t.rows[4][2] = "61.82"
    t.rows[5][3] = "1.312"
    assert not audit(t, CLAIM)
    t.rows[5][3] = VALUES[1][2]
    f, = audit(t, CLAIM)
    assert {t.cell_ids[1, 2], t.cell_ids[5, 2]}.isdisjoint(f["profileCellIds"])


def test_repeated_readings_allow_another_valid_choice_of_three_pairs():
    rows = [["1", "61.23", "1.310"], ["2", "61.23", "1.390"],
            ["3", "68.41", "1.310"], ["4", "70.86", "1.522"]]
    t = table(values=rows)
    f, = audit(t, CLAIM)
    assert "4 对" in f["reason"]
    assert {s["excerpt"] for s in f["related"] if s.get("col") == 1 and s["row"]} == {"2", "3", "4"}
    assert set(f["profileCellIds"]) == set(t.cell_ids.values())


def test_docx_all_anchors_are_real(tmp_path):
    doc = Document()
    doc.add_heading("虚拟人群设置", level=1)
    doc.add_paragraph(CLAIM)
    t = table()
    doc.add_paragraph(t.caption)
    tab = doc.add_table(rows=len(t.rows) + 1, cols=len(t.header))
    for r, row in enumerate([t.header, *t.rows]):
        for c, value in enumerate(row):
            tab.cell(r, c).text = value
    path = tmp_path / "synthetic.docx"
    doc.save(path)
    store = Store(tmp_path / "data")
    parsed = DocxParseEngine(store).parse_document(path, "demo", "rev", "check")
    pipeline = ReviewPipeline(store, dict(projectId="demo", documentVersion="rev",
                                         sourceSha256=parsed.snapshotSha256, format="docx",
                                         snapshotPath=str(path), coverage={}))
    result = check_virtual_audit(pipeline.doc, pipeline.tables)
    f, = result.findings
    assert all(pipeline.query.locate(uid).found for uid in f["profileCellIds"])
    finding, = aggregate_review([result], locator_query=pipeline.query)["findings"]
    assert finding["source"]["excerpt"] == CLAIM
    assert len(finding["related"]) == 23
    for ref in [finding["source"], *finding["related"]]:
        hit = pipeline.query.locate_source(ref)
        assert hit.found and ref["excerpt"] in hit.excerpt


@pytest.mark.parametrize("description", [
    "两个虚拟人群相互独立，体重和肝体积每批均重新随机抽取。",
    "每次独立抽取新个体，体重和肝体积来自连续分布。",
    "每次独立生成虚拟人群，并从连续分布重新抽取个体体重和肝脏体积。",
    "两个模拟批次分别独立抽取个体。体重和肝体积均由联合分布随机生成。",
    "两个剂量情景均为虚拟个体重新独立抽样体重和肝体积，未共享同一组虚拟个体。",
])
def test_population_draw_and_variables_can_be_in_two_clauses(description):
    assert audit(table(), description)


@pytest.mark.parametrize("explanation", [
    "两组虚拟人群分别独立抽取体重、肝体积以外的所有连续变量。",
    "两组虚拟人群各自的体重与肝体积间相互独立抽样。",
    "两组虚拟试验是独立运行，体重和肝体积均由连续分布随机生成。",
    "每批虚拟人群体重和肝体积均未实现独立抽取。",
    "每批的残差独立抽样，体重和肝脏体积从连续分布随机生成。",
    "每组独立抽取误差项。肝体积和体重随机生成。",
    CLAIM + "采用一致的随机数流。",
    CLAIM + "此处仅示中间步骤。",
    CLAIM + "两组的序号按个体匹配一一对应。",
    CLAIM + "体重列甲组为千克，乙组为克。",
])
def test_other_sources_of_independence_or_matching(explanation):
    assert not audit(table(), explanation)


def adjacent_sections(t, method, file, intro, statement, description):
    return build_units([
        dict(kind="heading", section=method, text=method),
        dict(section=method, text=intro),
        dict(section=method, text=statement, unit_id="sampling"),
        dict(page=2, kind="heading", section=file, text=file),
        dict(page=2, section=file, text=description),
        dict(page=2, section=file, kind="table_caption", text=t.caption, unit_id=t.unit_id),
    ])


def test_adjacent_method_requires_study_and_population_links():
    t = table(header=["模拟批次", "批内序号", "体重 (kg)", "肝脏容积 (L)"], groups=("方案一", "方案二"), page=2)
    method = "研究甲 试验设计"
    file = "研究甲 人群文件"
    intro = "两次模拟分别评估不同给药方式，每次纳入虚拟志愿者。"
    statement = "各批独立抽取新的虚拟个体，肝容积与体重依连续分布随机生成。"
    description = "下面节选各批的个体样本。"
    doc = adjacent_sections(t, method, file, intro, statement, description)
    f, = check_virtual_audit(doc, [t]).findings
    assert f["source"]["unitId"] == "sampling"
    assert f["source"]["page"] == 1 and f["related"][-1]["page"] == 2
    for title, first, latter in [
        ("研究乙 人群文件", intro, description),
        ("研究甲 其他研究", intro, description),
        (file, intro, "下表为另一项研究的各批个体。"),
        (file, intro, "文件按导出时间排序。"),
        (file, intro + "为便于比较采用相同的随机种子。", description),
        (file, intro, description + "两组采用交叉设计。"),
    ]:
        doc = adjacent_sections(t, method, title, first, statement, latter)
        assert not check_virtual_audit(doc, [t]).findings
    other = table(no=9, page=5)
    doc = adjacent_sections(t, method, file, intro, statement, description)
    assert not check_virtual_audit(doc, [t, other]).findings
    named = adjacent_sections(t, method, file, "方案一和方案二各纳入多名虚拟个体。", statement, description)
    assert len(check_virtual_audit(named, [t, other]).findings) == 1


@pytest.mark.parametrize("population", ["虚拟受试者", "虚拟成人", "虚拟健康儿童", "虚拟老年人"])
def test_adjacent_method_docx_and_second_sentence(tmp_path, population):
    doc = Document()
    doc.add_heading("模拟设置", level=1)
    intro = f"针对两种剂量分别开展模拟，每批纳入若干{population}。"
    claim = "各批均独立抽取一批新个体，体重和肝脏容积由联合分布随机生成。"
    doc.add_paragraph(intro + claim)
    doc.add_heading("人群清单", level=1)
    doc.add_paragraph("各批均展示部分样本。")
    t = table(header=["模拟批次", "批内序号", "体重（kg）", "肝脏容积（L）"], groups=("低剂量", "高剂量"))
    doc.add_paragraph("表 5 虚拟受试者的参数")
    tab = doc.add_table(rows=len(t.rows) + 1, cols=4)
    for r, row in enumerate([t.header, *t.rows]):
        for c, value in enumerate(row):
            tab.cell(r, c).text = value
    path = tmp_path / "adjacent.docx"
    doc.save(path)
    store = Store(tmp_path / "data")
    parsed = DocxParseEngine(store).parse_document(path, "demo", "rev", "check")
    pipeline = ReviewPipeline(store, dict(projectId="demo", documentVersion="rev",
                                          sourceSha256=parsed.snapshotSha256, format="docx",
                                          snapshotPath=str(path), coverage={}))
    finding, = check_virtual_audit(pipeline.doc, pipeline.tables).findings
    assert finding["source"]["excerpt"] == claim
    assert len(finding["profileCellIds"]) == 28
    assert all(pipeline.query.locate_source(s).found for s in [finding["source"], *finding["related"]])


def test_following_table_introduction_is_local_to_the_second_table():
    a, b = table(no=7), table(no=8)
    doc = build_units([
        dict(text=a.caption, kind="table_caption", unit_id=a.unit_id),
        dict(text=CLAIM),
        dict(text=b.caption, kind="table_caption", unit_id=b.unit_id),
    ])
    f, = check_virtual_audit(doc, [a, b]).findings
    assert f["related"][0]["tableNo"] == 8


@pytest.mark.parametrize("note", [
    "两组使用的种子均设为371。",
    "两组的随机数种子分别为371和371。",
    "甲组采用种子371，乙组采用种子371。",
])
def test_numeric_seed_repetition(note):
    assert not audit(table(), CLAIM, note=note)
    assert audit(table(), CLAIM, note="两组的随机数种子分别为371和3710。")


def test_common_seeds_in_a_separate_column_and_single_batch_scope():
    assert not audit(table(), "第二批虚拟人群独立抽取体重及肝体积。")
    t = table(values=[[*row, "46"] for row in VALUES], header=[*HEADER, "随机种子"])
    assert not audit(t, CLAIM)
    for row in t.rows[3:]:
        row[4] = "74"
    f, = audit(t, CLAIM)
    assert all(not loc.endswith("/4") for loc in f["profileCellIds"])
