"""Model-requested arithmetic and exact evidence coordinates in the 3033 pipeline."""
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
import sys

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.ai import semantic as sem, review_tools, review_decisions
from server.ai.units import TextUnit


def para(key,text,number=None):
    return TextUnit(key,1,1,1,"paragraph",text,section_no=number),text


def table(keys,row,values,*,material=False,serialized=None):
    text = serialized or (" | " if material else "  ").join(values)
    cols = tuple((keys+str(i),v) for i,v in enumerate(values,1))
    obj = TextUnit(keys,0 if material else 1,1,1,"material" if material else "table_row",text,cells=cols,
                   table_key=(-1,1) if material else (0,1),
                   cell_positions={uid:(row,c) for c,(uid,_) in enumerate(cols)})
    if material:
        obj.material_header_id="M1R1"
    return obj,text


def pair(reason,first,second,key="U2",**fields):
    return dict(category="前后矛盾",severity="Error",minTier="standard",source=dict(id="U1",quote=first),reason=reason,
                related=[dict(id=key,quote=second,**fields)])


def calculate(readings,operation,values):
    evidence={"U1":para("quoted",readings)}
    op={"id":"test","operation":operation,"operands":[
        {"id":"U1","quote":readings,"value":value} for value in values]}
    return review_tools.calculate(op,evidence)


@pytest.mark.parametrize("operation,values,readings,expected",[
    ("subtract",["99","2"],"共纳入 99 人，剔除 2 人和 8 人。","97"),
    ("subtract",["88","11"],"共纳入 88 人，分别剔除 2 人与 11 人。","77"),
    ("percent",["930","1,000"],"重采样 1,000 次，其中成功 930 次。","93"),
    ("percent",["2","3"],"测得 2 例，共 3 例。","66.7"),
    ("divide",["160","100"],"预测值160、实测值100。","1.6"),
    ("multiply",["24","50"],"24 组各 50 人。","1200"),
    ("sum",["−2","8","1.25"],"低值 −2，中值 1.25 和高值 8。","7.25"),
    ("mean",["1.25","0.75"],"两次记录为 1.25 和 0.75。","1.00"),
])
def test_model_requested_computations(operation,values,readings,expected):
    actual=calculate(readings,operation,values)
    assert actual["status"]=="completed",actual
    assert Decimal(actual["value"]).quantize(Decimal(expected))==Decimal(expected)
    assert [r["value"] for r in actual["operands"]]==values
    assert actual["unit"]==("%" if operation=="percent" else "")


@pytest.mark.parametrize("readings,values",[
    ("99 人、8 人。",["99","2"]),("5 人、0 人。",["5","0"]),
    ("受试者编号 A3、分量 2。",["3","2"]),("值为 - 5 与 2。",["5","2"]),
    ("分别为 5% 和 2。",["5","2"]),("值为 120 与 3。",["20","3"]),
    ("量值为 9.32 与 1。",["9.3","1"]),("浓度 < 5，限值 1。",["5","1"]),
    ("样本 1,000 人，分组 2。",["000","2"]),("总量 1e3，人数 2。",["1","2"]),
    ("值为 1 和 2。",["1","NaN"]),("值为 1 和 2。",["1","1+2"]),
])
def test_missing_or_clipped_operands_are_reported(readings,values):
    result=calculate(readings,"divide",values)
    assert result["status"]=="unavailable" and result["reason"] and "value" not in result


def test_computation_does_not_silently_replace_the_model_statement():
    evidence={"U1":para("a","甲组 18 人。"),"U2":para("b","总计 24 人。")}
    request={"id":"ratio","operation":"percent","operands":[
        {"id":"U1","quote":"18 人","value":"18"},{"id":"U2","quote":"24 人","value":"24"}]}
    result=review_tools.calculate(request,evidence)
    assert result["value"]=="75"
    f=pair("请核对原稿所报的 80%。","甲组 18 人。","总计 24 人。")
    f["calculationIds"]=["ratio"]
    hit,=sem.verify_candidates([f],evidence,{},calculation_ids={"ratio"})["findings"]
    review_decisions.attach_calculations(hit,{"ratio":result},evidence)
    saved=hit["calculations"][0]["operands"]
    assert hit["reason"]==f["reason"] and result["operands"]==request["operands"]
    assert [{k:v for k,v in r.items() if k not in ("locationId","quoteOffset")} for r in saved] == request["operands"]
    assert [(r["locationId"],r["quoteOffset"]) for r in saved]==[("a",3),("b",3)]
    assert "75%" in hit["checkedScope"][-1]
    assert not sem.verify_candidates([f],evidence,{})["findings"]


def test_only_verified_section_and_complete_cell_coordinates_are_used():
    b={"U1":para("a","甲组完成 15 人。","2.3"),"U2":table("row",1,["甲组","11 人"])}
    item=pair("核对 2.3 节与该表。",b["U1"][1],"11 人",column=2)
    hit,=sem.verify_candidates([item],b,{})["findings"]
    assert hit["related"][0]["unitId"]=="row2"
    for col in [1,3,True,"2"]:
        bad=dict(item,related=[dict(item["related"][0],column=col)])
        assert not sem.verify_candidates([bad],b,{})["findings"]


