"""AI29 多中心复算测试。所有矩阵、文字和原生文件均在测试中生成。"""

from pathlib import Path
import sys

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import ParsedTable, aggregate_review, build_units, validate_candidate
from server.ai.center_audit import check_center_audit
from server.ai.pipeline import ReviewPipeline
from server.docxparse import DocxParseEngine
from server.pdfparse import PDFParseEngine
from server.store import Store


TITLE = "表 1 各中心应答情况（人）"
HEAD = ["中心", "甲药应答", "甲药可评价", "安慰剂应答", "安慰剂可评价"]
DATA = [["A", "7", "10", "3", "10"], ["B", "9", "12", "4", "12"], ["C", "8", "8", "5", "8"]]
ONE = "甲药组有25人应答（83.3%）"
TWO = "安慰剂组有12人应答（40.0%）"
BODY = f"合并三个中心，{ONE}，{TWO}。"
RIGHT = BODY.replace(ONE, "甲药组有24人应答（80.0%）")
BOTH = BODY.replace(TWO, "安慰剂组有13人应答（43.3%）")


def table(rows=DATA, headers=HEAD, title=TITLE, key=1):
    t = ParsedTable(title, 1, f"title{key}", list(headers), [list(row) for row in rows], key)
    t.cell_ids = {(r, c): f"tbl-{key}-{r}-{c}" for r, row in enumerate([t.header, *t.rows])
                  for c, value in enumerate(row) if value}
    return t


def cap(t):
    return dict(unit_id=t.unit_id, page=t.page, kind="table_caption", text=t.caption)


def review(t=None, text=BODY, intro="", note="", first=False):
    t = t or table()
    para = dict(text=text, unit_id="statement")
    parts = [dict(text=intro)] if intro else []
    parts.extend([para, cap(t)] if first else [cap(t), para])
    if note:
        parts.append(dict(kind="footnote", text=note))
    result = check_center_audit(build_units(parts), [t, t])
    assert result.direction == "AI29"
    for f in result.findings:
        assert not validate_candidate(f)
        assert (f["ruleId"], f["category"]) == ("AI29-CENTER-RESPONSE", "前后矛盾")
        assert (f["severity"], f["minTier"], f["modelConsult"]) == ("Error", "relaxed", "rule-only")
        main = f["source"]
        assert main["unitId"] == main["locationId"] == "statement"
        assert text[main["offset"]:].startswith(main["excerpt"]) and "应答" in main["excerpt"]
        assert main["locator"] == "paragraph" and "× 100%" in f["reason"]
        assert len(f["related"]) == len({s["locationId"] for s in f["related"]})
        for ref in f["related"]:
            r, c = ref["row"], ref["col"]
            assert ref["unitId"] == ref["locationId"] == t.cell_ids[r, c]
            assert ref["locator"] == "table_cell" and ref["tableNo"] == t.source_table_no
            assert ref["excerpt"] == [t.header, *t.rows][r][c]
    return result.findings


@pytest.mark.parametrize("first", [True, False])
def test_exact_columns_duplicate_numbers_and_crude_rate(first):
    f, = review(first=first)
    assert f["source"]["excerpt"] == ONE
    assert all(s in f["reason"] for s in ("甲药组", "7 + 9 + 8 = 24", "10 + 12 + 8 = 30",
                                          "24 ÷ 30 × 100% = 80.0%", "25 人", "83.3%"))
    assert "安慰剂" not in str(f)
    assert {(s["row"], s["col"]) for s in f["related"]} == {(r, c) for r in range(4) for c in range(3)}
    assert not review(text=RIGHT, first=first)


def test_preserve_two_arm_quotes_and_offsets_through_aggregation():
    issues = review(text=BOTH)
    assert [f["source"]["excerpt"] for f in issues] == [ONE, "安慰剂组有13人应答（43.3%）"]
    assert len({f["localId"] for f in issues}) == len({f["source"]["offset"] for f in issues}) == 2
    assert {s["col"] for s in issues[1]["related"]} == {0, 3, 4}
    assert "12 ÷ 30 × 100% = 40.0%" in issues[1]["reason"]
    public = aggregate_review([dict(direction="AI29", findings=issues)])
    assert {f["source"]["excerpt"] for f in public["findings"]} == {f["source"]["excerpt"] for f in issues}


