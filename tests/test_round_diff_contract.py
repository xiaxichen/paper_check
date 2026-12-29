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


def run_report(api, key, main, sheet, *, model="rules-only", path=REPORT):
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


@pytest.mark.parametrize(("value", "shifted", "state"), [
    (118, False, "已解决"), (109, False, "证据变化"), (109, True, "证据变化"),
    (108, True, "证据变化"),
])
def test_revision_recovers_both_cells_and_the_original_report(api, monkeypatch, value, shifted, state):
    """QA-26、27、32。改值、插行后重启，从两轮历史分别回到当时的格址。"""
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    main = manuscript()
    old = run_report(api, "first", main, table(108), model=model)
    original = frozen(api)
    initial_calls = len(calls)
    new = run_report(api, "second", main, table(value, shifted=shifted), model=model)
    n_calls = len(calls)
    assert 0 < initial_calls < n_calls
    assert old["documentVersion"] != new["documentVersion"]
    assert len(contents(api.results)) == 4
    current = frozen(api)
    assert all(current[path] == data for path, data in original.items())

    def unexpected_parse(*args, **kwargs):
        pytest.fail("历史对照应使用已保存的审查结果和定位索引")

    monkeypatch.setattr(DocxParseEngine, "parse_document", unexpected_parse)
    monkeypatch.setattr(material_review, "read_material", unexpected_parse)
    api.restart()
    tasks = {t["taskId"]: t for t in api.send(BASE + "/history")["history"]}
    body = pair(tasks[old["taskId"]], tasks[new["taskId"]])
    result = compare(api, body, state)
    item, = result["items"]
    if state == "证据变化":
        assert "仍" in item["reason"] and item["after"]["ruleId"] == "MATERIAL-VALUE"
    for side, task, n, path, cell in (
        ("before", old, 108, TABLE, "B2"),
        ("after", new, value, "项目资料/修订版 2/" + SHEET, "B3" if shifted else "B2"),
    ):
        for key in ("documentVersion", "resultId", "status"):
            assert result[side][key] == task[key]
        assert len(api.result(task, "standard")["findings"]) == (0 if n == 118 else 1)
        report = proof(api, body, item, side, 0)
        sheet = proof(api, body, item, side, 1)
        for p in (report, sheet):
            assert p["taskId"] == task["taskId"] and p["documentVersion"] == task["documentVersion"]
        assert report["reportPath"] == MAIN and "118" in report["excerpt"]
        assert sheet["reportPath"] == path and sheet["detail"]["materialPath"] == path
        assert sheet["displayText"] == f"{path} · 入组统计!{cell}"
        assert f"纳入人数（例）={n}" in sheet["excerpt"] and "CL-101" in sheet["excerpt"]
    assert api.send(DIFF, body) == result
    assert len(calls) == n_calls and frozen(api) == current


@pytest.mark.parametrize("changed", ["paragraph", "adjacent-cell"])
def test_new_completion_precedes_the_original_enrollment_finding(api, changed):
    """QA-28。入组人数从清单第一条变为第二条，完成人数独立计入新增。"""
    api.bind()

    def sheet(n):
        return workbook([["研究编号", "纳入人数（例）", "完成研究人数（例）"], ["CL-101", 108, n]])

    adjacent = changed == "adjacent-cell"
    old = run_report(api, "first", manuscript(completed=adjacent), sheet(105 if adjacent else 100))
    new = run_report(api, "second", manuscript(completed=True), sheet(100))
    prior, = api.result(old)["findings"]
    added, carried = api.result(new)["findings"]
    assert "完成" in added["source"]["excerpt"]
    assert prior["source"]["excerpt"] == carried["source"]["excerpt"]
    body = pair(old, new)
    result = compare(api, body, "仍存在", "新增")
    items = {i["state"]: i for i in result["items"]}
    assert items["新增"]["before"] is None
    for state, side, finding, cell in (("仍存在", "before", prior, "B2"),
                                        ("仍存在", "after", carried, "B2"),
                                        ("新增", "after", added, "C2")):
        item = items[state]
        assert item[side]["source"]["excerpt"] == finding["source"]["excerpt"]
        assert proof(api, body, item, side, 1)["displayText"].endswith("入组统计!" + cell)


