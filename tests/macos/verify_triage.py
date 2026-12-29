"""Check real candidate decisions, evidence and downloads after a private service restart.

papercheck/.venv/bin/python -IB tests/macos/verify_triage.py [--app PATH] [--proof] [--proof-dir NEW]
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Thread
from urllib.parse import quote

from docx import Document
from openpyxl import load_workbook
import pymupdf

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
from materials_flow import service
from qa_support import compile_host, options, qa_app, save_proof

PROJECT = "triageqa"
MODEL = "offline-triage"
REDACTED = "rejected-synthetic-column-detail"
IDS = ("projectId", "taskId", "resultId", "documentVersion")
FORMAL = (
    ("研究目的", "系统评价", "请核对评价范围和主要观察目标。"),
    ("研究设计", "适当调整", "请核对调整条件是否明确。"),
    ("研究人群", "多数受试者", "请核对所指人群及分母。"),
    ("采样安排", "适时采样", "请核对采样时间窗。"),
    ("暴露指标", "较大幅度", "请核对比较基准和变化幅度。"),
    ("药时曲线", "总体平稳", "请核对曲线的观察时段。"),
    ("研究方法", "常规方法", "请核对所用方法的名称。"),
    ("数据来源", "历史记录", "请核对所引数据的时间范围。"),
    ("质量控制", "必要复测", "请核对触发复测的条件。"),
    ("参数估计", "拟合良好", "请核对拟合评价指标。"),
    ("敏感性分析", "变化不大", "请核对敏感性阈值。"),
    ("协变量分析", "相关因素", "请核对协变量的具体范围。"),
    ("个体差异", "个别受试者", "请核对涉及的个体范围。"),
    ("外部验证", "一定差异", "请核对验证集差异的方向。"),
    ("结果解释", "临床相关", "请核对判断相关性的依据。"),
    ("总结", "基本一致", "请核对一致性评价口径。"),
)
GAPS = (
    ("分析采用 PBPK 模型。", "请核实所用模型的版本说明。"),
    ("观测记录含 BLQ。", "请核实 BLQ 的处理办法。"),
    ("模型关键参数由拟合获得。", "请核实关键参数的数据来源。"),
    ("已生成虚拟人群。", "请核实虚拟人群的构建依据。"),
)
EXPOSURE = ("药物暴露量下降。", "AUC 升高。")
LEFT = "受试者 A01 在给药后 1、2、4、8 h 的实测浓度为 1.39、2.26、6.12、3.25 ng/mL。"
RIGHT = LEFT.replace("A01", "B02")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def sources():
    paths = [Path(__file__).resolve(), HERE / "VerifyTriage.swift", HERE / "qa_support.py",
             HERE.parent / "materials_flow.py", HERE.parent / "material_cases.py",
             ROOT / "scripts/macos/Service.swift", ROOT / "scripts/macos/ReviewPage.swift"]
    for pattern in ("papercheck/frontend/*.js", "papercheck/frontend/*.css", "papercheck/frontend/index.html",
                    "papercheck/server/*.py", "papercheck/server/ai/*.py"):
        paths.extend(sorted(ROOT.glob(pattern)))
    return {p.relative_to(ROOT).as_posix(): digest(p) for p in paths}


def report(path):
    doc = Document()
    doc.core_properties.author = "本机合成验证"
    for number, (heading, phrase, _) in enumerate(FORMAL, 1):
        doc.add_heading(f"{number} {heading}", level=1)
        doc.add_paragraph(f"{heading}采用“{phrase}”的表述。")
        if number <= len(GAPS):
            doc.add_paragraph(GAPS[number - 1][0])
        elif number in (5, 6):
            doc.add_paragraph(EXPOSURE[number - 5])
    doc.add_heading("17 实测记录甲", level=1)
    doc.add_paragraph(LEFT)
    doc.add_heading("18 实测记录乙", level=1)
    doc.add_paragraph(RIGHT + "是否共用对照尚待核实。")
    doc.add_heading("19 组别汇总", level=1)
    table = doc.add_table(rows=2, cols=3)
    for row, texts in zip(table.rows, (("组别", "期初", "期末"), ("汇总组", "10", "10"))):
        for cell, text in zip(row.cells, texts):
            cell.text = text
    doc.add_paragraph("本次复核通过。。")
    doc.add_paragraph("试验数据经双人核对，，处理流程另列。")
    doc.add_paragraph("附表已经锁定。。")
    doc.save(path)


def proposals(units):
    """Bind every citation to the identifiers actually submitted by the production parser."""
    def cite(text, row=None):
        unit, = [u for u in units if (row or text) in u["text"]]
        assert text in unit["text"]
        return {"id": unit["id"], "quote": text}

    def item(category, reason, source, *related):
        return {"category": category, "reason": reason, "source": source, "related": list(related)}

    rows = [item("措辞含混", reason, cite(phrase)) for _, phrase, reason in FORMAL]
    rows.append(item("前后矛盾", "请核实暴露量的统计口径。", *map(cite, EXPOSURE)))
    rows.extend(item("报告遗漏", reason, cite(text)) for text, reason in GAPS)
    rows.append(item("数据完整性", "两组有 4 个读数重合，请核实。", cite(LEFT), cite(RIGHT)))
    rows.append(item("词语误用", REDACTED, cite("10", row="汇总组")))
    return rows


class LocalReplies(BaseHTTPRequestHandler):
    """No credentials, no remote routes and no persistent model settings."""
    def log_message(self, *_):
        pass

    def respond(self, obj):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        assert self.path == "/v1/models" and "Authorization" not in self.headers
        self.server.calls.append("catalog")
        self.respond({"data": [{"id": MODEL}]})

    def do_POST(self):
        assert self.path == "/v1/chat/completions" and "Authorization" not in self.headers
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["model"] == MODEL and len(request["messages"]) == 2
        prompt = request["messages"][-1]["content"]
        assert "/private/" not in prompt and "/Users/" not in prompt
        payload = json.loads(prompt)
        assert set(payload) == {"units"}
        if payload["units"] == [{"id": "U1", "text": "本轮模拟错误的结构化回复。"}]:
            self.server.calls.append("malformed")
            self.respond({"choices": [{"finish_reason": "stop", "message": {"content": REDACTED}}]})
            return
        rows = proposals(payload["units"])
        self.server.calls.append("review")
        self.respond({"choices": [{"finish_reason": "stop", "message": {
            "content": json.dumps({"findings": rows}, ensure_ascii=False)}}]})


@contextmanager
def api(storage, home, app):
    with service(storage, home, app) as (port, session):
        assert port > 1024 and port != 8765

        def request(path, payload=None, status=200, extra=None):
            conn = HTTPConnection("127.0.0.1", port, timeout=35)
            headers = {"Cookie": "pc_session=" + session, "Origin": f"http://127.0.0.1:{port}"}
            if isinstance(payload, dict):
                headers["Content-Type"] = "application/json"
                payload = json.dumps(payload).encode()
            try:
                conn.request("POST" if payload is not None else "GET", path, payload, headers | (extra or {}))
                response = conn.getresponse()
                raw = response.read()
                assert REDACTED.encode() not in raw
                assert response.status == status, (path, response.status, raw[:200])
                return json.loads(raw)
            finally:
                conn.close()

        yield request


def result_path(ids):
    return f"/api/reviews/{ids['taskId']}/results/{ids['resultId']}?projectId={PROJECT}&tier=strict"


def seed(work, storage, app):
    project = work / "临床药理合成项目"
    project.mkdir()
    original = work / "模型研究报告.docx"
    report(original)
    source_hash = digest(original)
    with ThreadingHTTPServer(("127.0.0.1", 0), LocalReplies) as model:
        assert model.server_port > 1024 and model.server_port != 8765
        model.calls = []
        thread = Thread(target=model.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        try:
            with api(storage, work / "home", app) as request:
                request("/api/projects", {"projectId": PROJECT, "name": project.name,
                                         "directory": str(project)}, 201)
                config = request("/api/model/session", {
                    "endpoint": f"http://127.0.0.1:{model.server_port}/v1", "model": MODEL,
                    "remember": False}, 201)
                job = request("/api/reviews/upload", original.read_bytes(), 201, {
                    "Content-Type": "application/octet-stream", "X-Papercheck-Project": PROJECT,
                    "X-Papercheck-Name": quote(original.name), "X-Papercheck-Request": "synthetic-19",
                    "X-Papercheck-Model": config["modelConfigId"]})
                task = request("/api/reviews/start", {"projectId": PROJECT, "taskId": job["taskId"]})
                assert model.calls == ["catalog", "review"], model.calls
                assert task["status"] == "completed" and not task.get("restrictedNote"), (
                    task["status"], task.get("restrictedNote"), task.get("failureReason"))
                assert task["archive"]["results"]["status"] == "saved"
                ids = {key: task[key] for key in IDS}
                result = request(result_path(ids))
                data = request("/api/triage/list", ids)
                # Persist an independent failure through the same review pipeline.
                malformed = Document()
                malformed.add_paragraph("本轮模拟错误的结构化回复。")
                buf = BytesIO()
                malformed.save(buf)
                second = request("/api/reviews/upload", buf.getvalue(), 201, {
                    "Content-Type": "application/octet-stream", "X-Papercheck-Project": PROJECT,
                    "X-Papercheck-Name": quote("模型回复异常示例.docx"), "X-Papercheck-Request": "bad-structure",
                    "X-Papercheck-Model": config["modelConfigId"]})
                failed = request("/api/reviews/start", {"projectId": PROJECT, "taskId": second["taskId"]})
                assert failed["status"] == "failed" and not failed.get("resultId")
                assert failed["coverage"]["modelReview"]["diagnostic"]["code"] == "invalid_json"
                assert model.calls == ["catalog", "review", "malformed"], model.calls
                assert request("/api/model/profiles") == {"profiles": []}
        finally:
            model.shutdown()
            thread.join(5)
    assert source_hash == digest(original)
    assert result["status"] == "completed" and not result["header"]["restrictedNote"]
    scope = result["header"]["checkedScope"]
    summary = result["reviewSummary"]
    assert scope["modelReview"]["status"] == "completed" and scope["modelReview"]["calls"] == 1
    assert summary["planned"] == summary["submittedBatches"] == summary["returnedBatches"] == 1
    assert not summary["coverageLimited"] and not summary["legacy"]
    assert summary["totalUnits"] == summary["submittedUnits"] == summary["reviewedUnits"] == 19, summary
    assert [summary[k] for k in ("returned", "admitted", "pending", "rejected")] == [23, 16, 6, 1], summary
    assert summary["exclusions"][0]["code"] == "column"
    rows = result["findings"]
    local = sum("semantic" not in f["directions"] for f in rows)
    ai = sum(f["directions"] == ["semantic"] for f in rows)
    assert (16, 7, 0) == (ai, local, len(rows) - ai - local) == (
        summary["formalAI"], summary["formalLocal"], summary["formalJoint"])
    assert [result[k] for k in ("findingsCount", "errorCount", "warningCount")] == [23, 3, 20]
    assert data["revision"] == 0 and len(data["items"]) == 6
    assert all(row["decision"] == "pending" and row["source"]["locationId"] for row in data["items"])
    first = data["items"][0]
    assert first["checkCode"] == "relation" and first["id"] == "candidate-1-17"
    assert (first["source"]["excerpt"], first["related"][0]["excerpt"]) == EXPOSURE
    fixture = {"ids": ids, "summary": summary, "items": data["items"], "formal": len(rows),
               "failedId": failed["taskId"]}
    (work / "fixture.json").write_text(json.dumps(fixture, ensure_ascii=False))
    return project, original, result, data


def fingerprint(project, original, storage):
    private = storage / "projects" / PROJECT
    frozen = {}
    for folder in (project / "项目资料", project / "审查结果", private / "snapshots", private / "results"):
        assert folder.is_dir() and not folder.is_symlink()
        files = [p for p in folder.rglob("*") if p.is_file() and not p.name.startswith(".review-")]
        assert files
        for path in files:
            assert not path.is_symlink()
            stat = path.stat()
            frozen[path] = (digest(path), stat.st_ino, stat.st_mtime_ns)
    frozen[original] = (digest(original), original.stat().st_ino, original.stat().st_mtime_ns)
    return frozen


def sheet(path):
    book = load_workbook(path, read_only=True)
    try:
        assert len(book.worksheets) == 1
        rows = list(book.active.rows)
        assert not any(c.data_type == "f" for row in rows for c in row)
        return [[str(c.value) if c.value is not None else "" for c in row] for row in rows]
    finally:
        book.close()


def check_exports(downloads, project, result, data):
    names = {f"{title}.{ext}" for title in ("全部候选", "已采纳", "正式清单") for ext in ("xlsx", "docx")}
    assert {p.name for p in downloads.iterdir()} == names
    for path in downloads.iterdir():
        assert path.is_file() and not path.is_symlink() and path.stat().st_mode & 0o777 == 0o600
    pending = data["items"]
    for title, count in (("全部候选", 6), ("已采纳", 1)):
        doc = Document(downloads / (title + ".docx"))
        text = "\n".join(p.text for p in doc.paragraphs)
        entries = sheet(downloads / (title + ".xlsx"))
        start = next(i for i, row in enumerate(entries) if row[0] == "批次 / 序号")
        assert len(entries[start]) == 8 and len(entries[start+1:]) == count
        for output in (text, "\n".join(" ".join(line) for line in entries)):
            assert REDACTED not in output and "复核修订 1" in output and "已采纳" in output
            assert result["documentVersion"] in output and result["resultId"] in output
            for index, item in enumerate(pending):
                assert (item["reason"] in output) == (index < count)
                if index < count:
                    assert item["checkReason"] in output
                    for ref in (item["source"], *item["related"]):
                        assert ref["excerpt"] in output and ref["positionText"] in output
        for i, row in enumerate(entries[start+1:]):
            item = pending[i]
            assert row[1:7] == ["已采纳" if i == 0 else "待核实", item["category"], item["reason"],
                                item["checkReason"], item["source"]["positionText"], item["source"]["excerpt"]]
    # All four issued lists must have identical seven columns and row order,
    # with no candidate reason or feedback in either the header or table.
    formal = list((project / "审查结果").glob("*/*.*")) + list(downloads.glob("正式清单.*"))
    assert sorted(p.suffix for p in formal) == [".docx", ".docx", ".xlsx", ".xlsx"]
    originals = []
    for path in formal:
        if path.suffix == ".docx":
            doc = Document(path)
            records = [[cell.text for cell in row.cells] for table in doc.tables for row in table.rows]
        else:
            records = sheet(path)
        output = "\n".join(" ".join(row) for row in records)
        assert "已采纳" not in output and REDACTED not in output
        assert not any(item["reason"] in output for item in pending)
        start = next(i for i, row in enumerate(records) if row[0] == "序号")
        rows = records[start:]
        assert len(rows) == 24 and all(len(row) == 7 for row in rows)
        assert [(r[0], r[1], r[4]) for r in rows[1:]] == [
            (f["id"], f["severity"], f["source"]["excerpt"]) for f in result["findings"]]
        originals.append(rows)
    assert all(rows == originals[0] for rows in originals)


def verify(work, keep, app, proof_dir=None):
    initial = sources()
    for name in ("home", "tmp", "proof", "downloads"):
        (work / name).mkdir(mode=0o700)
    home = str(work / "home")
    env = dict(HOME=home, CFFIXED_USER_HOME=home, TMPDIR=str(work / "tmp") + "/",
               PATH="/usr/bin:/bin:/usr/sbin:/sbin", LANG="en_US.UTF-8")
    os.environ.update(env)
    installed, runtime = qa_app(app, work, env, initial)
    args = [work / "VerifyTriage", work]
    if installed:
        args.append(installed)
        storage = work / "support/Papercheck"
    else:
        storage = work / "papercheck/data-user"
        storage.parent.mkdir()
        for name in ("server", "frontend", ".venv"):
            (storage.parent / name).symlink_to(ROOT / "papercheck" / name)
    storage.mkdir(mode=0o700, parents=True)
    project, original, result, initial_items = seed(work, storage, installed)
    frozen = fingerprint(project, original, storage)
    print("PASS 19 章单批已核验并归档，模拟模型和预置服务已退出", flush=True)
    compile_host(args[0], runtime["targetArchitecture"], env)
    completed = subprocess.run(args, text=True, cwd=work, env=env, timeout=150,
                               stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)
    print(completed.stdout, end="", flush=True)
    completed.check_returncode()
    checks = [line[5:] for line in completed.stdout.splitlines() if line.startswith("PASS ")]
    assert len(checks) == 7 and all("/private/" not in line and "/Users/" not in line for line in checks)
    with api(storage, work / "home", installed) as request:
        ids = {key: result[key] for key in IDS}
        final = request("/api/triage/list", ids)
        assert final["revision"] == 5 and final["items"][0]["decision"] == "accepted"
        assert final["items"][1:] == initial_items["items"][1:]
        assert {**final["items"][0], "decision": "pending"} == initial_items["items"][0]
        assert request(result_path(ids)) == result
        history = request(f"/api/projects/{PROJECT}/history")["history"]
        assert len(history) == 2 and {r["status"] for r in history} == {"failed", "completed"}
        assert [r.get("resultId") for r in history if r["status"] == "completed"] == [result["resultId"]]
    assert frozen == fingerprint(project, original, storage)
    assert not (storage / "model-profiles.json").exists()
    assert not any((work / "tmp").rglob("review.*"))
    assert all(REDACTED not in p.read_text() for p in storage.rglob("*.json"))
    check_exports(work / "downloads", project, result, initial_items)
    screenshots = sorted((work / "proof").glob("*.png"))
    assert len(screenshots) == 12
    sizes = {}
    for png in screenshots:
        image = pymupdf.Pixmap(str(png))
        sizes[png.name] = (image.width, image.height)
        pixels = image.samples[::113]
        assert min(pixels) < 125 and max(pixels) > 225, png.name
    viewports = [(1280, 900), (740, 500), (390, 780)]
    # WKSnapshotConfiguration takes a size in points. The PNG uses the actual
    # backing scale of the hidden window on both standard and Retina displays.
    scale, = [s for s in (1, 2) if {(w*s, h*s) for w, h in viewports} == set(sizes.values())]
    if installed:
        subprocess.run(["codesign", "--verify", "--strict", "--deep", installed], check=True, env=env)
    current = sources()
    changed = sorted(k for k in set(initial) | set(current) if initial.get(k) != current.get(k))
    assert not changed, ("Source changed during test, rerun against a stable revision.", changed)
    if keep:
        info = {
            **runtime, "isolatedHome": True, "hiddenWKWebView": True, "privateLoopbackServices": 3,
            "syntheticModel": {"catalogRequests": 1, "reviewRequests": 2, "externalRequests": 0,
                               "valid": 1, "failed": 1, "failureCode": "invalid_json"},
            "viewports": viewports, "backingScale": scale,
            "checks": checks, "reviewSummary": result["reviewSummary"], "strictErrors": 3, "strictWarnings": 20,
            "savedUsing": "WKDownload with isolated save destinations", "savedRevision": final["revision"],
            "afterRestart": {"accepted": 1, "pending": 5, "unchangedFiles": len(frozen)},
            "exports": {"defaultRows": 23, "candidateRows": 6, "filteredRows": 1, "mode": "0600",
                        "formats": ["xlsx", "docx"], "matchesAutomaticArchive": True},
            "screenshots": {p.name: {"size": sizes[p.name], "sha256": digest(p)} for p in screenshots},
            "sourceSHA256": initial,
        }
        save_proof(work, "triage", info, proof_dir)
    print("PASS 再次重启核对修订 5，六份导出内容及权限正确，正式 Word 和 Excel 与自动归档逐格一致")


if __name__ == "__main__":
    os.umask(0o077)
    cli = options()
    with tempfile.TemporaryDirectory(prefix="papercheck-triage.", dir="/private/tmp") as tmp:
        verify(Path(tmp), cli.proof, cli.app, cli.proof_dir)
