"""Cross-chapter retrieval, actual tool delivery and evidence identity in round trips."""
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import json
import sys
from docx import Document
import pytest

sys.path[:0]=[str(Path(__file__).resolve().parents[1]/"papercheck"), str(Path(__file__).resolve().parent)]
from material_cases import word
from test_full_review import MAIN, model, answer, start, prepare
from test_3033_ai_engine import issue, ref
from server.ai import semantic, review_guide, review_skills, review_decisions
from server.ai.units import TextUnit
from server.ai.guidance import REFERENCES
from server.results import query_results
from server.store import Store
from server.exporter import _build_xlsx, _build_docx


def report():
    doc=Document()
    doc.add_heading("主报告",1)
    doc.add_paragraph("最终有效集（版本乙）纳入 118 人。")
    for num in range(1,5):
        doc.add_heading(f"阶段 {num}",1)
        for j in range(18):
            doc.add_paragraph(f"第 {j+1} 项说明。" + "上下文内容。"*54)
    doc.add_heading("附录",1)
    doc.add_paragraph("最终有效集（版本乙）纳入 108 人。")
    buf=BytesIO()
    doc.save(buf)
    return buf.getvalue()


def test_cross_batch_index_is_only_navigation_and_all_claims_have_physical_evidence(tmp_path, model, monkeypatch):
    monkeypatch.setenv("PAPERCHECK_CONTEXT_TOKENS","30000")
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS","6500")
    service,task,scope=prepare(tmp_path,{MAIN:report()})
    assert scope["files"][0]["rows"]==80
    stages=[]
    primary=[]
    def review(body):
        out=answer(body)
        units=body["units"]
        keys={u["id"] for u in units}
        stage=body["targets"][0]["kind"]
        if stage=="main":
            primary.append(keys)
            if "U2" in keys:
                out["assessment"]={"clinicalSkills":["ppk","unrecognized"],
                    "facts":[ref("U2","纳入 118 人",topic="最终有效集人数"),
                             ref("U2","纳入 777 人",topic="错误引文"),
                             ref("U80","纳入 108 人",topic="尚未获准的位置")]}
            return out
        hints=body.get("priorFacts",[])
        assert any(h["quote"]=="纳入 118 人" for h in hints)
        assert not any(h["topic"] in ("错误引文","尚未获准的位置") for h in hints)
        assert "777 人" not in str(body)
        assert all("path" not in hint and "sourceId" not in hint for hint in body["outline"])
        stages.append(body.get("finalSynthesis"))
        if not body.get("finalSynthesis"):
            return out
        target=next(t for t in body["targets"] if "U80" in t["refs"])
        word_id=target["id"]
        if not body.get("lookupResults"):
            out["lookups"]=[{"targetId":word_id,"ids":["U2","U80"]}]
            return out
        assert {"U2","U80"}<={r["id"] for r in units+body["context"]}
        assert body["lookupResults"][0]["ids"]==["U2","U80"]
        issue(out,word_id,ref("U2","纳入 118 人"),"同一分析集、同一版本的人数不同。",
              refs=[ref("U80","纳入 108 人")],skillIds=["ppk"],
              reviewBasis=dict(criterion="最终有效集",alternative="同为版本乙",limitation="需核对最终锁定值。"))
        return out
    model.respond=review
    actual=start(service,task)
    assert any(not item for item in stages) and stages.count(True)==2
    assert not any({"U2","U80"}.issubset(keys) for keys in primary)
    assert actual["status"]=="completed"
    audit=actual["coverage"]["investigation"]
    assert audit["verifiedFacts"]==1 and audit["omittedHints"]==2
    tool,=audit["records"]
    assert tool["count"]==tool["sentCount"]==2 and tool["feedback"]=="sent"
    assert tool["positions"]==["第 2 段","第 80 段"]
    assert actual["coverage"]["clinicalSkills"]==["ppk"]
    opened=query_results(Store(service.store.root),"pilot",actual["taskId"],actual["resultId"],"strict")
    finding,=opened["findings"]
    direct,indirect=opened["contexts"][finding["id"]]
    assert direct["found"] and indirect["found"]
    assert direct["focus"]=="纳入 118 人" and indirect["focus"]=="纳入 108 人"
    for content in (str(list(_build_xlsx(opened).active.values)),
                    " ".join(c.text for r in _build_docx(opened).tables[1].rows for c in r.cells)):
        for text in ("纳入 118 人","纳入 108 人","比较口径","最终有效集","同为版本乙","需核对最终锁定值"):
            assert text in content


