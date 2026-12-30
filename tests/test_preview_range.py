"""Follow a Word quotation through subsequent pages and keep its version pinned."""
from pathlib import Path
import json
import sys

from docx import Document
import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"papercheck"))
from server.browser import _fixed_pages, evidence
from server.position import format_location
from read_3033_config_fixture import review_model, paragraph_opinion
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store
from server.orchestrator import Orchestrator


def pages(tmp_path,count=4):
    base = tmp_path/"review-layout"
    base.mkdir()
    for number in range(1,count+1):
        view={"page":number,"version":"v","count":count,"lines":[
            {"text":"数据列","kind":"header" if number==1 else "continued-header"},
            {"text":"正文首行","kind":"row"},{"text":"正文次行","kind":"row"}]}
        (base/f"{number}.json").write_text(json.dumps(view))
    return base


def test_range_preserves_every_page_without_polluting_cache(tmp_path):
    pages(tmp_path)
    point={"page":1,"line":3,"endPage":4,"endLine":2}
    cache={}
    data=_fixed_pages(tmp_path,"v",point,cache)
    assert format_location({"preview":point})=="固定预览第1页第3行至第4页第2行"
    assert [x["page"] for x in data["continuationPages"]]==[2,3,4]
    assert all(x["lines"][0]["kind"]=="continued-header" for x in data["continuationPages"])
    for i in (1,2,3,4):
        single=_fixed_pages(tmp_path,"v",{"page":i,"line":2},cache)
        assert "continuationPages" not in single
    assert len(cache)==4


@pytest.mark.parametrize("patch",[
    {"version":"another-task"},{"lines":[]},{"page":4},{"lines":[{},{}]},
    {"lines":[{"text":123}]},{"count":18},{"count":"four"}])
def test_malformed_intermediate_page_is_not_a_valid_shorter_preview(tmp_path,patch):
    root=pages(tmp_path)
    p=root/"2.json"
    p.write_text(json.dumps({**json.loads(p.read_bytes()),**patch}))
    with pytest.raises(ValueError):
        _fixed_pages(tmp_path,"v",{"page":1,"line":2,"endPage":3,"endLine":3},{})


@pytest.mark.parametrize("crumb",[
    {"page":0,"line":1},{"page":1,"line":0},{"page":"../test","line":1},
    {"page":1,"line":2,"endLine":1},{"page":2,"line":1,"endPage":1,"endLine":3},
    {"page":1,"line":2,"endPage":3},{"page":1,"line":4,"endLine":4},
    {"page":1,"line":1,"endPage":2,"endLine":8},{"page":1,"line":False},
    {"page":1,"line":3,"endPage":500000,"endLine":1}])
def test_bad_ranges_and_upper_bound(tmp_path,crumb):
    pages(tmp_path)
    with pytest.raises((ValueError,OverflowError)):
        _fixed_pages(tmp_path,"v",crumb,{})


def test_preview_range_rejects_symlink_for_middle_page(tmp_path):
    base=pages(tmp_path)
    p=base/"2.json"
    p.rename(tmp_path/"actual.json")
    p.symlink_to(tmp_path/"actual.json")
    with pytest.raises(ValueError):
        _fixed_pages(tmp_path,"v",{"page":1,"line":2,"endPage":3,"endLine":3},{})


def test_real_preview_range_when_reopened_and_missing_page(tmp_path):
    doc=Document()
    doc.add_paragraph("本研究采用采用平行设计。"+"对照组资料保存在项目内。"*300)
    src=tmp_path/"sample.docx"
    doc.save(src)
    store=Store(tmp_path/"scratch")
    svc=SnapshotService(store)
    svc.create_project("sample")
    repo=ResultService(store)
    with review_model(paragraph_opinion("本研究采用采用平行设计。")) as model:
        request,_=svc.create_review("sample","only",str(src),model)
        task=Orchestrator(store,repo).start_review("sample",request["taskId"])
    assert task["status"]=="completed"
    finding=next(f for f in task["findings"] if f["ruleId"]=="MODEL-REVIEW")
    version=task["documentVersion"]
    selection={"projectId":["sample"],"resultId":[task["resultId"]],"documentVersion":[version],
               "findingId":[finding["id"]]}
    def open_proof():
        return evidence(store,ResultService(store),task["taskId"],selection)["source"]
    first=open_proof()
    assert first["reviewPage"]["continuationPages"][0]["page"]==2
    assert "至第 " in first["displayText"] and not first.get("previewWarning")
    assert "至第" in finding["source"]["positionText"]
    assert open_proof()==first
    p=store.cache_dir("sample")/version/"review-layout"/"2.json"
    p.rename(p.with_name("unavailable-2.json"))
    fallback=open_proof()
    assert fallback["isFallback"] and "固定预览" in fallback["previewWarning"]
    assert "reviewPage" not in fallback and "preview" not in fallback["detail"]
    assert fallback["reviewExcerpt"]==first["reviewExcerpt"]
    assert "固定预览" not in fallback["displayText"]
