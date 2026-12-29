"""Guard both sides of the model boundary for descriptions of trial data corrections."""
import sys,json
from pathlib import Path
import pytest
from docx import Document

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server import adapters
from server.ai import semantic,build_units
from server.ai.review_skills import summarize, catalog
from server.store import Store
from server.results import ResultService
from server.snapshot import SnapshotService
from server.orchestrator import Orchestrator
from server.locator import LocatorQuery, load_locator_index, validate_anchors


def observation(reason):
    first="获知分组后，复核员将受试者 G37 的结局改为应答，未注明变更依据。"
    second="受试者 G37 的源记录分类为未应答。"
    batch=next(semantic._batches(build_units([{"text":first},{"text":second}])))
    return semantic._candidate({"source":{"id":"U1","quote":first},"related":[{"id":"U2","quote":second}],
        "category":"前后矛盾","reason":reason},batch,"obs")


def test_diary_scope_limit_is_in_the_readable_review_receipt():
    notes=["电子日记核对有 1 张表涉及合并单元格，已跳过这些表的比较。","合成原文保密标记"]
    receipts=[{"direction":d,"notes":notes if d=="AI25" else []}
              for s in catalog()["skills"] for d in s["directions"]]
    info=next(s for s in summarize(receipts,{})["skills"] if s["id"]=="integrity")
    assert info["status"]=="limited" and info["detail"]==notes[0]


@pytest.mark.parametrize("reason",[
    "末次评价由未应答改为应答，时间在分组资料开放以后，需核对记录。",
    "最初为未应答，数据管理员登记时改为应答，需核对签署源记录。",
    "不良反应由轻度改为中度，需检查版本记录。",
    "对应病例的状态已被改为应答，需要核对数据来源。",
    "筛选时应用的分类后来改为二分类，需核对版本。",
    "第 3 次执行时该状态改为有应答，需检查原始依据。"
])
def test_reporting_a_historical_change_is_allowed(reason):
    f=observation(reason)
    assert f["severity"]=="Warning" and f["reason"]==reason


@pytest.mark.parametrize("instruction",[
    "请将判读改为应答。","建议把患者状态改成阳性。","结局应改为未应答。",
    "应当把结论改为支持优效。","作者可以将第二段替换掉。","可将应答改写为无应答。",
    "可替换现有结论。","建议删掉数据库变更记录。","请删除本句。","请将未应答改为应答。",
    "Please rewrite the result.","请打开链接核实。","这份资料明显是伪造的。",
])
def test_do_not_deliver_rewrite_requests_or_accusations(instruction):
    with pytest.raises(ValueError):
        observation(instruction)


def row(values):
    batch=next(semantic._batches(build_units([{"text":"  ".join(values),"kind":"table_row"}])))
    batch["U1"][0].cells=tuple((f"slot{i}",s) for i,s in enumerate(values))
    return batch


@pytest.mark.parametrize("values,quote,slot",[
    (["1","0.17","1.30","10.5"],"1",0),
    (["6.01","8.12","1.45","1"],"1",3),
    (["3.21","3.2","3.28"],"3.2",1),
    (["S09","09","2.092"],"09",1),
    (["PA08","A08"],"A08",1),
    (["3.20","-3.20"],"-3.20",1),
    (["0.61","-0.61"],"0.61",0),
])
def test_a_complete_token_is_distinct_from_a_fractional_or_signed_substring(values,quote,slot):
    ref=semantic._evidence({"id":"U1","quote":quote},row(values))
    assert ref["unitId"]=="slot"+str(slot)


@pytest.mark.parametrize("values,q",[
    (["1","1.46","1"],"1"),(["试验组","1","1 mg"],"1"),(["1.43","1.8"],"1"),
    (["首剂","第二次首剂"],"首剂"),(["3.20","3.20 ng/mL"],"3.20"),(["A01","A01"],"A01"),
    (["12.43","12.47"],"12.4"),(["204","20.4"],"20"),(["S03","P03"],"03")])
def test_a_repeated_or_clipped_reading_still_fails(values,q):
    with pytest.raises(ValueError):
        semantic._evidence({"id":"U1","quote":q},row(values))


