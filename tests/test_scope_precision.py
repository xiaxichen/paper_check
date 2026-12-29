"""人数与事件口径、相对位置引用。所有输入均在本机合成。"""
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import NumericChecker, StructureChecker, build_units, load_plain_text
from server.ai.ai04_numeric import extract_person_claims


def _people(*paragraphs):
    doc = build_units({"text": text} for text in paragraphs)
    return [f for f in NumericChecker().check(doc).findings if f["ruleId"] == "AI04-CROSS-VALUE"]


def _values(finding):
    return {int(ref["note"].split("=")[-1]) for ref in [finding["source"], *finding["related"]]}


def test_diary_denominator_is_distinct_from_affected_people_and_event_count():
    study = "32名接受给药的受试者均交回了7天的电子日记。安全性分析按出现过头痛的受试者人数计算发生比例，每人至多计入一次。"
    events = "观察期间共记录到7次头痛，涉及5名受试者。头痛发生比例为15.6%。"
    assert not _people(study, events)
    total, = _people(study, events, "本研究的受试者总数为 31 人。")
    assert _values(total) == {31, 32}
    affected, = _people(study, events, "共 6 例受试者出现过头痛。")
    assert _values(affected) == {5, 6}
    assert "头痛" in affected["reason"]


@pytest.mark.parametrize("first,second", [
    ("共报告 9 次耳鸣，累及 4 位受试者。", "出现耳鸣的受试者为 6 名。"),
    ("观察到 9 例次皮疹，共涉及 4 名受试者。", "6例受试者报告了皮疹。"),
    ("恶心共发生9次，涉及4人。", "6位受试者发生了恶心。"),
    ("记录到9起严重不良事件，涉及4例受试者。", "出现 SAE 的受试者共 6 人。"),
    ("有4名受试者出现了9次眩晕。", "发生过眩晕的受试者人数为 6 人。"),
    ("4名发生心悸的受试者接受检查。", "6名受试者报告心悸。"),
    ("同一批受试者中有4人发生了低血糖。", "6名受试者出现低血糖。"),
    ("4名受试者报告口干9次。", "共记录到7次口干，涉及6名受试者。"),
    ("观察期共记录耳鸣 9 次，累计涉及 4 人。", "6名受试者主诉耳鸣。"),
    ("发生心悸的4位受试者已恢复。", "6名受试者至少出现过一次心悸。"),
    ("报告过皮疹的受试者有4人。", "观察到皮疹，涉及6名受试者。"),
    ("出现2级不良事件的受试者共4例。", "6人发生了2级不良事件。"),
    ("共发生不良反应9次，累及4名受试者。", "不良反应涉及6名受试者。"),
    ("甲组头痛共发生9次，涉及4人。", "甲组6名受试者出现过头痛。"),
])
def test_same_event_different_affected_counts_retain_both_sources(first, second):
    issue, = _people("共 28 名受试者。", first, second)
    assert issue["severity"] == "Error" and _values(issue) == {4, 6}
    assert {r["unitId"] for r in [issue["source"], *issue["related"]]} == {"U001-0002", "U001-0003"}


@pytest.mark.parametrize("event", [
    "有 4 名受试者报告了耳鸣。",
    "发生过眩晕的受试者人数为 4 人。",
    "其中4名出现皮疹的受试者再次到访。",
    "不良事件共发生7次，涉及4位受试者。",
    "共观察到 7 次咽部不适，累及 4 例受试者。",
    "甲组出现7次皮疹，涉及4名受试者。乙组出现3次皮疹，涉及2名受试者。",
    "4名受试者发生不良事件，2名受试者发生严重不良事件。",
    "4名受试者出现低血糖，2名受试者出现恶心。",
    "32名受试者中有4名受试者出现头痛，另有2名受试者出现皮疹。",
    "受试者中共报告7例头痛，涉及4名受试者。",
    "受试者中5名出现头痛、4名出现皮疹。",
    "32名受试者（其中4名受试者发生过头痛）均已交回日记。",
    "4名受试者发生2级不良事件，2名受试者发生3级不良事件。",
    "32名受试者中有4例发生过头痛，28例未发生头痛。",
])
def test_population_and_different_events_or_arms_stay_separate(event):
    assert not _people("本研究有32名受试者。", event)


@pytest.mark.parametrize("measure", ["人次", "例次", "人 次", "例 次"])
def test_event_frequencies_never_become_people(measure):
    text = f"受试者共报告7{measure}头痛，涉及4名受试者。"
    assert [c.value for c in extract_person_claims(build_units([{"text": text}]))] == [4]


