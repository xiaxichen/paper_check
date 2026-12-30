"""Run the real loopback service for either the browser or isolated Swift UI check.

Usage with Python -IB
    tests/verify_3033_config.py --browser <node> <playwright> <chromium> [--out <fresh-folder>]
    tests/verify_3033_config.py --native <compiled-3033_config> [--interactive] [--out <fresh-folder>]
Compile tests/macos/3033_config.swift beside scripts/macos/Service.swift and ReviewPage.swift.
"""
import argparse
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch

from openpyxl import Workbook

HERE = Path(__file__).resolve().parent
sys.path.insert(0,str(HERE.parent / "papercheck"))
from server import model_settings
from server.app import make_handler
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def run(args):
    with TemporaryDirectory(prefix="pc3033-config.", dir="/private/tmp" if sys.platform == "darwin" else None) as tmp:
        root = Path(tmp)
        home, work = root / "home", root / "fixture"
        home.mkdir()
        work.mkdir()
        env = {"LANG":"en_US.UTF-8","PATH":"/usr/bin:/bin:/opt/homebrew/bin",
               "HOME":str(home),"CFFIXED_USER_HOME":str(home),"TMPDIR":str(home)+"/"}
        (work / "filled.csv").write_text("词条\r\nIPRED\r\nipred\r\n体重\r\n\r\nIPRED\r\n123\r\n",
                                         encoding="utf-8-sig", newline="")
        (work / "encoding.csv").write_text('编号,术语\r\n一,"体重,基线"\r\n二,IPRED\r\n',encoding="gb18030",newline="")
        book = Workbook()
        book.active.title = "说明"
        book.active["A1"] = "请切换到下一页"
        page = book.create_sheet("变量词表")
        for i,entry in enumerate(["另列","IPRED","CL/F","THETA(1)","=SUM(1,2)","IPRED",None,123,"体重  基线"],1):
            page.cell(i,1,"标题" if i == 1 else f"备注{i}")
            page.cell(i,2,entry)
        book.save(work / "filled.xlsx")
        store = Store(work / "papercheck/data-user")
        service = SnapshotService(store)
        if args.browser:
            service.create_project("demo", name="导入测试")
        result = ResultService(store)
        session = secrets.token_hex(32)
        handler = make_handler(service, Orchestrator(store, result_service=result),
                               (HERE.parent/"papercheck/frontend").resolve(), result, desktop_session=session)
        with ThreadingHTTPServer(("127.0.0.1",0),handler) as http:
            url = f"http://127.0.0.1:{http.server_port}/"
            thread = Thread(target=http.serve_forever,daemon=True)
            thread.start()
            try:
                if args.native:
                    cmd = [args.native,work] + (["--interactive"] if args.interactive else [])
                    data = f"{url}\n{session}\n"
                else:
                    node, pw, chrom = args.browser
                    cmd = [node,HERE / "test_3033_config_ui.mjs",pw,chrom]
                    data = json.dumps({"origin":url.rstrip("/"),"session":session,"root":str(work)})
                with patch.object(model_settings.Keychain,"_load",side_effect=AssertionError("credential lookup")), \
                     patch.object(model_settings,"_model_request",side_effect=AssertionError("model call")):
                    subprocess.run(cmd, input=data, text=True, check=True, env=env, timeout=750 if args.interactive else 90)
            finally:
                http.shutdown()
                thread.join(3)
                handler.material_batches.close()
                if args.out:
                    args.out.mkdir(parents=True,exist_ok=False)
                    for p in work.iterdir():
                        if p.is_file() and p.suffix in (".csv",".xlsx",".png"):
                            shutil.copy2(p, args.out / p.name)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    select = parser.add_mutually_exclusive_group(required=True)
    select.add_argument("--native",type=Path)
    select.add_argument("--browser",nargs=3)
    parser.add_argument("--interactive",action="store_true")
    parser.add_argument("--out",type=Path)
    run(parser.parse_args())
