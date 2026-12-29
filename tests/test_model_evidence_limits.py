"""Bounded evidence chains, table coordinates and archived-skill receipts.

The examples here are synthetic and independent of acceptance documents.
"""
import json
import sys
from pathlib import Path

import pytest
from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters
from server.ai import build_units, semantic
from server.ai.ai12_guideline import _scope_receipt, _GAP_PARAM_SOURCE, _GAP_BLQ
from server.locator import LocatorQuery, load_locator_index, validate_anchors
from server.store import Store
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService


def units(*texts):
    return next(semantic._batches(build_units([{"text":t} for t in texts])))


def citation(id_, quote):
    return {"id":id_,"quote":quote}


def proposal(*refs,kind="前后矛盾",reason="核对分组指标和摘要对应的原始定义。"):
    return {"category":kind,"source":refs[0],"related":list(refs[1:]),"reason":reason,
            "severity":"Error","minTier":"relaxed","corroborates":"must-be-ignored"}


def check(*texts):
    refs=[citation("U"+str(i),t) for i,t in enumerate(texts,1)]
    return semantic._candidate(proposal(*refs),units(*texts),"case")


@pytest.mark.parametrize("count",[1,4,5,12,19,20,21,30])
def test_evidence_cardinality(count):
    chunks=["受试者按分配顺序编号"+str(n) for n in range(count+1)]
    if count>20:
        with pytest.raises(ValueError,match="超过 20 处"):
            check(*chunks)
    else:
        f=check(*chunks)
        assert len(f["related"])==count and f["severity"]=="Warning"
        assert "corroborates" not in f


@pytest.mark.parametrize("each,total",[(350,2400),(349,2400),(350,2401),(348,2401),(351,2350)])
def test_aggregate_quote_budget(each,total):
    before=[("组别编号"+"甲"*each)[:each-1]+str(i) for i in range(6)]
    texts=before+["组别"+"乙"*(total-6*each-2)]
    assert sum(map(len,texts))==total
    if total>2400 or each>350:
        with pytest.raises(ValueError):
            check(*texts)
    else:
        assert len(check(*texts)["related"])==6


@pytest.mark.parametrize("value,q",[
    ("−6.2","6.2"),("− 6.2","6.2"),("≤0.1","0.1"),("<0.1","0.1"),("±2","2"),
    ("P>=0.02","0.02"),("M437","437"),("1.000","1.00"),("4.10","10"),
    ("83.2%","83.2"),("120","20"),("240","24"),("1,000","1"),("1,000","000"),
    ("浓度 4.21e-3","浓度 4.21"),("AUC 为 4.21 ×10⁻³","AUC 为 4.21"),
    ("受试者 S304B","受试者 S304"),("受试者 S304-2","受试者 S304"),
    ("－4.99","4.99"),("阈值 >=0.1","=0.1"),("达标率为 76.5 %","达标率为 76.5"),
])
@pytest.mark.parametrize("table",[True,False])
def test_readings_cannot_drop_signs_or_digits(value,q,table):
    batch=units(value)
    if table:
        batch["U1"][0].cells=(("row-1",value),)
    with pytest.raises(ValueError,match="截断"):
        semantic._evidence(citation("U1",q),batch)
    assert semantic._evidence(citation("U1",value),batch)["excerpt"]==value


def table_batch():
    batch=units("队列  人数","东部  40","西部  60","本次仅两队列合计99人。","归档封面统一采用浅蓝色。")
    for row,uid in enumerate(("U1","U2","U3")):
        u=batch[uid][0]
        u.table_key=(4,3)
        u.cells=tuple((f"c{row}-{i}",s) for i,s in enumerate(u.text.split("  ")))
        u.cell_positions={k:(row,i) for i,(k,_) in enumerate(u.cells)}
    return batch


def test_row_heading_formula_chain_and_no_coordinates_sent():
    batch=table_batch()
    q=[citation("U2","40"),citation("U2","东部"),citation("U3","60"),citation("U3","西部"),
       citation("U1","人数"),citation("U1","队列"),citation("U4",batch["U4"][1])]
    f=semantic._candidate(proposal(*q),batch,"1")
    assert f["source"]["unitId"]=="c1-1" and len(f["related"])==6
    refs=[f["source"],*f["related"]]
    assert len({r["unitId"] for r in refs})==7
    assert all(set(x)=={"id","text"} for x in semantic._outbound(batch))
    assert "c1-1" not in json.dumps(semantic._outbound(batch))
    with pytest.raises(ValueError,match="共同"):
        semantic._candidate(proposal(*q,citation("U5",batch["U5"][1])),batch,"2")
    # A different table/page at identical row and column numbers is unrelated.
    for different in ((5,3),(4,4)):
        other=table_batch()
        other["U2"][0].table_key=different
        with pytest.raises(ValueError,match="共同"):
            semantic._candidate(proposal(*q),other,"3")
    del batch["U3"][0].cell_positions["c2-0"]
    with pytest.raises(ValueError,match="合并"):
        semantic._candidate(proposal(*q),batch,"4")