def test_tool_resolution_is_not_dispatch_and_repeated_sends_do_not_inflate_the_count():
    attempt=dict(requestBatch=2,lookups=[dict(targetId="U3",status="completed",ids=["U5","U6"])],
                 skills=[dict(status="completed",skills=["ppk"])])
    targets={"U3":[attempt]}
    state={"history":[],"tools":targets,"assessments":[]}
    plan=SimpleNamespace(sources={k:SimpleNamespace(marker=k) for k in ("U5","U6")},
        fragments={"U5":True,"U6":True},marker=lambda k:"第 "+k[1:]+" 段")
    def record():
        cov={}
        review_guide.publish(cov,state,plan,[])
        return cov["investigation"]
    assert record()["pending"]==2 and record()["guidanceReads"]==0
    body=dict(lookupResults=[dict(targetId="U3",ids=["U5"],status="completed")],
              skillResults=[dict(targetId="U3",status="unavailable",cards=[],reason="需分开调取。")])
    def dispatch():
        return review_guide.dispatch({"messages":[{},dict(content=json.dumps(body))]})
    state["history"].append(dict(batch=3,sent=False,toolFeedback=dispatch()))
    assert record()["pending"]==2
    state["history"][-1]["sent"]=True
    limited=record()
    a,b=limited["records"]
    assert a["sentCount"]==1 and a["feedback"]=="partial" and b["status"]=="unavailable"
    assert limited["unavailable"]==2 and limited["guidanceReads"]==limited["pending"]==0
    body["lookupResults"][0]["ids"].append("U6")
    body["skillResults"][0]=dict(status="completed",cards=[{"id":"ppk"}],targetId="U3")
    for batch in (4,5):
        state["history"].append(dict(batch=batch,sent=True,toolFeedback=dispatch()))
    final=record()
    assert final["guidanceReads"]==final["lookups"]==1 and not final["unavailable"]
    assert [r["feedback"] for r in final["records"]]==["sent","sent"]
    assert all(r["sentBatch"]==4 for r in final["records"])


def test_sources_declared_by_a_model_preserve_title_only_as_unverified_text(tmp_path, model):
    service,task,_=prepare(tmp_path,{MAIN:word("临床报告",["请复核统计方法。"])})
    def review(body):
        out=answer(body)
        if body["targets"][0]["kind"]=="main":
            issue(out,"U2",ref("U2","统计方法"),"需要说明方法选择。",
                  references=[dict(kind="domestic",label="国内依据",referenceId=next(iter(REFERENCES)),
                                   sourceRef="https://example.invalid",title="自填的来源")])
        return out
    model.respond=review
    actual=start(service,task)
    view=query_results(service.store,"pilot",actual["taskId"],actual["resultId"],"strict")
    f,=view["findings"]
    note,=f["references"]
    assert note["kind"]=="model" and note["label"]=="模型提及，出处待核"
    assert "sourceRef" not in note and "referenceId" not in note
    for doc in [str(list(_build_xlsx(view).active.values)),
                str([c.text for r in _build_docx(view).tables[1].rows for c in r.cells])]:
        assert "模型提及，出处待核" in doc and "自填的来源" in doc and "国内依据" not in doc
        assert "example.invalid" not in doc