@pytest.mark.parametrize("prefix", [
    "合并三个中心", "汇总3个中心", "合并多个研究中心", "三家中心合并后", "各中心合计", "所有中心汇总",
    "合并全部试验中心", "表 1 显示，合并三个中心", "合并上述各中心", "合并各中心后",
])
def test_clear_pooling(prefix):
    assert review(text=f"{prefix}，{ONE}。")


@pytest.mark.parametrize("statement", [
    "甲药组有25人应答", "甲药组应答人数为25人", "甲药组应答25例（83.3%）", "甲药组粗应答率为83.3%",
    "甲药组25名受试者达到应答（应答率为83.3%）", "甲药组共有25人应答，粗应答率为83.3%",
    "甲药组有25/30人应答（83.3%）", "甲药组应答率为83.3%（25/30）",
    "甲药组有30名可评价受试者，其中25人应答（83.3%）", "甲药组可评价人数为30人，其中25人应答",
    "甲 药 组 有 ２５ 人 应答 （８３．３％）", "甲药组有24人应答（83.3%）", "甲药组有25人应答（80.0%）",
])
def test_contiguous_original_quotes(statement):
    f, = review(text=f"按方案判断。合并三个中心，{statement}。下一步将考察基线差异。")
    assert f["source"]["excerpt"] == statement


def test_only_explicit_evaluable_denominator_can_be_challenged():
    f, = review(text="合并三个中心，甲药组有31名可评价受试者，其中24人应答（77.4%）。")
    assert "可评价人数为 31 人" in f["reason"]
    assert not review(text="合并三个中心，甲药组24/31人应答（77.4%）。")
    assert not review(text="合并三个中心，甲药组应答率为77.4%（24/31）。")


@pytest.mark.parametrize("heading", [
    ["研究中心", "甲药组应答人数（人）", "甲药组可评价人数（人）"],
    ["中心编号", "甲药应答例数（例）", "甲药可评价例数（例）"],
    ["临床中心", "甲药组应答者数（n）", "甲药组可评价者数（n）"],
    ["中心名称", "甲药组应答人数/人", "甲药组可评价人数/人"],
    ["中心ID", "甲药应答受试者人数", "甲药可评价受试者人数"],
])
def test_reordered_columns_and_units(heading):
    order = [2, 0, 3, 4, 1]
    headers = [*heading, *HEAD[3:]]
    t = table([[row[i] for i in order] for row in DATA], [headers[i] for i in order])
    f, = review(t)
    assert {s["col"] for s in f["related"]} == {0, 1, 4}
    assert "24 ÷ 30" in f["reason"]


@pytest.mark.parametrize("method", [
    "中心之间无重叠。", "各中心互不重叠。", "各中心受试者独立，不加权。", "未使用中心权重。", "未按中心加权。",
    "未做分层、加权或校正。", "按每组可评价人数计算。", "两组都以各自的可评价人数为分母。",
    "至少改善三成定义为应答。", "以评分下降至少30%为应答阈值。", "表2采用加权应答率。",
])
def test_independent_counts_and_negation(method):
    assert review(intro=method)
    assert review(note=method)


@pytest.mark.parametrize("qualifier", [
    "按中心加权", "经基线校正", "对疗效作协变量调整", "分层应答率", "按中心权重计算", "使用模型估计",
    "中心平均应答率", "采用CMH", "标准化应答率", "人次统计", "受试者重叠", "含重复受试者", "跨中心登记",
    "转中心人员另计", "去重后计算", "共享病例", "各中心交叉纳入", "按随机入组人群", "符合方案集", "安全集",
    "全分析集", "ITT分析", "FAS分析", "按意向治疗", "以所有参加者为分母", "按入组人数计算", "另用分母",
    "插补后数据", "失访计入分母", "剔除中途退出者", "敏感性分析", "历史对照", "预期结果", "计划应答人数",
    "样例", "教学用", "模拟数据", "预计结果", "假设", "仅合并部分中心", "节选", "期中分析", "持续应答",
])
def test_noncomparable_context(qualifier):
    assert not review(intro=qualifier)
    assert not review(note=qualifier)
    assert not review(text=qualifier + "，" + BODY)
    assert not review(table(title=TITLE+qualifier))


