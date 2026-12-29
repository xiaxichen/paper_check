"""Restart a private service with synthetic history, then test the production Mac bridge.

papercheck/.venv/bin/python -IB tests/macos/verify_abc.py [--app PATH] [--proof] [--proof-dir NEW]
"""
from __future__ import annotations

import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from docx import Document
from openpyxl import load_workbook
import pymupdf

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
MAC = ROOT / "scripts/macos"
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from qa_support import compile_host, options, qa_app, save_proof
from comparison_flow import report, verify_pair
from material_cases import envelope
from materials_flow import service
from round_diff_flow import sample


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources():
    paths = [MAC / "Service.swift", MAC / "ReviewPage.swift", HERE / "VerifyABC.swift",
             HERE / "verify_abc.py", HERE / "qa_support.py", *(HERE.parent / f"{name}.py" for name in
                ("comparison_flow", "round_diff_flow", "materials_flow", "material_cases"))]
    for pattern in ("papercheck/frontend/*.js", "papercheck/frontend/*.css", "papercheck/frontend/index.html",
                    "papercheck/server/*.py", "papercheck/server/ai/*.py"):
        paths.extend(sorted(ROOT.glob(pattern)))
    return {p.relative_to(ROOT).as_posix(): digest(p) for p in paths}


def seed(work, storage, app):
    """Create both kinds of history via HTTP. Never insert synthetic JSON in the store."""
    project = work / "合成试验项目"
    project.mkdir()
    sample(work / "first", False)
    sample(work / "second", True)
    first = report(118, 105, "FIRSTSTUDY")
    names = ["项目资料/项目材料/临床报告.docx", "项目资料/项目材料/试验报告.docx"]
    groups, versions = [], []
    with service(storage, work / "home", app) as (port, session):
        def request(path, payload=None, status=200):
            connection = HTTPConnection("127.0.0.1", port, timeout=30)
            headers = {"Cookie": "pc_session=" + session, "Origin": f"http://127.0.0.1:{port}"}
            if isinstance(payload, bytes):
                headers.update({"Content-Type": "application/octet-stream", "X-Papercheck-Project": "abc"})
            elif payload is not None:
                headers["Content-Type"] = "application/json"
                payload = json.dumps(payload).encode()
            try:
                connection.request("GET" if payload is None else "POST", path, payload, headers)
                response = connection.getresponse()
                data = json.loads(response.read())
                assert response.status == status, (path, response.status, data.get("error"))
                return data
            finally:
                connection.close()

        def submit(files, label, members=None):
            preview = request("/api/materials/preview", envelope(files, "zip" if members else "files"))
            batch = request("/api/projects/abc/materials/commit", {
                "previewId": preview["previewId"], "fingerprint": preview["fingerprint"], "included": list(files)})
            body = dict(previewId=batch["previewId"], fingerprint=batch["fingerprint"], projectId="abc",
                        modelConfigId="rules-only", requestId=label)
            if members:
                assert set(members) == {f["path"] for f in batch["files"]}
                body["plans"] = [dict(main=name, references=[]) for name in members]
                body["comparison"] = dict(members=members, mode="local")
            else:
                body["plans"] = [dict(main="项目资料/临床试验报告.docx", references=["项目资料/附表.xlsx"])]
            tasks = request("/api/reviews/materials", body, 201)["tasks"]
            assert len(tasks) == len(body["plans"])
            job = request("/api/reviews/start", dict(projectId="abc", taskId=tasks[0]["taskId"]))
            assert job["status"] == "completed" and job["archive"]["results"]["status"] == "saved"
            if not members:
                versions.append(job["documentVersion"])
                return
            cid = tasks[0]["comparisonId"]
            assert tasks[1]["comparisonId"] == cid
            end = time.monotonic() + 30
            while time.monotonic() < end:
                group = request(f"/api/comparisons/{cid}?projectId=abc")
                if group["status"] == "completed" and group["archive"]["status"] == "saved":
                    assert group["modelCalls"] == 0 and len(group["findings"]) == 2 - len(groups)
                    groups.append(group)
                    return
                time.sleep(.05)
            raise AssertionError(("group timeout", group["status"], group["archive"]["status"]))

        request("/api/projects", dict(projectId="abc", name="合成试验项目", directory=str(project)), 201)
        for i, n in enumerate((108, 118)):
            submit({"临床报告.docx": first, "试验报告.docx": report(n, 100, "SECONDSTUDY")},
                   "group-" + str(i), names if i == 0 else names[::-1])
        for stage in ("first", "second"):
            submit({p.name: p.read_bytes() for p in (work / stage).iterdir()}, stage)
        history = request("/api/projects/abc/history")["history"]
        assert len(history) == 6 and all(item["status"] == "completed" for item in history)
        assert len(set(versions)) == 2
    assert len(list((project / "审查结果").glob("*/*.xlsx"))) == 8
    assert len(list((project / "审查结果").glob("*/*.docx"))) == 8
    for stage, subdir in (("first", ""), ("second", "修订版 2")):
        assert digest(project / "项目资料" / subdir / "附表.xlsx") == digest(work / stage / "附表.xlsx")
    fixture = {"versions": versions, "groupIds": [g["comparisonId"] for g in groups]}
    (work / "fixture.json").write_text(json.dumps(fixture))
    return project, groups[0]


