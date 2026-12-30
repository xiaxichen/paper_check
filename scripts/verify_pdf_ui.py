"""Offline PDF A/B regression, from Chromium to the actual workbench HTTP service.

Run papercheck/.venv/bin/python -IB scripts/verify_pdf_ui.py [new_output_dir].
Only HTTPS to the official model is replaced. No live mode or saved credentials.
The development fixtures and evidence are independent of the desktop distribution.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
from http.server import ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/pdf-vision"
MODEL = "deepseek-flash"
TOKEN = "offline-synthetic-only"
LOCKED = {
    "PDF图文试审-A.pdf": "bd23d86dade7c9eef4f62ebd4c9ae8acbf9cfd5dc2d78f608613734db72cd6ad",
    "PDF图文试审-B.pdf": "f1dd6445298b7a387b1a28b21a955afab4c7e6a51924773d9eb79178606dd378",
    "A-1-answer.json": "76e84558fb09075864cd965daaeb011d0f24d840ac49802def2b8e6447b2c274",
    "A-2-answer.json": "33b4bcb82bf5435046736287bbd418898763cc03d18ae0ab78e1c1786be30d82",
    "A-3-answer.json": "65c547692010f8d10e91bdb7e171c12624c0f90c13603332346aa2719fef8b18",
    "B-4-answer.json": "d5936d204b491e800db3803bfea27823e5b258d083404236f7a26a5af19a5c04",
    "B-5-answer.json": "33b4bcb82bf5435046736287bbd418898763cc03d18ae0ab78e1c1786be30d82",
    "B-6-answer.json": "48583703b072f5dce1ea4e8f7207e6708c400a40cc72f742afb51e029f524ebb",
}


def digest(content):
    return hashlib.sha256(content).hexdigest()


def off_network(event, args):
    if event in ("socket.bind", "socket.connect", "socket.sendto"):
        if args[1][0] != "127.0.0.1":
            raise PermissionError("Loopback only")
    if event.startswith("socket.get") and args and args[0] not in ("127.0.0.1", "localhost"):
        raise PermissionError("No external name resolution")
    if event == "ctypes.dlopen" and "Security.framework" in str(args[0]):
        raise PermissionError("No Keychain access in this test")


def provider(inputs, rendered, crops, calls):
    """Match the actual rendered PNG, not completion order across reader threads."""
    lock = threading.Lock()

    class Connection:
        def __init__(self, host, port, timeout):
            assert host == "api.deepseek.com" and port in (None, 443)

        def request(self, method, path, body=None, headers=None):
            assert headers.get("Authorization") == "Bearer " + TOKEN
            with lock:
                if method == "GET":
                    assert path == "/v1/models" and body is None and not calls
                    calls.append({"phase": "catalog"})
                    self.result = {"data": [{"id": MODEL}]}
                    return
                assert method == "POST" and path == "/v1/chat/completions"
                payload = json.loads(body)
                assert payload["model"] == MODEL and payload["stream"] is False
                messages = payload["messages"]
                if messages == [{"role": "user", "content": "Reply OK."}]:
                    assert len(calls) == 1 and payload["thinking"]["type"] == "disabled"
                    calls.append({"phase": "probe"})
                    answer = "OK"
                else:
                    assert 2 <= len(calls) < 12
                    assert [m["role"] for m in messages] == ["system", "user"]
                    parts = messages[1]["content"]
                    if isinstance(parts, str):
                        data = json.loads(parts)
                        texts = {u["id"]: u["text"] for u in data["units"]}
                        case = "A" if len(calls) < 7 else "B"
                        mode = data["targets"][0]["kind"]
                        assert mode == {5:"main", 6:"synthesis", 10:"main", 11:"synthesis"}[len(calls)]
                        calls.append({"phase": mode, "case": case})
                        receipts = [{"id": row["id"], "verdict": "clear", "evidence": [
                            {"id": k, "quote": texts[k]} for k in row["refs"]]} for row in data["targets"]]
                        result = {"batch": data["batch"], "receipts": receipts, "findings": []}
                        self.result = {"choices": [{"finish_reason": "stop", "message": {
                            "content": json.dumps(result, ensure_ascii=False)}}]}
                        return
                    units = json.loads(parts[0]["text"])["units"]
                    assert all(p["type"] == "image_url" for p in parts[1:])
                    urls = [p["image_url"]["url"] for p in parts[1:]]
                    prefix = "data:image/png;base64,"
                    assert all(u.startswith(prefix) for u in urls)
                    images = [base64.b64decode(u[len(prefix) :], validate=True) for u in urls]
                    assert all(img.startswith(b"\x89PNG\r\n\x1a\n") for img in images)
                    hashes = [digest(img) for img in images]
                    case, number = rendered[hashes[0]]
                    assert case == ("A" if len(calls) < 7 else "B")
                    thinking = payload["thinking"]["type"]
                    if "checkedPages" in messages[0]["content"]:
                        assert len(hashes) == 3 and number == 1 and rendered[hashes[1]] == (case, 2)
                        assert hashes[2] == crops[case] and thinking == "enabled"
                        assert "checkedPages 应为 [1, 2]" in messages[0]["content"]
                        text = "\n".join(u["text"] for u in units)
                        n = 27 if case == "A" else 30
                        assert f"安慰剂组有 {n} 人进入延长期" in text
                        assert "安慰剂组 ｜ 进入延长期 ｜ N = 30" in text
                        assert "进入延长期 / 人 ｜ 31 ｜ 30" in text
                        assert len(calls) in (4, 9)
                        number = 3
                    else:
                        assert len(hashes) == len(units) == 1 and units[0]["id"] == f"U{number}"
                        assert f"原稿第 {number} 页" in units[0]["text"]
                        if number == 1:
                            assert thinking == "enabled"
                    name = f"{case}-{number + (3 if case == 'B' else 0)}-answer.json"
                    assert all(c.get("receipt") != name for c in calls)
                    answer = inputs[name].decode()
                    calls.append(
                        dict(
                            case=case,
                            phase="review" if number == 3 else "read",
                            receipt=name,
                            pngSha256=hashes,
                            thinking=thinking,
                            effort=payload.get("reasoning_effort", ""),
                        )
                    )
                self.result = {"choices": [{"finish_reason": "stop", "message": {"content": answer}}]}

        def getresponse(self):
            data = json.dumps(self.result, ensure_ascii=False).encode()
            stream = BytesIO(data)
            stream.status, stream.length = 200, len(data)
            return stream

        def close(self):
            pass

    return Connection


def run():
    if not (__debug__ and sys.flags.isolated and sys.dont_write_bytecode):
        raise SystemExit("Use python -IB scripts/verify_pdf_ui.py with assertions enabled")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "output", nargs="?", type=Path, help="New directory, defaults to temporary output"
    )
    parser.add_argument(
        "--playwright",
        default=str(
            Path.home()
            / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/node_modules/playwright"
        ),
    )
    parser.add_argument("--chromium", default="")
    args = parser.parse_args()
    cached = sorted(
        (Path.home() / "Library/Caches/ms-playwright").glob(
            "chromium_headless_shell-*/chrome-headless-shell-*/chrome-headless-shell"
        )
    )
    chrome = args.chromium or str(cached[-1] if cached else "")
    os.umask(0o077)
    inputs = {name: (FIXTURES / name).read_bytes() for name in LOCKED}
    assert {name: digest(raw) for name, raw in inputs.items()} == LOCKED
    sys.addaudithook(off_network)
    with tempfile.TemporaryDirectory(prefix="papercheck-vision-") as tmp:
        env = {
            "HOME": tmp,
            "TMPDIR": tmp,
            "PATH": os.environ["PATH"],
            "LANG": "en_US.UTF-8",
            "XDG_CACHE_HOME": tmp,
            "HF_HUB_OFFLINE": "1",
        }
        os.environ.clear()
        os.environ.update(env)
        tempfile.tempdir = tmp
        folder = Path(tmp).resolve()
        contents = Path(sys.executable).resolve().parents[3]
        frozen = (contents / "Resources/build.json").is_file()
        if frozen:
            os.environ["PAPERCHECK_OCR_HELPER"] = str(contents / "MacOS/PapercheckOCR")
            product = Path(sys.prefix) / "lib/python3.12/site-packages"
            manifest = json.loads((contents / "Resources/build.json").read_text())
            for path, checksum in manifest["sourceSHA256"].items():
                if path.startswith(("papercheck/server/", "papercheck/frontend/")):
                    assert (
                        digest((product / Path(path).relative_to("papercheck")).read_bytes()) == checksum
                    )
        else:
            product = ROOT / "papercheck"
            sys.path.insert(0, str(product))
        import pymupdf
        from server import __version__
        from server.app import make_handler
        from server.orchestrator import Orchestrator
        from server.pdfparse import RENDER_DPI
        from server.pdfvision import render_png
        from server.results import ResultService
        from server.snapshot import SnapshotService
        from server.store import Store

        # The clean source tree has no prebuilt .app. Compile the signed
        # desktop helper's source counterpart before timing browser requests.
        if not frozen and sys.platform == "darwin":
            from server.ocr import _helper
            _helper()

        rendered, crops, previews, calls = {}, {}, {}, []
        anchors = {}
        for case in "AB":
            pdf = folder / f"PDF图文试审-{case}.pdf"
            pdf.write_bytes(inputs[pdf.name])
            previews[case] = {}
            with pymupdf.open(pdf) as source:
                assert len(source) == 2
                first = source[0]
                n_entered = 27 if case == "A" else 30
                sentence = (
                    f"完成核心期后，安慰剂组有 {n_entered} 人进入延长期。各阶段人数见图 1 和表 1。"
                )
                (text_box,) = first.search_for(sentence)
                (figure,) = first.get_image_info()
                # The review prompt adds one enlarged view with two PDF points
                # of margin. Check its pixels against the original raster region.
                expanded = dict(
                    zip(
                        ("x0", "y0", "x1", "y1"), (v + d for v, d in zip(figure["bbox"], (-2, -2, 2, 2)))
                    )
                )
                crops[case] = digest(render_png(pdf, 1, expanded))
                if case == "A":
                    for kind, box in [("text", text_box), ("vision", figure["bbox"])]:
                        x, y, right, bottom = box
                        anchors[kind] = [x, y, right - x, bottom - y]
                for n in (1, 2):
                    rendered[digest(render_png(pdf, n))] = (case, n)
                    png = source[n - 1].get_pixmap(dpi=RENDER_DPI).tobytes("png")
                    previews[case][n] = digest(png)
        assert len(rendered) == 4
        store = Store(folder / "db")
        svc, repo = SnapshotService(store), ResultService(store)
        session = secrets.token_hex(32)
        handler = make_handler(
            svc, Orchestrator(store, repo), product / "frontend", repo, desktop_session=session
        )
        with (
            patch.object(http.client, "HTTPSConnection", provider(inputs, rendered, crops, calls)),
            ThreadingHTTPServer(("127.0.0.1", 0), handler) as server,
        ):
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                command = [
                    "node",
                    str(Path(__file__).with_suffix(".mjs")),
                    str(server.server_port),
                    str(folder),
                    args.playwright,
                    chrome,
                ]
                settings = dict(session=session, token=TOKEN, previews=previews)
                proc = subprocess.run(
                    command,
                    cwd=ROOT,
                    env=env,
                    input=json.dumps(settings),
                    text=True,
                    capture_output=True,
                    timeout=150,
                )
            finally:
                server.shutdown()
                thread.join(5)
        if proc.returncode:
            print(
                proc.stderr.replace(TOKEN, "[redacted]").replace(session, "[redacted]")[-1800:],
                file=sys.stderr,
            )
            print("Provider phases:", [c.get("receipt", c["phase"]) for c in calls], file=sys.stderr)
            raise SystemExit(1)
        report = json.loads(proc.stdout)
        assert len(calls) == 12 and len(store.load_registry()) == 1
        evidence = report["tests"]["A"]["evidence"]
        assert [e["source"] for e in evidence] == ["text", "vision", "vision"]
        for e in evidence:
            # Compare each CSS highlight with the native text or figure's PDF
            # rectangle measured above. Allow at most one rendered pixel of error.
            for axis, (percent, pt) in enumerate(
                zip(e["highlightPercent"], anchors[e["source"]], strict=True)
            ):
                assert abs(percent / 100 * e["dimensions"][axis % 2] - pt * RENDER_DPI / 72) < 1
        tasks = svc.load_tasks(next(iter(store.load_registry())))
        assert len(tasks) == 2
        for task in tasks:
            name = task["originalName"]
            assert task["status"] == "completed" and task["pdfVision"] and task["modelCallLimit"] == "all" and task["fullReview"]
            assert task["sourceSha256"] == digest((folder / name).read_bytes()) == LOCKED[name]
            coverage = task["coverage"]
            assert coverage["modelReview"]["calls"] == 5 and coverage["fullReview"]["status"] == "complete"
            vision = coverage["pdfVision"]
            assert vision["status"] == "completed" and vision["reviewedPages"] == vision[
                "transcribedPages"
            ] == [1, 2]
            assert vision["coveredTextBatches"] == vision["textBatches"] == 1
            assert not any(vision[k] for k in ("failedPages", "unreviewedPages", "unreviewedTextPages"))
        assert not any(TOKEN.encode() in f.read_bytes() for f in store.root.rglob("*") if f.is_file())
        assert not (store.root / "model-profiles.json").exists()
        assert all(digest((FIXTURES / name).read_bytes()) == h for name, h in LOCKED.items())
        report.update(
            service=__version__,
            build=manifest["build"] if frozen else "workspace",
            mode="offline-https-replay",
            calls=calls,
            inputs=LOCKED,
            verifiedCropPixels=True,
            verifiedHighlightGeometry=True,
            originalUnchanged=True,
            persistedCredentials=False,
            passed=True,
        )
        record = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
        assert TOKEN not in record and session not in record
        shots = folder / "screens"
        (shots / "results.json").write_text(record, encoding="utf-8")
        output = (
            args.output.resolve()
            if args.output
            else Path(tempfile.mkdtemp(prefix="pdf-ui-proof-", dir=folder.parent)) / "report"
        )
        shutil.copytree(shots, output)
        print("PASS", __version__, output)


if __name__ == "__main__":
    run()
