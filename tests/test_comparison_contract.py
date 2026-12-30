"""P01 主报告互查联测。合成稿走内存 HTTP，逐稿模型由本机响应桩计数。"""
from collections import Counter
import errno
from io import BytesIO
import json
import os
from pathlib import Path
from time import monotonic, sleep
from types import SimpleNamespace
from urllib.parse import urlencode
from zipfile import ZipFile

from docx import Document
from openpyxl import load_workbook
import pytest

from test_archive_integration import (
    BASE, SEVEN_COLUMNS, api, contents, fake_profile, review, selection, verify_saved, wire, word,
)
from server import workspace_archive

pytestmark = pytest.mark.skipif(os.name != "posix", reason="Mac 项目互查")
MAIN = ("甲/报告.docx", "乙/报告.docx", "丙/报告.docx")
SUPPORT = "乙/专用附表.docx"
MARKS = ("ORCHID", "WILLOW", "CHERRY")
PRIVATE = "VIOLET"
FOREIGN = "LAVENDER"


def report(n, marker, *, finished=None, repeat=False):
    line = f"CL-101 同一批受试者最终入组 {n} 例。标记 {marker}。"
    rows = ["研究编号 CL-101。", "研究结果", line]
    if repeat:
        rows.append(line)
    if finished is not None:
        rows.append(f"CL-101 同一批受试者完成研究 {finished} 例。")
    return word("临床试验报告", [*rows, "研究结论", "本报告仅用于验证审稿工具。"])


def request(view, mains, members, *, key="compare", model="server-env", support=False):
    body = review(view, mains[0], request=key, model=model)
    body["plans"] = [{"main": name, "references": [SUPPORT] if support and name == MAIN[1] else []}
                     for name in mains]
    if members is not None:
        body["comparison"] = {"members": list(members), "mode": "ai"}
    return body


def route(cid):
    return f"/api/comparisons/{cid}"


def group(api, cid):
    result = api.send(route(cid) + "?projectId=alpha")
    api.check_public(result)
    assert (result["projectId"], result["comparisonId"]) == ("alpha", cid)
    return result


def finish(api, batch, *, archive=None):
    queued = batch["tasks"]
    api.start(queued[0])
    ids = {task["taskId"] for task in queued}
    cid = next((t["comparisonId"] for t in queued if t.get("comparisonId")), None)
    end = monotonic() + 30
    result = None
    while monotonic() < end:
        saved = [t for t in api.store.load_tasks("alpha") if t["taskId"] in ids]
        if len(saved) == len(ids) and all(t["status"] in ("completed", "partial", "failed") for t in saved):
            assert all(t["status"] == "completed" for t in saved)
            if not cid:
                return saved, None
            result = group(api, cid)
            if (result["status"] in ("completed", "partial", "unverified")
                    and result["archive"]["status"] != "pending"):
                assert result["status"] == "completed", result["limitations"]
                assert result["archive"]["status"] == archive
                assert result["resultId"] and result["modelCalls"] >= result["confirmedSegments"] > 0
                return saved, result
        sleep(.025)
    pytest.fail(f"逐稿或互查逾时：{[t['status'] for t in saved]}，{result}")


def identity(result):
    return {"projectId": "alpha", "resultId": result["resultId"]}


def evidence(result, finding, index, **overrides):
    fields = {**identity(result), "findingId": finding["id"], "index": index, **overrides}
    return route(result["comparisonId"]) + "/evidence?" + urlencode(fields)


def download(api, result, fmt):
    # wire.send 只解析 JSON，沿用同一内存通道承接二进制下载。
    path = route(result["comparisonId"]) + "/download"
    data = json.dumps({**identity(result), "format": fmt}).encode()
    head = (f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1:8100\r\nOrigin: http://127.0.0.1:8100\r\n"
            f"Cookie: pc_session={wire.TOKEN}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(data)}\r\n\r\n")
    channel = wire._Channel(head.encode("ascii") + data)
    api.http.handler(channel, ("127.0.0.1", 8101), SimpleNamespace(server_port=8100))
    headers, blob = bytes(channel.sent).split(b"\r\n\r\n", 1)
    assert headers.split()[1] == b"200", blob[:300]
    assert b"Cache-Control: no-store" in headers and b"attachment" in headers
    return blob