@pytest.mark.parametrize("claim", [
    ONE, "各中心分别报告，" + ONE, "合并两个中心，" + ONE, "合并4个中心，" + ONE,
    "合并三个中心，乙药组有25人应答（83.3%）。", "合并三个中心，低剂量甲药组有25人应答（83.3%）。",
    "合并三个中心，甲药组有25人未应答（83.3%）。", "合并三个中心，甲药组有25人应答者失访。",
    "合并三个中心，甲药组至少有25人应答。", "合并三个中心，甲药组约有25人应答。",
    "合并三个中心，A中心，" + ONE, "合并三个中心，本中心，" + ONE,
    "合并三个中心，甲药组有25人应答（83.3%），甲药组有26人应答（86.7%）。",
    "表2汇总三个中心，" + ONE, "见表1和表2，合并三个中心，" + ONE, "合并三个中心。另一项研究中，" + ONE,
    "甲药组有25人应答。合并三个中心，" + TWO,
])
def test_other_groups_subsets_uncertainty_and_unlinked_text(claim):
    assert not review(text=claim)


@pytest.mark.parametrize("title,when,match", [
    ("第8周", "第八周", True), ("第八周", "第12周", False), ("第七天", "第7日", True),
    ("第1次访视", "访视2", False), ("基线", "第4周", False), ("第12周", "", False),
    ("", "第4周", False), ("队列A", "队列B", False), ("成人", "儿童", False),
    ("首次访视", "末次访视", False), ("第2周期", "第3周期", False),
    ("治疗首月", "治疗末月", False), ("首周", "末周", False),
])
def test_time_and_population(title, when, match):
    assert bool(review(table(title="表1 " + title + "各中心应答情况"), when + BODY)) is match


@pytest.mark.parametrize("text", ["甲药组应答率为12%", "甲药组应答率为13%", "甲药组应答率为12.5%"])
def test_half_last_digit_ties(text):
    t = table([["北", "1", "3"], ["南", "0", "5"]], HEAD[:3])
    assert not review(t, "合并两个中心，" + text)
    assert review(t, "合并两个中心，甲药组应答率为12.4%")


def test_totals_are_checked_but_never_added_twice():
    t = table([*DATA, ["合计", "24", "30", "12", "30"]])
    f, = review(t)
    assert len(f["related"]) == 12 and "24 ÷ 30" in f["reason"]
    assert not review(t, RIGHT)
    t.rows[-1][1] = "23"
    assert not review(t)
    t.rows[-1][0] = "小计"
    assert not review(t)
    assert not review(table([["总计", "24", "30", "12", "30"], *DATA]))


@pytest.mark.parametrize("a,b", [
    ("北院", "北院"), ("中心1", "01"), ("第一中心", "1号中心"), ("中心A", "A中心"), ("A-1", "a01"),
    ("A", ""), ("A", "NA"), ("A", "其他"), ("A", "小计"), ("A", "未知"),
])
def test_center_identity(a, b):
    t = table()
    t.rows[0][0], t.rows[1][0] = a, b
    assert not review(t)


@pytest.mark.parametrize("label,col", [
    ("地区", 0), ("队列", 0), ("甲药应答率", 1), ("甲药未应答", 1), ("丙药应答", 1), ("应答人数", 1),
    ("甲药组可评价", 1), ("甲药组入组人数", 2), ("可评价", 2), ("甲药总人数", 2), ("甲药完成", 2),
])
def test_headers_have_to_establish_both_group_and_role(label, col):
    t = table()
    t.header[col] = label
    assert not review(t)


@pytest.mark.parametrize("v", ["", "NA", "缺失", "-1", "2.5", "0%", "51", "7人次", "约8", "3/5", "8*"])
def test_ambiguous_non_integer_or_impossible_counts(v):
    t = table()
    t.rows[0][1] = v
    assert not review(t)


