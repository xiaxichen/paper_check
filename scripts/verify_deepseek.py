"""Opt-in live smoke test. Only fixed synthetic paragraphs go to the selected provider."""
from pathlib import Path
import getpass
import json
import shutil
import sys
import tempfile
import time
from unittest.mock import patch

from docx import Document

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.adapters import LocalModelGateway, register_session_model
from server.exporter import export_to_docx, export_to_xlsx
from server.orchestrator import Orchestrator
from server.results import ResultService
from server.snapshot import SnapshotService
from server.store import Store


def run():
    if not sys.stdin.isatty():
        raise SystemExit("请在本机交互终端中运行。")
    output = None
    if len(sys.argv) == 3 and sys.argv[1] == "--save-demo":
        output = Path(sys.argv[2])
        output.mkdir(parents=True, exist_ok=False)
    elif len(sys.argv) > 1:
        raise SystemExit("用法：verify_deepseek.py [--save-demo 新样例目录]")
    profile = register_session_model(
        "https://api.deepseek.com/v1", "deepseek-flash",
        getpass.getpass("DeepSeek API key (hidden): ").strip()
    )
    gateway_call = LocalModelGateway.complete
    calls = 0

    def count(self, *args):
        nonlocal calls
        calls += 1
        return gateway_call(self, *args)

    with tempfile.TemporaryDirectory(prefix="papercheck-live-") as raw, \
            patch.object(LocalModelGateway, "complete", count):
        folder = Path(raw)
        store = Store(folder / "data")
        svc = SnapshotService(store)
        svc.create_project("demo", "合成对照")
        results = ResultService(store)
        orch = Orchestrator(store, results)
        outcomes = []
        for i, conclusion in enumerate(("全部采血均在进食标准早餐后进行。", "全部采血均在早餐前空腹状态下进行。")):
            path = folder / "稿件.docx"
            doc = Document()
            doc.add_heading("合成观察报告", level=1)
            doc.add_paragraph("本报告仅涉及一组受试者，每人仅接受一次采血。")
            doc.add_heading("研究方法", level=2)
            doc.add_paragraph("本研究所有受试者均在早餐前空腹采血，采血结束后方可进食。")
            doc.add_heading("实际执行情况", level=2)
            doc.add_paragraph(conclusion)
            doc.save(path)
            task, _ = svc.create_review("demo", f"synthetic-{i}", str(path), profile)
            before = calls
            start = time.monotonic()
            task = orch.start_review("demo", task["taskId"])
            duration = round(time.monotonic() - start, 1)
            semantic = task["coverage"]["modelReview"]
            row = {"case": ["conflict", "control"][i], "model": "deepseek-flash",
                   "modelReview": semantic, "taskStatus": task["status"],
                   "seconds": duration, "modelRequests": calls-before}
            if not task.get("resultId") or semantic["status"] == "failed":
                print(json.dumps(row, ensure_ascii=False), flush=True)
                return 2
            before_read = calls
            ids = ("demo", task["taskId"], task["resultId"])
            tiers = [results.query(*ids, tier) for tier in ("relaxed","standard","strict")]
            findings = tiers[-1]["findings"]
            checked = [x for x in findings if "semantic" in x.get("directions", ())]
            label = "01-矛盾稿" if i == 0 else "02-修订稿"
            row["counts"] = [t["findingsCount"] for t in tiers]
            row["verifiedPairs"] = sum(bool(x["source"].get("locationId"))
                and any(a.get("locationId") and a["locationId"]!=x["source"].get("locationId")
                        for a in x["related"]) for x in checked)
            row["categories"] = [x["category"] for x in checked]
            assert all(ref["excerpt"] in "\n".join(p.text for p in doc.paragraphs)
                       for finding in checked for ref in [finding["source"], *finding["related"]])
            if output:
                shutil.copyfile(path, output / (label + ".docx"))
            for fmt, export in (("docx",export_to_docx),("xlsx",export_to_xlsx)):
                out = folder/f"report-{i}.{fmt}"
                meta = export(store, *ids, "standard", str(out))
                assert meta["findingsCount"] == tiers[1]["findingsCount"] and out.is_file()
                if output:
                    shutil.copyfile(out, output / f"{label}-标准档.{fmt}")
            row["extraRequestsAfterTierAndExport"] = calls-before_read
            print(json.dumps(row, ensure_ascii=False), flush=True)
            outcomes.append(
                semantic["status"] == "completed" and row["modelRequests"] == 1
                and row["extraRequestsAfterTierAndExport"] == 0
                and (row["verifiedPairs"] >= 1 if not i else not checked)
            )
        return 0 if all(outcomes) else 3


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except Exception as exc:
        print("合成审查未完成，错误类型", type(exc).__name__, file=sys.stderr)
        raise SystemExit(1)