def read_pair(api, result, files=None, *, excluded=()):
    """比对两个完整七列清单，连同摘要、其他工作表和 XML 中的隔离标记。"""
    tables = {}
    for fmt in ("docx", "xlsx"):
        blob = download(api, result, fmt) if files is None else files[fmt]
        with ZipFile(BytesIO(blob)) as package:
            for name in package.namelist():
                if name.endswith(".xml"):
                    xml = package.read(name)
                    assert all(marker.encode() not in xml for marker in excluded)
        if fmt == "docx":
            info, table = Document(BytesIO(blob)).tables
            summary = {k.text: v.text for k, v in (row.cells for row in info.rows)}
            rows = [[cell.text for cell in row.cells] for row in table.rows]
        else:
            book = load_workbook(BytesIO(blob), read_only=True)
            try:
                values = list(book.active.values)
            finally:
                book.close()
            start = next(n for n, row in enumerate(values) if row[0] == SEVEN_COLUMNS[0])
            summary = {row[0]: row[1] for row in values[:start]}
            rows = [[str(cell or "") for cell in row] for row in values[start:]]
        assert summary["版本"] == result["comparisonId"] and summary["档位"] == "严格"
        assert all(m["reportPath"] in summary["检查范围"] for m in result["members"])
        assert int(summary["Error 数量"]) == len(result["findings"])
        assert rows[0] == list(SEVEN_COLUMNS)
        assert [row[0] for row in rows[1:]] == [f["id"] for f in result["findings"]]
        api.check_public(rows)
        tables[fmt] = rows
    assert tables["docx"] == tables["xlsx"]
    return tables["docx"][1:]


def test_invalid_selection_is_atomic_and_all_eleven_can_still_run_separately(api):
    """QA-15。拒绝错误选择后，原预览仍可逐份送审。"""
    names = [f"材料{i:02}/报告.docx" for i in range(11)]
    files = {name: report(100 + i, f"REPORT{i}") for i, name in enumerate(names)}
    files[names[-1]] = word("研究报告", ["编号待确认。共 92 例。"])
    files[SUPPORT] = report(96, PRIVATE)
    view = api.upload(files)
    first, second = names[:2]
    for selected in ([first], names):
        response = api.send(wire.SUBMIT, request(view, names, selected), status=400)
        message = response["error"]["message"]
        assert "2" in message and "10" in message and "逐份" in message
    for selected in ([first, first], [first, SUPPORT], [first, "../报告.docx"]):
        api.reject(wire.SUBMIT, request(view, names, selected))
    invalid = request(view, names, names[:2])
    invalid["comparison"]["mode"] = "local"
    api.reject(wire.SUBMIT, invalid)
    invalid["comparison"]["mode"] = "remote"
    api.reject(wire.SUBMIT, invalid)
    for members in (names[:2], None):
        mixed = request(view, names, members)
        mixed["plans"][0]["references"] = [second]
        api.reject(wire.SUBMIT, mixed)
    assert not api.store.load_tasks("alpha") and not api.store.load_doc_history("alpha")
    assert not list(api.store.snapshots_dir("alpha").iterdir())
    batch = api.send(wire.SUBMIT, request(view, names, None), status=201)
    assert len(batch["tasks"]) == 11 and all(not t.get("comparisonId") for t in batch["tasks"])
    saved, result = finish(api, batch)
    assert result is None and {t["materials"]["main"] for t in saved} == set(names)


def test_same_content_under_different_paths_cannot_create_an_independent_group(api):
    duplicate = report(118, MARKS[0])
    view = api.upload(dict.fromkeys(MAIN[:2], duplicate))
    api.reject(wire.SUBMIT, request(view, MAIN[:2], MAIN[:2]))
    assert not api.store.load_tasks("alpha")
    batch = api.send(wire.SUBMIT, request(view, MAIN[:2], None), status=201)
    assert len(batch["tasks"]) == 2


