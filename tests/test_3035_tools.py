"""Auditable quantitative tools. All inputs and transport replies here are synthetic."""
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
import sys

from docx import Document
from openpyxl import Workbook
import pytest

sys.path[:0]=[str(Path(__file__).resolve().parents[1]/"papercheck"),str(Path(__file__).parent)]
from server.ai import review_decisions, review_tools, semantic
from server.ai.review_plan import Source, Target
from server.ai.units import TextUnit
from server.exporter import _build_docx, _build_xlsx
from server.results import query_results
from server.store import Store
from test_full_review import MAIN, REF, answer, model, prepare, start
from test_3033_ai_engine import issue, ref


def packet(values, op, **extra):
    batch={}
    operands=[]
    for n, value in enumerate(values,1):
        uid=f"U{n}"
        text="本次观测得 "+value+" 。"
        batch[uid]=(TextUnit("loc-"+uid,1,n,n,"paragraph",text),text)
        operands.append({"id":uid,"quote":text,"value":value})
    return review_tools.calculate({"operation":op,"id":"c1","operands":operands,**extra},batch)


@pytest.mark.parametrize("op,inputs,expected,unit",[
    ("sum",["1.2","2.8","-3"],"1",""),
    ("subtract",["1,208","1,200"],"8",""),
    ("difference",["72%","63%"],"9","百分点"),
    ("multiply",[".03","2"],"0.06",""),
    ("divide",["-5","2"],"-2.5",""),
    ("ratio",["0.92","0.80"],"1.15",""),
    ("percent",["7","8"],"87.5","%"),
    ("percent_change",["10","9"],"-10","%"),
    ("percent_change",["20%","25%"],"25","%"),
    ("mean",["1.1","0.7"],"0.9",""),
    ("mean",["50%","20％"],"35","%"),
    ("weighted_mean",["8","3","20","1"],"11",""),
    ("weighted_mean",["12.5","25%","7.5","75%"],"8.75",""),
    ("geometric_mean",["4","16"],"8",""),
    ("geometric_mean",["0.25","1","4"],"1",""),
    ("median",["2","1","9"],"2",""),
    ("median",["2","1","8","5"],"3.5",""),
    ("sd",["4","6","8"],"2",""),
    ("cv",["2","4","6"],"50","%"),
    ("cv",["2.2","2.2","2.2"],"0","%"),
    ("ratio",["1.8E+02","90"],"2",""),
])
def test_fixed_operations_have_recoverable_inputs(op,inputs,expected,unit):
    result=packet(inputs,op)
    assert result["status"]=="completed",result
    assert result["unit"]==unit
    assert result["value"]==result["rawValue"]==expected
    assert [i["value"] for i in result["operands"]]==inputs
    assert all(v in result["formula"] for v in inputs) and result["rounding"]


@pytest.mark.parametrize("op,values,digits,expected",[
    ("ratio",["1","8"],2,"0.13"),
    ("ratio",["−1","8"],2,"-0.13"),
    ("percent",["2","3"],2,"66.67"),
    ("sd",["1","2"],4,"0.7071"),
    ("cv",["1","2","3"],0,"50"),
    ("geometric_mean",["2","1"],5,"1.41421"),
    ("weighted_mean",["1","1","0","2"],5,"0.33333")
])
def test_round_only_after_calculation(op,values,digits,expected):
    val=packet(values,op,digits=digits)
    assert val["value"]==expected and val["digits"]==digits
    assert "四舍五入" in val["rounding"]


@pytest.mark.parametrize("op,values,raw,expected",[
    ("geometric_mean",["4.5"]*3,"4.5","5"),
    ("geometric_mean",["0.5"]*6,"0.5","1"),
    ("geometric_mean",["1","1","91.125"],"4.5","5"),
    ("sd",list("134555556"),"1.5","2"),
    ("cv",list("123444455"),"37.5","38"),
    ("mean",["-1","0"],"-0.5","-1"),
    ("weighted_mean",["1","3","3","1"],"1.5","2"),
    ("percent_change",["200","199"],"-0.5","-1"),
])
def test_exact_half_ties_round_away_from_zero(op,values,raw,expected):
    result=packet(values,op,digits=0)
    assert result["rawValue"]==raw
    assert result["value"]==expected


@pytest.mark.parametrize("places",[0,1,2,4,7,11,12])
def test_geometric_mean_rounds_correctly_for_each_permitted_degree(places):
    value="4."+"0"*places+"5"
    expected="4."+"0"*(places-1)+"1" if places else "5"
    for degree in range(1,33):
        result=packet([value]*degree,"geometric_mean",digits=places)
        assert result["rawValue"]==value
        assert result["value"]==expected