def test_multiple_numbers_in_one_paragraph_keep_independent_comparisons():
    first = "32名受试者中有4人出现皮疹。记录到7次耳鸣，涉及5名受试者。"
    second = "33名受试者中有3人出现皮疹。观察到8次耳鸣，涉及5例受试者。"
    assert sorted(sorted(_values(f)) for f in _people(first, second)) == [[3, 4], [32, 33]]


@pytest.mark.parametrize("measure", ["次", "人次", "例次", "例"])
def test_explicit_affected_number_overrides_event_total_after_a_population(measure):
    text = f"32名受试者报告了7{measure}头痛，涉及5名受试者。"
    assert not _people(text)
    assert sorted(sorted(_values(f)) for f in _people(
        text, "受试者总数为31人。", "6名受试者出现过头痛。")) == [[5, 6], [31, 32]]


def test_frequency_without_a_separate_affected_count_preserves_the_denominator():
    assert not _people("32名受试者交回日记。", "受试者共报告7例头痛。")


def test_repeated_event_counts_for_separate_arms_have_independent_evidence():
    rows = _people(
        "甲组记录到9次皮疹，涉及4名受试者。乙组记录到7次皮疹，涉及3名受试者。",
        "甲组有5例受试者出现皮疹。乙组有4名受试者出现皮疹。")
    assert {tuple(r["source"]["countScope"]): _values(r) for r in rows} == {
        ("甲组",): {4, 5}, ("乙组",): {3, 4}}


@pytest.mark.parametrize("first,second", [
    ("本研究涉及32名受试者。", "本研究共31位受试者。"),
    ("32名受试者中有3人出现头痛。", "共31名受试者。"),
    ("32名受试者填写了头痛日记。", "共31名受试者。安全性分析将记录头痛。"),
    ("患者日记覆盖32名受试者。", "患者日记覆盖31例受试者。"),
    ("本次入组32例受试者。", "本次入组31人。"),
])
def test_population_totals_still_compared(first, second):
    issue, = _people(first, second)
    assert _values(issue) == {31, 32}


def _structure(*blocks):
    doc = build_units({"text": block} if isinstance(block, str) else block for block in blocks)
    return StructureChecker().check(doc).findings


def _uncited(*blocks):
    return [f["source"]["unitId"] for f in _structure(*blocks) if f["ruleId"] == "AI03-CAPTION-UNCITED"]


TABLE = {"kind": "table_caption", "text": "表 1 采血时间与浓度"}
ROW = {"kind": "table_row", "text": "1 h  20.8"}
FIGURE = {"kind": "figure_caption", "text": "图 1 血药浓度曲线"}


@pytest.mark.parametrize("blocks", [
    ["下表按采血时间列出实测浓度。", TABLE],
    ["观察结果见下图。", FIGURE],
    ["如 下 图 所示，趋势平缓。", FIGURE],
    ["血药浓度详见下表。", TABLE, ROW],
    [TABLE, ROW, ROW, "由上表可知，浓度随时间降低。"],
    [FIGURE, "上图显示了浓度随时间的变化。"],
    [FIGURE, "结果如上图所示。"],
    [TABLE, "根据上表，各项数据完整。"],
])
def test_explicit_direction_identifies_an_adjacent_caption(blocks):
    assert not _uncited(*blocks)


@pytest.mark.parametrize("blocks", [
    ["下表摘录连续两天的记录。", TABLE],
    ["下图节选了原始输出。", FIGURE],
    ["共设两队列。表中给出各队列样本量。", TABLE],
    [TABLE, ROW, "表内列出了名义时点。"],
    ["图中标注采样时间。", FIGURE],
    [FIGURE, "该图中显示了个体预测值。"],
])
def test_nearby_reference_without_a_number_is_unambiguous(blocks):
    assert not _uncited(*blocks)


@pytest.mark.parametrize("lead",[
    "用药记录表中列出了服药时间。",
    "表中未给出单位。","根据外部资料表中给出的范围，计算平均值。","访视汇总表中显示了分组方案。",
    "研究者用量表中的题目计算总分。","未见下表所述读取规则。",
])
def test_ordinary_words_and_negative_mentions_do_not_introduce_the_next_table(lead):
    assert _uncited(lead,TABLE)


def test_undirected_reference_between_two_tables_does_not_resolve_either():
    another={**TABLE,"text":"表 19 预设计划"}
    assert len(_uncited(TABLE,ROW,"表中给出各项数据。",another))==2


def test_relative_reference_targets_only_one_caption_even_with_reused_number():
    other = {**FIGURE, "text": "图 2 血压变化"}
    appendix = {**FIGURE, "section": "附录 A"}
    assert _uncited("浓度曲线见下图。", FIGURE, other, TABLE, appendix) == [
        "U001-0003", "U001-0004", "U001-0005"]
    assert _uncited(other, FIGURE, "由上图可见浓度逐渐下降。") == ["U001-0001"]