def check_downloads(folder, project, group):
    files = list(folder.iterdir())
    assert {p.name for p in files} == {"互查.xlsx", "互查.docx"}
    assert all(p.is_file() and not p.is_symlink() and p.stat().st_mode & 0o777 == 0o600 for p in files)
    rows = verify_pair(files)
    archived = [project / rel for rel in group["archive"]["paths"]]
    assert all(p.resolve().is_relative_to(project / "审查结果") for p in archived)
    assert verify_pair(archived) == rows
    assert [row[0] for row in rows[1:]] == [f["id"] for f in group["findings"]]
    doc = Document(folder / "互查.docx")
    summary = {r.cells[0].text: r.cells[1].text for r in doc.tables[0].rows}
    book = load_workbook(folder / "互查.xlsx", read_only=True)
    try:
        sheet = list(book.active.values)
        start = next(i for i, row in enumerate(sheet) if row[0] == rows[0][0])
        assert [[str(c or "") for c in r] for r in sheet[start:]] == rows
        for meta in (summary, {r[0]: r[1] for r in sheet[:start]}):
            assert meta["版本"] == group["comparisonId"] and meta["档位"] == "严格"
            assert int(meta["Error 数量"]) == 2
    finally:
        book.close()


def verify(work, keep, app=None, proof_dir=None):
    initial = sources()
    for name in ("home", "tmp", "proof", "downloads"):
        (work / name).mkdir(mode=0o700)
    home = str(work / "home")
    env = dict(HOME=home, CFFIXED_USER_HOME=home, TMPDIR=str(work / "tmp") + "/",
               PATH="/usr/bin:/bin:/usr/sbin:/sbin", LANG="en_US.UTF-8")
    args = [work / "VerifyABC", work]
    installed, runtime = qa_app(app, work, env, initial)
    if app:
        args.append(installed)
        storage = work / "support/Papercheck"
    else:
        storage = work / "papercheck/data-user"
        storage.parent.mkdir()
        for name in ("server", "frontend", ".venv"):
            (storage.parent / name).symlink_to(ROOT / "papercheck" / name)
    storage.mkdir(mode=0o700, parents=True)
    project, group = seed(work, storage, installed)
    print("PASS 合成项目已归档六份逐稿清单、两份互查清单，预置服务已退出", flush=True)

    def fingerprint():
        return {p: digest(p) for p in project.rglob("*") if p.is_file() and p.suffix in {".xlsx", ".docx"}}

    frozen = fingerprint()
    compile_host(args[0], runtime["targetArchitecture"], env)
    run = subprocess.run(args, text=True, cwd=work, env=env, timeout=110,
                         stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    print(run.stdout, end="", flush=True)
    run.check_returncode()
    checks = [line[5:] for line in run.stdout.splitlines() if line.startswith("PASS ")]
    assert len(checks) == 7 and all("/private/" not in line and "/Users/" not in line for line in checks)
    assert frozen == fingerprint() and not (storage / "model-profiles.json").exists()
    assert not any((work / "tmp").rglob("review.*"))
    check_downloads(work / "downloads", project, group)
    screenshots = sorted((work / "proof").glob("*.png"))
    assert len(screenshots) == 8
    for path in screenshots:
        image = pymupdf.Pixmap(str(path))
        assert image.width >= 1150 and image.height >= 800
        pixels = image.samples[::113]
        assert min(pixels) < 110 and max(pixels) > 230, path.name
    if app:
        subprocess.run(["codesign", "--verify", "--strict", "--deep", installed], check=True, env=env)
    assert sources() == initial, "Source changed during test, rerun against a stable revision."
    info = {**runtime,
            "isolatedHome": True, "hiddenWKWebView": True, "privateLoopbackServices": 2,
            "seed": "rules-only HTTP, 6 reports and 2 comparisons", "modelRequests": 0,
            "savedUsing": "WKDownload with synthetic save-panel responses", "checks": checks,
            "manualDownloads": {"formats": ["xlsx", "docx"], "rows": 2, "columns": 7,
                                "matchesAutomaticArchive": True, "fileMode": "0600"},
            "screenshots": [p.name for p in screenshots], "sourceSHA256": initial}
    if keep:
        save_proof(work, "abc", info, proof_dir)
    print("PASS 两份原生导出均为 0600，严格档两条七列逐格一致，原稿与全部归档保持原样")


if __name__ == "__main__":
    os.umask(0o077)
    cli = options()
    with tempfile.TemporaryDirectory(prefix="papercheck-abc.", dir="/private/tmp") as tmp:
        verify(Path(tmp), cli.proof, cli.app, cli.proof_dir)
