"""Synthetic DOC round trip through the shipped importer, service, UI and exports.

Run on macOS: python -IB tests/doc_import_flow.py OUTPUT PLAYWRIGHT CHROMIUM [--app PATH]
The only external processes are a local Word fixture generator, the application's
service and a temporary Chromium profile. No credentials or real files are loaded.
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

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE))
from materials_flow import SyntheticModel, service
from test_legacy_word import MAC, make_doc


class LegacyFixture(SyntheticModel):
    """Return empty findings for this clean sample in either review protocol."""

    def do_POST(self):
        assert self.path == "/v1/chat/completions" and not self.headers.get("Authorization")
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert body["model"] == "doc-import-fixture"
        prompt = body["messages"][-1]["content"]
        if prompt == "Reply OK.":
            reply = "OK"
            self.server.calls.append("probe")
        else:
            payload = json.loads(prompt)
            assert self.server.private_root not in prompt and "/Users/" not in prompt
            draft = {"findings":[]}
            # The full-review variant also expects per-target acknowledgements.
            if "targets" in payload:
                texts = {u["id"]:u["text"] for u in payload["units"]}
                receipts = [
                    dict(id=t["id"], verdict="clear",
                         evidence=[dict(id=key,quote=texts[key]) for key in t["refs"]])
                    for t in payload["targets"]
                ]
                draft.update(batch=payload["batch"],receipts=receipts,
                             keepIds=[r["id"] for r in payload.get("priorFindings",[])])
            reply = json.dumps(draft,ensure_ascii=False)
            self.server.calls.append("review")
        self._reply({"choices":[{"finish_reason":"stop","message":{"role":"assistant","content":reply}}]})


def run(args):
    if not MAC or not __debug__:
        raise SystemExit("请在 macOS 使用启用断言的 Python 运行此项验证。")
    out = args.output.resolve()
    out.mkdir(mode=0o700,parents=True,exist_ok=False)
    with TemporaryDirectory(prefix="word-intake-") as tmp, ThreadingHTTPServer(
            ("127.0.0.1",0), LegacyFixture) as model:
        base = Path(tmp).resolve()
        data, home = base/"data", base/"home"
        data.mkdir(mode=0o700)
        home.mkdir(mode=0o700)
        original = home/"合成药代报告.doc"
        source = make_doc()
        assert source.startswith(bytes.fromhex("D0CF11E0A1B11AE1"))
        original.write_bytes(source)
        model.calls, model.private_root = [], str(base)
        worker = Thread(target=model.serve_forever,daemon=True)
        worker.start()
        try:
            with service(data,home,args.app.resolve() if args.app else None) as (port,session):
                params = dict(port=port, model=model.server_port, session=session,
                              pw=str(args.playwright.resolve()), shell=str(args.chromium.resolve()),
                              folder=str(home), out=str(out))
                env = dict(HOME=str(home), CFFIXED_USER_HOME=str(home), TMPDIR=str(home)+"/",
                           LANG="en_US.UTF-8", PATH=os.environ["PATH"])
                proc = subprocess.run(["node",HERE/"doc_import_flow.mjs"],cwd=home,env=env,
                                      input=json.dumps(params),text=True,capture_output=True,timeout=110)
                if proc.returncode:
                    raise RuntimeError(proc.stderr.replace(session,"[session]")[-1200:])
                result = json.loads(proc.stdout)
        finally:
            model.shutdown()
            worker.join(5)
        assert model.calls[:2] == ["catalog","probe"] and "review" in model.calls
        assert source == original.read_bytes()
        assert not list(home.glob("合成药代报告*.docx"))
        for ext in ("docx","xlsx"):
            file = out/("合成清单."+ext)
            with ZipFile(file) as z:
                assert z.testzip() is None
        book = load_workbook(out/"合成清单.xlsx",read_only=True)
        try:
            cells = [str(value) for row in book.active.values for value in row if value is not None]
        finally:
            book.close()
        word = Document(out/"合成清单.docx")
        texts = [p.text for p in word.paragraphs]
        texts += [cell.text for table in word.tables for row in table.rows for cell in row.cells]
        for values in (cells,texts):
            assert any("合成药代报告.doc（转换）.docx" in s for s in values), "导出缺少 DOC 转换副本标识"
        result.update(calls=model.calls,synthetic=True,originalUnchanged=True,
                      runtime="embedded" if args.app else "source",
                      images={f.name:sha256(f.read_bytes()).hexdigest() for f in sorted(out.glob("*.png"))})
        (out/"report.json").write_text(json.dumps(result,ensure_ascii=False,indent=2)+"\n")
        print("PASS binary DOC, local conversion, Chinese + 3×3 table + code, two exports and history",out)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("output","playwright","chromium"):
        parser.add_argument(name,type=Path)
    parser.add_argument("--app",type=Path)
    run(parser.parse_args())