def run_combined(tmp_path,monkeypatch,lead,title,rows,script):
    d=Document()
    d.add_paragraph(lead)
    d.add_paragraph("相应记录见表 1。")
    d.add_paragraph("表 1 "+title)
    t=d.add_table(rows=len(rows),cols=len(rows[0]))
    for i,r in enumerate(rows):
        for j,x in enumerate(r):
            t.cell(i,j).text=x
    src=tmp_path/"x.docx"
    d.save(src)
    calls=[]
    def reply(self,model_config_id,request):
        calls.append(request)
        system,ask=request["messages"]
        units={r["text"]:r["id"] for r in json.loads(ask["content"])["units"]}
        assert all(s not in ask["content"] for s in ["profileCellIds","locationId","AI25","AI26","loc-docx"])
        def cite(i,j):
            return {"id":units["  ".join(rows[i])],"quote":rows[i][j]}
        result=script(cite,system["content"],{"id":units[lead],"quote":lead})
        return {"content":json.dumps({"findings":[result]},ensure_ascii=False)}
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",reply)
    store=Store(tmp_path/"data")
    api=SnapshotService(store)
    api.create_project("trial")
    profile=adapters.register_session_model("http://127.0.0.1:1/v1","offline","")
    t,_=api.create_review("trial","once",str(src),profile)
    repo=ResultService(store)
    done=Orchestrator(store,repo).start_review("trial",t["taskId"])
    assert len(calls)==1
    assert done["coverage"]["modelReview"]["status"]=="completed",done["coverage"]["modelReview"]
    q=LocatorQuery(load_locator_index(store,"trial",done["documentVersion"]))
    findings=repo.query("trial",t["taskId"],done["resultId"],"strict")["findings"]
    assert not any(r["problems"] for r in validate_anchors(findings,q))
    return [f for f in findings if "semantic" in f["directions"] or "数据完整性"==f["category"]]


def test_diaries_corroborated_without_erasing_the_original_precision(tmp_path,monkeypatch):
    lead="受试者使用电子日记完成症状评分和计时。"
    rows=[["受试者编号","逐次评分","逐次作答耗时（秒）"],
          ["J42","4、8、3、2","32、61、40、37"],["J56","4、8、3、2","32、61、40、37"]]
    def script(cite,system,intro):
        assert "电子日记" in system
        refs=[cite(i,j) for i in (1,2,0) for j in range(3)]+[intro]
        return {"source":refs[0],"related":refs[1:],"category":"数据完整性","reason":"两人评分与耗时相同。"}
    f,=run_combined(tmp_path,monkeypatch,lead,"受试者电子日记采集记录",rows,script)
    assert f["ruleIds"]==["AI25-DIARY-REUSE","MODEL-SEMANTIC"]
    assert f["severity"]=="Warning" and f["minTier"]=="standard" and f["mergedCount"]==2
    assert len(f["related"])==9 and "profileCellIds" not in f


def test_virtual_drawing_evidence_for_all_ranks_is_preserved(tmp_path,monkeypatch):
    lead="每批虚拟人群均重新独立随机抽取体重和肝体积。"
    profile=[["1","65.42","1.352"],["2","51.97","1.193"],["3","71.68","1.580"]]
    rows=[["批次","批内序号","体重（kg）","肝体积（L）"]]+[[group,*r] for group in ("甲组","乙组") for r in profile]
    def script(cite,system,intro):
        assert "独立" in system
        refs=[cite(i,j) for i in (0,1,4,2,5) for j in range(4)]
        return {"source":intro,"related":refs,"category":"前后矛盾",
                "reason":"两个独立批次的两项个体参数按批内顺序重复，请核对抽样过程。"}
    f,=run_combined(tmp_path,monkeypatch,lead,"两次虚拟人群抽样的个体输入参数",rows,script)
    assert f["ruleIds"]==["AI26-INDEPENDENT-DRAWS","MODEL-SEMANTIC"]
    assert f["severity"]=="Warning" and f["minTier"]=="standard"
    assert "profileCellIds" not in f and f["mergedCount"]==2
    assert {r.get("row") for r in f["related"] if r.get("col")==3}>={1,2,3,4,5,6}