def test_bare_values_and_duplicate_contradiction_are_unsupported():
    batch=table_batch()
    with pytest.raises(ValueError):
        semantic._candidate(proposal(citation("U2","40"),citation("U3","60")),batch,"bad")
    with pytest.raises(ValueError):
        check("血药浓度为3.0","血药浓度为3.0")
    q=proposal(citation("U1","治疗组改善"),citation("U2","治疗组改善"),kind="疑似重复")
    assert semantic._candidate(q,units("治疗组改善","治疗组改善"),"ok")["category"]=="疑似重复"


def test_allow_evidence_chain_but_not_a_free_association():
    source="结论称清除率降低。"
    link="模型 CL/F 使用体重指数作为协变量。"
    premise="其他变量固定时体重指数按基线取值。"
    assert len(check(source,link,premise)["related"])==2
    with pytest.raises(ValueError):
        check(source,link,premise,"纸张使用红色封面印刷。")


@pytest.mark.parametrize("word",["使用","本次","本研究中","在本次研究报告中","所示","为本研究","在研究中","作为","进行","根据","用于"])
def test_fillers_do_not_connect_disjoint_quotes(word):
    with pytest.raises(ValueError,match="共同"):
        check(word+"系数由公式推导。",word+"红色封面归档。")


def test_explicit_identifier_can_link_nonadjacent_statements():
    assert check("Q190 初次完成采血。","联系人查到 Q190 曾于前日再次留样。")


@pytest.mark.parametrize("tail",["、5.43。","， 6.42", "；缺测"," ng/mL"," (µg/mL)"," 和 2.14。","、BLQ",
                                 "。两条记录为共用对照。","。本表用于教学。","。系同一受试者重复测定。",
                                 "（ng·mL⁻¹）","毫克/升","（单位为微克/升）","、ND","、缺失"," 10.23",
                                 "。两份为同一样品的重复检测。"])
def test_record_quotes_keep_suffix_and_disclosure(tail):
    a="受试者 A01 的实测浓度为 1.39、2.26、6.12、3.25"
    b=a.replace("A01","B02")
    refs=[citation("U1",a),citation("U2",b)]
    with pytest.raises(ValueError):
        semantic._candidate(proposal(*refs,kind="数据完整性"),units(a+"。",b+tail),"one")


@pytest.mark.parametrize("series",["4.00、3.00、2.00、1.00","3.20、2.10、1.98、0.00","0.00、1.00、1.00、0.00"])
def test_display_padding_alone_is_insufficient(series):
    a="受试者 001 实测浓度为"+series
    b=a.replace("001","002")
    with pytest.raises(ValueError):
        semantic._candidate(proposal(citation("U1",a),citation("U2",b),kind="数据完整性"),units(a,b),"low")


def test_simulation_disclosed_in_heading_excluded():
    left="受试者 001 实测浓度为 1.39、2.26、6.12、3.25。"
    right=left.replace("001","002")
    batch=units(left,right)
    batch["U1"][0].section="模拟试验一"
    with pytest.raises(ValueError,match="测量来源"):
        semantic._candidate(proposal(citation("U1",left),citation("U2",right),kind="数据完整性"),batch,"one")


@pytest.mark.parametrize("left,right",[
    ("受试者 A02 退出，受试者 K44","受试者 B03 退出，受试者 K44"),
    ("受试者 A02 和受试者 K44","受试者 B03 和受试者 K44"),
    ("受试者 A02、K44","受试者 B03、K44"),
    ("受试者 A02 1、2、4、8 h","受试者 B03 2、4、8、12 h"),
    ("受试者 A02 1、2、4、8 h","受试者 B03 1、2、4、8 min"),
    ("受试者 A02 1、2、4 h","受试者 B03 1、2、4 h"),
])
def test_require_unambiguous_series_owners_and_times(left,right):
    tail="的实测浓度为1.55、3.76、2.83、0.98。"
    a,b=left+tail,right+tail
    with pytest.raises(ValueError):
        semantic._candidate(proposal(citation("U1",a),citation("U2",b),kind="数据完整性"),units(a,b),"bad")


def test_compatible_explicit_times():
    a="受试者 A02 在给药后 1、2、4、8 h 的实测浓度为1.55、3.76、2.83、0.98 ng/mL。"
    b=a.replace("A02","B03").replace("h ","小时")
    f=semantic._candidate(proposal(citation("U1",a),citation("U2",b),kind="数据完整性"),units(a,b),"ok")
    assert f["severity"]=="Warning" and "4 个" in f["reason"]


