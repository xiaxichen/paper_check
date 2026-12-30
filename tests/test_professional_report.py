"""QA02 synthetic report: evidence-level regression rather than an assumed count."""
from pathlib import Path
import sys

from docx import Document
import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "papercheck"), str(ROOT / "scripts")]
from qa02_fixture import convert
from server.ai import CheckResult, aggregate_review
from server.ai.findings import make_finding
sys.path.insert(0, str(ROOT / "tests"))
import chat_review_fixture as fixed
from server.exporter import _format_source_location


def review(path,proposals):
    return fixed.exercise(path.parent,path,proposals,project="qa")[1]


def test_clinical_report_repeated_claims_keep_original_evidence(tmp_path):
    path=tmp_path/"combined.docx"
    convert(path)
    rows=[
        fixed.issue("比值核对",("125  100","0.80",6),"比值方向按本文预设：预测值除以实测值",
                    reason="约定方向为预测值除以实测值，125 / 100 = 1.25。",severity="Error"),
        fixed.issue("人数核对","最终分析集 118 人","剩余 108 人进入最终分析",("最终分析集  108 人","108 人",2),
                    reason="最终分析集人数出现 118 和 108 两种记录。",severity="Error"),
        fixed.issue("成功率","重采样成功 930 次，成功率 98%","成功次数除以总次数",
                    reason="重采样成功率应为 93%，原文写成 98%。",severity="Error"),
        fixed.issue("虚拟人群","肝重量与酶活性按年龄标化",references=[{"kind":"domestic","title":"合成儿科模型参考资料"}]),
        fixed.issue("图题核对","队列 A 与队列 B 血药浓度"),
        fixed.issue("方法核对","NOSE 法初估"),
        fixed.issue("协变量核对","保留体重对 CL 的协变量效应","体重项与年龄项均保留于最终方程"),
    ]
    task=review(path,rows)
    assert task["coverage"]["modelReview"]["calls"]>=2
    rows=task["findings"]
    assert all(f["directions"]==["semantic"] for f in rows)
    assert len(rows)==7 and sum(r["severity"]=="Error" for r in rows)==3
    ratio,=[r for r in rows if r["category"]=="比值核对"]
    assert "125 / 100 = 1.25" in ratio["reason"]
    sources=[ratio["source"],*ratio["related"]]
    assert any(s.get("tableLabel")=="B1" and s.get("col")==5 and s.get("row")==3 for s in sources)
    assert any("预测值除以实测值" in s["excerpt"] for s in sources)
    people,=[r for r in rows if r["category"]=="人数核对" and "最终分析集" in r["reason"]]
    anchors=[x["locationId"] for x in [people["source"], *people["related"]]]
    assert len(anchors)==len(set(anchors)) and len(anchors)>=3
    rate,=[r for r in rows if r["category"]=="成功率"]
    assert "93" in rate["reason"] and "98" in rate["reason"]
    assert any("总次数" in s["excerpt"] for s in rate["related"])
    assert not any(r["category"] in ("I01","I02") for r in rows)
    virtual, = [row for row in rows if row["category"]=="虚拟人群"]
    assert virtual["references"][0]["kind"] == "model"
    assert virtual["references"][0]["label"] == "模型提及，出处待核"
    assert "referenceId" not in virtual["references"][0]
    assert "儿科" in virtual["references"][0]["title"]
    assert "酶活性" in virtual["source"]["excerpt"]
    uncited, = [r for r in rows if r["category"]=="图题核对"]
    assert uncited["source"]["figureLabel"] == "2"
    assert "图2" in _format_source_location(uncited["source"])


@pytest.mark.parametrize("value,note,expected",[
    ("98","表注：实测记录数按受试者人数×采样时点计算。",True),
    ("96","表注：实测记录数按受试者人数×采样时点计算。",False),
    ("98","表注：每位受试者按计划完成随访。",False),
    ("192","表注：记录数为受试者×时点×周期。",False),
    ("98","表注：受试者×时点之外另有重复测定。",False),
])
def test_multiplication_requires_an_explicit_formula(tmp_path,value,note,expected):
    doc=Document()
    doc.add_heading("PPK 数据构成", level=1)
    table=doc.add_table(rows=0,cols=2)
    for cells in [("项目","数值"),("最终分析集","24 人"),("采样时点","4 个"),("浓度观测记录",value+" 条")]:
        for cell,text in zip(table.add_row().cells,cells):
            cell.text=text
    doc.add_paragraph(note)
    path=tmp_path/"ppk.docx"
    doc.save(path)
    proposal=fixed.issue("观测记录",("浓度观测记录",value+" 条",2),("24 人","24 人",2),
                         ("4 个","4 个",2),note,reason="按所列时点计算，24 × 4 = 96。")
    hits=review(path,[proposal] if expected else [])["findings"]
    assert len(hits)==int(expected)
    if expected:
        assert hits[0]["severity"]=="Warning" and len(hits[0]["related"])==3
        assert "24 × 4 = 96" in hits[0]["reason"]


def test_identical_ratios_in_different_scenarios_are_independent():
    def ratio(i,scenario,metric):
        return make_finding(direction="semantic",local_id=str(i),
            rule_id="MODEL-REVIEW",severity="Error",category="计算错误",
            min_tier="relaxed",source={"unitId":str(i),"page":1,"excerpt":scenario+" "+metric+"  76  38  0.5"},
            reason="76 / 38 = 2")
    items=[ratio(1,"S1","肝清除率"),ratio(2,"S2","肝清除率"),ratio(3,"S2","肾清除率")]
    assert len(aggregate_review([CheckResult("semantic", findings=items)])["findings"])==3