@pytest.mark.parametrize("op,values,expected",[
    ("geometric_mean",["1","1","91.12499999999999999999999999999999999999999999"],"4"),
    ("geometric_mean",["1","1","91.12500000000000000000000000000000000000000001"],"5"),
    ("sd",list("13455555")+["5.999999999999999999999999999999999999999999999"],"1"),
    ("sd",list("13455555")+["6.000000000000000000000000000000000000000000001"],"2"),
    ("cv",["1.000000000000000000000000000000000000000000001"]+list("23444455"),"37"),
    ("cv",["0.999999999999999999999999999999999999999999999"]+list("23444455"),"38"),
    ("weighted_mean",["0.5","1e99","0","1e-99"],"0"),
    ("weighted_mean",["0.5","1e99","1","1e-99"],"1"),
])
def test_values_immediately_either_side_of_half_are_not_ties(op,values,expected):
    assert packet(values,op,digits=0)["value"]==expected


def test_significant_display_and_fixed_places_are_rounded_independently():
    # The exact weighted mean is just below 0.5 at the 199th decimal place.
    low=packet(["0.5","1e99","0","1e-99"],"weighted_mean",digits=0)
    assert low["rawValue"]=="0.5" and low["value"]=="0"
    root=packet(["2","1"],"geometric_mean",digits=12)
    assert root["rawValue"]=="1.4142135623730950488016887242096980785696718753769"
    assert root["value"]=="1.414213562373"
    assert packet(["-1e-99"],"sum",digits=2)["value"]=="0.00"


@pytest.mark.parametrize("op,inputs,kw",[
    ("divide",["1","0"],{}),("percent",["1"],{}),("percent_change",["0","8"],{}),
    ("weighted_mean",["1","2","3"],{}),("weighted_mean",["2","0","3","0"],{}),
    ("weighted_mean",["1","−1","3","6"],{}),("weighted_mean",["1","2%","3","6"],{}),
    ("geometric_mean",["0","1"],{}),("geometric_mean",["−2","−1"],{}),
    ("sd",["77"],{}),("cv",["0","0"],{}),("cv",["−3","2"],{}),
    ("mean",["35","40%"],{}),("multiply",["3%","40%"],{}),
    ("ratio",["7","8"],{"digits":-2}),("ratio",["7","8"],{"digits":True}),
    ("ratio",["7","8"],{"digits":13}),("ratio",["7","8"],{"digits":None}),
    ("sum",["3","4"],{"command":"not_allowed"}),("formula",["2","3"],{}),
    ("sum",["1e1000","4"],{}),("sum",["=2+3","4"],{}),("sum",["NaN"],{})
])
def test_failed_calculations_are_explanatory_and_value_free(op,inputs,kw):
    result=packet(inputs,op,**kw)
    assert result["status"]=="unavailable" and result["reason"]
    assert not {"value","formula","rawValue","operands"} & result.keys()


def literal(text, quote, value, **options):
    batch={"U1":(TextUnit("test",1,1,1,"paragraph",text),text)}
    command=dict(id="sum",operation="sum",operands=[ref("U1",quote,value=value,**options)])
    return review_tools.calculate(command,batch)


@pytest.mark.parametrize("text,value",[
    ("人数 118 人","18"),("人数 1180 人","118"),("读数 2.71","2.7"),
    ("始值 1,000 人","000"),("负值 - 5","5"),("浓度< 0.1","0.1"),
    ("读数 0.85%","0.85"),("置信限 ≥42","42"),("编号 ID42","42"),("浓度 1.0e-12","-12"),
    ("浓度 1.0e-12","1.0"),("浓度 -0.25 与 -0.25","-0.25"),
])
def test_no_clipped_or_ambiguous_value_even_in_an_exact_long_quote(text,value):
    invalid=literal(text,text,value)
    assert invalid["status"]=="unavailable" and "value" not in invalid


def test_exact_numeric_occurrence_and_quote_disambiguation():
    text="本次 118 人，复核 18 人。"
    good=text.rfind("18")
    bad=text.find("18")
    assert literal(text,"18","18",offset=bad)["status"]=="unavailable"
    assert literal(text,"18","18",offset=good)["value"]=="18"
    assert literal(text,text,"18",valueOffset=bad)["status"]=="unavailable"
    assert literal(text,text,"18",valueOffset=good)["value"]=="18"
    repeated="读数 8 人。读数 8 人。"
    assert literal(repeated,"读数 8 人","8")["status"]=="unavailable"
    assert literal(repeated,"读数 8 人","8",occurrence=2)["value"]=="8"
    assert literal(repeated,repeated,"8",valueOffset=repeated.rfind("8"))["value"]=="8"
    assert literal(repeated,repeated,"8",valueOffset=True)["status"]=="unavailable"