def test_slot_specific_offsets_are_frozen_even_for_repeated_phrases():
    text="完成 7 人，完成 7 人。"
    unit=TextUnit("p",1,1,1,"paragraph",text)
    raw={"U9":(unit,text)}
    def anchor(**cols):
        return semantic._evidence(ref("U9","完成 7 人",**cols),raw)
    pos=text.rindex("完成")
    for value in ({},{"offset":1},{"occurrence":3},{"occurrence":True},{"occurrence":2,"offset":0}):
        with pytest.raises(semantic.EvidenceError):
            anchor(**value)
    assert anchor(occurrence=1)["offset"]==0
    assert anchor(occurrence=2)["offset"]==anchor(offset=pos)["offset"]==pos
    unit.fragment_ranges["U9P2"]=(pos,len(text))
    assert semantic._evidence(ref("U9P2","完成 7 人",offset=0),{"U9P2":(unit,text[pos:])})["offset"]==pos
    ambiguous="172 与 72"
    unit.text=ambiguous
    with pytest.raises(semantic.EvidenceError):
        semantic._evidence(ref("U9","72",occurrence=1),{"U9":(unit,ambiguous)})
    assert semantic._evidence(ref("U9","72",occurrence=2),{"U9":(unit,ambiguous)})["offset"]==6


def test_table_excerpt_never_reanchors_to_another_occurrence_or_another_cell():
    row=TextUnit("r",1,1,1,"table_row","甲 7  乙 7   甲 7",
                 cells=(("p","甲 7"),("q","乙 7   甲 7")),cell_positions={"p":(1,0),"q":(1,1)})
    row.cell_ranges={"p":(0,3),"q":(5,len(row.text))}
    row.fragment_ranges={"U2":(0,len(row.text)),"U2P2":(5,len(row.text))}
    def resolve(key,text,quote,**fields):
        return semantic._evidence(ref(key,quote,**fields),{key:(row,text)})
    assert resolve("U2","乙 7","7",column=2,offset=2)["unitId"]=="q"
    for col,offset in ((1,2),(2,8)):
        with pytest.raises(semantic.EvidenceError):
            resolve("U2","乙 7","7",column=col,offset=offset)
    assert resolve("U2P2",row.text[5:],"7",column=2,occurrence=2)["offset"]==8
    with pytest.raises(semantic.EvidenceError):
        resolve("U2P2",row.text[5:],"7",column=1)


def test_only_explicit_skill_ids_are_carried_across_model_merges():
    catalog=review_skills.catalog()
    assert catalog["revision"]=="3035"
    assert {c["id"] for c in catalog["skills"] if c.get("group")=="clinical"}=={"clinical","er","pbpk","ppk"}
    def make(key,basis,skills):
        return dict(localId=key,source=dict(unitId=key,excerpt="摘要"),related=[],
                    reviewBasis=dict(criterion=basis),skillIds=skills,originalIds=[key],mergedCount=1)
    active={"one":make("one","同一人群",["er"]), "two":make("two","同一时点",["ppk","er"])}
    review_decisions.apply(active,dict(merges=[dict(keepId="one",mergeIds=["two"])],findings=[]))
    assert list(active)==["one"] and active["one"]["skillIds"]==["er","ppk"]
    assert active["one"]["reviewBasis"]=={"criterion":"同一人群\n同一时点"}