@pytest.mark.parametrize("kind",sorted(semantic._COMPARISONS-{"数据完整性"}))
def test_no_detached_premise_for_any_multi_evidence_category(kind):
    texts=["全部队列均改善。","乙组无变化。","出版时统一使用灰色封面。"]
    refs=[citation(f"U{i}",t) for i,t in enumerate(texts,1)]
    with pytest.raises(ValueError):
        semantic._candidate(proposal(*refs,kind=kind),units(*texts),"bad")


@pytest.mark.parametrize("a,b",[
    ("体重下降3千克","餐饮费用增加5元"),("入组总人数为58名","共12人担任评审专家"),
    ("研究者解释体重增加","稽核员称稿件页数增加"),
    ("受试者 S098 的 Cmax 降低","受试者 Q003 的 AUC 升高"),
    ("受试者 S001 退出","受试者 S003 入组"),
])
def test_generic_direction_or_role_does_not_connect(a,b):
    assert not semantic._linked(a,b)


@pytest.mark.parametrize("reverse",[False,True])
@pytest.mark.parametrize("shorter",[False,True])
def test_same_two_positions_separate_reasons_survive_in_either_order(reverse,shorter):
    from server.ai.ai07_review import aggregate_review
    texts=["本次研究 AUC 为 189，Cmax 为 36。","本次研究 AUC 为 198，Cmax 为 45。"]
    refs=[citation("U1",texts[0]),citation("U2",texts[1])]
    batch=units(*texts)
    first=semantic._candidate(proposal(*refs,reason="AUC 相差 9。"),batch,"full")
    if shorter:
        refs=[citation("U1","Cmax 为 36"),citation("U2","Cmax 为 45")]
    second=semantic._candidate(proposal(*refs,reason="Cmax 的读数有差异。"),batch,"detail")
    for f in (first,second):
        for r in [f["source"],*f["related"]]:
            r["locationId"]=r["unitId"]
    rows=[first,second,dict(second,localId="copy")]
    result=aggregate_review([{"direction":"semantic","findings":rows[::-1] if reverse else rows}])
    assert {r["reason"] for r in result["findings"]}=={first["reason"],second["reason"]}
    assert sorted(r["mergedCount"] for r in result["findings"])==[1,2]


@pytest.mark.parametrize("section,expected",[
    ("模型开发","其中识别到模型开发章节"),("模型的建立","其中识别到模型开发章节"),
    ("Model development","其中识别到模型开发章节"),("方法","未单独识别出模型开发章节"),
    ("附录","未单独识别出方法章节、模型开发章节"),
])
def test_scope_receipt_reports_observed_sections(section,expected):
    doc=build_units([{"text":"参数结果另见表格。","section":section}])
    receipt=" ".join(_scope_receipt(doc,_GAP_PARAM_SOURCE))
    assert expected in receipt and "脚注" in receipt and "同稿附录" in receipt
    assert "模型开发章节" not in " ".join(_scope_receipt(doc,_GAP_BLQ))


def test_heading_or_unread_entry_does_not_establish_searched_content():
    doc=build_units([{"kind":"heading","text":"模型开发","section":"模型开发"},
                     {"text":"缺图","section":"模型开发","unread":True},
                     {"text":"结果","section":"结果"}])
    receipt=_scope_receipt(doc,_GAP_PARAM_SOURCE)
    assert any("模型开发" in line and line.startswith("未单独识别出") for line in receipt)
    assert all("模型开发" not in line for line in receipt if line.startswith("其中识别到"))