def test_number_inputs_are_exact_copyable_and_leave_role_selection_to_model():
    text="重采样 1,000 次，成功 930 次。成功率写作 98%。另记 930 次。"
    unit=TextUnit("test",1,1,1,"paragraph",text)
    values=review_tools.operand_hints("U1",(unit,text))
    assert [r["value"] for r in values]==["1,000","930","98%","930"]
    assert [r["offset"] for r in values]==[text.index("1,000"),text.index("930"),text.index("98%"),text.rindex("930")]
    for x in values:
        assert x=={"id":"U1","quote":x["value"],"value":x["value"],"offset":x["offset"]}
    assert review_tools.operand_hints("U1",(unit,text),limit=1)==values[:1]
    assert not review_tools.operand_hints("U1",(unit,text),limit=0)
    assert "units[].numberInputs" in review_tools.instructions()
    result=review_tools.calculate({"id":"a","operation":"percent","operands":[values[3],values[0]]},
                                  {"U1":(unit,text)})
    assert result["formula"]=="930 ÷ 1,000 × 100" and result["value"]=="93"
    assert result["operands"]==[values[3],values[0]]


def test_number_inputs_skip_partial_source_tokens_and_unverified_positions():
    text="数量为 1,000，浓度<8，编号 ID45、ID_8、A-9。另有 10^3 与 1.2e-3 及 -5.2%。"
    unit=TextUnit("test",1,1,1,"paragraph",text)
    hints=review_tools.operand_hints("U1",(unit,text))
    assert [r["value"] for r in hints]==["1,000","1.2e-3","-5.2%"]
    assert not review_tools.operand_hints("U1",(unit,"000，浓度"))
    assert not review_tools.operand_hints("U1",(unit,"数量为 1,0"))
    assert not review_tools.operand_hints("U1",(unit,"不存在 49"))
    repeated="甲 7 人。甲 7 人。"
    other=TextUnit("test",1,1,1,"paragraph",repeated)
    assert not review_tools.operand_hints("U1",(other,"甲 7 人。"))
    other.fragment_ranges["U1P2"]=(6,12)
    assert review_tools.operand_hints("U1P2",(other,"甲 7 人。"))==[
        {"id":"U1P2","offset":2,"quote":"7","value":"7"}]


def test_input_hints_for_partial_table_keep_cell_offsets_and_exclude_read_labels():
    plan=_split_plan(["甲 123 | 分组=1,0","00 与 930 和"," 77"],workbook=True)
    first,second,last=(review_tools.operand_hints(k,v) for k,v in plan.fragments.items())
    assert first==[{"id":"M1R2P1","column":1,"offset":2,"quote":"123","value":"123"}]
    assert second==[{"id":"M1R2P2","column":2,"offset":8,"quote":"930","value":"930"}]
    assert last==[{"id":"M1R2P3","column":2,"offset":14,"quote":"77","value":"77"}]
    compact=(plan.fragments["M1R2P2"][0],"与 930 和")
    assert review_tools.operand_hints("M1R2P2",compact)==second
    result=review_tools.calculate({"id":"ac","operation":"subtract","operands":second+first+last},
                                  plan.fragments,plan)
    assert result["value"]=="730" and result["formula"]=="930 − 123 − 77"
    assert [x["position"] for x in result["operands"]]==["佐证 1 · 统计!B2","佐证 1 · 统计!A2","佐证 1 · 统计!B2"]
    unit=TextUnit("test",1,1,1,"material","第 41 项=930",cells=(("cell","930"),),
                  cell_positions={"cell":(0,2)},cell_ranges={"cell":(7,10)})
    assert review_tools.operand_hints("M1R2",(unit,unit.text))==[
        {"id":"M1R2","column":3,"offset":0,"quote":"930","value":"930"}]


@pytest.mark.parametrize("value",["1000",1000,"1,000"])
def test_unique_grouped_value_can_only_restore_original_literal_after_exact_quote(value):
    text="重采样 1,000 次，成功 930 次。"
    args=[{"id":"U1","quote":930,"value":930},{"id":"U1","quote":text,"value":value}]
    result=review_tools.calculate({"id":"rate","operation":"percent","operands":args},
                                  {"U1":(TextUnit("test",1,1,1,"paragraph",text),text)})
    assert [i["value"] for i in result["operands"]]==["930","1,000"]
    assert result["value"]=="93" and result["formula"]=="930 ÷ 1,000 × 100"
    assert args[0]["quote"]==930 and args[1]["value"]==value


