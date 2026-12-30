"""Local read views over immutable results. No review judgement or network I/O."""
from __future__ import annotations

from collections import Counter, defaultdict

from .models import ApiError
from .round_evidence import actual_report


def unavailable(note="暂时无法核对该处上下文，已保留原引文。"):
    return dict(found=False, kind="text", position="", before="", focus="", after="", note=note)


def _refs(finding):
    return [finding["source"], *(finding.get("related") or [])]


def project_contexts(store, task, rows):
    """Never prevent opening the saved list when one of its documents is offline."""
    if not rows:
        return {}
    from .finding_context import contexts_for
    try:
        projected = contexts_for(store, task, rows)
    except (OSError, ApiError, ValueError, TypeError, LookupError, AttributeError, RuntimeError):
        projected = {}
    output = {}
    counts = Counter(row['id'] for row in rows)
    for row in rows:
        key = row['id']
        parts = projected.get(key) if counts[key] == 1 else None
        if not isinstance(parts, list) or len(parts) != len(_refs(row)):
            parts = [unavailable() for _ in _refs(row)]
        output[key] = parts
    return output


def comparison_contexts(store, members, rows):
    """Resolve every comparison excerpt against its own main report.

    A comparison's evidence may span several tasks. Never look up a file by
    basename, read another member's attachments or use a neighbouring version.
    """
    tasks = {t["taskId"]: t for t in members}
    keys = Counter(row["id"] for row in rows)
    output = {}
    work = defaultdict(list)
    for row in rows:
        fid = row["id"]
        refs = _refs(row)
        output[fid] = [unavailable() for _ in refs]
        if keys[fid] != 1:
            continue
        for i, ref in enumerate(refs):
            t = tasks.get(ref.get("taskId"))
            if not t or any(ref.get(k) != t.get(k) for k in ("documentVersion","sourceSha256")):
                continue
            if (ref.get("memberPath",t["materials"]["main"])!=t["materials"]["main"] or
                    ref.get("reportPath",actual_report(t))!=actual_report(t) or
                    ref.get("locator")=="material" or
                    not str(ref.get("locationId","")).startswith("loc-"+t["format"]+"-")):
                continue
            work[t["taskId"]].append((fid, i, ref))
    for tid, group in work.items():
        # Store temporary keys only within this projection. Results and originals
        # are read-only, including the sealed multi-report result.
        subset = [{"id":str(n), "source":ref, "related":[]} for n,(_,_,ref) in enumerate(group)]
        contexts = project_contexts(store,tasks[tid],subset)
        for n,(fid,i,_) in enumerate(group):
            output[fid][i]=contexts[str(n)][0]
    return output
