"""临床数字校验经由真实单稿入口运行，保留原表单元格与定义的双端证据。"""
import sys
from pathlib import Path

import pymupdf
import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import PBPKChecker, PPKChecker, build_units, load_plain_text
from server.locator import LocatorQuery, load_locator_index
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def submit(tmp_path, paragraphs, rows=(), fmt="docx"):
    path = tmp_path / ("clinical." + fmt)
    if fmt == "docx":
        doc = Document()
        for text in paragraphs:
            if text.startswith("#"):
                doc.add_heading(text[1:], level=1)
            else:
                doc.add_paragraph(text)
        if rows:
            table = doc.add_table(rows=len(rows), cols=len(rows[0]))
            for i, row in enumerate(rows):
                for j, cell in enumerate(row):
                    table.cell(i, j).text = cell
        doc.save(path)
    else:
        with pymupdf.open() as doc:
            page = doc.new_page()
            y = 90
            for text in paragraphs:
                page.insert_text((60, y), text.lstrip("#"), fontname="china-s", fontsize=10)
                y += 32
            for row in rows:
                for j, cell in enumerate(row):
                    x = 60 + 112 * j
                    page.draw_rect((x, y, x + 112, y + 28), width=.4)
                    page.insert_text((x + 3, y + 16), cell, fontname="china-s", fontsize=10)
                y += 28
            doc.save(path)
    store = Store(tmp_path / "data")
    service = SnapshotService(store)
    project = service.create_project(name="合成稿")["projectId"]
    task, _ = service.create_review(project, "synthetic-1", str(path))
    result = Orchestrator(store).start_review(project, task["taskId"])
    assert result["status"] in {"completed", "partial"}
    saved = ResultService(store).query(project, task["taskId"], result["resultId"], "relaxed")
    locator = LocatorQuery(load_locator_index(store, project, task["documentVersion"]))
    errors = [f for f in saved["findings"] if f["severity"] == "Error"]
    return errors, locator


@pytest.mark.parametrize("fmt", ["docx", "pdf"])
@pytest.mark.parametrize("direction,wrong,right,calculation", [
    ("预测值除以实测值", "0.75", "1.33", "160 / 120 ≈ 1.33"),
    ("实测值除以预测值", "1.33", "0.75", "120 / 160 = 0.75"),
])
def test_table_values_and_real_anchors(tmp_path, fmt, direction, wrong, right, calculation):
    errors, locator = submit(
        tmp_path, ["#PBPK 报告", f"比值定义为{direction}。", "详见表 1。", "表 1 模型结果"],
        [["场景", "实测值", "预测值", "比值"], ["S3", "120", "160", wrong],
         ["S4", "120", "160", right]], fmt,
    )
    finding, = errors
    assert calculation in finding["reason"]
    assert locator.locate_source(finding["source"]).excerpt == wrong
    assert any(direction in locator.locate_source(r).excerpt for r in finding["related"])


@pytest.mark.parametrize("direction,stated,expected", [
    ("实测值 / 预测值", "1.40", "50 / 70 ≈ 0.71"),
    ("实测值除以预测值", "0.71", ""),
    ("预测值除以实测值", "0.71", "70 / 50 = 1.40"),
    ("预测值除以实测值", "1.4", ""),
])
def test_prose_follows_definition(tmp_path, direction, stated, expected):
    errors, loc = submit(tmp_path, ["#PBPK 报告", f"比值定义为{direction}。",
                                   f"实测值为 50，预测值为 70，比值为 {stated}。"])
    if not expected:
        assert errors == []
        return
    row, = errors
    assert expected in row["reason"]
    assert any(direction in loc.locate_source(r).excerpt for r in row["related"])


def test_only_explicit_acceptance_criteria_apply():
    header = {"kind": "table_row", "text": "指标  预测值  实测值  比值  判定"}
    row = {"kind": "table_row", "text": "Cmax  180  100  1.80  通过"}
    intro = [{"text": "PBPK 比值定义为预测值除以实测值。"}]
    checker = PBPKChecker()
    assert not checker.check(build_units([*intro, header, row])).findings
    limit = {"text": "比值验收区间为 0.67–1.50。"}
    result = checker.check(build_units([*intro, limit, header, row]))
    assert [f["ruleId"] for f in result.findings] == ["AI11-B04-ACCEPTANCE-CONFLICT"]


@pytest.mark.parametrize("records,expected", [("75", 1), ("80", 0)])
def test_ppk_count_uses_person_column_only(tmp_path, records, expected):
    errors, loc = submit(tmp_path, ["#摘要", "PPK 最终分析集 80 人，另有 800 条浓度记录。",
                                    "#附录", "详见表 1。", "表 1 最终分析集"],
                         [["分析集", "浓度观测数", "受试者人数"], ["最终分析集", "800", records]])
    assert len(errors) == expected
    if errors:
        refs = [errors[0]["source"], *errors[0]["related"]]
        assert len(refs) == 2
        assert records in [loc.locate_source(ref).excerpt for ref in refs]


def test_repeated_exclusion_is_counted_once():
    original = "临床试验入组 90 人，排除 11 人，最终分析集 79 人。"
    repeated = f"摘要\n\n{original}\n\n正文\n\n{original}"
    assert not PPKChecker().check(load_plain_text(repeated)).findings
    errors = PPKChecker().check(load_plain_text(repeated.replace("79 人", "81 人"))).findings
    assert len(errors) == 1 and "排除合计 11 人" in errors[0]["reason"]


def test_ppk_pred_and_ipred_are_distinct():
    intro = [{"text": "PPK 诊断。PRED 为群体预测值，IPRED 为个体预测值。"},
             {"kind": "figure_caption", "text": "图 2 群体预测值 PRED 与观测值"}]
    checker = PPKChecker()
    issue, = checker.check(build_units([*intro, {"text": "唯一面板的横轴为 IPRED。"}])).findings
    assert issue["category"] == "图题冲突" and issue["related"]
    assert not checker.check(build_units([*intro, {"text": "横轴为 PRED。"}])).findings
    assert not checker.check(build_units([*intro, {"text": "左面板横轴为 IPRED。"}])).findings
