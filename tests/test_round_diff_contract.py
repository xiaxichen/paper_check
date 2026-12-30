"""跨轮复核的 HTTP 验收。使用临时项目、合成文件及内存模型回执。"""
from __future__ import annotations

from collections import Counter
import errno
import os
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_archive_integration import (
    BASE, REPORT, SHEET, Orchestrator, api, contents, fake_profile, review, selection,
    verify_saved, wire, word, workbook,
)
import test_comparison_contract as groups
import test_comparison_recovery as recovery
from server import workspace_archive
from server.ai import material_review, semantic
from server.docxparse import DocxParseEngine

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Mac 工作目录跨轮复核")
DIFF = "/api/round-diff"
EVIDENCE = DIFF + "/evidence"
MAIN = "项目资料/" + REPORT
TABLE = "项目资料/" + SHEET


def manuscript(*, completed=False):
    rows = ["研究编号 CL-101。", "研究结果"]
    if completed:
        rows.append("其中完成研究105例。")
    rows.extend(["本研究共纳入118例受试者。", "入组统计见附表.xlsx。",
                 "研究结论", "本报告仅用于验证审稿工具。"])
    return word("临床试验报告", rows)


def table(value, *, shifted=False, study="CL-101"):
    rows = [["研究编号", "纳入人数（例）"]]
    if shifted:
        rows.append(["PK-202", 221])
    return workbook([*rows, [study, value]])


def run_report(api, key, main, sheet, *, model="server-env", path=REPORT):
    files = {path: main}
    if sheet is not None:
        files[SHEET] = sheet
    catalog = api.commit(api.upload(files), *files)
    refs = [TABLE] if sheet is not None else []
    body = review(catalog, "项目资料/" + path, *refs, request=key, model=model)
    job, = api.send(wire.SUBMIT, body, status=201)["tasks"]
    task = api.start(job)
    assert task["status"] in ("completed", "partial")
    verify_saved(api, task, task["status"])
    return task


def pair(first, second, kind="report"):
    key = "taskId" if kind == "report" else "comparisonId"
    return {"projectId": "alpha", "kind": kind, "beforeId": first[key], "afterId": second[key]}


def compare(api, body, *expected):
    result = api.send(DIFF, body)
    api.check_public(result)
    for key in body:
        assert result[key] == body[key]
    for name in ("before", "after"):
        assert result[name]["id"] == body[name + "Id"]
        assert result[name]["resultId"]
    assert isinstance(result["limitations"], list)
    items = result["items"]
    assert len({i["id"] for i in items}) == len(items)
    assert all(i["reason"] for i in items)
    assert Counter(i["state"] for i in items) == Counter(expected) == Counter(result["counts"])
    return result


def proof(api, body, item, side, index):
    view = api.send(EVIDENCE, dict(body, itemId=item["id"], side=side, index=index))
    api.check_public(view)
    source = [item[side]["source"], *item[side]["related"]][index]
    assert source["locationId"] and source["positionText"]
    assert view["found"] and view["displayText"] and view["excerpt"]
    assert view["reviewExcerpt"] == source["excerpt"]
    assert view["reportPath"] == (source.get("materialPath") or source["reportPath"])
    for key in ("taskId", "documentVersion"):
        assert view[key] == source[key]
    return view


def frozen(api):
    return {root / name: data
            for root in (api.store.snapshots_dir("alpha"), api.store.results_dir("alpha"),
                         api.store.cache_dir("alpha"), api.results, api.materials)
            for name, data in contents(root).items()}


@pytest.mark.parametrize("value,shifted,expected",[
    (108,False,["两轮均有"]),(109,False,["记录变化"]),(118,False,["仅前轮列出"]),
    (109,True,["仅前轮列出","新增"]),(108,True,["仅前轮列出","新增"])])
