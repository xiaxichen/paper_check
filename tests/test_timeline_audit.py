from pathlib import Path
import sys
import pytest
import pymupdf
from docx import Document

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.ai import build_units,ParsedTable,validate_candidate
from server.ai.timeline_audit import check_timeline_audit
from server.locator import LocatorQuery,load_locator_index,validate_anchors
from server.snapshot import SnapshotService
from server.store import Store
from server.orchestrator import Orchestrator
from server.results import ResultService

def audit(*pieces,tables=()):
    doc=build_units([x if isinstance(x,dict) else {"text":x} for x in pieces])
    sources={u.unit_id:u.text for u in doc.units}
    for t in tables:
        sources.update({v:[t.header,*t.rows][r][c] for (r,c),v in t.cell_ids.items()})
    findings=check_timeline_audit(doc,tables).findings
    for f in findings:
        assert not validate_candidate(f) and f["related"]
        assert f["minTier"]==("standard" if f["severity"]=="Warning" else "relaxed")
        for e in [f["source"],*f["related"]]:
            assert e["excerpt"] in sources[e["unitId"]]
    return findings

DAY_RULE="首次给药日为研究第1天，以后每过一个自然日递增1天。"
FIRST="受试者K088于2024年2月26日首次给药。"
LAST="该受试者于2024年3月4日返院，访视记录为研究第7天。"
GIVEN="受试者M017于2025年8月31日22:30给药，采样时间以给药时刻为零点。"
BLOOD="9月1日02:30采集第二份血浆样本。"
ELAPSED="该样本的实际给药后经过时间为2小时。"

@pytest.mark.parametrize("year,correct", [(2023,7),(2024,8),(2000,8),(1900,7)])
@pytest.mark.parametrize("origin",[0,1])
def test_civil_day_including_leap_years(year,correct,origin):
    rule=DAY_RULE.replace("第1天","第%d天"%origin)
    expected=correct-1+origin
    first=FIRST.replace("2024",str(year))
    final=LAST.replace("2024",str(year))
    assert not audit(rule,first,final.replace("第7天","第%d天"%expected))
    hit,=audit(rule,first,final.replace("第7天","第%d天"%(expected+1)))
    assert hit["ruleId"]=="AI24-CALENDAR-DAY"
    assert len(hit["related"])==2 and str(expected) in hit["reason"]

@pytest.mark.parametrize("date",["9月1日","2025年9月1日","次日","翌日","2025-09-01 ","2025/09/01 "])
def test_elapsed_across_midnight(date):
    draw=BLOOD.replace('9月1日',date)
    hit,=audit(GIVEN,draw,ELAPSED)
    assert hit["ruleId"]=="AI24-ELAPSED" and hit["severity"]=="Error"
    assert len(hit["related"])==2 and '4 小时' in hit["reason"]
    for correct in ("4小时","240分钟","4.01小时","4.0 h","239 min"):
        assert not audit(GIVEN,draw,ELAPSED.replace("2小时",correct))

@pytest.mark.parametrize("parts",[
    (FIRST,LAST), ("按首次给药时刻为起点计算。",FIRST,LAST),
    (DAY_RULE,FIRST,LAST.replace('该受试者','受试者K086')),
    (DAY_RULE,FIRST,{"text":LAST,"unread":True}),
    (DAY_RULE,FIRST,{"text":LAST,"section":"另一项研究"}),
    ("首次给药日不作为研究第1天。",FIRST,LAST),
    (GIVEN,BLOOD.replace("9月1日","7月2日"),ELAPSED),
    (GIVEN,"受试者M019于"+BLOOD,ELAPSED),
    (GIVEN,BLOOD,"时间窗为给药后2小时。"),
    (GIVEN,BLOOD,"该样本的预计给药后经过时间为2小时。"),
    (GIVEN,BLOOD,"该样本的实际给药后经过时间为约2小时。"),
    (GIVEN.replace("22:30","00:15:12"),BLOOD,ELAPSED),
    (GIVEN,"第二周期"+BLOOD, "第一周期"+ELAPSED),
    (GIVEN,{"text":BLOOD,"kind":"heading"},ELAPSED),
    (GIVEN,{"text":BLOOD,"unread":True},ELAPSED),
    (GIVEN,BLOOD.replace("02:30","25:30"),ELAPSED),
    (GIVEN,BLOOD.replace("02:30","02:62"),ELAPSED),
    (GIVEN.replace("给药","按当地时间给药"),BLOOD,ELAPSED),
    (GIVEN.replace("22:30",""),BLOOD,ELAPSED),
])
def test_no_global_inference(parts):
    assert not audit(*parts)

def test_inline_same_day_and_across_midnight():
    hit,=audit("受试者A105于2026年2月16日23:20给药，次日02:20采血，实际间隔为2小时。")
    assert len(hit["related"])==1 and "3 小时" in hit["reason"]
    assert not audit("受试者A105于2026年2月16日23:20给药，次日02:20采血，实际间隔为3小时。")