@pytest.mark.parametrize(("first", "second", "state"), [
    ("截至2025年1月1日。", "截至2025年2月1日。", "本次未核实"),
    ("数据版本 V1", "数据版本 V2", "本次未核实"),
    ("排版版本 V1", "排版版本 V2", "已解决"),
], ids=["cutoff", "data-version", "layout-only"])
def test_cutoff_and_data_version_in_separate_paragraph(api, first, second, state):
    """QA-29。区分上一段中的统计时点、数据版本与排版版次。"""
    api.bind()

    def report(scope):
        return word("临床试验报告", ["研究编号 CL-101。", scope, "本研究共纳入118例受试者。",
                                    "入组统计见附表.xlsx。"])

    old = run_report(api, "first", report(first), table(109))
    new = run_report(api, "second", report(second), table(118))
    body = pair(old, new)
    item, = compare(api, body, state)["items"]
    assert "109" in proof(api, body, item, "before", 1)["excerpt"]


@pytest.mark.parametrize(("n", "state"), [(108, "仍存在"), (109, "证据变化")])
def test_legacy_result_without_value_scope_stays_read_only_and_counts_once(api, monkeypatch, n, state):
    """旧版意见缺少结构化口径时，仅在能唯一对应时匹配，避免同一问题重复计数。"""
    api.bind()
    main = manuscript()
    run = material_review.MaterialReview._local

    def legacy(runner):
        run(runner)
        for issue in runner.local.findings:
            issue.pop("valueScope", None)
            for source in (issue["source"], *issue["related"]):
                source.pop("checkedValue", None)

    with monkeypatch.context() as patch:
        patch.setattr(material_review.MaterialReview, "_local", legacy)
        old = run_report(api, "old-format", main, table(108))
    assert not api.result(old)["findings"][0].get("valueScope")
    saved = frozen(api)
    new = run_report(api, "second", main, table(n))
    api.restart()
    body = pair(old, new)
    result = api.send(DIFF, body)
    item, = result["items"]
    assert item["state"] in (state, "本次未核实")
    assert sum(result["counts"].values()) == 1 and result["counts"][item["state"]] == 1
    assert "108" in proof(api, body, item, "before", 1)["excerpt"]
    if item["state"] == state:
        assert f"纳入人数（例）={n}" in proof(api, body, item, "after", 1)["excerpt"]
    assert all(path.read_bytes() == data for path, data in saved.items())


@pytest.mark.parametrize("baseline", ["without-sheet", "partial", "complete"])
def test_new_requires_a_comparable_previous_round(api, monkeypatch, baseline):
    """前轮缺附件或仅核到表头时，保留本轮命中的冲突并说明前轮覆盖缺口。"""
    api.bind()
    main = manuscript()
    with monkeypatch.context() as patch:
        if baseline == "partial":
            patch.setattr(material_review, "_MAX_ROWS", 1)
        sheet = None if baseline == "without-sheet" else table(118)
        old = run_report(api, "first", main, sheet)
    assert not api.result(old)["findings"]
    new = run_report(api, "second", main, table(108))
    body = pair(old, new)
    state = "新增" if baseline == "complete" else "本次未核实"
    item, = compare(api, body, state)["items"]
    assert item["before"] is None and item["after"]["ruleId"] == "MATERIAL-VALUE"
    assert "108" in proof(api, body, item, "after", 1)["excerpt"]
    rejected(api, EVIDENCE, dict(body, itemId=item["id"], side="before", index=0))


