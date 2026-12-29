"""Structured, single-manuscript evidence, including independent negative controls."""
import sys,json
from pathlib import Path
from docx import Document
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server import adapters
from server.ai import build_units,semantic,aggregate_review
from server.ai.ai12_guideline import GuidelineGapChecker
from server.ai.report_audit import check_report_audit
from server.store import Store
from server.snapshot import SnapshotService
from server.orchestrator import Orchestrator
from server.results import ResultService


def cite(uid,quote,**other):
    return {"id":uid,"quote":quote,**other}


def test_duplicate_value_needs_a_real_column():
    doc=build_units([{"text":"甲组  31  7  31","kind":"table_row"}])
    unit=doc.units[0]
    unit.cells=(("arm","甲组"),("received","31"),("stopped","7"),("completed","31"))
    unit.table_key=(2,3)
    unit.cell_positions={k:(1,i) for i,(k,v) in enumerate(unit.cells)}
    batch=next(semantic._batches(doc))
    for val in (None,0,-1,1,3,5,True,False,"2",2.0):
        fields={"column":val} if val is not None else {}
        with pytest.raises(ValueError):
            semantic._evidence(cite("U1","31",**fields),batch)
    assert semantic._evidence(cite("U1","31",column=2),batch)["unitId"]=="received"
    assert semantic._evidence(cite("U1","31",column=4),batch)["unitId"]=="completed"
    assert "column" in semantic._instructions(batch,{})
    assert semantic._outbound(batch)==[{"id":"U1","text":unit.text}]
    unit.cell_positions.pop("completed")
    with pytest.raises(ValueError):
        semantic._evidence(cite("U1","31",column=4),batch)


@pytest.mark.parametrize("date",["2024年3月2日","9月14日","2025-06-02","2026/03/11"])
def test_exact_date_vs_timestamp(date):
    values=[date+" 08:37:12",date,date+" 11:49"]
    d=build_units([{"text":"  ".join(values)}])
    unit=d.units[0]
    b=next(semantic._batches(d))
    unit.cells=tuple((str(i),v) for i,v in enumerate(values))
    assert semantic._evidence(cite("U1",date),b)["unitId"]=="1"
    unit.cells+= (("duplicate",date),)
    with pytest.raises(ValueError):
        semantic._evidence(cite("U1",date),b)


@pytest.mark.parametrize("commitment",[
    "依据既定说明，本节应同时提供每组的访视记录和脱落原因。",
    "统计计划要求在此列明每例脱落的具体原因。","报告将列出本次各组的脱落原因。",
    "本章需交代每组脱落原因及退出时间。","方案明确要求分组展示每例脱落原因。",
])
def test_promised_disclosure_has_an_explicit_basis(commitment):
    actual="结果只记录了脱落患者的访视次数。"
    b=next(semantic._batches(build_units([{"text":commitment},{"text":actual}])))
    item={"category":"报告遗漏","source":cite("U1",commitment),"related":[cite("U2",actual)],"reason":"本节缺少脱落原因。"}
    assert semantic._candidate(item,b,"one")["category"]=="报告遗漏"


@pytest.mark.parametrize("lead",[
    "方法部分有一个常规示意图。","研究者讨论了是否需要列出脱落原因。",
    "计划未要求列出脱落原因。","原方案不再要求报告脱落原因。",
    "未规定本节应当提供脱落原因。","本研究无需提供其他原因。"
])
def test_unpromised_disclosure_is_not_a_mandatory_omission(lead):
    other="仅给出已完成患者人数。"
    b=next(semantic._batches(build_units([{"text":lead},{"text":other}])))
    item={"category":"报告遗漏","source":cite("U1",lead),"related":[cite("U2",other)],"reason":"本节缺少脱落原因。"}
    with pytest.raises(ValueError):
        semantic._candidate(item,b,"one")


def gaps(text):
    doc=build_units([{"text":"本项目使用 PBPK 模型。","section":"方法"},
                     {"text":text,"section":"模型开发"}])
    return [f["ruleId"] for f in GuidelineGapChecker(report_types=("pbpk",)).check(doc).findings]


@pytest.mark.parametrize("text",[
    "模拟按既往三项试验的实际年龄、身高和性别比例生成虚拟人群。",
    "按各项研究各自的年龄、性别与饮食情况生成相应虚拟受试者。",
    "模型向儿童外推。以扩展队列实测年龄与身高逐个生成匹配的虚拟儿童。",
    "外推至学龄儿童。建模人员根据验证队列实测的年龄、体重逐一生成对应的虚拟儿童。",
    "从登记数据库中提取患儿的年龄与体重，按上述分布生成虚拟人群。",
    "虚拟人群按原试验实际入组人群的年龄及性别分布生成。"
])
def test_concrete_population_source_covers_the_information_gap(text):
    assert "AI12-GAP-GAP-VIRTUAL-POP-DATA" not in gaps(text)