@pytest.mark.parametrize("text,quote,value",[
    ("重采样 1,000 次","1000",1000),("总量 1,000 次","总量 1,000 次","000"),
    ("总量 1,000 与 1,000","总量 1,000 与 1,000",1000),
    ("总量 1,000 与 1000","总量 1,000 与 1000",1000),
    ("总计 11,000","1,000",1000),("计 1,000.50","1,000.50","1000.5"),
    ("总计 1,000%","1,000%","1000"),("上限 < 1,000","上限 < 1,000","1000"),
    ("总量 −1,000","总量 −1,000",1000),("样本 1","样本 1",True),
    ("总量 1,000","总量 1,000",1000.0),("总量 1,000","总量 1,000","1e3"),
])
def test_grouping_never_fabricates_or_repairs_a_nonliteral_quote(text,quote,value):
    result=literal(text,quote,value)
    assert result["status"]=="unavailable" and "value" not in result


@pytest.mark.parametrize("argument,detail",[
    ({"id":"U998","quote":"936"},"原文编号"),
    ({"id":"U1","value":"936"},"缺少"),
    ({"id":"U1","quote":"秘密组值 936"},"逐字"),
    ({"id":"U1","quote":"36"},"数字边界"),
    ({"id":"U1","quote":"936","offset":12},"起点"),
    ({"id":"U1","quote":"936","column":3},"列"),
    ({"id":"U1","quote":"936","value":"871"},"缺少"),
])
def test_unavailable_input_explains_ordinal_without_internal_ids_or_document_text(argument,detail):
    text="私有记录 936 人。"
    args=[{"id":"U1","quote":"936"},argument]
    response=review_tools.calculate({"id":"ac","operation":"ratio","operands":args},
                                    {"U1":(TextUnit("test",1,1,1,"paragraph",text),text)})
    assert response["status"]=="unavailable" and "第 2 个操作数" in response["reason"]
    assert detail in response["reason"]
    assert all(token not in response["reason"] for token in ("U1","U998","私有","秘密","936","871"))
    assert not {"formula","operands","value"} & response.keys()


def test_subtract_keeps_explicit_order_and_difference_stays_binary():
    result=packet(["99","2","8"],"subtract")
    assert result["value"]=="89" and result["formula"]=="99 − 2 − 8"
    result=packet(["2","7","−5"],"subtract")
    assert result["value"]=="0" and result["formula"]=="2 − 7 − (−5)"
    assert packet(["1"],"subtract")["status"]=="unavailable"
    assert packet(["99","2","8"],"difference")["status"]=="unavailable"
    assert packet(["99%","2","8"],"subtract")["status"]=="unavailable"


def test_calculation_ids_are_scoped_per_target_and_conflicts_are_rejected():
    first=dict(packet(["6","3"],"ratio"),targetId="U1")
    second=dict(packet(["1","2"],"ratio"),targetId="U2")
    idx=review_tools.calculation_index([first,second])
    assert idx=={("U1","c1"):first,("U2","c1"):second}
    conflict={**first,"targetId":"U2"}
    assert review_tools.calculation_index([first,second,conflict])=={("U1","c1"):first}
    text="仅甲组涉及 6 人。"
    refs={"U1":(TextUnit("test",1,1,1,"paragraph",text),text)}
    command={"targetId":"U1","minTier":"strict","severity":"Warning","category":"复核比例",
             "source":{"id":"U1","quote":text},"reason":"需核查分母。","calculationIds":["c1"]}
    for use,ok in [({("U2","c1")},False),({("U1","c1")},True)]:
        accepted=semantic.verify_candidates([command],refs,{},targets=[Target("U1","main",("U1",))],calculation_ids=use)
        assert bool(accepted["findings"]) is ok


def passage():
    text="本次 108 人。复核 108 人。"
    u=TextUnit("loc1",1,1,1,"paragraph",text)
    u.source_section=1
    u.source_page=1
    src=Source("U1",u,"第 4 段","local:q",{},marker="第 4 段")
    return SimpleNamespace(sources={"U1":src},fragments={"U1":(u,text)},
        main_parts=("U1",),material_parts=(),extra_parts={},format="docx",
        marker=lambda k:src.marker,offsets={"U1":0})


