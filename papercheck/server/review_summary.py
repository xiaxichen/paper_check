"""Separate coverage, candidate decisions and the displayed (deduplicated) list.

Only numeric summaries leave the private receipts. A legacy exclusion count does
not reconstruct rejected rows or imply which ones would pass the new checks.
"""
from __future__ import annotations

import re
from collections import Counter

from .review_diagnostics import diagnostic

_OLD_FILTER = re.compile(r"已剔除 ([1-9]\d{0,4}) 条未通过本机核对的候选（([^。\n]{1,4096})）。")


def _count(value):
    return value if type(value) is int and value >= 0 else None


def _old_exclusions(model, rows):
    # The old rollup coalesced repeated messages. Prefer each individual receipt.
    reasons = [r.get("reason", "") for r in rows if r.get("status") == "partial"]
    if not reasons:
        reasons = [model.get("reason", "")]
    filtered = [(int(n), raw) for reason in reasons if isinstance(reason, str)
                for n,raw in _OLD_FILTER.findall(reason)]
    if not filtered:
        return None, []
    from .ai.semantic_triage import EXCLUSIONS, exclusion_code
    totals = Counter()
    for count,raw in filtered:
        breakdown = Counter()
        for part in re.split(r"(?<=条)、",raw):
            match = re.fullmatch(r"(.+) ([1-9]\d{0,4}) 条", part)
            if match:
                category = exclusion_code(ValueError(match[1]))
                breakdown[category] += int(match[2])
        if sum(breakdown.values()) == count:
            totals.update(breakdown)
    total = sum(n for n,_ in filtered)
    return total, ([{"code":k,"reason":EXCLUSIONS[k],"count":n} for k,n in totals.items()]
                   if sum(totals.values()) == total else [])


def _filter_only(task, cov, model, rows, submitted, total):
    if task.get("status") != "partial" or not total or submitted != total:
        return False
    if (len(rows) != total or any(r.get("status") not in ("partial", "completed") for r in rows)
            or not any(r.get("status") == "partial" for r in rows)):
        return False
    if any(r.get("status") == "partial" and not _OLD_FILTER.fullmatch(str(r.get("reason", "")))
           for r in rows):
        return False
    note = task.get("restrictedNote") or ""
    reason = str(model.get("reason") or "")
    if (not reason or _OLD_FILTER.sub("", reason) or note != "模型复核受限：" + reason
            or model.get("status") != "partial" or model.get("allRequestsFailed")):
        return False
    return not (cov.get("restrictedPages") or cov.get("restrictedPageCount")
                or cov.get("failedUnits") or cov.get("restrictedUnits")
                or cov.get("unverifiedEvidence") or cov.get("materials", {}).get("limited")
                or cov.get("pdfVision", {}).get("status") in ("partial", "failed", "unavailable")
                or any(r.get("restrictedGaps") for r in cov.get("directions", {}).values()
                       if isinstance(r, dict)))


def summary(task, findings=None):
    """Return an optional view. Never change the persisted status or any old receipt."""
    if not isinstance(task, dict):
        return {}
    cov = task.get("coverage") or {}
    model = cov.get("modelReview") or {}
    chapters = cov.get("chapterReview", {}).get("semantic") or {}
    if not model or model.get("status") == "disabled":
        return {}
    rows = [r for r in chapters.get("receipts", []) if isinstance(r, dict)]
    candidate = model.get("candidateReview")
    legacy = not isinstance(candidate, dict) and not model.get("diagnostic")
    candidate = candidate if isinstance(candidate, dict) else {}
    planned = _count(chapters.get("total"))
    attempted = sum(bool(r.get("attempts")) or bool(r.get("reused")) for r in rows)
    submitted = sum(any(a.get("submitted", True) for a in r.get("attempts", []) if isinstance(a,dict))
                    or (not r.get("attempts") and bool(r.get("reused"))) for r in rows)
    valid = sum(r.get("status") in ("completed", "partial") for r in rows)
    failed = sum(r.get("status") == "failed" for r in rows)
    skipped = _count(chapters.get("skipped")) or 0
    if planned is not None and rows and task.get("status") in ("completed", "partial", "failed"):
        skipped = max(skipped, planned - attempted)
    limited = (task.get("status") in ("partial", "failed", "interrupted") or
               model.get("status") in ("failed", "partial") or bool(skipped or failed))
    if legacy and _filter_only(task, cov, model, rows, submitted, planned):
        limited = False
    is_word = task.get("format") == "docx" or cov.get("locationMethod") == "structural" or bool(cov.get("structuralIndex"))
    total_units = _count((cov.get("structuralIndex") or {}).get("sectionCount") if is_word else cov.get("totalPageCount"))
    rejected, reasons = _old_exclusions(model, rows) if legacy else (
        _count(candidate.get("rejected")), candidate.get("exclusions", []))
    result = {
        "planned": planned,
        "submittedBatches": submitted if rows or planned == 0 else None,
        "returnedBatches": valid if rows or planned == 0 else None,
        "failedBatches": failed if rows or planned == 0 else None,
        "skippedBatches": skipped if planned is not None else None,
        "attempts": _count(chapters.get("attempts", model.get("calls"))),
        "submittedUnits": _count(model.get("submittedUnits")),
        "reviewedUnits": _count(model.get("reviewedUnits")),
        "totalUnits": total_units, "unitLabel": "章节" if is_word else "页",
        "legacy": legacy, "coverageLimited": bool(limited),
        "returned": _count(candidate.get("returned")),
        "admitted": _count(candidate.get("admitted")),
        "pending": _count(candidate.get("pending")),
        "rejected": rejected, "exclusions": reasons,
    }
    if findings is not None:
        ai = joint = 0
        for finding in findings:
            directions = set(finding.get("directions") or [finding.get("direction")])
            if "semantic" in directions:
                if len(directions) == 1:
                    ai += 1
                else:
                    joint += 1
        result.update(formalAI=ai, formalJoint=joint, formalLocal=len(findings)-ai-joint)
    return {"reviewSummary": result}


def progress_coverage(cov):
    """Add a safe explanation to pre-1026 failures only in the read view."""
    model = cov.get("modelReview") or {}
    if model.get("status") == "failed" and not model.get("diagnostic"):
        return {**cov, "modelReview": {**model, "diagnostic": diagnostic(model.get("reason") or "")}}
    return cov
