"""P03、P05 用合成材料区分直接矛盾、需核实与有合理解释的情形。"""
from pathlib import Path
import sys

from docx import Document
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import build_units
from server.ai.ai10_ppk import _check_p03_covariate_model, _check_p05_bootstrap_success
from server.locator import LocatorQuery, load_locator_index
from server.orchestrator import Orchestrator
from server.snapshot import SnapshotService
from server.store import Store


EQUATION = "CL (L/h) = 6.1 × (体重/60)^0.66 × (1 − 0.008 × (年龄 − 43))"


def check(statement, formula=EQUATION, heading="最终模型方程为："):
    manuscript = build_units([
        {"text": statement, "section": "摘要"},
        {"text": heading, "kind": "heading", "page": 2},
        {"text": formula, "page": 2, "unit_id": "actual-eq"},
    ])
    return _check_p03_covariate_model(manuscript, [0])


@pytest.mark.parametrize("statement", [
    "PPK 最终模型只保留体重协变量。",
    "最终模型的协变量只有体重。",
    "最终模型仅保留体重对 CL 的协变量效应，另评价了年龄。",
    "最终模型只纳入 WT 对 CL 的影响。",
])
def test_explicit_exclusivity_and_definite_equation(statement):
    issue, = check(statement)
    assert (issue["severity"], issue["minTier"]) == ("Error", "relaxed")
    assert "年龄" in issue["reason"] and "体重" in issue["reason"]
    assert issue["related"][0]["unitId"] == "actual-eq"
    assert issue["related"][0]["excerpt"] == EQUATION


@pytest.mark.parametrize("statement", [
    "PPK 模型保留体重对 CL 的协变量效应。",
    "PPK 模型保留体重对 CL 的协变量效应，另评价了性别。",
    "最终模型只保留了体重与年龄对 CL 的影响。",
    "最终模型不仅保留体重，也纳入了年龄。",
    "最终模型仅保留体重对 CL/F 的影响。",
    "备选模型仅保留体重。",
    "本研究仅评价体重，保留体重对 CL 的效应。",
])
def test_do_not_infer_exclusivity_or_mix_parameters(statement):
    assert check(statement) == []


def test_formula_in_a_nonfinal_model_is_not_evidence():
    claim = "最终模型仅保留体重对 CL 的协变量效应。"
    assert check(claim, heading="备选模型方程为：") == []
    assert check(claim, formula="另评价了年龄和性别对参数的影响。") == []
    assert check(claim, formula="CL/F = 6.1 × (体重/60) × (年龄/43)") == []


def test_s03_and_s05_retain_real_docx_locations(tmp_path):
    doc = Document()
    doc.add_heading("摘要", level=1)
    doc.add_paragraph(
        "群体药代动力学（PPK）模型中保留体重对 CL 的协变量效应；"
        "协变量筛选另评价了年龄、性别与肌酐清除率。"
        "自助法 800 次重采样成功 742 次，成功率 90%。"
    )
    doc.add_heading("模型方法", level=1)
    doc.add_paragraph("采用自助法重采样。成功率定义为成功次数除以总次数，按两位小数报告。")
    doc.add_heading("PPK 结果", level=1)
    doc.add_paragraph("最终模型方程为：")
    doc.add_paragraph(EQUATION)
    doc.add_paragraph("V/F (L) = 92.6")
    doc.add_paragraph("其中体重项与年龄项均保留于最终方程。")
    path = tmp_path / "synthetic.docx"
    doc.save(path)
    store = Store(tmp_path / "store")
    service = SnapshotService(store)
    project = service.create_project(name="test")["projectId"]
    initial, _ = service.create_review(project, "test-s03", str(path))
    task = Orchestrator(store).start_review(project, initial["taskId"])
    locator = LocatorQuery(load_locator_index(store, project, task["documentVersion"]))
    p03, = [f for f in task["findings"] if f["ruleId"].startswith("AI10-P03")]
    assert (p03["severity"], p03["minTier"]) == ("Warning", "standard")
    assert p03["source"]["note"] == "声明保留协变量：体重"
    assert "年龄" in p03["reason"] and "性别" not in p03["reason"]
    assert "仅保留" not in p03["reason"]
    assert locator.locate_source(p03["related"][0]).excerpt == EQUATION
    p05, = [f for f in task["findings"] if f["ruleId"].startswith("AI10-P05")]
    assert "92.75%" in p05["reason"]
    assert "成功次数除以总次数" in locator.locate_source(p05["related"][0]).excerpt


def test_rounded_success_rate_without_specified_precision():
    doc = build_units([{"text": "自助法 300 次重采样成功 299 次，成功率 100%。"}])
    assert not _check_p05_bootstrap_success(doc, [0])