@pytest.mark.parametrize("gap", ["removed", "limited", "wrong-study", "budget"])
def test_missing_coverage_keeps_the_old_conflict_open(api, monkeypatch, gap):
    """QA-29、32。缺附件、限读、换研究或用尽批次时仍可回看旧证据。"""
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    main = manuscript()
    old = run_report(api, "first", main, table(108), model=model)
    previous = len(calls)
    sheet = table(118)
    if gap == "removed":
        sheet = None
    elif gap == "limited":
        # 仅读到第一行表头，快照中的实际人数仍为 118。
        monkeypatch.setattr(material_review, "_MAX_ROWS", 1)
    elif gap == "wrong-study":
        sheet = table(118, study="PK-202")
    else:
        monkeypatch.setattr(semantic, "_MAX_BATCH_UNITS", 1)
        main = word("临床试验报告", ["研究编号 CL-101。", "本研究共纳入118例受试者。",
                                    *[f"访视编号 {n} 日程说明见下文。" for n in range(30)]])
    new = run_report(api, "second", main, sheet, model=model)
    coverage = new["coverage"]
    if gap == "limited":
        assert coverage["materials"]["limited"] and not coverage["materials"]["checked"]
    if gap == "budget":
        assert new["status"] == "partial"
        assert len(calls) - previous == 24 and "上限" in coverage["modelReview"]["reason"]
    n_calls = len(calls)
    body = pair(old, new)
    api.restart()
    result = compare(api, body, "本次未核实")
    item, = result["items"]
    assert item["before"]["ruleId"] == "MATERIAL-VALUE"
    assert "108" in proof(api, body, item, "before", 1)["excerpt"]
    assert api.send(DIFF, body) == result and len(calls) == n_calls


@pytest.mark.parametrize("damage", ["missing-receipt", "replaced-sheet"])
def test_resolution_requires_verified_positive_evidence(api, damage):
    """两轮均用本机规则。历史重开时复核回执失效或快照被替换，应撤回解决判断。"""
    api.bind()
    main = manuscript()
    old = run_report(api, "first", main, table(108))
    new = run_report(api, "second", main, table(118))
    body = pair(old, new)
    item, = compare(api, body, "已解决")["items"]
    assert "118" in proof(api, body, item, "after", 1)["excerpt"]
    if damage == "missing-receipt":
        folder = api.store.cache_dir("alpha") / new["documentVersion"]
        (folder / "material-checks.json").rename(api.root / "历史回执.json")
    else:
        folder = api.store.snapshots_dir("alpha") / new["materials"]["groupId"]
        sheet, = folder.glob("*.xlsx")
        sheet.rename(api.root / "合成佐证.xlsx")
        sheet.write_bytes(table(973, study="PK-857"))
    api.restart()
    before = frozen(api)
    result = compare(api, body, "本次未核实")
    assert "PK-857" not in str(result)
    assert "108" in proof(api, body, result["items"][0], "before", 1)["excerpt"]
    assert frozen(api) == before