def test_reliable_cells_and_per_arm_independence():
    for r in range(4):
        for c in range(3):
            t = table()
            del t.cell_ids[r, c]
            assert not review(t)
            t = table()
            t.cell_ids[r, c] = t.cell_ids[3, 4]
            assert not review(t)
            t = table()
            t.merged_cells.add((r, c))
            assert not review(t)
    t = table()
    t.rows[0].pop()
    assert not review(t)
    t = table()
    t.rows[0][3] = "NA"
    f, = review(t, BOTH)
    assert f["source"]["excerpt"] == ONE


def test_adjacent_tables_and_section_barriers():
    t, b = table(), table(title="表2 分中心应答情况", key=2)
    paragraph = dict(text=BODY)
    for between in [dict(kind="heading", text="另一个研究"), dict(text="中断", unread=True),
                    dict(kind="table_caption", text="表2 不相关表格")]:
        assert not check_center_audit(build_units([cap(t), between, paragraph]), [t]).findings
    assert not check_center_audit(build_units([cap(t), paragraph, cap(b)]), [t, b]).findings
    tied = build_units([cap(t), dict(text="表2显示，" + BODY), cap(b)])
    f, = check_center_audit(tied, [t, b]).findings
    assert {s["tableNo"] for s in f["related"]} == {2}
    assert not check_center_audit(build_units([cap(t), dict(text=BODY, page=2)]), [t]).findings
    t.printed_label = ""
    assert not check_center_audit(build_units([cap(t), dict(text="表1显示，" + BODY)]), [t]).findings


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
@pytest.mark.parametrize("body,expected", [(BODY, 1), (BOTH, 2), (RIGHT, 0)])
def test_native_files_through_review_and_original_locator(tmp_path, fmt, body, expected):
    t = table()
    matrix = [t.header, *t.rows]
    path = tmp_path / f"centers.{fmt}"
    method = "以评分减少至少三成为应答。每位患者归属一家中心。"
    note = "注　各中心按人统计，未使用中心权重。"
    claim = body + "后续将描述基线差异。"
    if fmt == "docx":
        doc = Document()
        doc.add_heading("疗效观察", level=1)
        doc.add_paragraph(method)
        doc.add_paragraph(t.caption)
        grid = doc.add_table(rows=len(matrix), cols=len(t.header))
        for r, row in enumerate(matrix):
            for c, value in enumerate(row):
                grid.cell(r, c).text = value
        doc.add_paragraph(note)
        doc.add_paragraph(claim)
        doc.save(path)
    else:
        with pymupdf.open() as doc:
            page = doc.new_page(width=800)
            for y, text in ((40, method), (68, t.caption), (230, note), (260, claim)):
                page.insert_text((30, y), text, fontname="china-s", fontsize=10)
            for r, row in enumerate(matrix):
                for c, value in enumerate(row):
                    x, y = 30 + 145*c, 85 + 28*r
                    page.draw_rect((x, y, x + 145, y + 28), width=.4)
                    page.insert_text((x+2, y+17), value, fontname="china-s", fontsize=10)
            doc.save(path)
    store = Store(tmp_path / "store")
    engine = DocxParseEngine if fmt == "docx" else PDFParseEngine
    index = engine(store).parse_document(path, "test", "rev", "centers")
    task = dict(projectId="test", documentVersion="rev", sourceSha256=index.snapshotSha256,
                format=fmt, snapshotPath=str(path), coverage={})
    pipeline = ReviewPipeline(store, task)
    receipt = pipeline.run("AI04", {})
    audit, = [r for r in receipt["additionalChecks"] if r["direction"] == "AI29"]
    assert not audit.get("failed") and audit["counts"]["error"] == expected
    public = pipeline.aggregate([receipt], {})
    visible = [f for f in public["findings"] if f["ruleId"] == "AI29-CENTER-RESPONSE"]
    assert len(visible) == expected
    for f in visible:
        assert f["source"]["excerpt"] in claim and len(f["related"]) == 12
        assert not f.get("unverifiedEvidence") and f["severity"] == "Error" and f["minTier"] == "relaxed"
        for src in [f["source"], *f["related"]]:
            ref = pipeline.query.locate_source(src)
            assert ref.found and src["excerpt"] in ref.excerpt