@pytest.mark.parametrize("last_key,legacy_id,uncited", [
    ((0, 1), "loc-docx-cell-2-1-0", False),
    ((0, 2), "loc-docx-cell-1-2-0", True),
])
def test_parsed_table_identity_takes_priority_over_legacy_anchors(last_key, legacy_id, uncited):
    doc = build_units([TABLE, {**ROW, "unit_id": "loc-docx-cell-1-1-0"},
                       {**ROW, "unit_id": legacy_id}, {"text": "由上表可见浓度降低。"}])
    doc.units[1].table_key = (0, 1)
    doc.units[2].table_key = last_key
    warnings = [f for f in StructureChecker().check(doc).findings if f["ruleId"] == "AI03-CAPTION-UNCITED"]
    assert len(warnings) == int(uncited)


@pytest.mark.parametrize("blocks", [
    ["浓度变化见下图。", TABLE],
    ["由上图可知，浓度随时间降低。", FIGURE],
    [FIGURE, "浓度曲线详见下图。"],
    ["详见下表。", "采血人员已接受培训。", TABLE],
    ["详见下图。", ROW, FIGURE],
    ["详见下图。", {**FIGURE, "page": 2}],
    [{"text": "详见下图。", "section": "结果"}, {**FIGURE, "section": "讨论"}],
    [{"text": "详见下图。", "section_no": "2"}, {**FIGURE, "section_no": "3"}],
    [{"text": "详见下表。", "kind": "footnote"}, TABLE],
    [{"text": "详见下表。", "unread": True}, TABLE],
    [TABLE, ROW, {"kind": "heading", "text": "讨论"}, "详见上表。"],
    ["采血时间与浓度见表。", TABLE],
    ["在上述条件下表观清除率保持稳定。", TABLE],
    ["该段未引用下图。", FIGURE],
    ["以下表述均沿用原定义。", TABLE],
    ["结果见下图 3。", FIGURE],
    ["本段未见下图。", FIGURE],
    ["如图所示。", FIGURE],
    [TABLE, {**ROW, "unit_id": "loc-docx-cell-1-1-0"},
     {**ROW, "unit_id": "loc-docx-cell-2-1-0"}, "详见上表。"],
])
def test_ambiguous_or_remote_reference_keeps_warning(blocks):
    hit, = [f for f in _structure(*blocks) if f["ruleId"] == "AI03-CAPTION-UNCITED"]
    assert hit["severity"] == "Warning"
    assert hit["source"]["excerpt"] in {TABLE["text"], FIGURE["text"]}


def test_numbered_missing_reference_survives_in_a_paragraph_with_relative_reference():
    doc = load_plain_text("浓度见下表，另见图 6。\n\n表 3 实测浓度")
    issue, = StructureChecker().check(doc).findings
    assert issue["ruleId"] == "AI03-REF-MISSING" and "图 6" in issue["reason"]


def test_native_word_review_keeps_exact_event_paragraphs_and_unmentioned_figure(tmp_path):
    from docx import Document
    from server.orchestrator import Orchestrator
    from server.snapshot import SnapshotService
    from server.store import Store

    doc = Document()
    doc.add_heading("结果", 1)
    doc.add_paragraph("32名受试者交回日记。")
    doc.add_paragraph("观察期累计记录到7次头痛，涉及5名受试者。")
    doc.add_paragraph("有6位受试者出现过头痛。")
    for n, lead in enumerate(("下表按采血时间列出实测浓度。", "另一名受试者接受检测。"), 1):
        doc.add_paragraph(lead)
        doc.add_paragraph(f"表 {n} 实测浓度")
        table = doc.add_table(rows=2, cols=2)
        for r, texts in enumerate((("时间", "浓度"), ("1 h", f"{n} ng/mL"))):
            for c, text in enumerate(texts):
                table.cell(r, c).text = text
    doc.add_paragraph("由上表可知，浓度为2 ng/mL。")
    doc.add_paragraph("图 1 采血示意图")
    path = tmp_path / "scope.docx"
    doc.save(path)
    store = Store(tmp_path / "store")
    service = SnapshotService(store)
    project = service.create_project("scope")["projectId"]
    task, _ = service.create_review(project, "scope", str(path))
    report = Orchestrator(store).start_review(project, task["taskId"])
    assert report["status"] == "completed"
    counts, = [f for f in report["findings"] if f["ruleId"] == "AI04-CROSS-VALUE"]
    assert "头痛" in counts["reason"]
    assert {ref["locationId"] for ref in [counts["source"], *counts["related"]]} == {
        "loc-docx-para-3", "loc-docx-para-4"}
    warning, = [f for f in report["findings"] if f["ruleId"] == "AI03-CAPTION-UNCITED"]
    assert warning["source"]["locationId"] == "loc-docx-fig-1"