def test_late_receipt_and_duplicate_rearchive_preserve_the_same_diff(api, monkeypatch):
    """QA-30、31。上轮回执迟到、归档只读和重复补存时，两轮清单仍可原样对照。"""
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    main = manuscript()
    old = run_report(api, "first", main, table(108), model=model)
    original, = api.results.rglob("*.docx")
    original.write_bytes(word("人工复核记录", ["保留上轮批注。"]))
    saved = frozen(api)
    catalog = api.commit(api.upload({SHEET: table(118)}), SHEET)
    next_body = review(catalog, MAIN, TABLE, request="second", model=model)
    job, = api.send(wire.SUBMIT, next_body, status=201)["tasks"]

    def read_only(*args, **kwargs):
        raise OSError(errno.EROFS, "模拟归档只读")

    with monkeypatch.context() as patch:
        patch.setattr(workspace_archive, "write_result_pair", read_only)
        new = api.start(job)
    assert new["status"] == "completed" and new["archive"]["results"]["status"] == "failed"
    n_calls = len(calls)
    body = pair(old, new)
    result = compare(api, body, "已解决")
    api.restart()
    late = {k: old[k] for k in ("taskId", "documentVersion", "resultId", "projectId")}
    receipt = Orchestrator(api.store).submit_receipt(
        "alpha", new["taskId"], "AI02", dict(late, marker="STALE-ROUND"))
    assert receipt["receiptType"] == "expired"
    assert "STALE-ROUND" not in str(api.store.load_tasks("alpha"))
    assert api.send(DIFF, body) == result and len(contents(api.results)) == 2
    route = f"/api/reviews/{new['taskId']}/archive"
    identity = {"projectId": "alpha", "resultId": new["resultId"]}
    for _ in range(2):
        assert api.send(route, identity)["archive"]["results"]["status"] == "saved"
        assert api.send(DIFF, body) == result and len(contents(api.results)) == 4
    assert all(path.read_bytes() == data for path, data in saved.items())
    assert len(calls) == n_calls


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
    result = compare(api, body, "证据变化")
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
    (2, 108, "仍存在"), (2, 109, "证据变化"), (2, 118, "已解决"), (10, 118, "已解决"),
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
    assert n_calls == 2 * count
    body = pair(old, new, "comparison")
    api.restart()
    result = compare(api, body, state)
    item, = result["items"]
    for side, group, tasks, n in (("before", old, prior_tasks, 108), ("after", new, next_tasks, value)):
        assert result[side]["resultId"] == group["resultId"]
        assert groups.group(api, group["comparisonId"]) == group
        assert len(groups.read_pair(api, group)) == (0 if n == 118 else 1)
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


def test_interrupted_second_group_requires_resume_and_same_members(api, monkeypatch):
    """QA-30。中断时仅开放完成轮，重启恢复后复用已完成回执，换成员另行核对。"""
    api.bind()
    model, calls = fake_profile(api, monkeypatch)

    def submit(key, names, value):
        files = {name: groups.report(value if i else 118, groups.MARKS[i]) for i, name in enumerate(names)}
        view = api.commit(api.upload(files), *files)
        members = ["项目资料/" + path for path in names]
        request = groups.request(view, members, members, key=key, model=model)
        return api.send(wire.SUBMIT, request, status=201)

    first = submit("initial", groups.MAIN[:2], 108)
    _, old = groups.finish(api, first, archive="saved")
    second = submit("revision", groups.MAIN[:2], 118)
    job, paused = second["tasks"]
    cid = paused["comparisonId"]
    body = pair(old, paused, "comparison")
    execute = Orchestrator._execute_unit

    def interrupt(runner, project, task, unit):
        reply = execute(runner, project, task, unit)
        if task["taskId"] == paused["taskId"] and unit["unitId"] == "semantic":
            runner.request_interrupt(project, task["taskId"])
        return reply

    with monkeypatch.context() as patch:
        patch.setattr(Orchestrator, "_execute_unit", interrupt)
        api.start(job)
        recovery.wait_until(lambda: api.store.load_tasks("alpha")[-1]["status"] == "interrupted")
    assert groups.group(api, cid)["limitations"] and len(calls) == 4
    rejected(api, DIFF, body)
    api.restart()
    resume = {"projectId": "alpha", "taskId": paused["taskId"], "modelConfigId": model}
    api.send("/api/reviews/resume", resume)
    api.reject("/api/reviews/resume", resume)
    assert recovery.result(api, cid)["status"] == "completed"
    result = compare(api, body, "已解决")
    assert len(calls) == 4 and len(contents(api.results)) == 12
    changed = submit("new-members", groups.MAIN[::2], 118)
    _, other = groups.finish(api, changed, archive="saved")
    invalid = pair(old, other, "comparison")
    rejected(api, DIFF, invalid)
    rejected(api, EVIDENCE, dict(invalid, itemId=result["items"][0]["id"], side="before", index=0))
    assert api.send(DIFF, body) == result and len(calls) == 6