@pytest.mark.parametrize("count", [2, 10])
def test_only_consented_reports_share_evidence_and_attachments_stay_private(api, monkeypatch, count):
    """QA-10、15、17、32。开关互查前后逐稿请求、私有标记和意见逐项核对。"""
    model, calls = fake_profile(api, monkeypatch)
    marks = dict(zip(MAIN[:2], MARKS[:2]))
    marks.update({f"补充{i}/报告.docx": f"EXTRA{i}" for i in range(2, count)})
    chosen = list(marks)
    marks[MAIN[2]] = MARKS[2]
    # 十稿场景让未勾选的稿件排在队首，互查由实际成员触发。
    mains = [MAIN[2], *chosen] if count == 10 else list(marks)
    files = {path: report(118 if path == MAIN[0] else 108, mark) for path, mark in marks.items()}
    files[MAIN[2]] = report(97, MARKS[2])
    files[SUPPORT] = report(96, PRIVATE)
    other = {path: report(81 + i, FOREIGN) for i, path in enumerate(MAIN[:2])}
    beta = api.send(wire.PREVIEW, wire.payload(other), headers={"X-Papercheck-Project": "beta"})
    api.send("/api/projects/beta/materials/commit", selection(beta, *other))

    def run(key, members):
        start = len(calls)
        body = request(api.upload(files), mains, members, key=key, model=model, support=True)
        batch = api.send(wire.SUBMIT, body, status=201)
        if members:
            cid = next(t["comparisonId"] for t in batch["tasks"] if t.get("comparisonId"))
            assert group(api, cid)["status"] == "waiting"
        tasks, result = finish(api, batch, archive="unbound")
        seen = Counter()
        combined = 0
        for payload in calls[start:]:
            raw = str(payload)
            assert FOREIGN not in raw
            part = json.loads(payload["messages"][1]["content"])
            matches = [name for name, mark in marks.items() if mark in raw]
            if part.get("task")=="compare_reports":
                assert members and PRIVATE not in raw and set(matches)==set(chosen)
                combined+=1
                continue
            assert len(matches) <= 1
            if PRIVATE in raw and matches:
                assert matches==[MAIN[1]]
            seen.update(matches)
        assert combined == int(bool(members))
        assert set(seen) == set(marks)
        # 保留逐稿的全部意见内容，忽略每次新建任务时生成的编号。
        findings = {t["materials"]["main"]: [
            (f["severity"], f["category"], f["source"]["excerpt"], f["reason"])
            for f in api.result(t)["findings"]] for t in tasks}
        return seen, findings, tasks, result

    baseline, original, old, _ = run("standalone", None)
    assert all(not t.get("comparisonId") for t in old)
    seen, findings, tasks, result = run("with-comparison", chosen)
    assert seen == baseline and findings == original
    assert not any(original.values())  # Each single-report task received a clear model response.
    n_calls = len(calls)
    cid = result["comparisonId"]
    selected = {t["taskId"]: t["documentVersion"] for t in tasks if t["materials"]["main"] in chosen}
    assert len(selected) == count and len(tasks) == count + 1
    assert result["pairCount"] == count * (count - 1) // 2
    assert {m["taskId"]: m["documentVersion"] for m in result["members"]} == selected
    assert {m["path"] for m in result["members"]} == set(chosen)
    assert all(t.get("comparisonId") == (cid if t["taskId"] in selected else None) for t in tasks)
    excluded = (MARKS[2], PRIVATE, FOREIGN)
    assert all(mark not in str(result) for mark in excluded)
    finding, = result["findings"]
    assert finding["severity"] == "Error"
    assert len(finding["related"]) == count - 1
    api.restart()
    history = api.send(BASE + "/history")["history"]
    assert {t["taskId"] for t in history if t.get("comparisonId") == cid} == set(selected)
    assert group(api, cid) == result
    proofs = [api.send(evidence(result, finding, i)) for i in range(count)]
    assert {p["reportPath"] for p in proofs} == set(chosen)
    for proof in proofs:
        path = proof["reportPath"]
        assert proof["found"] and proof["displayText"]
        assert marks[path] in proof["excerpt"]
        assert ("118" if path == MAIN[0] else "108") in proof["excerpt"]
        assert all(mark not in str(proof) for mark in excluded)
        api.check_public(proof)
    for task in tasks:
        api.result(task, "standard")
    row, = read_pair(api, result, excluded=excluded)
    assert all(name in row[3] + row[5] for name in chosen)
    assert "118" in row[4] + row[5] and "108" in row[4] + row[5]
    assert len(calls) == n_calls

    bad = {"projectId": "beta", "resultId": result["resultId"]}
    requests = [(route(cid) + "?projectId=beta", None),
                (evidence(result, finding, 0, projectId="beta"), None),
                (evidence(result, finding, 0, resultId=old[0]["resultId"]), None),
                (evidence(result, finding, 0, findingId="missing"), None),
                (evidence(result, finding, count), None), (evidence(result, finding, -1), None),
                (route(cid) + "/download", {**bad, "format": "xlsx"}),
                (route(cid) + "/archive", bad)]
    for path, body in requests:
        code, rejected = api.send(path, body, status=None)
        assert code in (400, 403, 404, 409) and rejected["error"]["message"]
        assert all(mark not in str(rejected) for mark in (*marks.values(), PRIVATE, FOREIGN, "excerpt"))
        api.check_public(rejected)
    assert not contents(api.other / "审查结果") and len(calls) == n_calls

    # 对照端快照已失效时，保留本轮摘录，原主端仍可定位。
    original_task = next(t for t in tasks if t["taskId"] == proofs[1]["taskId"])
    snapshot = Path(original_task["snapshotPath"])
    snapshot.rename(api.root / "原快照.docx")
    snapshot.write_bytes(report(51, FOREIGN))
    fallback = api.send(evidence(result, finding, 1))
    assert not fallback["found"] and fallback["reason"] and FOREIGN not in str(fallback)
    assert fallback["reviewExcerpt"] == proofs[1]["reviewExcerpt"]
    assert api.send(evidence(result, finding, 0)) == proofs[0]
    # The sealed result stays identical. The newly derived context must
    # disappear only for the member whose snapshot no longer checks out.
    current = group(api, cid)
    old_context = result["contexts"][finding["id"]]
    new_context = current["contexts"][finding["id"]]
    assert old_context[1]["found"] and not new_context[1]["found"]
    assert new_context[1]["note"] and not any(new_context[1][k] for k in ("before","focus","after"))
    assert old_context[:1] + old_context[2:] == new_context[:1] + new_context[2:]
    assert FOREIGN not in str(current) and PRIVATE not in str(current)
    assert current == {**result, "contexts":current["contexts"]} and len(calls) == n_calls
    snapshot.write_bytes((api.root / "原快照.docx").read_bytes())
    assert group(api, cid) == result and len(calls) == n_calls