@pytest.mark.parametrize("text",[
    "虚拟人群以常规流程生成。","按年龄和体重生成虚拟人群。","按试验方案生成虚拟人群。",
    "虚拟人群的年龄和性别与另一项试验接近。","按给定的年龄分布生成虚拟人群，来源尚未说明。",
    "研究者未按登记试验的实际年龄和体重分布生成虚拟人群。",
    "后续拟按验证队列的实测年龄、性别生成虚拟人群。此次另行处理。",
    "按队列年龄确定采样区间。程序另外生成虚拟人群。"
])
def test_demographics_alone_are_not_a_source(text):
    assert "AI12-GAP-GAP-VIRTUAL-POP-DATA" in gaps(text)


@pytest.mark.parametrize("text",[
    "静脉给药资料用于估计系统清除。口服模拟时固定参数。",
    "通过拟合实验室测量值获得吸收常数。模型参数另表显示。",
    "本次完成估算；其他参数不变。",
])
def test_parameter_trigger_does_not_span_unrelated_sentences(text):
    assert "AI12-GAP-GAP-PARAM-SOURCE" not in gaps(text)


def test_real_parameter_gap_still_reported():
    assert "AI12-GAP-GAP-PARAM-SOURCE" in gaps("模型关键参数由拟合获得。")


def test_caption_is_physically_attached_to_one_table_only(monkeypatch,tmp_path):
    d=Document()
    d.add_paragraph("各中心依据出院日计算住院天数，合计为十八天。")
    d.add_paragraph("表 1 本期随访概览")
    t=d.add_table(rows=2,cols=2)
    t.cell(0,0).text="项目"
    t.cell(0,1).text="住院天数"
    t.cell(1,0).text="总计"
    t.cell(1,1).text="21"
    d.add_paragraph("表 2 设备登记册")
    t=d.add_table(rows=2,cols=2)
    t.cell(0,0).text="设备"
    t.cell(0,1).text="库存"
    t.cell(1,0).text="工作站"
    t.cell(1,1).text="7"
    src=tmp_path/"table.docx";d.save(src)
    def send(self,mid,payload):
        data=json.loads(payload["messages"][1]["content"])["units"]
        def ref(s):
            uid,=[x["id"] for x in data if s in x["text"] and (s!="住院天数" or "项目" in x["text"])]
            return cite(uid,s)
        original={"category":"前后矛盾","source":ref("21"),"reason":"请核对总天数。",
                  "related":[ref("随访概览"),ref("住院天数"),ref("各中心依据出院日计算住院天数，合计为十八天。")]}
        unrelated={**original,"related":[ref("设备登记册"),*original["related"][1:]]}
        return {"content":json.dumps({"findings":[original,unrelated]})}
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",send)
    store=Store(tmp_path/"store");svc=SnapshotService(store);svc.create_project("project")
    key=adapters.register_session_model("http://127.0.0.1:1/v1","example","")
    t,_=svc.create_review("project","once",str(src),key)
    repo=ResultService(store)
    task=Orchestrator(store,repo).start_review("project",t["taskId"])
    assert task["coverage"]["modelReview"]["calls"]==1
    result=repo.reload("project",task["resultId"])
    model,=[row for row in result["findings"] if "semantic" in row["directions"]]
    assert sum("随访概览" in ref["excerpt"] for ref in model["related"])==1
    assert "登记册" not in str(model)
    review=task["coverage"]["modelReview"]
    assert review["status"]=="completed" and not review["reason"]
    summary=review["candidateReview"]
    assert summary["returned"]==2 and summary["admitted"]==summary["rejected"]==1
    assert summary["exclusions"][0]["code"]=="relation"


