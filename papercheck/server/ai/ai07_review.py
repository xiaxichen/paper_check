"""Assemble the model's decisions for storage. Preserve order, grades and distinct IDs."""
from __future__ import annotations

from copy import deepcopy

from ..locator import validate_anchors
from .findings import CheckResult, SEVERITY_ERROR, SEVERITY_WARNING


def _receipts(results):
    if isinstance(results, CheckResult) or isinstance(results, dict) and "direction" in results:
        results = [results]
    elif isinstance(results, dict):
        results = results.values()
    for entry in results or ():
        if isinstance(entry, CheckResult):
            entry = entry.to_dict()
        if not isinstance(entry, dict) or entry.get("direction") != "semantic":
            raise ValueError("审查记录缺少可核实的模型来源。")
        yield entry


def aggregate_review(check_results, *, locator_query=None, coverage=None):
    """Perform a final locator integrity check, without resolving any content dispute."""
    cov = dict(coverage or {})
    directions = cov.setdefault("directions", {})
    findings = []
    for receipt in _receipts(check_results):
        rows = receipt.get("findings") or []
        findings.extend(deepcopy(rows))
        entry = directions.setdefault("semantic", {"candidateCount": 0, "notes": []})
        entry["candidateCount"] = len(findings)
        entry["notes"].extend(receipt.get("notes", []))
        if receipt.get("restrictedGaps"):
            entry.setdefault("restrictedGaps", []).extend(receipt["restrictedGaps"])
    if locator_query is not None:
        invalid = [r for r in validate_anchors(findings, locator_query) if r["problems"]]
        if invalid:
            # A changed index is a storage/integrity error. A saved record must
            # never silently lose a citation or have its severity rewritten.
            raise ValueError("保存前原文定位索引发生变化，请核实本轮原稿和索引。")
    return {
        "findings": findings, "coverage": cov, "mergeLog": [],
        "counts": {
            "candidates": len(findings), "merged": len(findings),
            "error": sum(f["severity"] == SEVERITY_ERROR for f in findings),
            "warning": sum(f["severity"] == SEVERITY_WARNING for f in findings),
            "dropped": 0, "downgraded": 0,
        },
    }


def candidates_to_finalize_findings(check_results, *, locator_query=None):
    return aggregate_review(check_results, locator_query=locator_query)["findings"]


def to_finalize_payload(check_results, *, locator_query=None, coverage=None, restricted_note=""):
    result = aggregate_review(check_results, locator_query=locator_query, coverage=coverage)
    return {"findings": result["findings"], "coverage": result["coverage"],
            "restricted_note": restricted_note, "aggregate": result}
