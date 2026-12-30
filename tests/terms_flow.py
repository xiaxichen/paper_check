"""Exercise a real isolated desktop service, two projects, restart and three synthetic reviews.

papercheck/.venv/bin/python -IB tests/terms_flow.py <new-output> <playwright-module> <chromium> [--app PATH]
The fixed test endpoint receives only the relevant, frozen terms. All decisions must come from this endpoint.
"""

from __future__ import annotations

import argparse
from hashlib import sha256
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from zipfile import ZipFile

from docx import Document
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))
from materials_flow import ROOT, SyntheticModel, service


PROJECT = ["血桨浓度", "TMAX_REF", "SYNTHETIC_PROJECT_CANARY"]
PERSONAL = ["药带动力学", "SYNTHETIC_PERSONAL_CANARY"]
UNUSED = [PROJECT[-1], PERSONAL[-1]]


def specimen(file):
    # Genuine sentences without descriptive hints like "常见错字" that skip typo detection.
    doc = Document()
    for line in ("冷冻样本的血桨浓度在次日完成测定。",
                 "本次药带动力学分析沿用了既定程序。",
                 "记录员按计划复核了给药频律。",
                 "浓度记录沿用字段 TMAX_REF，按原表排列。",
                 "$PK", "CL=THETA(1)*EXP(ETA(1));;",
                 "审阅结束后将结果归档。。"):
        doc.add_paragraph(line)
    doc.save(file)


def simulate(request):
    units = {row["id"]:row["text"] for row in request["units"]}
    findings=[]
    if request["targets"][0]["kind"]=="main":
        for row in request["units"]:
            for token in ("血桨浓度","药带动力学","频律","TMAX_REF","。。"):
                if token in row["text"] and token not in row.get("terms",[]):
                    findings.append(dict(targetId=row["id"], category="标点" if token=="。。" else
                        "语句衔接" if token=="TMAX_REF" else "错字", severity="Error" if token=="。。" else "Warning",
                        minTier="standard", source=dict(id=row["id"],quote=token),
                        related=[], reason="模拟模型判断该处文字或符号需要核实。"))
    ids={f["targetId"] for f in findings}
    receipts=[dict(id=t["id"],verdict="issue" if t["id"] in ids else "clear",
                   quotes={k:units[k] for k in t["refs"]}) for t in request["targets"]]
    return dict(batch=request["batch"],findings=findings,receipts=receipts,
                keepIds=[r["id"] for r in request.get("priorFindings",[])])