@pytest.mark.parametrize("other",["同日","人数","不同日","不同位置","同日不同判断"])
def test_date_merge_requires_matching_anchor_value_and_date_reason(other):
    texts=["本次资料的统计截止日期为2027年2月29日。","统计截止日期为2027年2月28日。"]
    doc=build_units([{"text":s} for s in texts])
    errors=check_report_audit(doc).findings
    local,=[r for r in errors if r["ruleId"]=="AI18-INVALID-DATE"]
    batch=next(semantic._batches(doc))
    explanation={
        "同日":"统计日期2027年2月29日为无效日期，另一处为2月28日。",
        "人数":"两处人数相差8人。",
        "不同日":"该段另有无效日期2027年4月31日。",
        "不同位置":"统计日期2027年2月29日为无效日期。",
        "同日不同判断":"2027年2月29日的名单与前次不同，人数需核实。"
    }[other]
    model=semantic._candidate({"category":"前后矛盾","source":cite("U1",texts[0]),
        "related":[cite("U2",texts[1])],"reason":explanation},batch,"S1")
    for f in [local,model]:
        for s in [f["source"],*f["related"]]:
            s["locationId"]=s["unitId"]
    if other=="不同位置":
        local["source"]["locationId"]="different"
    summary=aggregate_review([{"direction":"semantic","findings":[model]},
                              {"direction":"AI18","findings":[local]}])
    if other!="同日":
        assert len(summary["findings"])==2
    else:
        row,=summary["findings"]
        assert row["severity"]=="Error" and row["ruleIds"]==["AI18-INVALID-DATE","MODEL-SEMANTIC"]
        assert row["related"][0]["excerpt"]==texts[1]
        assert explanation in row["reason"] and local["reason"] in row["reason"]


@pytest.mark.parametrize("col",[None,3,5])
def test_calculated_center_totals_do_not_depend_on_an_ambiguous_model_response(tmp_path,monkeypatch,col):
    doc=Document()
    doc.add_paragraph("各中心的应答情况见表 1。")
    doc.add_paragraph("表 1 各中心可评价受试者应答情况")
    rows=[["中心","甲药应答","甲药可评价","安慰剂应答","安慰剂可评价"],
          ["东区","7","10","3","10"],["南区","9","12","4","12"],["西区","8","8","5","8"]]
    table=doc.add_table(rows=4,cols=5)
    for i,values in enumerate(rows):
        for j,value in enumerate(values):
            table.cell(i,j).text=value
    statement="合并三个中心，甲药组有25人应答（83.3%），安慰剂组有12人应答（40.0%）。"
    doc.add_paragraph(statement)
    path=tmp_path/"trial.docx";doc.save(path)
    def send(self,mid,payload):
        units={r["text"]:r["id"] for r in json.loads(payload["messages"][1]["content"])["units"]}
        refs=[]
        for i,values in enumerate(rows):
            uid=units["  ".join(values)]
            for j in range(3):
                fields={} if not i or col is None else {"column":col if j==2 else j+1}
                refs.append(cite(uid,values[j],**fields))
        f={"category":"前后矛盾","source":cite(units[statement],"合并三个中心，甲药组有25人应答（83.3%）"),
           "related":refs,"reason":"甲药组应答人数合计24人，明细支持的粗率为80%。"}
        return {"content":json.dumps({"findings":[f]},ensure_ascii=False)}
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",send)
    store=Store(tmp_path/"storage")
    svc=SnapshotService(store)
    svc.create_project("trial")
    model=adapters.register_session_model("http://127.0.0.1:1/v1","offline","")
    req,_=svc.create_review("trial","once",str(path),model)
    repo=ResultService(store)
    t=Orchestrator(store,repo).start_review("trial",req["taskId"])
    findings=repo.query("trial",t["taskId"],t["resultId"],"strict")["findings"]
    local,=[r for r in findings if r["ruleId"]=="AI29-CENTER-RESPONSE"]
    assert local["severity"]=="Error" and local["minTier"]=="relaxed"
    assert "24" in local["reason"] and "30" in local["reason"]
    review=t["coverage"]["modelReview"]
    assert review["status"]=="completed" and not review["reason"]
    summary=review["candidateReview"]
    assert summary["returned"]==1 and summary["admitted"]==int(col==3)
    assert summary["rejected"]==int(col!=3)
    if col is None:
        assert summary["exclusions"][0]["code"]=="column"
        assert "semantic" not in local["directions"]
    elif col==3:
        assert "semantic" in local["directions"] and local["mergedCount"]==2
        assert len([f for f in findings if "semantic" in f["directions"]])==1
    else:
        # The same figures appear in a second denominator column. Its
        # distinct anchors must never be presented as rule-verified evidence.
        assert not any("semantic" in f["directions"] for f in findings)
        assert summary["exclusions"][0]["code"]=="header"
        assert "表头" in summary["exclusions"][0]["reason"]
    refs=[r for r in local["related"] if r.get("row")==3]
    assert sum(r["excerpt"]=="8" for r in refs)==2 and all(r["col"] in (0,1,2) for r in refs)