def test_failed_operand_can_be_corrected_from_the_same_approved_passage(tmp_path,model):
    # The denominator and numerator are in distant paragraphs of one
    # batch. The second call receives only the relevant target and context.
    lines=["本轮完成率为 98.0%。","逐项说明。","访视记录。","分层说明。","本次重采样 1,000 次。","实际成功 930 次。"]
    service,task,_=prepare(tmp_path,{MAIN:word("核对报告",lines)})
    packets=[]
    def review(body):
        out=answer(body)
        if body["targets"][0]["kind"]!="main":
            return out
        packets.append(body)
        def inputs(key):
            row=next(r for r in body["units"]+body["context"] if r["id"]==key)
            return row["numberInputs"]
        if len(packets)==1:
            assert inputs("U6")==[{"id":"U6","quote":"1,000","value":"1,000","offset":6}]
            out["calculations"]=[dict(targetId="U2",id="rate",operation="percent",digits=1,
                operands=[inputs("U7")[0],ref("U6","一千",value="1000")])]
        elif len(packets)==2:
            assert len(body["targets"])==1 and body["remainingToolRounds"]=={"U2":2}
            failed,=body["calculationResults"]
            assert failed["status"]=="unavailable" and "第 2" in failed["reason"]
            assert "一千" not in str(body)
            assert "1,000"==inputs("U6")[0]["quote"]
            out["calculations"]=[dict(targetId="U2",id="corrected",operation="percent",digits=1,
                operands=[inputs("U7")[0],inputs("U6")[0]])]
        else:
            assert body["remainingToolRounds"]=={"U2":1}
            assert body["calculationResults"][-1]["value"]=="93.0"
            issue(out,"U2",ref("U2","98.0%"),"应核对成功次数及分母。",calculationIds=["corrected"])
        return out
    model.respond=review
    actual=start(service,task)
    assert len(packets)==3 and actual["status"]=="completed"
    finding,=actual["findings"]
    formula,=finding["calculations"]
    assert formula["formula"]=="930 ÷ 1,000 × 100" and formula["value"]=="93.0"
    seen=actual["coverage"]["investigation"]
    assert seen["calculations"]==seen["unavailable"]==1 and seen["pending"]==0
    assert all(item["feedback"]=="sent" for item in seen["records"])


def test_final_tool_round_explicitly_requests_a_decision_and_preserves_uncertainty(tmp_path,model):
    service,task,_=prepare(tmp_path,{MAIN:word("试验",["记录有待核对。"])})
    left=[]
    def review(body):
        out=answer(body)
        if body["targets"][0]["kind"]!="main":
            return out
        count=body.get("remainingToolRounds",{}).get("U2",3)
        left.append(count)
        if count:
            out["lookups"]=[dict(targetId="U2",query=f"缺失说明{count}")]
        else:
            out["receipts"][0].update(verdict="uncertain",reason="当前资料未记录相关说明。")
        return out
    model.respond=review
    actual=start(service,task)
    assert left==[3,2,1,0]
    assert actual["status"]=="partial" and not actual["findings"]
    assert actual["coverage"]["fullReview"]["groups"]["main"]["confirmed"]==1
    assert actual["coverage"]["investigation"]["unavailable"]==3


def test_prelabelled_numbers_fit_their_own_budget_and_exclude_partial_context():
    a=TextUnit("p",1,1,1,"paragraph","完成 7 人。"*250)
    sources={"U1":(a,a.text),"U2":(a,"完成 7 人。")}
    for budget in (90,220,440,750):
        body={"units":[dict(id="U1",text=a.text)],"context":[dict(id="U2",text="完成 7 人。",excerpt=True)]}
        def size():
            return len(json.dumps(json.dumps(body,ensure_ascii=False,separators=(",",":")),ensure_ascii=False).encode())
        before=size()
        review_guide.number_inputs(body,sources,budget,True)
        assert size()-before<=budget
        assert "numberInputs" not in body["context"][0]
        for argument in body["units"][0].get("numberInputs",[]):
            assert a.text[argument["offset"]]=="7"
        if budget==750:
            assert len(body["units"][0]["numberInputs"])>1


def test_one_unassigned_tool_request_does_not_repeat_the_whole_unbound_batch(tmp_path,model):
    service,task,_=prepare(tmp_path,{MAIN:word("检查",["一组。","二组。","三组。"])})
    groups=[]
    def review(body):
        out=answer(body)
        if body["targets"][0]["kind"]=="main":
            groups.append([r["id"] for r in body["targets"]])
            if len(groups)==1:
                out["lookups"]=[dict(targetId="U9999",query="一组")]
            else:
                assert not body.get("lookupResults")
                assert all("targets.id" in text for text in body["validationFeedback"].values())
        return out
    model.respond=review
    actual=start(service,task)
    assert groups==[["U1","U2","U3","U4"],["U1","U2"],["U3","U4"]]
    assert actual["status"]=="completed" and not actual["findings"]
    assert not actual["coverage"]["investigation"]["lookups"]
