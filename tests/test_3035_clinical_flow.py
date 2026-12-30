"""End-to-end protocol checks, using the real 3035 engine and a scripted reply.

These cases distinguish a discrepancy from a plausible counterexample. The
fixture's verdict is deliberate. No test judges a real subject or calls a model.
"""
from __future__ import annotations

from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import sys
import pytest
from docx import Document
from openpyxl import load_workbook

sys.path[:0]=[str(Path(__file__).parents[1]/"papercheck"),str(Path(__file__).parent)]
from material_cases import word
from test_full_review import MAIN, model, prepare, start, answer
from server import adapters
from server.ai.clinical_review import catalog
from server.ai.guidance import REFERENCES
from server.exporter import _build_docx,_build_xlsx
from server.results import query_results


# Each scenario uses the same opening statement, with one controlled variation
# in the later supporting statement. The model, not the app, chooses an outcome.
PAIRS=[
    ("clinical","NMPA-2019-88","ICH-E3","受试者去向",
     "本试验共随机 118 人。",
     "随机人数总计 108 人，各组汇总亦为 108 人。",
     "随机 118 人，其中 10 人未给药，安全性集共 108 人。",
     "两处都指本次随机人数，需核实汇总时纳入的人群。"),
    ("ppk","CDE-2020-63-POP","FDA-POP-2022","建模数据核对",
     "最终 PopPK 数据集纳入 108 名受试者和 900 条浓度观测。",
     "附录中同一模型的最终纳入量为 108 条浓度观测。",
     "纳入 108 人，排除记录核实后最终使用 900 条观测。",
     "同一最终模型的观测记录数表述不一，需区分人数和浓度记录数。"),
    ("pbpk","CDE-2020-59-MIDD","EMA-PBPK-2018","独立验证",
     "成人 PBPK 模型使用独立数据集验证。",
     "验证与参数优化使用的是完全相同的资料与记录。",
     "验证数据来自同一研究的预留分组，未参与参数优化。",
     "验证记录与优化记录重合，需要核实独立验证的依据。"),
    ("er","CDE-2025-29-ER","FDA-ER-2003","暴露与效应时间窗",
     "报告将观察到的暴露关系描述为第 4 周事件的确定原因。",
     "该暴露指标取自第 12 周事件发生后的调整值。",
     "分析记录为事件发生前的暴露，仅支持观察性关联。",
     "两处时间窗和推断强度存在差异，需核查事件后调整和潜在混杂。")
]


def exported(data):
    stream=BytesIO()
    book=_build_xlsx(data)
    try:
        book.save(stream)
    finally:
        book.close()
    saved=load_workbook(stream,read_only=True)
    try:
        header=next(r for r in saved.active.values if r[0]=="序号")
        labels=next(r[6] for r in saved.active.values if str(r[0])==str(data['findings'][0]["id"]))
    finally:
        saved.close()
    doc=BytesIO()
    _build_docx(data).save(doc)
    table=Document(doc).tables[1]
    assert tuple(c.text for c in table.rows[0].cells)==header
    assert table.rows[1].cells[6].text==labels
    return labels


