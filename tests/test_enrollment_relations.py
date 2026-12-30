"""Synthetic evidence for model-selected associations, code and vocabulary decisions."""
import sys
from pathlib import Path

import pytest

sys.path[:0] = [str(Path(__file__).resolve().parents[1]/"papercheck"), str(Path(__file__).parent)]
from material_cases import word, workbook
from test_full_review import MAIN, REF, answer, model, prepare, start
from server.ai.units import TextUnit, DocumentText
from server.ai.language import prepare_language, visible_terms
from server.ai.semantic import verify_candidates

A = "摘要：本研究共纳入118例受试者，均完成安全性分析。"
B = "3.1 人口学特征：本研究共纳入108例受试者，均完成安全性分析。"
HEADER = ["指标", "分析集", "人数", "说明"]
ROW = ["纳入人数", "安全性分析集", "108", "合成汇总"]
SAS = ["data analysis;", "set source;", "if aval > 0 then flag = “Y”;", "else flag = “N”;", "run;"]
REPEAT = "文字对照：所有受试者均完成完成安全性分析。"


def _doc(texts):
    return DocumentText([TextUnit(f"u{i}", 1, i, i, "paragraph", line)
                        for i, line in enumerate(texts, 1)], 1)


@pytest.mark.parametrize("header,row", [
    (HEADER, ROW), (HEADER, [*ROW[:2], "999", ROW[-1]]),
    (HEADER[::-1], ROW[::-1]), (["未命名", "代码", "甲列", "附注"], [ROW[0], "SS", "118", ""]),
])
def test_every_position_is_reviewable_regardless_of_wording_or_value(tmp_path, model, header, row):
    service, task, _ = prepare(tmp_path, {MAIN: word("异形文稿", [A, B]),
                                         REF: workbook([header, row], "明细")})
    result = start(service, task)
    relation = next(req for req in model.requests if req["targets"][0]["kind"] == "relation")
    assert {r["id"] for r in relation["context"]} >= {"U2", "U3"}
    assert {r["id"] for r in relation["units"]} == {"M1R1", "M1R2"}
    assert result["status"] == "completed" and result["findings"] == []


@pytest.mark.parametrize("case", ["under-defined", "wrong-set", "planned", "different count meaning",
                                  "multiple rows", "multiple columns", "arm", "sample", "program", "footnote",
                                  "different unit", "scope", "future", "incomplete", "negated", "date", "version"])
def test_associations_are_explained_by_the_model(tmp_path, model, case):
    row, top = ROW.copy(), HEADER.copy()
    rows = [row]
    text, heading, sheet = A, "主稿", "明细"
    if case == "under-defined":
        text = A.split("，")[0] + "。"
    if case == "wrong-set":
        row[1] = "全分析集"
    if case == "planned":
        text = A.replace("共纳入", "计划纳入")
    if case == "future":
        text = A.replace("均完成", "均将完成")
    if case == "negated":
        text = A.replace("均完成", "均未完成")
    if case == "different count meaning":
        row[0] = "完成人数"
    if case == "multiple rows":
        rows.append([*ROW[:2], "118", ""])
    if case == "multiple columns":
        top.append("组别")
        row.append("A")
    if case == "different unit":
        row[2] = "118人次"
    if case == "arm":
        heading = "A组"
    if case == "sample":
        heading = "示例文本"
    if case == "program":
        text = "/* " + A + " */"
    if case == "footnote":
        text = "注：" + A
    if case == "scope":
        sheet = "第一阶段"
    if case == "date":
        row[3] = "截至2024年5月"
    if case == "version":
        row[3] = "版本 2"
    if case == "incomplete":
        text = A.replace("均完成", "其中部分完成")

    def needs_expert(body):
        result = answer(body)
        for item in result["receipts"]:
            if item["id"] == "R1_2":
                item.update(verdict="uncertain", reason="模型要求进一步确认适用人群。")
        return result

    model.respond = needs_expert
    service, task, _ = prepare(tmp_path, {MAIN: word(heading, [text]), REF: workbook([top, *rows], sheet)})
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    item = next(x for x in full["items"] if x["id"] == "R1_2")
    relation = next(req for req in model.requests if req["targets"][0]["kind"] == "relation")
    assert item["status"] == "manual" and item["attempts"] == 1 and "进一步确认" in item["reason"]
    assert any(text in u["text"] for u in relation["context"])
    assert full["groups"]["material"]["confirmed"] == len(rows)+1
    assert full["groups"]["relation"]["confirmed"] == len(rows)
    assert result["findings"] == [] and result["status"] == "partial"