def test_shortened_quote_stays_literal_and_cannot_be_reassigned_to_another_unit():
    start,tail="最终分析集 80 人","剩余 75 人进入最终分析"
    sentence="登记 90 人；剔除 5 人、采样缺失 10 人；"+tail+"。"
    b={"U1":para("a",start+"。"),"U2":para("b","既往另有 3 人。"+sentence+"详情见表。")}
    f=pair("同一最终分析集摘要 80 人，方法段报告 75 人。",start,tail)
    unchanged=deepcopy(f)
    hit,=sem.verify_candidates([f],b,{})["findings"]
    assert hit["related"][0]["excerpt"]==tail and f==unchanged
    # A secondary quotation has its own physical proof even if its separate
    # judgment is still outstanding. The primary target needs a valid receipt.
    assert sem.verify_candidates([f],b,{},unreviewed=["U2"])["findings"]==[hit]
    missing=sem.verify_candidates([f],b,{},unreviewed=["U1"])
    assert not missing["findings"] and missing["candidates"][0]["status"]=="awaitingReceipt"
    for changed in (sentence.replace("75 人","75 mg"),sentence.replace("75 人","−75 人"),"75 人"):
        assert not sem.verify_candidates([f],{**b,"U2":para("b",changed)},{})["findings"]
    assert not sem.verify_candidates([f],{**b,"U2":(b["U2"][0],"登记 90 人")},{})["findings"]
    assert not sem.verify_candidates([dict(f,related=[dict(id="U1",quote=tail)])],b,{})["findings"]


def test_whole_row_requires_explicit_physical_cells():
    b={"U1":para("x","甲组最终分析集 77 人。"),"U2":table("row",1,["甲组最终分析集","72 人"])}
    f=pair("人数为 77 与 72，需核对。",b["U1"][1],b["U2"][1])
    assert not sem.verify_candidates([f],b,{})["findings"]
    f["related"]=[dict(id="U2",quote="甲组最终分析集",column=1),dict(id="U2",quote="72 人",column=2)]
    hit,=sem.verify_candidates([f],b,{})["findings"]
    assert [q["unitId"] for q in hit["related"]]==["row1","row2"]
    b["U2"][0].cell_positions.pop("row2")
    assert not sem.verify_candidates([f],b,{})["findings"]


def test_serialized_fields_require_a_literal_cell_and_a_separate_header_anchor():
    b={"U1":para("p","受试者共纳入 93 人。"),
       "M1R2":table("r",1,["全组","91","甲"],material=True,serialized="对象=全组 | 人数=91 | 组别=甲")}
    header={"M1R1":table("h",0,["对象","人数","组别"],material=True)}
    proposal=pair("纳入人数 93 与 91 不一致。",b["U1"][1],"人数=91","M1R2")
    assert not sem.verify_candidates([proposal],b,header)["findings"]
    proposal["related"]=[dict(id="M1R2",quote="91",column=2),dict(id="M1R1",quote="人数",column=2)]
    outcome=sem.verify_candidates([proposal],b,header)
    accepted,=outcome["findings"]
    assert [(q["unitId"],q["excerpt"])for q in accepted["related"]]==[("r2","91"),("h2","人数")]
    assert accepted["reason"]==proposal["reason"] and outcome["candidates"][0]["refs"]==["U1","M1R2","M1R1"]
    for wrong in ({},{"M1R1":table("h",0,["人数","其他","组别"],material=True)}):
        assert not sem.verify_candidates([proposal],b,wrong)["findings"]
    assert sem.verify_candidates([proposal],b,header,unreviewed=["M1R1"])["findings"]==[accepted]
    missing=sem.verify_candidates([proposal],b,header,unreviewed=["U1"])
    assert not missing["findings"] and missing["candidates"][0]["code"]=="unreviewed"
    for q in (dict(column=3),dict(quote="人数＝91"),dict(quote="人数=9"),dict(quote="对象=全组 | 人数=91")):
        bad=dict(proposal,related=[{**proposal["related"][0],**q}])
        assert not sem.verify_candidates([bad],b,header)["findings"]


def test_comparison_keeps_original_units():
    b={"U1":para("p","原记录实测值是 90 mg。"),"U2":para("q","预测值 72 mL，实测值 80 mL。")}
    f=pair("两处单位不同，请核实。","90 mg","72 mg")
    assert not sem.verify_candidates([f],b,{})["findings"]
    f["related"]=[dict(id="U2",quote="72 mL")]
    assert sem.verify_candidates([f],b,{})["findings"][0]["related"][0]["excerpt"]=="72 mL"


def test_repeated_values_require_an_exact_column_and_respect_provided_header():
    b={"U1":para("p","受试者共纳入 93 人。"),"U2":table("v",2,["人数","91","91"])}
    header={"U3":table("h",0,["统计类型","纳入人数","完成例数"])}
    f=pair("纳入人数 93 与 91 不一致。",b["U1"][1],"91")
    assert not sem.verify_candidates([f],b,header)["findings"]
    f["related"][0]["column"]=2
    f["related"].append(dict(id="U3",quote="完成例数",column=2))
    assert not sem.verify_candidates([f],b,header)["findings"]
    f["related"][-1]["quote"]="纳入人数"
    ok,=sem.verify_candidates([f],b,header)["findings"]
    assert [r["unitId"] for r in ok["related"]]==["v2","h2"]