@pytest.mark.parametrize("variant",["verified","distinct","untrusted","unrelated","missing","claimed","simulated"])
def test_only_preverified_profiles_can_merge_with_table_reply(tmp_path,monkeypatch,variant):
    d=Document()
    text="表 3 受试者实测血浆浓度（ng/mL）"
    if variant=="simulated":
        text="表 3 受试者模拟血浆浓度（ng/mL）"
    d.add_paragraph("记录见表 3。")
    d.add_paragraph(text)
    series=["3.84","7.12","4.17","1.72"]
    other=series.copy()
    if variant=="distinct":
        other[2]="4.18"
    rows=[["受试者编号","1 h","2 h","4 h","8 h"],["K302",*series],["K398",*other],
          ["Q502","2.02","3.13","2.74","1.29"]]
    t=d.add_table(rows=len(rows),cols=len(rows[0]))
    for i,row in enumerate(rows):
        for j,value in enumerate(row):
            t.cell(i,j).text=value
    path=tmp_path/"synthetic.docx"
    d.save(path)
    calls=[]
    def gateway(self,model_config_id,payload):
        calls.append(payload)
        data=json.loads(payload["messages"][1]["content"])
        assert set(data)=={"units"}
        assert "AI15" not in repr(data) and "loc-docx" not in repr(data)
        refs=[]
        for i,row in enumerate(rows[:3]):
            uid,=[c["id"] for c in data["units"] if row[0] in c["text"]]
            refs.extend(citation(uid,v) for v in row if not (i==0 and v=="受试者编号"))
        if variant=="missing":
            refs.pop()
        if variant=="unrelated":
            refs.append(citation(next(c["id"] for c in data["units"] if "Q502" in c["text"]),"Q502"))
        if variant=="untrusted":
            refs[-1]["quote"]="99.88"
        r=proposal(*refs,kind="数据完整性",reason="数据经过伪造。" if variant=="claimed" else "无关评论。")
        return {"content":json.dumps({"findings":[r]})}
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",gateway)
    store=Store(tmp_path/"project")
    api=SnapshotService(store)
    api.create_project("test")
    model=adapters.register_session_model("http://127.0.0.1:1/v1","offline","")
    request,_=api.create_review("test","once",str(path),model)
    repo=ResultService(store)
    task=Orchestrator(store,repo).start_review("test",request["taskId"])
    result=repo.reload("test",task["resultId"])
    assert len(calls)==1
    hits=[r for r in result["findings"] if "AI15-R01-PROFILE-REUSE" in r.get("ruleIds",[])]
    models=[r for r in result["findings"] if "semantic" in r.get("directions",[])]
    if variant=="verified":
        assert len(hits)==1 and hits==models
        f=hits[0]
        assert f["mergedCount"]==2 and f["minTier"]=="standard" and f["severity"]=="Warning"
        assert "无关评论" not in f["reason"] and "K302" in f["reason"]
        assert len({x["locationId"] for x in [f["source"],*f["related"]]})==14
        query=LocatorQuery(load_locator_index(store,"test",task["documentVersion"]))
        assert not any(a["problems"] for a in validate_anchors([f],query))
        assert task["coverage"]["modelReview"]["status"]=="completed"
    else:
        review=task["coverage"]["modelReview"]
        assert not models and review["status"]=="completed" and not review["reason"]
        summary=review["candidateReview"]
        assert summary["returned"]==summary["rejected"]==1 and not summary["admitted"]
        assert not summary["pending"] and len(summary["exclusions"])==1
        assert len(hits)==int(variant not in {"simulated","distinct"})
        assert "伪造" not in repr(result)


def _series_table(ids):
    from server.ai import ParsedTable
    from server.ai.record_audit import check_record_audit
    caption="表 5 受试者实测血药浓度（ng/mL）"
    head=["受试者编号","时间(h)","浓度","备注"]
    rows=[[code,tm,value,"另一个样本 Q101 用于对照"] for code in ids
          for tm,value in zip(("0.5","1","2","4"), ("6.25","8.26","4.28","1.11"))]
    table=ParsedTable(caption,2,"title",head,rows,5)
    matrix=[head,*rows]
    table.cell_ids={(i,j):f"cell-{i}-{j}" for i,row in enumerate(matrix) for j,_ in enumerate(row)}
    doc=build_units([{"text":caption,"kind":"table_caption","unit_id":"title"}])
    return matrix,check_record_audit(doc,[table]).findings


@pytest.mark.parametrize("ids",[("S03","S-003"),("P02","P002"),("T036","T36"),("002","2")])
def test_code_spellings_cannot_establish_two_people(ids):
    _,hits=_series_table(ids)
    assert not hits


def test_provenance_covers_interior_measurements_not_whole_rows():
    matrix,hits=_series_table(("E11","E12"))
    trusted,=hits
    notes=["采用相同仪器留取血样，所有实测值保留两位小数。","Q101 患者本周出院。","受试者 Q101 的实测浓度另行分析。"]
    batch=units(*["  ".join(row) for row in matrix],*notes)
    for i,row in enumerate(matrix):
        unit=batch[f"U{i+1}"][0]
        unit.cells=tuple((f"cell-{i}-{j}",s) for j,s in enumerate(row))
        unit.table_key=(0,5)
        unit.cell_positions={k:(i,j) for j,(k,_) in enumerate(unit.cells)}
    cite=lambda i,j:citation(f"U{i+1}",matrix[i][j])
    refs=[cite(s["row"],s["col"]) for s in [trusted["source"],*trusted["related"]]]
    refs+= [cite(i,2) for i in (2,3,6,7)]
    def test(extra):
        return semantic._candidate(proposal(*refs,extra,kind="数据完整性"),batch,"one",hits)
    assert test(citation("U10",notes[0]))["corroborates"]==trusted["localId"]
    for extra in (cite(1,3),cite(4,3),citation("U11",notes[1]),citation("U12",notes[2])):
        with pytest.raises(ValueError,match="实测数列"):
            test(extra)