def test_one_model_issue_can_name_the_two_prose_sites_and_the_exact_cell(tmp_path, model):
    def compare(body):
        result = answer(body)
        for item in result["receipts"]:
            if item["id"] == "R1_2":
                item.update(verdict="issue")
                result["findings"].append({
                    "targetId": "R1_2", "category": "口径核对", "severity": "Error", "minTier": "strict",
                    "source": {"id": "U2", "quote": A},
                    "related": [{"id": "U3", "quote": B}, {"id": "M1R2", "column": 3, "quote": "108"}],
                    "reason": "两段文字与工作表中的安全性分析集记录不一致。",
                })
                result["assessment"] = {"materials": [{"file": "M1", "role": "分析集汇总表",
                                                        "reason": "本表对应主稿中的安全性分析。"}]}
        return result
    model.respond = compare
    report = word("统计分析报告", [A, B, *SAS, REPEAT])
    service, task, _ = prepare(tmp_path, {MAIN: report, REF: workbook([HEADER, ROW], "明细")})
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    assert full["groups"]["relation"] == dict(total=2, read=2, sent=2, returned=2, confirmed=2)
    opinion, = result["findings"]
    assert opinion["source"]["excerpt"] == A and opinion["related"][0]["excerpt"] == B
    assert opinion["related"][1]["materialPosition"] == "明细!C2"
    assert opinion["severity"] == "Error" and opinion["minTier"] == "strict"
    assert result["coverage"]["materialRoles"][0]["role"] == "分析集汇总表"
    assert all(any(u["text"] == line for r in model.requests for u in r["units"]) for line in SAS)


def test_no_receipt_for_the_relation_keeps_it_pending(tmp_path, model):
    def omit(req):
        r = answer(req)
        r["receipts"] = [x for x in r["receipts"] if x["id"] != "R1_2"]
        return r
    model.respond = omit
    service, task, _ = prepare(tmp_path, {MAIN: word("报告", [A, B]), REF: workbook([HEADER, ROW], "明细")})
    result = start(service, task)
    coverage = result["coverage"]["fullReview"]
    assert result["status"] == "partial" and coverage["groups"]["relation"]["confirmed"] == 1
    assert any(x["id"] == "R1_2" and x["status"] == "pending" for x in coverage["items"])


@pytest.mark.parametrize("term,quote,reason", [
    ("完成完成", REPEAT, "「完成完成」短语可能重复。"),
    ("完成完成", REPEAT, "“完成”在这里相邻重复。"),
    ("完成完成", "完成完成", "这是一个疑似重复词。"),
    ("完成完成", REPEAT, "「完成完成」所在位置的两个人数不同。"),
    ("完成完成", REPEAT, "这里有一个重复术语。"),
    ("完成完成", REPEAT, "「观察」重复出现。"),
    ("完成", REPEAT, "「完成」重复出现。"),
    ("完成完成", "完成安全性分析", "「完成」重复出现。")])
def test_dictionary_context_never_rewrites_a_model_judgment(term, quote, reason):
    data = _doc([REPEAT])
    prepare_language(data, [term, "无关词条"])
    item = data.units[0]
    assert visible_terms(item, item.text) == [term]
    row = dict(category="疑似重复", severity="Warning", minTier="standard",
               source=dict(id="U10", quote=quote), reason=reason)
    result = verify_candidates([row], {"U10": (item, item.text)}, {})
    assert result["findings"][0]["reason"] == reason
    assert result["findings"][0]["source"]["excerpt"] == quote


def test_plain_english_and_code_have_the_same_technical_treatment():
    lines = ["Data collection was incomplete;", "the remaining patients were excluded.", "Set a date;",
             *SAS, "无关的的段落。。", "set source;", "run of patients;"]
    data = _doc(lines)
    prepare_language(data)
    assert [u.text for u in data.units] == lines
    assert not any(u.language_role for u in data.units)