PLAN="按方案，受试者首次签署知情同意书后方可接受研究药物。"
def table():
    t=ParsedTable("表 1 中心07首例受试者的研究记录",1,"ref",
                  ["受试者编号","首次签署知情同意书日期","首次给药日期"],
                  [["07-004","2025年3月12日","2025年3月11日"]],1)
    t.cell_ids={(r,c):"s%d-%d"%(r,c) for r in range(2) for c in range(3)}
    return t

def test_consent_chronology_is_about_records():
    t=table()
    hit,=audit(PLAN,tables=[t])
    assert hit["severity"]=="Error" and "早于" in hit["reason"] and len(hit["related"])==2
    suspect,=audit("只提供给药日期和签署日期。",tables=[t])
    assert suspect["severity"]=="Warning" and "违规" not in suspect["reason"]
    assert not audit(PLAN,"另有紧急延迟知情同意的情形。",tables=[t])
    t.merged_cells.add((1,2))
    assert not audit(PLAN,tables=[t])
    t.merged_cells.clear()
    t.rows[0][2]=t.rows[0][1]
    assert not audit(PLAN,tables=[t])

@pytest.mark.parametrize("extension",["docx","pdf"])
def test_caption_beginning_with_centre_is_an_actual_caption(tmp_path,extension):
    t=table()
    source=tmp_path/("clinical."+extension)
    lead=[PLAN,"记录见表 1。",t.caption]
    if extension=="docx":
        d=Document()
        for item in lead:d.add_paragraph(item)
        tb=d.add_table(rows=2,cols=3)
        for i,items in enumerate([t.header,*t.rows]):
            for j,value in enumerate(items):
                tb.cell(i,j).text=value
        d.save(source)
    else:
        with pymupdf.open() as d:
            p=d.new_page(width=610,height=520)
            for i,s in enumerate(lead):
                p.insert_text((32,40+30*i),s,fontname="china-s",fontsize=10)
            for i in range(3):p.draw_line((30,110+32*i),(570,110+32*i))
            for i in range(4):p.draw_line((30+180*i,110),(30+180*i,174))
            for i,items in enumerate([t.header,*t.rows]):
                for j,v in enumerate(items):
                    p.insert_text((40+180*j,131+32*i),v,fontname="china-s",fontsize=10)
            d.save(source)
    store=Store(tmp_path/"store")
    s=SnapshotService(store)
    s.create_project("one")
    task,_=s.create_review("one","example",str(source.resolve()))
    repo=ResultService(store)
    task=Orchestrator(store,repo).start_review("one",task["taskId"])
    rows=repo.reload("one",task["resultId"])["findings"]
    assert not [f for f in rows if f["ruleId"]=="AI03-REF-MISSING"]
    hit,=[f for f in rows if f["ruleId"]=="AI24-CONSENT-DATE"]
    assert hit["source"]["row"]==1 and hit["source"]["col"]==2 and hit["related"][0]["col"]==1
    q=LocatorQuery(load_locator_index(store,"one",task["documentVersion"]))
    assert not any(r["problems"] for r in validate_anchors(rows,q))


@pytest.mark.parametrize("body",[
    ["受试者甲于2025年2月1日08:00给药。","受试者乙于同日10:00采血，实际间隔1小时。"],
    ["S01于2025年2月1日08:00给药。","S02于同日10:00采血，实际间隔1小时。"],
    ["受试者S01于2025年2月1日08:00开始静脉滴注给药，持续1小时。","该受试者于同日10:00采血，距滴注结束实际间隔1小时。"],
    ["首次给药日定义为研究第1天，按自然日计算。","受试者S01于2025年2月1日首次给药。","研究第7天访视延迟至2025年2月10日完成。"]
])
def test_conflicting_id_and_elapsed_clock_exclusions(body):
    assert not audit(*body)

@pytest.mark.parametrize("left,right",[
    ("模型中CL=5×(WT/70)^0.75。","未控制其他协变量，体重从70 kg增加到80 kg，CL下降。"),
    ("模型中CL=5×(WT/70)^0.75。","在没有固定其他协变量的情况下，体重从70 kg增加到80 kg，CL下降。"),
    ("初始模型中CL=5×(WT/70)^0.75。","最终模型中固定其余协变量，体重从70 kg增加到80 kg，CL下降。"),
    ("基础模型中CL=5×(WT/70)^0.75。","修订模型中固定其余协变量，体重从70 kg增加到80 kg，CL下降。"),
])
def test_covariate_models_and_qualifying_negatives(left,right):
    from server.ai.claim_audit import check_claim_audit
    d=build_units([{"text":left},{"text":right}])
    assert not check_claim_audit(d,[]).findings