def test_compact_context_rebases_to_original_before_saving_and_attachment():
    plan=passage()
    raw=plan.fragments["U1"]
    compact={"U1":(raw[0],"复核 108 人。")}
    result=review_tools.calculate(dict(id="a",operation="sum",
        operands=[dict(id="U1",quote="108",value="108",offset=3)]),compact,plan)
    expected=raw[1].rfind("108")
    assert result["operands"][0]["offset"]==expected
    finding={"source":dict(unitId="test",excerpt="read"),"related":[],"checkedScope":[],
             "calculationIds":["a"],"targetId":"U1"}
    review_decisions.attach_calculations(finding,{("U1","a"):result},plan.fragments)
    assert finding["related"][0]["offset"]==expected


@pytest.mark.parametrize("request_row",[
    {"file":True},{"file":999},{"query":"file:///home/blocked/file"},{"query":"../secret"},
    {"query":"x","path":"other"},{"ids":["U2"]},{"ids":[]},{"near":"U2"},
    {"query":"复核","offset":-1},{"query":"复核","limit":True},{"query":"复核","limit":13},
    {"near":"U1","radius":7},{"near":"U1","file":2},{"position":"其他!B3"},
    {"sheet":"私有"},{"page":3},{"section":2},{"offset":1},
])
def test_lookup_refusals_preserve_visibility_and_never_echo_paths(request_row):
    result=review_tools._lookup(request_row,passage())
    assert result["status"]=="unavailable" and result["ids"]==[]
    assert "file:" not in str(result) and "../" not in str(result)


def test_repeated_mentions_have_distinct_offsets_and_bounded_pages():
    plan=passage()
    command={"query":"108","file":0,"section":1,"page":1,"limit":1}
    one=review_tools._lookup(command,plan)
    assert one["total"]==2 and one["more"] and one["nextOffset"]==1
    two=review_tools._lookup({**command,"offset":one["nextOffset"]},plan)
    assert not two["more"]
    indexes=[r["matches"][0]["offset"]for r in [one,two]]
    assert indexes==[plan.fragments["U1"][1].index("108"),plan.fragments["U1"][1].rindex("108")]
    missing=review_tools._lookup({**command,"offset":2},plan)
    assert missing["status"]=="unavailable" and missing["total"]==2


def test_omitted_lookup_result_preserves_next_offset_to_first_omitted_hit():
    entry=dict(ids=["U1","U2","U3"],offset=4,total=9,matches=[
        {"id":"U1","offset":0},{"id":"U1","offset":23},{"id":"U2","offset":4},{"id":"U3","offset":5}])
    review_tools.limit_lookup(entry,{"U1","U3"})
    assert entry["ids"]==["U1"] and entry["nextOffset"]==6 and len(entry["matches"])==2
    review_tools.limit_lookup(entry,set())
    assert entry["status"]=="unavailable" and not entry["ids"] and entry["nextOffset"]==4


def _split_plan(chunks, *, workbook=False):
    from server.ai.review_plan import Plan
    plan=object.__new__(Plan)
    key="M1R2" if workbook else "U1"
    plan.format="docx"
    text="".join(chunks)
    unit=TextUnit("loc1",3,1,1,"material" if workbook else "paragraph",text)
    unit.source_page=3
    unit.source_section=2
    cells={}
    addresses={}
    marker="第 4 段"
    if workbook:
        # A physical first cell and the labelled value of the second cell.
        first,second=text.split(" | 分组=")
        marker="统计!A2:B2"
        cells={1:("a",first),2:("b",second)}
        addresses={1:"A2",2:"B2"}
        unit.cells=tuple(cells.values())
        unit.table_key=(-1,1)
        unit.cell_positions={"a":(1,0),"b":(1,1)}
        unit.cell_ranges={"a":(0,len(first)),"b":(len(text)-len(second),len(text))}
    plan.sources={key:Source(key,unit,marker,"test",cells,marker=marker,addresses=addresses)}
    plan.offsets={}
    plan.fragments={}
    plan.extra_parts={}
    offset=0
    for i,chunk in enumerate(chunks,1):
        part=key+"P"+str(i)
        plan.fragments[part]=(unit,chunk)
        plan.offsets[part]=offset
        unit.fragment_ranges[part]=(offset,offset+len(chunk))
        offset+=len(chunk)
    plan.parts={key:list(plan.fragments)}
    plan.main_parts=tuple(plan.fragments) if not workbook else ()
    plan.material_parts=tuple(plan.fragments) if workbook else ()
    return plan


