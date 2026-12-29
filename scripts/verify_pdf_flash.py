"""Opt-in verification of the release code with hash-locked public/synthetic data only.
Never reads user profiles, Keychain entries or the default store. Without --live no
provider connection is allowed. For an embedded test use its Python with -IB.
"""

from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import sys
import termios
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if not (Path(sys.executable).resolve().parents[3] / "Resources/build.json").is_file():
    sys.path.insert(0, str(ROOT / "papercheck"))
import pymupdf
from server import __version__, adapters, model_settings
from server.ai.pdf_review import page_evidence
from server.browser import evidence, preview_path
from server.exporter import export_to_docx, export_to_xlsx
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService, sha256_of_file
from server.store import Store

SAMPLES = {
    "A": ("PDF图文试审-A.pdf", "bd23d86dade7c9eef4f62ebd4c9ae8acbf9cfd5dc2d78f608613734db72cd6ad", None),
    "B": ("PDF图文试审-B.pdf", "f1dd6445298b7a387b1a28b21a955afab4c7e6a51924773d9eb79178606dd378", None),
    "flow": (
        "EMA-Isturisa-EPAR.pdf",
        "703f4e5d35e7838fe106e59d84c25830a16c4efaf858989f34f67e34cd40e21b",
        [53],
    ),
    "EMA": (
        "EMA-Isturisa-EPAR.pdf",
        "703f4e5d35e7838fe106e59d84c25830a16c4efaf858989f34f67e34cd40e21b",
        [52, 53, 54],
    ),
    "table": (
        "EMA-Isturisa-EPAR.pdf",
        "703f4e5d35e7838fe106e59d84c25830a16c4efaf858989f34f67e34cd40e21b",
        [58, 59],
    ),
    "BE": (
        "CHN-Be-2013-10-16.pdf",
        "2f03ffc4807877adf1aafdccc76ce86cfa086d45ef11f5cebd9955189957b84c",
        [3],
    ),
    "DDI": ("CHN-DDI-2025.pdf", "4ff9177ae98ff35b43b0c7b5ed5e4133d1bdf346022a65fd2fd435da91198d39", [2]),
    "forest": (
        "EMA-Isturisa-EPAR.pdf",
        "703f4e5d35e7838fe106e59d84c25830a16c4efaf858989f34f67e34cd40e21b",
        [32],
    ),
    "whole": (
        "EMA-Isturisa-EPAR.pdf",
        "703f4e5d35e7838fe106e59d84c25830a16c4efaf858989f34f67e34cd40e21b",
        None,
    ),
}


def _credential():
    if not sys.stdin.isatty():
        raise SystemExit("Only a private terminal can enter the credential")
    raw = termios.tcgetattr(0)
    changed = termios.tcgetattr(0)
    changed[3] &= ~termios.ECHO
    termios.tcsetattr(0, termios.TCSAFLUSH, changed)
    try:
        assert not termios.tcgetattr(0)[3] & termios.ECHO
        print("HIDDEN INPUT READY", flush=True)
        return sys.stdin.readline().strip()
    finally:
        termios.tcsetattr(0, termios.TCSADRAIN, raw)


def _layout_stub(raw):
    """Deterministic transport fixture. Use index IDs, never claim visual accuracy."""
    from server.pdfvision import plan_pages

    plans = {e["page"]: e for e in plan_pages(raw)}
    labels = {}
    for page in raw["pages"]:
        for f in page.get("figures", []):
            region = f.get("visual") or {}
            if region.get("figureType") == "flow":
                labels[(page["pageNo"], f.get("figureLabel"))] = [
                    x["text"]
                    for x in region.get("textLines", [])
                    if re.fullmatch(r"(?i)n\s*[=＝]\s*\d+", x["text"].strip())
                ]

    def factory(n):
        out = []
        seen = set()
        for r in plans[n]["regions"]:
            kind = r["kind"] if r["kind"] in ("figure", "table") else "text"
            label = r["label"]
            if (kind, label) in seen:
                continue
            seen.add((kind, label))
            title = "合成回执"
            if label and kind != "text":
                title = ("图" if kind == "figure" else "表") + label
            tokens = labels.get((n, label)) if kind == "figure" else None
            out.append(
                dict(
                    kind=kind,
                    label=title,
                    columns=["分组", "数量"],
                    rows=[[f"模拟行{i}", v] for i, v in enumerate(tokens or ["1"], 1)],
                )
            )
        return out

    return factory


