"""Verify two offline verify_pdf_flash.py --progress-audit runs. Export only counters and page numbers."""
from __future__ import annotations
from pathlib import Path
import argparse
import hashlib
import json
import os
from itertools import groupby
from zipfile import ZipFile


def load(src):
    return json.loads(src.read_bytes())


def check(folder, budget):
    summary = load(folder / "summary.json")
    test = summary["tests"]["whole"]
    assert summary["live"] is False and summary["simulation"] == "matched-labels"
    assert summary["limit"] == budget
    expected_calls = {24: 24, 96: 78}[budget]
    assert len(summary["requests"]) == test["model"]["calls"] == expected_calls
    assert test["notice"] == {"count": 1, "state": "partial", "resultMatched": True}
    assert test["status"] == "partial"
    task, = load(next((folder / "db").rglob("tasks.json")))
    assert task["status"] == test["notice"]["state"]
    assert task["sourceSha256"] == test["input"]
    result = load(next((folder / "db").rglob(task["resultId"] + ".json")))
    for field in ("taskId", "resultId", "documentVersion", "projectId", "status"):
        assert result[field] == task[field]
    assert len(result["findings"]) == result["findingsCount"]
    pages = task["coverage"]["restrictedPages"]
    assert [r["pageNo"] for r in pages] == [55]
    assert {r["reason"] for r in pages[0]["reasons"]} == {"ocr_uncertain_text"}
    vision = test["vision"]
    assert vision["totalPages"] == 134 and len(set(vision["plannedPages"])) == 60
    reviewed = set(vision["reviewedPages"])
    gaps = set(vision["unreviewedPages"])
    assert reviewed.isdisjoint(gaps) and reviewed | gaps == set(vision["plannedPages"])
    assert len(reviewed) == (16 if budget == 24 else 60)
    assert vision["unreviewedTextPages"] == (list(range(49, 135)) if budget == 24 else [])
    assert vision["status"] == ("partial" if budget == 24 else "completed")
    assert vision["planAdjusted"] == (budget == 96)
    receipts = test["progress"]
    assert [k for k, _ in groupby(r["phase"] for r in receipts)] == [
        "reading", "local", "ai", "saving", "finished"
    ]
    assert [k for k, _ in groupby(r["step"] for r in receipts if r["phase"] == "ai")] == ["vision", "semantic"]
    for a, b in zip(receipts, receipts[1:]):
        assert a["sequence"] <= b["sequence"]
        assert a["elapsedMs"] <= b["elapsedMs"]
        for stage in ("reading", "local", "ai", "saving"):
            assert a["stageMs"][stage] <= b["stageMs"][stage]
            if stage not in (a["phase"], b["phase"]):
                assert a["stageMs"][stage] == b["stageMs"][stage]
    for r in receipts:
        assert r["timingAvailable"] and r["elapsedMs"] == sum(r["stageMs"].values())
        assert sum(r["stepMs"].values()) == r["stageMs"]["ai"]
        if r["phase"] in ("saving", "finished"):
            assert r["total"] is None and r["processed"] is None
    counted = {}
    for step, covered, total in (
        ("vision", vision["readBatches"], vision["plannedReadBatches"]),
        ("semantic", vision["coveredTextBatches"], vision["textBatches"]),
    ):
        rows = [r for r in receipts if r["step"] == step and r["total"] is not None]
        unique = [i for i, _ in groupby(r["processed"] for r in rows)]
        assert unique == list(range(covered + 1))
        assert rows[-1]["skipped"] + covered == total
        assert all(r["total"] == total and r["processed"] == r["completed"] + r["restricted"] for r in rows)
        counted[step] = dict(total=total, processed=covered, skipped=rows[-1]["skipped"], values=unique)
    assert counted["vision"]["total"] == 30
    assert counted["semantic"]["total"] == (47 if budget == 24 else 48)
    assert test["exports"]
    for suffix in ("xlsx", "docx"):
        with ZipFile(folder / ("whole." + suffix)) as archive:
            assert archive.testzip() is None
    return dict(version=summary["version"], source=test["input"], budget=budget,
                model="offline simulated responses", actualRequests=expected_calls, pageCount=134,
                plannedImagePages=vision["plannedPages"], reviewedImagePages=sorted(reviewed),
                unreviewedImagePages=sorted(gaps), unreviewedTextPages=vision["unreviewedTextPages"],
                localRestrictions=pages, planAdjusted=vision["planAdjusted"], visionStatus=vision["status"],
                finalStatus=task["status"], notice=test["notice"], batches=counted, receipts=receipts,
                exports=["docx", "xlsx"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("limit24", type=Path)
    parser.add_argument("limit96", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    assert __debug__
    os.umask(0o077)
    results = [check(args.limit24, 24), check(args.limit96, 96)]
    assert results[0]["source"] == results[1]["source"]
    args.output.mkdir(exist_ok=True, parents=True)
    for data in results:
        path = args.output / ("budget-" + str(data["budget"]) + ".json")
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        print(path.name, hashlib.sha256(path.read_bytes()).hexdigest(), len(data["receipts"]), "checkpoints")


if __name__ == "__main__":
    main()