class WordModel(SyntheticModel):
    def do_POST(self):
        try:
            assert self.path == "/v1/chat/completions" and "Authorization" not in self.headers
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body["model"] == "word-fixture"
            wire = json.dumps(body, ensure_ascii=False)
            assert not any(tag in wire for tag in (*UNUSED, self.server.private_root, "/Users/", "pc_session="))
            if body["messages"] == [{"role": "user", "content": "Reply OK."}]:
                content = "OK"
                self.server.calls.append("probe")
            else:
                request = json.loads(body["messages"][-1]["content"])
                reply = simulate(request)
                self.server.calls.append({
                    "stage": request["targets"][0]["kind"] if "targets" in request else "text",
                    "proposals": [row["source"]["quote"] for row in reply["findings"]],
                })
                content = json.dumps(reply, ensure_ascii=False)
        except Exception as exc:
            self.server.failures.append(type(exc).__name__)
            self.send_error(422)
            return
        self._reply({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": content}}]})


def exports(output, stem, expected):
    doc = Document(output / (stem + ".docx"))
    book = load_workbook(output / (stem + ".xlsx"), read_only=True)
    try:
        excel = [[str(cell or "") for cell in row] for row in book.active.values]
        # Both app tracks contain the same seven-column formal list. The full
        # variant appends a separate coverage table.
        tables = [t for t in doc.tables if len(t.columns) == 7 and "问题类别" in t.rows[0].cells[2].text]
        assert len(tables) == 1
        rows = [[cell.text for cell in row.cells] for row in tables[0].rows]
        assert len(rows) == len(expected) + 1 and all(row in excel for row in rows)
        punctuation, = [row for row in rows[1:] if "。。" in row[4]]
        assert "第7段" in punctuation[3] and "$PK" not in punctuation[3] and "THETA(1)" not in punctuation[3]
        values = [row[4] for row in rows[1:]]
        assert all(sum(term in value for value in values) == 1 for term in expected), values
        for ext in (".docx", ".xlsx"):
            with ZipFile(output / (stem + ext)) as archive:
                for name in archive.namelist():
                    if name.endswith(".xml"):
                        xml = archive.read(name)
                        assert all(marker.encode() not in xml for marker in UNUSED)
        return len(values)
    finally:
        book.close()


def run(args):
    output = args.output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    with TemporaryDirectory(prefix="term-qa-") as temp, ThreadingHTTPServer(("127.0.0.1", 0), WordModel) as model:
        base = Path(temp).resolve()
        model.calls, model.failures, model.private_root = [], [], str(base)
        template = base / "词表合成稿.docx"
        specimen(template)
        digest = sha256(template.read_bytes()).hexdigest()
        data, home = base / "data", base / "home"
        for folder in (data, home):
            folder.mkdir(mode=0o700)
        env = {"HOME": str(home), "CFFIXED_USER_HOME": str(home), "TMPDIR": str(home) + "/",
               "PATH": os.environ["PATH"], "LANG": "en_US.UTF-8"}
        worker = Thread(target=model.serve_forever, daemon=True)
        worker.start()
        results = {}
        try:
            for phase in ("initial", "reopen"):
                with service(data, home, args.app) as (port, session):
                    payload = dict(phase=phase, port=port, session=session, model=model.server_port,
                                   pw=str(args.playwright.resolve()), shell=str(args.shell.resolve()),
                                   project=PROJECT, personal=PERSONAL, sample=str(template), out=str(output),
                                   previous=results.get("initial"))
                    check = subprocess.run(["node", ROOT / "tests/terms_flow.mjs"], env=env,
                                           input=json.dumps(payload), text=True, capture_output=True, timeout=170)
                    if check.returncode:
                        print(check.stderr.replace(session, "[session]")[-1600:], file=sys.stderr)
                        raise RuntimeError("Word-list GUI check failed at " + phase)
                    results[phase] = json.loads(check.stdout)
            assert not model.failures, model.failures
            full = results["initial"]["full"]
            sent=[r for r in model.calls if isinstance(r,dict)]
            assert [r["proposals"] for r in sent if r["stage"]=="main"] == [
                ["血桨浓度","药带动力学","频律","TMAX_REF","。。"],["频律","。。"],["血桨浓度","频律","TMAX_REF","。。"]], model.calls
            assert [r["stage"] for r in sent]==["main","synthesis"]*3,model.calls
            assert sha256(template.read_bytes()).hexdigest() == digest
            assert results["initial"]["before"] == results["reopen"]["history"]
            assert results["reopen"]["newA"]["projectId"] != results["reopen"]["newB"]["projectId"]
            exported = {stem: exports(output, stem, report["observed"]) for stem, report in (
                ("保存前", results["initial"]["before"]), ("项目甲", results["reopen"]["newA"]),
                ("项目乙", results["reopen"]["newB"]))}
            report = dict(results, synthetic=True, externalRequests=0, model="loopback fixture", calls=model.calls,
                          runtime="embedded" if args.app else "workspace", unchangedInput=True,
                          unusedTermsInModelRequests=False, exports=exported)
            # Keep a concise status trace in the failure log as well as checking
            # formal rows. Filtered language noise must not reappear as a gap.
            rounds = [results["initial"]["before"], results["reopen"]["newA"], results["reopen"]["newB"]]
            for item, accepted, count, matched in zip(rounds, (5, 2, 4),
                                                      (0, len(PROJECT)+len(PERSONAL), len(PERSONAL)), (0, 3, 1)):
                coverage = item["coverage"]
                if full:
                    assert coverage["main"] == dict(total=7, read=7, sent=7, returned=7, confirmed=7), coverage
                    assert coverage["synthesis"] == dict(total=1, read=1, sent=1, returned=1, confirmed=1)
                    assert coverage["status"] == "complete" and not coverage["incomplete"], coverage
                    assert len(coverage["candidates"]) == accepted, coverage
                    assert all(row[0]=="accepted" for row in coverage["candidates"]), coverage
                assert item["summary"] == dict(returned=accepted,admitted=accepted,pending=0,
                       rejected=0,limited=False,acceptedAI=accepted), item["summary"]
                assert item["status"] == "completed", item["status"]
                assert item["termsBound"] == count, item["termsBound"]
                language = item["language"]
                assert language["configuredTerms"] == count, language
                assert language["matchedTerms"] == matched, language
            (output / "terms-flow.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
            print("PASS term lists, restart, two projects, code exclusions, 6 exports", exported, report["runtime"])
        finally:
            model.shutdown()
            worker.join(timeout=5)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("请启用 Python 断言。")
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("output", "playwright", "shell"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--app", type=Path)
    options = parser.parse_args()
    if options.app:
        options.app = options.app.resolve(strict=True)
    run(options)
