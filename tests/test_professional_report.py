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
from server.orchestrator import Orchestrator
from server.snapshot import SnapshotService
from server.store import Store
from server.exporter import _format_source_location


def review(path):
    store=Store(path.parent/"data")
    svc=SnapshotService(store)
    svc.create_project("qa")
    record,_=svc.create_review("qa","qa-02",str(path))
    return Orchestrator(store).start_review("qa",record["taskId"])


def test_clinical_report_repeated_claims_keep_original_evidence(tmp_path):
    path=tmp_path/"combined.docx"
    convert(path)
    task=review(path)
    assert task["coverage"]["modelReview"]["calls"]==0
    rows=task["findings"]
    assert not any(f["ruleId"].startswith("AI03-HEADING-") for f in rows), "同一章下的不同子节应独立编号"
    assert len(rows)==7 and sum(r["severity"]=="Error" for r in rows)==3
    ratio,=[r for r in rows if "B04-" in r["ruleId"]]
    assert set(ratio["directions"])=={"AI10","AI11"}
    assert "125 / 100 = 1.25" in ratio["reason"]
    sources=[ratio["source"],*ratio["related"]]
    assert any(s.get("tableLabel")=="B1" and s.get("col")==5 and s.get("row")==3 for s in sources)
    assert any("预测值除以实测值" in s["excerpt"] for s in sources)
    people,=[r for r in rows if r["ruleId"]=="AI04-CROSS-VALUE" and "最终分析集" in r["reason"]]
    anchors=[x["locationId"] for x in [people["source"], *people["related"]]]
    assert len(anchors)==len(set(anchors)) and len(anchors)>=3
    rate,=[r for r in rows if r["ruleId"]=="AI10-P05-BOOTSTRAP-RATE"]
    assert "93" in rate["reason"] and "98" in rate["reason"]
    assert any("总次数" in s["excerpt"] for s in rate["related"])
    assert not any(r["category"] in ("I01","I02") for r in rows)
    virtual, = [row for row in rows if "VIRTUAL-POP" in row["ruleId"]]
    assert virtual["references"][0]["kind"] == "domestic"
    assert "儿科" in virtual["references"][0]["title"]
    assert "酶活性" in virtual["source"]["excerpt"]
    uncited, = [r for r in rows if r["ruleId"] == "AI03-CAPTION-UNCITED"]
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
    hits=[f for f in review(path)["findings"] if f["ruleId"]=="AI04-OBSERVATION-COUNT"]
    assert len(hits)==int(expected)
    if expected:
        assert hits[0]["severity"]=="Warning" and len(hits[0]["related"])==3
        assert "24 × 4 = 96" in hits[0]["reason"]


def test_identical_ratios_in_different_scenarios_are_independent():
    def ratio(i,scenario,metric):
        return make_finding(direction="AI11",local_id=str(i),
            rule_id="AI11-B04-TABLE-RATIO-ERROR",severity="Error",category="计算错误",
            min_tier="relaxed",source={"unitId":str(i),"page":1,"excerpt":scenario+" "+metric+"  76  38  0.5"},
            reason="76 / 38 = 2")
    items=[ratio(1,"S1","肝清除率"),ratio(2,"S2","肝清除率"),ratio(3,"S2","肾清除率")]
    assert len(aggregate_review([CheckResult("AI11", findings=items)])["findings"])==3