def test_revision_preserves_evidence_and_does_not_judge_content(api,monkeypatch,value,shifted,expected):
    api.bind()
    model,calls=fake_profile(api,monkeypatch)
    old=run_report(api,"first",manuscript(),table(108),model=model)
    original=frozen(api)
    new=run_report(api,"second",manuscript(),table(value,shifted=shifted),model=model)
    assert old["documentVersion"]!=new["documentVersion"]
    assert len(contents(api.results))==4
    assert all(file.read_bytes()==data for file,data in original.items())
    def unexpected_parse(*args,**kwargs):
        pytest.fail("已完成的历史记录只读")
    monkeypatch.setattr(DocxParseEngine,"parse_document",unexpected_parse)
    monkeypatch.setattr(material_review,"read_material",unexpected_parse)
    count=len(calls)
    api.restart()
    body=pair(old,new)
    result=compare(api,body,*expected)
    assert "已解决" not in str(result["counts"])
    for item in result["items"]:
        for side,task,n in (("before",old,108),("after",new,value)):
            if item[side] is None:
                rejected(api,EVIDENCE,dict(body,itemId=item["id"],side=side,index=1))
                continue
            assert result[side]["documentVersion"]==task["documentVersion"]
            report=proof(api,body,item,side,0)
            sheet=proof(api,body,item,side,1)
            assert "118" in report["excerpt"] and str(n) in sheet["excerpt"]
            cell="B3" if side=="after" and shifted else "B2"
            assert sheet["detail"]["materialPosition"]=="入组统计!"+cell
            assert sheet["reportPath"].endswith(SHEET)
    assert len(calls)==count and api.send(DIFF,body)==result


@pytest.mark.parametrize("gap",["changed-main","removed","limited","wrong-study","missing-attachment","failed"])
def test_lost_or_unmatched_evidence_never_proves_resolution(api,gap):
    api.bind()
    old=run_report(api,"first",manuscript(),table(108))
    new=run_report(api,"second",manuscript(completed=gap=="changed-main"),
                  None if gap=="removed" else table(118,study="AAA" if gap=="wrong-study" else "CL-101"))
    if gap=="missing-attachment":
        from server.material_batches import reference_sources
        src,_=next(reference_sources(api.store,old))
        src.chmod(0o600)
        src.write_bytes(b"broken")
    if gap=="limited":
        oldfile=api.store.results_dir("alpha")/(new["resultId"]+".json")
        import json
        data=json.loads(oldfile.read_bytes())
        data["status"]="partial"
        oldfile.write_text(json.dumps(data))
        with api.store.edit_tasks("alpha") as rows:
            rows[-1]["status"]="partial"
    if gap=="failed":
        with api.store.edit_tasks("alpha") as rows:
            rows[-1]["status"]="failed"
            rows[-1].pop("resultId",None)
    frozen_files=frozen(api)
    data=api.send(DIFF,pair(old,new))
    assert data["items"] and all(row["state"] in ("仅前轮列出","本次未核实") for row in data["items"])
    if gap in ("limited","missing-attachment","failed"):
        assert data["items"][0]["state"]=="本次未核实"
    assert frozen_files==frozen(api)


def test_added_opinion_must_have_an_available_prior_scope(api):
    api.bind()
    first=run_report(api,"a",manuscript(),None)
    second=run_report(api,"b",manuscript(),table(108))
    data=compare(api,pair(first,second),"本次未核实")
    assert data["items"][0]["before"] is None
    assert "108" in proof(api,pair(first,second),data["items"][0],"after",1)["excerpt"]


def rejected(api, route, body, *, anonymous=False):
    code, data = api.send(route, body, headers={"Cookie": ""} if anonymous else None, status=None)
    assert code in ((403,) if anonymous else (400, 403, 404, 409)), (route, code, data)
    assert data["error"]["message"]
    api.check_public(data)
    assert all(marker not in str(data) for marker in ("excerpt", "CL-101", "入组统计!", "LAVENDER"))


