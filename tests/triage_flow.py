"""Run the candidate review UI against the workspace or --app's embedded service.

Generate a 19-chapter DOCX, issue explicit AI-only decisions, restart the service
and check all exported files. The storage root, HOME and browser are temporary.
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

from docx import Document
from openpyxl import load_workbook

sys.path.insert(0, str(Path(__file__).resolve().parent))
from materials_flow import service, SyntheticModel, ROOT


REPORT = "合成研究报告.docx"
LEFT = "受试者 A01 在给药后 1、2、4、8 h 的实测浓度为 1.39、2.26、6.12、3.25 ng/mL。"
RIGHT = LEFT.replace("A01", "B02")
NOTES = [
    "分析采用 PBPK 模型。", "观测记录含 BLQ。", "模型关键参数由拟合获得。", "已生成虚拟人群。",
    "药物暴露量下降。", "AUC 升高。",
]
REASONS = [
    "请核实所用模型的版本说明。", "请核实 BLQ 的处理办法。",
    "请核实关键参数的数据来源。", "请核实虚拟人群的构建依据。",
]
DISCARD = "本条仅用于检查过滤后的隔离"


def make_report(path):
    document = Document()
    for n in range(1, 20):
        document.add_heading(f"第 {n} 章 合成研究记录", level=1)
        if n <= 16:
            document.add_paragraph(f"示例段落 {n} 中有句句重复。")
            if n <= len(NOTES):
                document.add_paragraph(NOTES[n-1])
        elif n == 17:
            document.add_paragraph(LEFT)
        elif n == 18:
            document.add_paragraph(RIGHT + "是否共用对照尚待核实。")
        else:
            document.add_paragraph("其他研究说明见附表。")
    document.save(path)


def findings(units):
    def ref(needle, quote=None):
        matched, = (unit for unit in units if needle in unit["text"])
        return {"id": matched["id"], "quote": quote or needle}

    def issue(category, reason, source, *related):
        return {"category": category, "reason": reason, "source": source, "related": list(related),
                "targetId": source["id"], "severity":"Warning", "minTier":"standard"}

    checked = [issue("错字", "句字重复。", ref(f"示例段落 {n} 中有", "句句")) for n in range(1, 17)]
    checked.extend(issue("报告遗漏", reason, ref(note)) for note, reason in zip(NOTES, REASONS))
    checked.extend([
        issue("前后矛盾", "请核实暴露量的统计口径。", ref(NOTES[4]), ref(NOTES[5])),
        issue("数据完整性", "两组有 4 个读数重合，请核实。", ref(LEFT), ref(RIGHT)),
        issue("词语误用", DISCARD, ref("其他研究说明见附表。", "没有出现在原稿的引文")),
    ])
    assert len(checked) == 23
    return checked


class LocalModel(SyntheticModel):
    def do_POST(self):
        assert self.path == "/v1/chat/completions" and "Authorization" not in self.headers
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == "case-check"
        if body["messages"] == [{"role": "user", "content": "Reply OK."}]:
            self.server.calls.append("probe")
            text = "OK"
        else:
            raw = body["messages"][-1]["content"]
            assert self.server.private_root not in raw and "/Users/" not in raw and REPORT not in raw
            data = json.loads(raw)
            kind = data["targets"][0]["kind"]
            self.server.calls.append(kind)
            rows = findings(data["units"]) if kind == "main" else []
            if kind == "recheck":
                assert list(data["candidateQuestions"]) == ["C1_23"]
            else:
                assert kind in ("main", "synthesis")
            # Six additional, independently addressed source paragraphs carry
            # explicit requests for human judgment. The unmatched quotation is
            # sent back to this same fixture, which withdraws it on recheck.
            verdicts = {r["targetId"]: "uncertain" if 16 <= i < 22 else "issue"
                        for i,r in enumerate(rows)}
            units = {u["id"]:u["text"] for u in data["units"]}
            receipts = [{"id": t["id"], "verdict": verdicts.get(t["id"], "clear"),
                         "quotes": {k: units[k] for k in t["refs"]}} for t in data["targets"]]
            text = json.dumps(dict(batch=data["batch"], findings=rows, receipts=receipts,
                keepIds=[r["id"] for r in data.get("priorFindings",[])]),ensure_ascii=False)
        self._reply({"choices": [{"finish_reason": "stop", "message": {"content": text}}]})


def export_text(path):
    if path.suffix == ".xlsx":
        book = load_workbook(path, read_only=True)
        try:
            return "\n".join(str(cell.value) for sheet in book for row in sheet for cell in row)
        finally:
            book.close()
    doc = Document(path)
    lines = [p.text for p in doc.paragraphs]
    lines.extend(cell.text for table in doc.tables for row in table.rows for cell in row.cells)
    return "\n".join(lines)


def verify_files(output):
    for ext in ("xlsx", "docx"):
        formal = export_text(output / ("正式清单." + ext))
        triage = export_text(output / ("全部候选." + ext))
        accepted = export_text(output / ("已采纳." + ext))
        assert "句字重复" in formal
        assert DISCARD not in formal + triage + accepted
        assert all(reason not in formal for reason in REASONS)
        assert all(reason in triage for reason in REASONS)
        assert all(fragment in triage for fragment in ("已采纳", "已忽略", "误判", "待核实", "A01", "B02"))
        assert REASONS[0] in accepted and all(reason not in accepted for reason in REASONS[1:])
        assert all(fragment in accepted for fragment in ("1 / 17", "已采纳", NOTES[0], "第 1 章"))


def run(args):
    output = args.output.resolve()
    output.mkdir(mode=0o700, exist_ok=False, parents=True)
    with TemporaryDirectory(prefix="triage-round-") as tmp, ThreadingHTTPServer(("127.0.0.1", 0), LocalModel) as model:
        base = Path(tmp).resolve()
        data, home = base / "storage", base / "user"
        for directory in (home, data):
            directory.mkdir(mode=0o700)
        sample = base / REPORT
        make_report(sample)
        digest = sha256(sample.read_bytes()).digest()
        model.private_root = str(base)
        model.calls = []
        Thread(target=model.serve_forever, daemon=True).start()
        runs = {}
        try:
            for phase in ("first", "reopen"):
                with service(data, home, args.app.resolve() if args.app else None) as (port, session):
                    options = dict(port=port, session=session, phase=phase, model=model.server_port, out=str(output),
                                   sample=str(sample), pw=str(args.playwright.resolve()), shell=str(args.shell.resolve()))
                    env = {"HOME": str(home), "TMPDIR": str(home) + "/", "CFFIXED_USER_HOME": str(home),
                           "LANG": "en_US.UTF-8", "PATH": os.environ["PATH"]}
                    result = subprocess.run(["node", ROOT / "tests/triage_flow.mjs"], input=json.dumps(options),
                                            text=True, capture_output=True, timeout=140, env=env)
                    if result.returncode:
                        print(result.stderr.replace(session, "[session]")[-2500:], file=sys.stderr)
                        raise RuntimeError("Candidate review failed during " + phase)
                    runs[phase] = json.loads(result.stdout)
                # Corrections precede synthesis so the final review also sees corrected opinions.
                assert model.calls == ["catalog", "probe", "main", "recheck", "synthesis"], model.calls
                assert digest == sha256(sample.read_bytes()).digest()
        finally:
            model.shutdown()
        assert runs["first"]["identity"] == runs["reopen"]["identity"]
        assert runs["first"]["position"] == runs["reopen"]["position"]
        assert runs["first"]["revision"] == runs["reopen"]["revision"]
        assert runs["first"]["summary"] == runs["reopen"]["summary"]
        verify_files(output)
        runs.update(modelCalls=model.calls, originalUnchanged=True, exportCount=6,
                    runtime="embedded" if args.app else "workspace")
        (output / "results.json").write_text(json.dumps(runs, indent=2, ensure_ascii=False) + "\n")
        print("PASS", runs["runtime"], "19 chapters, 23 proposals, original evidence, feedback, restart and 6 exports")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("output", "playwright", "shell"):
        parser.add_argument(key, type=Path)
    parser.add_argument("--app", type=Path)
    run(parser.parse_args())