def _fake(data, factory=None):
    """Exercise cost, dispatch and evidence routing, not provider accuracy."""
    content = data["messages"][-1]["content"]
    if isinstance(content, str):
        return {"content": '{"findings":[]}'}
    system = data["messages"][0]["content"]
    units = json.loads(content[0]["text"])["units"]
    if "checkedPages" in system:
        p = json.loads(re.search(r"checkedPages 应为 (\[[\d, ]+\])", system)[1])
        return {"content": json.dumps({"checkedPages": p, "findings": []})}
    if factory:
        pages = [dict(id=u["id"], status="ok", blocks=factory(int(u["id"][1:]))) for u in units]
        return {"content": json.dumps({"pages": pages})}
    blocks = [
        dict(kind=k, label="", columns=["测试列"], rows=[["合成回执"]])
        for k in ("figure", "table", "table", "figure", "table", "text")
    ]
    return {
        "content": json.dumps({"pages": [dict(id=u["id"], status="ok", blocks=blocks) for u in units]})
    }


def run():
    parser = argparse.ArgumentParser()
    parser.add_argument("out", type=Path)
    parser.add_argument("samples", type=Path)
    parser.add_argument("cases", nargs="+", choices=list(SAMPLES))
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--progress-audit", action="store_true", help="Offline only. Verify saved phase receipts and the completion journal.")
    parser.add_argument(
        "--layout-stub",
        action="store_true",
        help="Offline only. Simulate a full structured response for each selected region.",
    )
    parser.add_argument("--limit", type=int, choices=[24, 96, 240], default=96)
    args = parser.parse_args()
    assert __debug__ and sys.flags.dont_write_bytecode and sys.flags.isolated
    assert len(args.cases) == len(set(args.cases))
    assert not (args.live and ("whole" in args.cases or args.layout_stub or args.progress_audit))
    os.umask(0o077)
    root = args.out.resolve()
    root.mkdir(parents=True)
    os.environ.pop("PAPERCHECK_BASE_URL", None)
    os.environ.pop("PAPERCHECK_API_KEY", None)
    os.environ.pop("PAPERCHECK_MODEL", None)
    os.environ.update(HOME=str(root), TMPDIR=str(root), XDG_CACHE_HOME=str(root), HF_HUB_OFFLINE="1")
    if not args.live:

        def offline(event, values):
            if event.startswith("socket."):
                raise PermissionError("no network")

        sys.addaudithook(offline)
    inputs = {}
    for k in args.cases:
        name, digest, selection = SAMPLES[k]
        p = (args.samples if k in ("A", "B") else ROOT / "output/pdf/解析调研样本") / name
        assert sha256_of_file(p) == digest
        if selection:
            q = root / (k + ".pdf")
            with pymupdf.open(p) as source, pymupdf.open() as subset:
                for page in selection:
                    subset.insert_pdf(
                        source, from_page=page - 1, to_page=page - 1, links=False, annots=False
                    )
                subset.save(q, garbage=4, deflate=True)
            p = q
        inputs[k] = (p.resolve(), sha256_of_file(p))
    store = Store(root / "db")
    svc = SnapshotService(store)
    svc.create_project("public")
    key = _credential() if args.live else "offline-fixture"
    if args.live:
        assert key.startswith("sk-") and key[3:].isalnum()
    settings = model_settings.SavedModels(store)
    with patch.object(
        model_settings,
        "check_profile",
        model_settings.check_profile if args.live else lambda profile: None,
    ):
        profile = settings.configure(
            dict(model="deepseek-flash", endpoint="https://api.deepseek.com", apiKey=key, remember=False)
        )
    assert profile["imageSupported"]
    print("profile ok", __version__, flush=True)
    gateway = adapters.LocalModelGateway
    old = gateway._post
    log = []
    lock = threading.Lock()
    factories = {}
    active = threading.local()
    read_http = http.client.HTTPResponse.read

    def measured(response, *args, **kwargs):
        buf = read_http(response, *args, **kwargs)
        if response.status == 200 and getattr(active, "obj", None) is not None:
            try:
                obj = json.loads(buf)
                stop = obj["choices"][0]["finish_reason"]
                active.obj["finish"] = stop if stop in ("stop", "length", "content_filter") else "other"
                usage = obj["usage"]
                active.obj["tokens"] = {
                    x: int(usage.get(x, 0))
                    for x in (
                        "prompt_tokens",
                        "completion_tokens",
                        "prompt_cache_hit_tokens",
                        "prompt_cache_miss_tokens",
                    )
                }
            except (ValueError, KeyError, IndexError, TypeError, RecursionError):
                pass
        return buf

    def traced(profile, request, timeout, **options):
        assert profile.endpoint == "https://api.deepseek.com/v1/chat/completions"
        assert profile.model == "deepseek-flash" and profile.key == key
        body = request["messages"][-1]["content"]
        kind = (
            "text"
            if isinstance(body, str)
            else "review"
            if "checkedPages" in request["messages"][0]["content"]
            else "read"
        )
        with lock:
            if args.live and (len(log) >= 42 or len(now) >= 10):
                raise adapters.ModelRequestError("公开验收达到测试上限")
            obj = {
                "case": current,
                "phase": kind,
                "images": len(body) - 1 if isinstance(body, list) else 0,
                "thinking": request["thinking"]["type"],
                "seq": len(log) + 1,
            }
            obj["effort"] = request.get("reasoning_effort", "")
            active.obj = obj
            log.append(obj)
            now.append(obj)
        t = time.monotonic()
        try:
            if args.layout_stub and current not in factories:
                with lock:
                    if current not in factories:
                        source = store.cache_dir("public") / job["documentVersion"] / "parse-index.json"
                        factories[current] = _layout_stub(json.loads(source.read_text()))
            result = (
                old(profile, request, timeout, **options)
                if args.live
                else _fake(request, factories.get(current))
            )
            obj["ok"] = True
            obj["digest"] = hashlib.sha256(result["content"].encode()).hexdigest()
            if args.live:
                # Test-only model content (public or synthetic), never credentials, requests or hidden reasoning.
                (root / f"{current}-{obj['seq']}-answer.json").write_text(result["content"])
            return result
        finally:
            obj["seconds"] = round(time.monotonic() - t, 2)
            print(
                obj["seq"],
                current,
                kind,
                obj["images"],
                obj["seconds"],
                obj.get("ok", False),
                flush=True,
            )

    summary = {
        "version": __version__,
        "live": args.live,
        "simulation": None if args.live else "matched-labels" if args.layout_stub else "missing-labels",
        "limit": args.limit,
        "tests": {},
        "requests": log,
    }
    with (
        patch.object(gateway, "_post", staticmethod(traced)),
        patch.object(http.client.HTTPResponse, "read", measured),
    ):
        for current, (path, h) in inputs.items():
            now = []
            job, _ = svc.create_review(
                "public",
                "test-" + current,
                str(path),
                profile["modelConfigId"],
                model_call_limit=args.limit,
                pdf_vision=True,
            )
            repo = ResultService(store)
            t = time.monotonic()
            worker = Orchestrator(store, repo)
            if args.progress_audit:
                from server.activity import ReviewActivity

                activity = ReviewActivity(store)
                receipts = []

                def on_commit(task):
                    activity.observe(task)
                    receipts.append(dict(status=task["status"], sequence=task["sequence"], **task["progress"]))

                worker.on_progress = on_commit
            state = worker.start_review("public", job["taskId"])
            cov = state["coverage"]
            c = cov["pdfVision"]
            model = cov["modelReview"]
            report = dict(
                status=state["status"],
                seconds=round(time.monotonic() - t, 2),
                input=h,
                sourcePages=SAMPLES[current][2],
                model=model,
                vision=c,
                anchors=[],
                previews=0,
                extracted={},
                permissions=cov.get("permissions", {}).get("inferenceFields"),
            )
            assert sha256_of_file(path) == state["sourceSha256"] == h
            if state.get("resultId"):
                task, record = state["taskId"], state["resultId"]
                saved = repo.reload("public", record)
                ident = dict(
                    taskId=[task], resultId=[record], documentVersion=[state["documentVersion"]]
                )
                for pg in c["details"]:
                    if not pg.get("blocks"):
                        continue
                    page = pg["page"]
                    args1 = {**ident, "page": [str(page)]}
                    data = page_evidence(store, repo, "public", args1)
                    assert data["page"] == page
                    assert (
                        page_evidence(
                            store, repo, "public", {**args1, "preview": ["page"]}
                        ).read_bytes()[:4]
                        == b"\x89PNG"
                    )
                    report["previews"] += 1
                    report["extracted"][page] = [
                        dict(
                            kind=q["kind"],
                            rows=len(q["rows"]),
                            columns=len(q["columns"]),
                            continuesFrom=q.get("continuesFrom"),
                            hasContinuationRow=bool(q.get("continuedRow")),
                        )
                        for q in data["blocks"]
                    ]
                for f in saved["findings"]:
                    proof = evidence(
                        store, repo, task, {**ident, "projectId": ["public"], "findingId": [f["id"]]}
                    )
                    visual = False
                    for ref in [proof["source"], *proof["related"]]:
                        if ref["detail"].get("source") == "vision":
                            visual = True
                            assert preview_path(store, proof, ref["locationId"]).is_file()
                    report["anchors"].append(
                        {
                            "rule": f.get("ruleId"),
                            "category": f["category"],
                            "visual": visual,
                            "related": len(f["related"]),
                            "level": f["severity"],
                        }
                    )
                for ext, func in [("xlsx", export_to_xlsx), ("docx", export_to_docx)]:
                    file = root / (current + "." + ext)
                    func(store, "public", task, record, "strict", file)
                    assert file.stat().st_size > 1000
                report["exports"] = True
            if args.progress_audit:
                assert receipts and receipts[-1]["status"] == state["status"]
                event, = activity.list(native=True)["unread"]
                assert event["resultId"] == state.get("resultId") and event["status"] == state["status"]
                assert not activity.list()["active"]
                for row in receipts:
                    assert row["timingAvailable"] and row["elapsedMs"] == sum(row["stageMs"].values())
                    if row["total"] is not None:
                        assert row["completed"] + row["restricted"] == row["processed"] <= row["total"]
                        assert row["processed"] + row["skipped"] <= row["total"]
                for prior, later in zip(receipts, receipts[1:]):
                    assert prior["sequence"] <= later["sequence"]
                    assert prior["elapsedMs"] <= later["elapsedMs"], (prior, later)
                report["progress"] = receipts
                report["notice"] = {"count": 1, "state": event["status"], "resultMatched": True}
            summary["tests"][current] = report
            serialized = json.dumps(summary, ensure_ascii=False, indent=2)
            if args.live:
                assert key not in serialized
            (root / "summary.json").write_text(serialized)
            print(
                "done",
                current,
                state["status"],
                model["calls"],
                len(now),
                c["status"],
                len(c["reviewedPages"]),
                len(c["plannedPages"]),
                c.get("reason", "")[:150],
                len(report["anchors"]),
                flush=True,
            )
            assert len(now) <= args.limit
            if not state.get("resultId"):
                break
    assert not any(key.encode() in f.read_bytes() for f in root.rglob("*.json"))
    print("completed", len(log), flush=True)


if __name__ == "__main__":
    run()