@pytest.mark.parametrize("scenario", PAIRS, ids=[p[0]for p in PAIRS])
@pytest.mark.parametrize("conflict",[False,True],ids=["counterexample","review"])
def test_scoped_card_read_does_not_make_a_local_decision(tmp_path,monkeypatch,model,scenario,conflict):
    key,primary,extra,category,first,positive,control,reason=scenario
    # The association-vs-causation control also needs a suitably qualified
    # opening statement. Otherwise the counterexample itself would conflict.
    if key=="er" and not conflict:
        first="通过观察性资料探索暴露与第 4 周事件的关联。"
    second=positive if conflict else control
    systems=[]
    original=adapters.LocalModelGateway.complete
    def intercept(self,config,payload):
        systems.append(payload["messages"][0]["content"])
        return original(self,config,payload)
    monkeypatch.setattr(adapters.LocalModelGateway,"complete",intercept)
    def respond(packet):
        data=answer(packet)
        stage=packet["targets"][0]["kind"]
        if stage=="main" and not packet.get("skillResults"):
            data["skillRequests"]=[{"targetId":"U2","skills":[key]}]
            data["lookups"]=[{"targetId":"U2","ids":["U3"]}]
        elif stage=="main":
            data["assessment"]={"clinicalSkills":[key],"reason":"合成材料的口径与研究范围核对。"}
            if conflict:
                data["receipts"][0]["verdict"]="issue"
                data["findings"]=[{"targetId":"U2","category":category,"severity":"Warning",
                    "minTier":"standard","skillIds":[key],"referenceIds":[primary,extra,primary],
                    "source":{"id":"U2","quote":first},"related":[{"id":"U3","quote":second}],
                    "reason":reason,"checkedScope":["研究正文及附录"],"reviewBasis":{
                        "criterion":"对照原文中描述的研究对象与方法。",
                        "alternative":"已核对报告提供的差异解释。","limitation":"仍需核查原始记录。"}}]
        return data
    model.respond=respond
    service,t,_=prepare(tmp_path,{MAIN:word("合成验收输入",[first,second])})
    done=start(service,t)
    assert done["status"]=="completed"
    assert len(model.requests)==3
    assert [len(r["targets"])for r in model.requests]==[3,1,1]
    assert model.requests[1]["targets"][0]["id"]=="U2"
    assert first in str(model.requests[1]["units"]) and second in str(model.requests[1]["context"])
    batch,=model.requests[1]["skillResults"]
    assert batch["status"]=="completed" and batch["targetId"]=="U2"
    card,=batch["cards"]
    assert card["id"]==key and primary in card["referenceIds"]
    assert "skillRequests" in systems[0] and "skillResults" in systems[1]
    assert primary in systems[-1]
    assert not any("https://" in s or "/Users/" in s for s in systems)
    assert all("sourceRef" not in json.dumps(r,ensure_ascii=False) for r in model.requests)
    assert done['coverage']["clinicalSkills"]==[key]
    assert done['coverage']["investigation"]["guidanceReads"]==1
    listed=next(r for r in done["coverage"]["reviewSkills"]["skills"] if r["id"]==key)
    assert listed["status"]=="selected" and listed["findingCount"]==int(conflict)
    assert {r["referenceId"]for r in listed["references"]}==set(card["referenceIds"])
    assert not done['coverage']["fullReview"]["gaps"]
    service.store.load_tasks("pilot")
    args=(service.store, "pilot", done["taskId"], done['resultId'])
    assert query_results(*args,"relaxed")["findings"]==[]
    strict=query_results(*args,"strict")
    assert strict["findingsCount"]==int(conflict)
    assert strict["reviewSummary"]["formalLocal"]==0
    if not conflict:
        assert done["findings"]==[]
        return
    current,=strict["findings"]
    assert current["severity"]=="Warning" and current["minTier"]=="standard"
    assert current["skillIds"]==[key]
    assert current["source"]["excerpt"]==first
    assert current["related"][0]["excerpt"]==second
    assert all(c["found"] for c in strict['contexts'][current["id"]])
    assert [r["referenceId"]for r in current["references"]]==[primary,extra]
    assert [r["label"]for r in current["references"]]==["国内依据","国际补充依据"]
    labels=exported(strict)
    for cite in current["references"]:
        assert all(cite[name] in labels for name in ("title","version","section","relevance"))
    assert "国内依据" in labels and "国际补充依据" in labels
    old=deepcopy(current['references'])
    monkeypatch.setitem(REFERENCES[primary],"version","DIFFERENT_EDITION")
    replay=query_results(*args,"standard")
    assert replay["findings"][0]["references"]==old
    assert "DIFFERENT_EDITION" not in exported(replay)
    assert len(model.requests)==3


def test_innocuous_nonclinical_report_and_request_only_do_not_select_a_clinical_method(tmp_path,model):
    def respond(packet):
        data=answer(packet)
        if len(model.requests)==1:
            data["skillRequests"]=[{"targetId":"U2","skills":["clinical"]}]
        return data
    # A coincidental acronym in a title is not a model declaration of study type.
    model.respond=respond
    service,t,_=prepare(tmp_path,{MAIN:word("PPK 设备型号",["工程质量核查。"])})
    done=start(service,t)
    assert done["status"]=="completed" and not done["findings"]
    assert "clinicalSkills" not in done["coverage"]
    assert done["coverage"]["investigation"]["guidanceReads"]==1
    assert not any(r.get("id") in {c["id"]for c in catalog()} for r in
                   done["coverage"].get("reviewSkills",{}).get("skills",[]))


def test_unknown_reference_is_unavailable_and_never_shown_as_an_authority(tmp_path,model):
    def respond(packet):
        data=answer(packet)
        if len(model.requests)==1:
            data["skillRequests"]=[{"targetId":"U2","skills":["foreign-prompt"]}]
        return data
    model.respond=respond
    service,t,_=prepare(tmp_path,{MAIN:word("普通报告",["检索资料应限本轮。"])})
    done=start(service,t)
    assert done["status"]=="completed"
    read,=model.requests[1]["skillResults"]
    assert read["status"]=="unavailable" and read["cards"]==[]
    assert "foreign-prompt" not in str(read)
    assert "clinicalSkills" not in done["coverage"]
    assert done["coverage"]["investigation"]["unavailable"]==1