def test_round_and_evidence_authorization_is_project_and_path_specific(api):
    """同文件名出现在另一项目、另一目录，错误方向和伪造证据位置均应拒绝。"""
    api.bind()
    main = manuscript()
    old = run_report(api, "first", main, table(108))
    new = run_report(api, "second", main, table(109))
    other = run_report(api, "different", main, table(109), path="另一个研究/" + Path(REPORT).name)
    files = {REPORT: groups.report(175, "LAVENDER"), SHEET: table(179)}
    view = api.send(wire.PREVIEW, wire.payload(files), headers={"X-Papercheck-Project": "beta"})
    catalog = api.send("/api/projects/beta/materials/commit", selection(view, *files))
    foreign = dict(review(catalog, MAIN, TABLE, request="another"), projectId="beta")
    job, = api.send(wire.SUBMIT, foreign, status=201)["tasks"]
    beta = api.send("/api/reviews/start", {"projectId": "beta", "taskId": job["taskId"]})
    assert beta["status"] == "completed"
    body = pair(old, new)
    result = compare(api, body, "记录变化")
    assert "LAVENDER" not in str(result)
    item, = result["items"]
    slot = {"itemId": item["id"], "side": "before", "index": 1}
    snapshots = frozen(api)
    foreign_files = contents(api.other)
    for bad in (pair(new, old), pair(old, old), pair(old, other), pair(old, beta),
                dict(body, projectId="beta"), dict(body, kind="comparison"),
                dict(body, beforeId=old["resultId"]), dict(body, afterId="../foreign")):
        rejected(api, DIFF, bad)
        rejected(api, EVIDENCE, {**bad, **slot})
    rejected(api, DIFF, body, anonymous=True)
    rejected(api, EVIDENCE, {**body, **slot}, anonymous=True)
    for change in ({"side": "wrong"}, {"itemId": "D99"}, {"index": -1}, {"index": 2},
                   {"index": True}, {"index": "0"}, {"locationId": "fake"},
                   {"taskId": beta["taskId"]}, {"reportPath": "fake.docx"}):
        rejected(api, EVIDENCE, {**body, **slot, **change})
    assert "108" in proof(api, body, item, "before", 1)["excerpt"]
    assert contents(api.other) == foreign_files and frozen(api) == snapshots


@pytest.mark.parametrize(("count", "value", "state"), [
    (2, 108, "两轮均有"), (2, 109, "记录变化"), (2, 118, "仅前轮列出"), (10, 118, "仅前轮列出"),
])
def test_group_rounds_bind_each_proof_to_its_own_member(api, monkeypatch, count, value, state):
    """QA-26、27、32。互查重排提交顺序，逐处回看并验证切档与双导出零增量。"""
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    names = [f"研究{i:02}/报告.docx" for i in range(count)]
    paths = ["项目资料/" + name for name in names]
    marks = [f"REPORT{i:02}" for i in range(count)]

    def run(key, n, selected):
        files = {name: groups.report(n if i else 118, marks[i]) for i, name in enumerate(names)}
        catalog = api.commit(api.upload(files), *files)
        body = groups.request(catalog, selected, selected, key=key, model=model)
        batch = api.send(wire.SUBMIT, body, status=201)
        return groups.finish(api, batch, archive="saved")

    prior_tasks, old = run("first", 108, paths)
    old_files = frozen(api)
    next_tasks, new = run("second", value, paths[::-1])
    recorded = frozen(api)
    assert all(recorded[path] == data for path, data in old_files.items())
    n_calls = len(calls)
    assert n_calls == 2 * (2 * count + 1)  # two AI phases per member, plus one group call, per round
    body = pair(old, new, "comparison")
    api.restart()
    result = compare(api, body, state)
    item, = result["items"]
    for side, group, tasks, n in (("before", old, prior_tasks, 108), ("after", new, next_tasks, value)):
        assert result[side]["resultId"] == group["resultId"]
        assert groups.group(api, group["comparisonId"]) == group
        assert len(groups.read_pair(api, group)) == (0 if n == 118 else 1)
        if item[side] is None:
            assert n==118
            continue
        expected = {t["taskId"]: t for t in tasks}
        proofs = [proof(api, body, item, side, i) for i in range(count)]
        assert {p["taskId"] for p in proofs} == set(expected)
        for p in proofs:
            task = expected[p["taskId"]]
            idx = paths.index(task["materials"]["main"])
            assert p["documentVersion"] == task["documentVersion"]
            assert marks[idx] in p["excerpt"] and str(n if idx else 118) in p["excerpt"]
            api.result(task, "standard")
    rejected(api, DIFF, dict(body, projectId="beta"))
    rejected(api, DIFF, pair(new, old, "comparison"))
    rejected(api, EVIDENCE, dict(body, projectId="beta", itemId=item["id"], side="before", index=0))
    assert api.send(DIFF, body) == result
    assert len(calls) == n_calls and frozen(api) == recorded
