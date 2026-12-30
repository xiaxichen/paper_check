"""Cross-round evidence uses the frozen member, cell coordinate and verbatim quotation."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
import sys

import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT/"papercheck"),str(ROOT/"tests")]
import chat_review_fixture as fixed
from material_cases import word, workbook, envelope
from test_material_review import Wire
from server import adapters
from server.chat_evidence import Evidence
from server.locator import load_locator_index
from server.material_batches import MaterialBatches
from server.models import ApiError
from server.office_preview import preview
from server.orchestrator import Orchestrator
from server.review_scope import scope
from server.round_diff import round_diff
from server.round_evidence import evidence_for
from server.snapshot import SnapshotService
from server.store import Store,read_json,atomic_write_json


CELL="实收 108 人。"
POS="入组统计!B2"


@pytest.fixture
def rounds(tmp_path,monkeypatch):
    monkeypatch.setenv("HOME",str(tmp_path))
    monkeypatch.setattr(adapters,"_profiles",{})
    profile=fixed.profile()
    store=Store(tmp_path/"store")
    service=SnapshotService(store)
    service.create_project("pilot")
    def pair(*,quote="108 人",column=2,single=False,repeat=False,sheet_primary=False):
        files={"合成报告.docx":word("报告",["全组入组 118 人。"]),
               "数据表.xlsx":workbook([["组别","人数","完成"],["" if single else "全组",CELL,CELL if repeat else ""]])}
        batches=MaterialBatches(service)
        try:
            view=batches.preview(Wire(envelope(files,"zip")))
            body=dict(projectId="pilot",requestId="first",modelConfigId=profile,
                      previewId=view["previewId"],fingerprint=view["fingerprint"],
                      plans=[{"main":"合成报告.docx","references":["数据表.xlsx"],"modelCallLimit":"all"}])
            task,=batches.submit(body)[0]["tasks"]
        finally:
            batches.close()
        def script(gateway,identifier,payload):
            packet=fixed.read_packet(payload)
            if packet["targets"][0]["kind"]!="relation":
                return fixed.reply(packet)
            ref={"id":"M1R2","quote":quote}
            if column is not None:
                ref["column"]=column
            main={"id":"U2","quote":"入组 118 人"}
            mentions=[ref,{"id":"M1R2","column":1,"quote":"全组"},main] if sheet_primary else [main,ref]
            item=fixed.issue("前后矛盾",*mentions,targetId="R1_2",severity="Error",reason="合成记录需核实。")
            return fixed.reply(packet,issues=["R1_2"],findings=[item])
        def run(t):
            args={"projectId":"pilot","taskId":t["taskId"],"includeHidden":False}
            auth=scope(service,args)
            scope(service,{**args,"fingerprint":auth["fingerprint"]},authorize=True)
            with monkeypatch.context() as test:
                test.setattr(adapters.LocalModelGateway,"complete",script)
                return Orchestrator(store).start_review("pilot",t["taskId"])
        first=run(task)
        second=run(service.recheck_review("pilot",first["taskId"],first["resultId"],
                                          first["documentVersion"],"second",profile,"all")[0])
        query=dict(projectId="pilot",kind="report",beforeId=first["taskId"],afterId=second["taskId"])
        monkeypatch.setattr(adapters.LocalModelGateway,"complete",lambda *_:pytest.fail("Unexpected model call"))
        return store,first,second,query
    return pair


def snapshot(store):
    return {p:sha256(p.read_bytes()).digest() for p in store.root.rglob("*") if p.is_file()}


def proof(store,query,item,side):
    return round_diff(store,{**query,"itemId":item["id"],"side":side,"index":1},evidence=True)


@pytest.mark.parametrize("quote,column,single,repeat",[
    (CELL,2,False,False),("108 人",2,False,False),("108",2,False,False),
    (CELL,2,True,False),("108 人",2,True,False),
    ("108 人",2,False,True),("108 人",3,False,True),
])
def test_exact_sheet_path_and_cell_quote_through_both_rounds(rounds,quote,column,single,repeat):
    store,before,after,query=rounds(quote=quote,column=column,single=single,repeat=repeat)
    start=snapshot(store)
    item,=round_diff(store,query)["items"]
    assert item["state"]=="两轮均有"
    position=POS if column==2 else "入组统计!C2"
    for side,task in (("before",before),("after",after)):
        detail=proof(store,query,item,side)
        assert detail["found"] and detail["reviewExcerpt"]==quote and detail["excerpt"]==CELL
        assert detail["detail"]["materialPosition"]==position
        assert detail["documentVersion"]==task["documentVersion"]
        source=item[side]["related"][0]
        assert source["locationId"]==detail["locationId"] and source["materialPosition"]==position
        exact=Evidence(store,task).view(original=source)
        assert exact["found"] and exact["excerpt"]==quote and exact["position"]==position
        office=preview(store,{k:task[k] for k in ("projectId","taskId","documentVersion","resultId")}
                       |{"locationId":source["locationId"]})
        assert office["focusedText"]==CELL and office["focusLabel"]==position
    assert item["before"]["related"][0]["locationId"]!=item["after"]["related"][0]["locationId"]
    assert snapshot(store)==start


def test_repeated_value_missing_column_stays_unassigned(rounds):
    store,before,after,query=rounds(repeat=True,column=None)
    for task in (before,after):
        assert not task["findings"]
        audit=task["coverage"]["fullReview"]["candidates"]
        assert any(c["code"]=="column" for c in audit)
    assert not round_diff(store,query)["items"]


def test_archived_single_cell_label_remains_readable_without_rewriting_old_index(rounds):
    store,first,second,query=rounds(single=True)
    # Simulate an older issued list in which an identical cell and row
    # address had been associated with the header-labelled row ID.
    index=load_locator_index(store,"pilot",first["documentVersion"])
    original,= [u for u in index.units if u.materialPosition==POS and u.excerpt=="人数="+CELL]
    path=store.results_dir("pilot")/(first["resultId"]+".json")
    data=read_json(path)
    data["findings"][0]["related"][0].update(locationId=original.locationId,unitId=original.locationId)
    atomic_write_json(path,data)
    start=snapshot(store)
    item,=round_diff(store,query)["items"]
    assert item["state"]=="两轮均有"
    previous=proof(store,query,item,"before")
    assert previous["found"] and previous["reviewExcerpt"]=="108 人" and previous["detail"]["materialPosition"]==POS
    assert proof(store,query,item,"after")["found"] and snapshot(store)==start


@pytest.mark.parametrize("damage",["wrong-column","same-text-other-id","wrong-version","missing-file",
                                   "locator-position","locator-version","locator-content","parse-owner","clipped-value","missing-path"])
def test_wrong_member_coordinates_are_not_rescued_by_repeated_text(rounds,damage):
    store,first,second,query=rounds(repeat=True)
    folder=store.cache_dir("pilot")/first["documentVersion"]
    file=store.results_dir("pilot")/(first["resultId"]+".json")
    saved=read_json(file)
    slot=saved["findings"][0]["related"][0]
    if damage=="wrong-column":
        slot["materialPosition"]="入组统计!C2"
    elif damage=="same-text-other-id":
        index=load_locator_index(store,"pilot",first["documentVersion"])
        other=next(u for u in index.units if u.materialPosition=="入组统计!C2")
        slot.update(locationId=other.locationId,unitId=other.locationId)
    elif damage=="wrong-version":
        foreign=second["findings"][0]["related"][0]
        slot.update(locationId=foreign["locationId"],unitId=foreign["unitId"])
    elif damage=="missing-file":
        from server.material_batches import reference_sources
        path,_=next(reference_sources(store,first))
        path.unlink()
    elif damage.startswith("locator-"):
        path=folder/"locator-index.json"
        raw=read_json(path)
        unit=next(u for u in raw["units"] if u["locationId"]==slot["locationId"])
        if damage=="locator-position":
            unit["materialPosition"]=slot["materialPosition"]="入组统计!C2"
        elif damage=="locator-version":
            unit["documentVersion"]=second["documentVersion"]
        else:
            unit["excerpt"]="伪造数字，实收 108 人。"
        atomic_write_json(path,raw)
    elif damage=="parse-owner":
        path=folder/"parse-index.json"
        atomic_write_json(path,{**read_json(path),"taskId":second["taskId"]})
    elif damage=="clipped-value":
        slot["excerpt"]="08 人"
    else:
        slot.pop("materialPath")
    atomic_write_json(file,saved)
    frozen=snapshot(store)
    diff=round_diff(store,query)
    item=next(i for i in diff["items"] if i["before"])
    assert item["state"]=="本次未核实"
    assert not proof(store,query,item,"before")["found"]
    assert not evidence_for(store,first,slot)["found"]
    assert snapshot(store)==frozen


@pytest.mark.parametrize("key",["projectId","taskId","documentVersion","resultId","sourceSha256"])
def test_recorded_owner_mismatch_is_not_overwritten_on_open(rounds,key):
    store,first,second,query=rounds()
    file=store.results_dir("pilot")/(first["resultId"]+".json")
    saved=read_json(file)
    saved["findings"][0]["related"][0][key]="foreign"
    atomic_write_json(file,saved)
    with pytest.raises(ApiError):
        round_diff(store,query)



def test_material_as_primary_ref_opens_the_right_workbook(rounds):
    store,old,new,query=rounds(sheet_primary=True)
    assert not new["findings"][0]["source"].get("reportPath")
    # An older attachment-first opinion could carry a redundant primary
    # manuscript label. Keep its selected spreadsheet as the viewer target.
    file=store.results_dir("pilot")/(old["resultId"]+".json")
    data=read_json(file)
    data["findings"][0]["source"]["reportPath"]="合成报告.docx"
    atomic_write_json(file,data)
    item,=round_diff(store,query)["items"]
    assert item["state"]=="两轮均有"
    for side in ("before","after"):
        primary=item[side]["source"]
        assert (primary.get("reportPath") or primary["materialPath"])=="数据表.xlsx"
        detail=round_diff(store,{**query,"itemId":item["id"],"side":side,"index":0},evidence=True)
        assert detail["found"] and detail["reportPath"]=="数据表.xlsx"
        assert detail["detail"]["materialPosition"]==POS and detail["reviewExcerpt"]=="108 人"