def test_mixed_single_and_multi_fragment_occurrences_are_paged_as_hits():
    plan=_split_plan(["甲A","BC ABC A","B","C ABC"])
    request={"query":"ABC","file":0,"page":3,"section":2,"limit":2}
    first=review_tools._lookup(request,plan)
    assert first["total"]==4 and first["nextOffset"]==2 and first["more"]
    assert first["ids"]==["U1P1","U1P2"]
    assert first["matches"]==[
        {"id":"U1P1","offset":1,"length":3,"segments":[
            {"id":"U1P1","offset":1,"length":1},{"id":"U1P2","offset":0,"length":2}]},
        {"id":"U1P2","offset":3,"length":3}]
    second=review_tools._lookup({**request,"offset":first["nextOffset"]},plan)
    assert second["total"]==4 and not second["more"] and "nextOffset" not in second
    assert second["ids"]==["U1P2","U1P3","U1P4"]
    assert [s["offset"] for s in second["matches"][0]["segments"]]==[7,0,0]
    assert second["matches"][1]=={"id":"U1P4","offset":2,"length":3}
    for page in [first,second]:
        for match in page["matches"]:
            text="".join(plan.fragments[s["id"]][1][s["offset"]:s["offset"]+s["length"]]
                         for s in match.get("segments",[match]))
            assert text=="ABC"
    assert review_tools._lookup({**request,"page":2},plan)["status"]=="unavailable"
    assert review_tools._lookup({**request,"section":3},plan)["status"]=="unavailable"


def test_partial_delivery_never_advances_past_a_split_hit():
    plan=_split_plan(["ABC ABC A","B","C ABC"])
    request={"query":"ABC","offset":1}
    row=review_tools._lookup(request,plan)
    assert row["total"]==4 and len(row["matches"])==3
    review_tools.limit_lookup(row,{"U1P1","U1P3"})
    assert row["ids"]==["U1P1"] and row["matches"]==[{"id":"U1P1","offset":4,"length":3}]
    assert row["more"] and row["nextOffset"]==2 and "跨片" in row["reason"]
    next_page=review_tools._lookup({**request,"offset":row["nextOffset"]},plan)
    assert len(next_page["matches"])==2 and not next_page["more"]
    review_tools.limit_lookup(next_page,{"U1P1","U1P2"})
    assert next_page["status"]=="unavailable" and next_page["ids"]==[] and not next_page["matches"]
    assert next_page["nextOffset"]==2 and next_page["more"] and "跨片" in next_page["reason"]


def test_split_sheet_search_uses_original_cell_offsets_and_preserves_columns():
    plan=_split_plan(["甲 | 分组=ABC A","B","C ABC"],workbook=True)
    row=review_tools._lookup({"file":1,"sheet":"统计","position":"b2","query":"ABC"},plan)
    assert row["position"]=="统计!B2" and row["column"]==2 and row["total"]==3
    assert row["ids"]==["M1R2P1","M1R2P2","M1R2P3"]
    assert [m["offset"] for m in row["matches"]]==[0,4,8]
    split=row["matches"][1]["segments"]
    assert [s["offset"] for s in split]==[4,5,6] and all(s["column"]==2 for s in split)
    for s in split:
        evidence=semantic._evidence({**s,"quote":"ABC"[s["offset"]-4]},plan.fragments)
        assert evidence["unitId"]=="b" and evidence["offset"]==s["offset"]
    assert review_tools._lookup({"file":1,"position":"统计!A2","query":"ABC"},plan)["status"]=="unavailable"


@pytest.mark.parametrize("query",["甲 | 分组=乙","分组=乙","甲乙","组=乙"])
def test_no_match_across_separate_cells_or_synthetic_column_labels(query):
    plan=_split_plan(["甲 | 分","组=乙"],workbook=True)
    assert review_tools._lookup({"file":1,"query":query},plan)["status"]=="unavailable"


@pytest.mark.parametrize("kind",["unselected","changed","different_paragraph","discontinuous","wrong_span"])
def test_only_continuous_visible_fragments_can_extend_a_hit(kind):
    plan=_split_plan(["前A","B","C后"])
    unit,text=plan.fragments["U1P2"]
    if kind=="unselected":
        plan.main_parts=("U1P1","U1P3")
    elif kind=="changed":
        plan.fragments["U1P2"]=(unit,"X")
    elif kind=="different_paragraph":
        other=TextUnit("loc2",3,1,1,"paragraph","B")
        plan.sources["U2"]=Source("U2",other,"第 5 段","test",{},marker="第 5 段")
        plan.main_parts=("U1P1","U2","U1P3")
        plan.fragments["U2"]=(other,"B")
        plan.offsets["U2"]=0
    elif kind=="discontinuous":
        plan.offsets["U1P2"]+=1
    else:
        unit.fragment_ranges["U1P2"]=(2,4)
    assert review_tools._lookup({"query":"ABC"},plan)["status"]=="unavailable"