def archived_pair(api, result, before):
    current = contents(api.results)
    assert all(current.get(path) == data for path, data in before.items())
    added = current.keys() - before.keys()
    assert len(added) == 2 and len({Path(path).parent for path in added}) == 1
    assert {api.results / path for path in added} == {api.work / p for p in result["archive"]["paths"]}
    index = json.loads((api.index / "index.json").read_bytes())
    api.check_public(index)
    key = result["comparisonId"] + "/" + result["resultId"]
    metadata = index["results"][key]["metadata"]
    assert metadata["members"] == result["members"] and metadata["tier"] == "strict"
    assert all(marker not in str(index) for marker in (*MARKS, "excerpt", "modelConfigId"))
    files = {Path(path).suffix[1:]: current[path] for path in added}
    assert files.keys() == {"docx", "xlsx"}
    assert read_pair(api, result, files) == read_pair(api, result)
    return current


@pytest.mark.parametrize("conflicts", [0, 2])
def test_replay_and_independent_seven_column_exports(api, conflicts):
    """QA-16、18。重复段落和交换顺序均保持同组、同清单、同一对导出。"""
    api.bind()
    files = {MAIN[0]: report(118, MARKS[0], finished=105, repeat=True),
             MAIN[1]: report(108 if conflicts else 118, MARKS[1], finished=100 if conflicts else 105),
             MAIN[2]: report(108 if conflicts else 118, MARKS[2])}
    view = api.commit(api.upload(files), *files)
    paths = ["项目资料/" + name for name in files]
    body = request(view, paths, paths)
    batch = api.send(wire.SUBMIT, body, status=201)
    tasks, result = finish(api, batch, archive="saved")
    cid = result["comparisonId"]
    assert len({f["id"] for f in result["findings"]}) == len(result["findings"]) == conflicts
    if conflicts:
        enrollment, = [f for f in result["findings"] if "入组" in f["source"]["excerpt"]]
        completion, = [f for f in result["findings"] if "完成" in f["source"]["excerpt"]]
        for f, expected in ((enrollment, paths), (completion, paths[:2])):
            assert f["severity"] == "Error"
            proofs = [api.send(evidence(result, f, i)) for i in range(1 + len(f["related"]))]
            assert all(proof["found"] for proof in proofs)
            assert {proof["reportPath"] for proof in proofs} == set(expected)
    else:
        assert result["agreements"]
    singles = {file.relative_to(api.results).as_posix(): file.read_bytes()
               for task in tasks for file in verify_saved(api, task)}
    assert len(singles) == 6
    published = archived_pair(api, result, singles)
    api.restart()
    replay = request(view, paths[::-1], paths[::-1])
    again = api.send(wire.SUBMIT, replay)
    assert again["groupId"] == batch["groupId"]
    assert {t["taskId"] for t in again["tasks"]} == {t["taskId"] for t in tasks}
    assert {t["comparisonId"] for t in again["tasks"]} == {cid}
    api.reject(wire.SUBMIT, request(view, paths, paths[:2]), codes=(409,))
    api.reject(wire.SUBMIT, request(view, paths, None), codes=(409,))
    assert group(api, cid) == result
    assert len(api.send(BASE + "/history")["history"]) == 3
    assert contents(api.results) == published


