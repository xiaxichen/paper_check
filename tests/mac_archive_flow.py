"""在独立 Mac 服务进程里验证归档。可传 --app 指定打包后的应用，默认测试工作区。

仅使用临时 HOME、合成材料、本机规则和系统分配的回环端口。退出时清理全部测试数据。
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from docx import Document
from openpyxl import load_workbook

from material_cases import envelope, examples, workbook
from materials_flow import service

PROJECT = "/api/projects/pilot"
LIBRARY = PROJECT + "/materials"
REVIEW = "/api/reviews"
REPORT = "01-临床/临床试验报告.docx"
PDF = "02-药理/群体药代动力学报告.pdf"
REFS = ["01-临床/附表.xlsx", "02-药理/附表.xlsx", "共用/共用说明.docx"]


@contextmanager
def boot(base, app):
    with service(base / "state", base / "home", app) as (port, token):
        def send(path, data=None, status=200):
            binary = isinstance(data, bytes)
            headers = {"Cookie": "pc_session=" + token, "Origin": f"http://127.0.0.1:{port}",
                       "Content-Type": "application/octet-stream" if binary else "application/json"}
            if binary:
                headers["X-Papercheck-Project"] = "pilot"
            elif data is not None:
                data = json.dumps(data).encode()
            conn = HTTPConnection("127.0.0.1", port, timeout=40)
            try:
                conn.request("GET" if data is None else "POST", path, data, headers)
                response = conn.getresponse()
                raw = response.read()
                assert response.getheader("Cache-Control") == "no-store" and token.encode() not in raw
                if path.startswith(LIBRARY) or path == "/api/materials/preview":
                    assert str(base).encode() not in raw
                result = json.loads(raw)
                assert response.status == status, (path, response.status, result.get("error", {}).get("code"))
                return result
            finally:
                conn.close()
        yield send


def fingerprint(root):
    return {p.relative_to(root).as_posix(): sha256(p.read_bytes()).hexdigest()
            for p in root.rglob("*") if p.is_file()}


def commit(send, data, included):
    preview = send("/api/materials/preview", data)
    request = {k: preview[k] for k in ("previewId", "fingerprint")}
    return send(LIBRARY + "/commit", {**request, "included": included})


def inspect_file(file, task, tier, expected_count="108"):
    if file.suffix == ".docx":
        summary, table = Document(file).tables
        header = {r.cells[0].text: r.cells[1].text for r in summary.rows}
        rows = [[c.text for c in r.cells] for r in table.rows[1:]]
    else:
        assert file.suffix == ".xlsx"
        book = load_workbook(file, read_only=True)
        try:
            cells = list(book.active.values)
        finally:
            book.close()
        header = {r[0]: r[1] for r in cells[:7]}
        rows = cells[next(i for i, r in enumerate(cells) if r[0] == "序号") + 1:]
    assert header["版本"] == task["documentVersion"] and header["档位"] == tier
    assert header["文件名"] == task["originalName"]
    assert [r[0] for r in rows] == [f["id"] for f in task["findings"]]
    if task["format"] == "docx":
        ref = next(f["archivedPath"] for f in task["archive"]["materials"]["files"]
                   if f["path"].endswith(REFS[0]))
        assert rows and all(s in str(rows) for s in ("118", expected_count, ref + " · 入组统计!B2"))
    else:
        assert not rows


def verify_pair(send, work, task, expected_count="108"):
    result = send(f"{REVIEW}/{task['taskId']}/results/{task['resultId']}?projectId=pilot&tier=strict")
    assert result["archive"] == result["header"]["archive"] == task["archive"]
    saved = task["archive"]["results"]
    assert saved["status"] == "saved" and len(saved["paths"]) == 2
    for path in saved["paths"]:
        file = work / path
        assert not Path(path).is_absolute() and file.resolve().is_relative_to(work / "审查结果")
        inspect_file(file, task, "严格", expected_count)


def run(app):
    with TemporaryDirectory(prefix="papercheck-archive-") as temp:
        base = Path(temp).resolve()
        work = base / "合成项目"
        results = work / "审查结果"
        for p in (work, base / "state", base / "home"):
            p.mkdir(mode=0o700)
        docs = examples()
        data = envelope(docs, "zip")
        with boot(base, app) as send:
            version = send("/api/health")["version"]
            send("/api/projects", {"projectId": "pilot", "directory": str(work)}, 201)
            receipt = commit(send, data, REFS)
            assert receipt["materialCount"] == 3 and not receipt["reports"]
            assert not send(PROJECT + "/tasks")["tasks"] and not fingerprint(results)

        with boot(base, app) as send:
            assert send(LIBRARY + "/current", {})["materialCount"] == 3
            view = commit(send, data, [REPORT, PDF])
            assert view["materialCount"] == 5 and len(view["reports"]) == 2
            originals = fingerprint(work / "项目资料")
            assert originals == {"项目材料/" + name: sha256(docs[name]).hexdigest()
                                 for name in [REPORT, PDF, *REFS]}
            plans = [{"main": row["path"], "references": [r["path"] for r in row["references"]]}
                     for row in view["reports"]]
            assert all(len(p["references"]) == 2 for p in plans)
            body = {"projectId": "pilot", "modelConfigId": "rules-only", "requestId": "reports",
                    "previewId": view["previewId"], "fingerprint": view["fingerprint"], "plans": plans}
            jobs = send(REVIEW + "/materials", body, 201)["tasks"]
            send(REVIEW + "/start", {"projectId": "pilot", "taskId": jobs[0]["taskId"]})
            deadline = monotonic() + 30
            while True:
                tasks = send(PROJECT + "/tasks")["tasks"]
                if all(t["archive"]["results"]["status"] != "pending" for t in tasks):
                    break
                assert monotonic() < deadline, "第二份报告超时"
                sleep(.05)
            for task in tasks:
                verify_pair(send, work, task)
            assert len(fingerprint(results)) == 4
            for fmt in ("docx", "xlsx"):
                target = base / ("手动另存." + fmt)
                send(f"{REVIEW}/{tasks[0]['taskId']}/export",
                     {"projectId": "pilot", "resultId": tasks[0]["resultId"], "format": fmt,
                      "tier": "standard", "savePath": str(target)})
                inspect_file(target, tasks[0], "标准")
            revision = workbook([["研究编号", "纳入人数（例）"], ["CL-101", 109]])
            fresh = commit(send, envelope({REFS[0]: revision}, "zip"), REFS[:1])
            updated = "修订版 2/项目材料/" + REFS[0]
            assert fresh["materialCount"] == 5 and fresh["archive"]["versioned"] == 1
            originals[updated] = sha256(revision).hexdigest()
            next_plan = next(plan for plan in plans if plan["main"].endswith(REPORT))
            followup = dict(body, requestId="next", plans=[next_plan],
                            previewId=fresh["previewId"], fingerprint=fresh["fingerprint"])
            queued, = send(REVIEW + "/materials", followup, 201)["tasks"]
            results.chmod(0o500)
            try:
                blocked = send(REVIEW + "/start", {"projectId": "pilot", "taskId": queued["taskId"]})
            finally:
                results.chmod(0o700)
            assert blocked["status"] == "completed" and blocked["archive"]["results"]["status"] == "failed"
            assert len(fingerprint(results)) == 4

        with boot(base, app) as send:
            assert send(REVIEW + "/materials", body)["tasks"] == tasks
            route = f"{REVIEW}/{blocked['taskId']}/archive"
            request = {"projectId": "pilot", "resultId": blocked["resultId"]}
            send(route, request)
            recovered = send(PROJECT + "/tasks")["tasks"][-1]
            assert recovered["resultId"] == blocked["resultId"]
            verify_pair(send, work, recovered, "109")
            hit, = recovered["findings"]
            evidence = (f"{REVIEW}/{recovered['taskId']}/evidence?projectId=pilot&resultId={recovered['resultId']}"
                        f"&documentVersion={recovered['documentVersion']}&findingId={hit['id']}")
            ref, = send(evidence)["related"]
            assert ref["displayText"] == "项目资料/" + updated + " · 入组统计!B2" and "109" in ref["excerpt"]
            before = fingerprint(results)
            send(route, request)
            assert len(before) == 6 and fingerprint(results) == before
            assert fingerprint(work / "项目资料") == originals
            assert len(send(LIBRARY + "/preview", {})["files"]) == 5
            assert len(send(PROJECT + "/history")["history"]) == 3
        print(json.dumps({"version": version, "runtime": "bundle" if app else "workspace",
                          "launches": 3, "materials": 5, "reports": 2, "reviews": 3,
                          "automaticExports": 4, "retriedExports": 2, "manualExports": 2,
                          "revisedSheetLocated": True, "replayUnchanged": True, "modelCalls": 0}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", type=Path)
    args = parser.parse_args()
    run(args.app.resolve() if args.app else None)