def test_actual_lookup_reply_delivers_both_sides_of_a_transfer_seam(tmp_path,model,monkeypatch):
    from material_cases import word
    monkeypatch.setenv("PAPERCHECK_CONTEXT_TOKENS","26000")
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS","5000")
    text="".join(f"队列{i:04d}的状态已复核" for i in range(500))
    service,task,_=prepare(tmp_path,{MAIN:word("长段落",[text])})
    pieces={}
    query=[]
    received=[]
    def respond(body):
        result=answer(body)
        target=body["targets"][0]
        if target["kind"]=="main":
            pieces.update({u["id"]:u["text"] for u in body["units"] if u["id"].startswith("U2P")})
        if target["kind"]=="synthesis" and not query:
            query.append(pieces["U2P1"][-8:]+pieces["U2P2"][:8])
            assert text.count(query[0])==1 and all(query[0] not in s for s in pieces.values())
            result["lookups"]=[{"targetId":target["id"],"query":query[0]}]
        elif body.get("lookupResults"):
            hit=body["lookupResults"][0]
            assert hit["status"]=="completed" and hit["total"]==1
            assert hit["ids"]==["U2P1","U2P2"]
            sent={u["id"]:u["text"] for u in body["units"]+body["context"]}
            spans=hit["matches"][0]["segments"]
            received.append("".join(sent[s["id"]][s["offset"]:s["offset"]+s["length"]] for s in spans))
        return result
    model.respond=respond
    start(service,task)
    assert received==query and len(received)==1


def book():
    b=Workbook()
    s=b.active
    s.title="统计"
    s.append(["组别","人数","核对"])
    s.append(["入组",7,"另一值 8"])
    s.append(["HIDDEN_ROW",999,0])
    s.row_dimensions[3].hidden=True
    b.create_sheet("第二组")["A1"]="OTHER_TAB"
    b.create_sheet("不出表")["A1"]="HIDDEN_TAB"
    b["不出表"].sheet_state="hidden"
    f=BytesIO()
    b.save(f)
    return f.getvalue()


def report():
    doc=Document()
    doc.add_heading("摘要",level=1)
    doc.add_paragraph("完成率报告为 90%。")
    doc.add_heading("附录",level=1)
    doc.add_paragraph("该组可供分析为 8 人。")
    f=BytesIO()
    doc.save(f)
    return f.getvalue()


@pytest.mark.parametrize("repair",[False,True])
def test_request_to_lookup_cell_section_and_calculate_result_with_two_exports(tmp_path,model,repair):
    service,task,_=prepare(tmp_path,{MAIN:report(),REF:book()})
    def respond(body):
        result=answer(body)
        assert "HIDDEN_ROW" not in str(body) and "HIDDEN_TAB" not in str(body)
        if body["targets"][0]["kind"]!="main":
            if repair and body["targets"][0]["kind"]=="synthesis":
                result["receipts"]=[]
            return result
        if "lookupResults" not in body:
            result["lookups"]=[
                {"targetId":"U2","file":1,"position":"统计!B2","query":"7"},
                {"targetId":"U2","file":0,"section":2,"query":"可供分析"},
                {"targetId":"U2","file":"M1","sheet":"统计","position":"统计!B2","query":"8"},
                {"targetId":"U2","file":"M1","sheet":"统计","query":"OTHER_TAB"},
                {"targetId":"U2","near":"M1R2","radius":4},
                {"targetId":"U2","file":1,"position":"统计!B3"},
            ]
        elif "calculationResults" not in body:
            selected,analysis,wrong,other,near,hidden=body["lookupResults"]
            assert selected["column"]==2 and selected["ids"]==["M1R2"]
            assert selected["matches"]==[{"id":"M1R2","offset":0,"length":1,"column":2}]
            assert analysis["ids"]==["U4"]
            assert near["ids"]==["M1R1","M1R2"]
            assert all(x["status"]=="unavailable" for x in (wrong,other,hidden))
            result["calculations"]=[{"targetId":"U2","operation":"percent","id":"rate","digits":2,
               "operands":[ref("M1R2","7",column=2),ref("U4","该组可供分析为 8 人。",value="8")]}]
        else:
            calc,=body["calculationResults"]
            assert calc["value"]=="87.50" and calc["rawValue"]=="87.5"
            assert calc["operands"][0]["position"]=="佐证 1 · 统计!B2"
            assert calc["operands"][1]["position"]=="第 4 段"
            issue(result,"U2",ref("U2","90%"),"请核对本次比例依据。",calculationIds=["rate"])
        return result
    model.respond=respond
    actual=start(service,task)
    assert "locationId" not in json.dumps(model.requests)
    if repair:
        from server.review_scope import disposition
        from test_full_review import command
        parent=actual
        assert parent["status"]=="partial"
        old=service.store.results_dir("pilot")/(parent["resultId"]+".json")
        before=old.read_bytes()
        model.respond=answer
        model.requests.clear()
        actual=start(service,disposition(service,command(parent,"repair",["S1"])))
        assert len(model.requests)==1 and "locationId" not in json.dumps(model.requests)
        assert before==old.read_bytes()
        assert actual["findings"][0]["calculations"][0]["operands"][0]["locationId"]!=(
               parent["findings"][0]["calculations"][0]["operands"][0]["locationId"])
    assert actual["status"]=="completed"
    view=query_results(Store(service.store.root),"pilot",actual["taskId"],actual["resultId"],"strict")
    row,=view["findings"]
    assert row["calculations"][0]["formula"]=="7 ÷ 8 × 100"
    for original,anchor in zip(row["calculations"][0]["operands"],row["related"]):
        assert original["locationId"]==anchor["locationId"]
        assert original["quoteOffset"]==anchor["offset"]
    assert len(row["related"])==2 and row["related"][0]["materialPosition"]=="统计!B2"
    assert all(r["found"] for r in view["contexts"][row["id"]])
    docs=[str(list(_build_xlsx(view).active.values)),
          " ".join(c.text for r in _build_docx(view).tables[1].rows for c in r.cells)]
    for x in docs:
        assert "87.50%" in x and "四舍五入" in x and "统计!B2" in x and "第 4 段" in x