def test_retry_only_the_group_archive_preserves_single_report_results(api, monkeypatch):
    """QA-31、32。只让组清单写入遇到只读目录，重启后连续补存两次。"""
    api.bind()
    model, calls = fake_profile(api, monkeypatch)
    files = {MAIN[0]: report(118, MARKS[0]), MAIN[1]: report(108, MARKS[1])}
    body = request(api.upload(files), list(files), list(files), model=model)
    batch = api.send(wire.SUBMIT, body, status=201)
    cid = batch["tasks"][0]["comparisonId"]
    write = workspace_archive.write_result_pair
    failed_ids = []

    def read_only_for_this_group(*args, **kwargs):
        if kwargs["task_id"] == cid:
            failed_ids.append(kwargs["result_id"])
            raise OSError(errno.EROFS, "模拟组归档目录只读")
        return write(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(workspace_archive, "write_result_pair", read_only_for_this_group)
        tasks, result = finish(api, batch, archive="failed")
    assert failed_ids == [result["resultId"]] and result["archive"]["message"]
    assert len(result["findings"]) == 1 and calls
    n_calls = len(calls)
    saved_results = [api.result(task) for task in tasks]
    individual = [file for task in tasks for file in verify_saved(api, task)]
    assert len(individual) == len(contents(api.results)) == 4
    next(file for file in individual if file.suffix == ".docx").write_bytes(
        word("人工复核记录", ["请保留本条批注。"]))
    before, inputs = contents(api.results), contents(api.materials)
    assert inputs == files
    api.restart()
    assert group(api, cid)["findings"] == result["findings"]
    assert len(read_pair(api, result)) == 1
    path, data = route(cid) + "/archive", identity(result)
    api.reject(path, data, headers={"Cookie": ""}, codes=(403,))
    api.reject(path, dict(data, resultId=tasks[0]["resultId"]), codes=(400, 404, 409))
    assert contents(api.results) == before
    restored = api.send(path, data)
    assert restored["archive"]["status"] == "saved"
    assert restored["resultId"] == result["resultId"] and restored["findings"] == result["findings"]
    published = archived_pair(api, restored, before)
    assert api.send(path, data)["archive"]["status"] == "saved"
    assert contents(api.results) == published
    # 用户改过的组稿留在原目录，新的 Word 和 Excel 整对另存。
    group_word = next(name for name in published.keys() - before.keys() if name.endswith(".docx"))
    (api.results / group_word).write_bytes(word("人工复核互查", ["两份报告均待签字。"]))
    edited = contents(api.results)
    replacement = api.send(path, data)
    assert replacement["resultId"] == result["resultId"]
    archived_pair(api, replacement, edited)
    assert [api.result(task) for task in tasks] == saved_results
    assert contents(api.materials) == inputs and len(calls) == n_calls
