"""Exercise the complete 15-row review, repair and corrected version with a loopback fixture."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from http.server import ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

from docx import Document
from openpyxl import load_workbook

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "papercheck")]
from materials_flow import ROOT, SyntheticModel, service
sys.path.insert(0, str(ROOT/"scripts"))
from coverage_demo import simulate
from test_full_review import MAIN, REF, sample


class MissingPair(SyntheticModel):
    def do_POST(self):
        assert self.path == "/v1/chat/completions" and "Authorization" not in self.headers
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert request["model"] == "coverage-fixture"
        if request["messages"] == [{"role": "user", "content": "Reply OK."}]:
            self.server.calls.append("probe")
            answer = "OK"
        else:
            raw = request["messages"][-1]["content"]
            assert "/Users/" not in raw and "/private/" not in raw and MAIN not in raw and REF not in raw
            payload = json.loads(raw)
            ids = [t["id"] for t in payload["targets"]]
            omit = "R1_12" in ids and self.server.omitted < 3
            self.server.omitted += int(omit)
            results = simulate(payload, omit)
            self.server.calls.append(dict(stage=payload["targets"][0]["kind"], targets=ids,
                                          returned=[r["id"] for r in results["receipts"]],
                                          findings=len(results["findings"]),
                                          lengths={row["id"]: len(row["text"]) for row in payload["units"]}))
            answer = json.dumps(results, ensure_ascii=False)
        self._reply({"choices":[{"finish_reason":"stop","message":{"content":answer}}]})


def run(args):
    out = args.output.resolve()
    out.mkdir(mode=0o700, parents=True, exist_ok=False)
    for name, changed in (("数字改动", True), ("数字还原", False)):
        (out / name).mkdir()
        for path, data in sample(changed).items():
            (out / name / path).write_bytes(data)
    with TemporaryDirectory(prefix="papercheck-full-") as tmp, ThreadingHTTPServer(("127.0.0.1", 0), MissingPair) as model:
        home, data = Path(tmp).resolve(), Path(tmp).resolve() / "isolated"
        data.mkdir(mode=0o700)
        model.calls, model.omitted = [], 0
        Thread(target=model.serve_forever, daemon=True).start()
        try:
            with service(data, home, args.app) as (port, session):
                options = dict(port=port, session=session, model=model.server_port, out=str(out),
                               pw=str(args.playwright), shell=str(args.shell), main=MAIN, ref=REF)
                env = dict(HOME=str(home), CFFIXED_USER_HOME=str(home), TMPDIR=str(home)+"/", LANG="en_US.UTF-8",
                           PATH=os.environ["PATH"])
                run = subprocess.run(["node",ROOT/"tests/full_review_flow.mjs"], env=env, input=json.dumps(options),
                                     text=True, capture_output=True, timeout=140)
                if run.returncode:
                    print(run.stderr.replace(session, "[session]")[-1700:], file=sys.stderr)
                    raise RuntimeError("Review coverage GUI failed")
        finally:
            model.shutdown()
    assert model.calls[:2] == ["catalog","probe"]
    calls = model.calls[2:]
    # The mock model owns the discrepancy. A missing receipt creates a gap,
    # and only the targeted repair can return the formal finding.
    assert [c["stage"] for c in calls] == ["main","material","relation","relation","relation","synthesis",
                                        "relation","main","material","relation","synthesis"], calls
    assert [len(c["targets"]) for c in calls[:3]] == [16,15,15] and calls[1]["lengths"]["M1R12"] == 905
    assert calls[3]["targets"] == calls[4]["targets"] == calls[6]["targets"] == ["R1_12"]
    assert not calls[3]["returned"] and not calls[4]["returned"] and calls[6]["returned"] == ["R1_12"]
    assert [i for i, row in enumerate(calls) if row["findings"]] == [6]
    for name, issues in (("缺少回执", 0), ("补查完成", 1), ("数字还原", 0)):
        doc = Document(out / (name + ".docx"))
        book = load_workbook(out / (name + ".xlsx"), read_only=True)
        try:
            assert [c.text for c in doc.tables[1].rows[0].cells] == list(next(book.active.iter_rows(min_row=9,values_only=True)))
            assert len(doc.tables[1].rows) == 1 + issues
            if issues:
                row = [c.text for c in doc.tables[1].rows[1].cells]
                assert "E13" in row[5] and "213" in row[4] and "299" in row[5]
                assert "第5行第5列" in row[3] and "209" not in row[3]
            word = str([c.text for table in doc.tables[2:] for r in table.rows for c in r.cells])
            excel = str(list(book["审查覆盖"].values))
            for text in (word, excel):
                assert ("R1_12" in text) == (name == "缺少回执")
                assert ("A13:G13" in text) == (name == "缺少回执")
        finally:
            book.close()
    evidence = dict(cases=json.loads(run.stdout), requests=calls, model="synthetic loopback", externalRequests=0)
    (out / "results.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2)+"\n",encoding="utf8")
    print("PASS 15 synthetic rows, one withheld pair, 2 retries, targeted repair, 6 exported files, corrected comparison",out)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("output", "playwright", "shell"):
        parser.add_argument(arg, type=Path)
    parser.add_argument("--app", type=Path)
    run(parser.parse_args())