def test_pdf_joined_paragraph_second_line_gets_its_real_line_offset(tmp_path,model):
    import pymupdf
    from test_material_review import intake
    from server.review_scope import scope
    with pymupdf.open() as doc:
        p=doc.new_page()
        p.insert_text((64,149),"The final number of subjects who had completed")
        p.insert_text((64,164),"visits was 7 and the eligible population was 8.")
        p.insert_text((64,242),"The reported rate was 90%.")
        blob=doc.tobytes()
    service,(task,)=intake(tmp_path,{"test.pdf":blob},[{"main":"test.pdf","modelCallLimit":"all"}])
    args={"projectId":"pilot","taskId":task["taskId"],"includeHidden":False}
    view=scope(service,args)
    scope(service,{**args,"fingerprint":view["fingerprint"]},authorize=True)
    def respond(body):
        result=answer(body)
        if body["targets"][0]["kind"]!="main":
            return result
        if "calculationResults" not in body:
            row=next(t for t in body["units"] if "eligible" in t["text"])
            assert "completed" in row["text"]
            target=next(t for t in body["units"] if "reported" in t["text"])
            result["calculations"]=[dict(id="rate",operation="percent",targetId=target["id"],
                operands=[ref(row["id"],"7"),ref(row["id"],"8")])]
        else:
            issue(result,body["targets"][0]["id"],ref(body["targets"][0]["id"],"90%"),
                  "请核对本项比例。",calculationIds=["rate"])
        return result
    model.respond=respond
    reviewed=start(service,task)
    assert reviewed["status"]=="completed"
    one,=reviewed["findings"]
    op,=one["calculations"]
    assert op["value"]=="87.5"
    assert "locationId" not in json.dumps(model.requests)
    for raw,ref0 in zip(op["operands"],one["related"]):
        assert raw["locationId"]==ref0["locationId"]=="loc-pdf-line-1-2"
        assert raw["quoteOffset"]==ref0["offset"]=="visits was 7 and the eligible population was 8.".index(raw["value"])


def test_legacy_operand_uses_only_the_sealed_parent_anchor_and_unique_quote():
    anchors={"U2:0":"a","M1R1:1":"old","M1R1:2":"other"}
    raw={"id":"M1R1","quote":"7","column":1}
    finding={"source":{"unitId":"a","excerpt":"7"},"related":[{"unitId":"old","excerpt":"7","offset":5}],
             "calculations":[{"operands":[raw]}]}
    with review_decisions.rebind_calculation_anchors(finding,anchors):
        finding["related"][0]["unitId"]="new"
    assert raw["locationId"]=="new" and raw["quoteOffset"]==5
    raw["locationId"]="unrelated"
    with review_decisions.rebind_calculation_anchors(finding):
        pass
    assert "locationId" not in raw and "quoteOffset" not in raw
