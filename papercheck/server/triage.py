"""Expert referrals live alongside, but never in, an issued list.

A single task owns a sealed set of locally anchored excerpts. Only per-item
decisions and an optimistic revision can change after issue. Model responses
and user-supplied file paths are never accepted by these endpoints.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from .local_files import check_id
from .models import ApiError, ErrorCode
from .results import load_result, saved_list_ready
from .store import RESULTS_DIR, atomic_write_json, read_json

IDS = ("projectId", "taskId", "documentVersion", "resultId")
FIELDS = {"list": set(IDS), "decide": {*IDS, "revision", "candidateId", "decision"},
          "download": {*IDS, "revision", "format", "filter"}}
DECISIONS = {"pending": "待核实", "accepted": "已采纳", "ignored": "已忽略", "falsePositive": "误判"}
_ID = re.compile(r"candidate-[1-9]\d*-[1-9]\d*")
_STALE = "本轮待核记录已更新，请重新打开核对。"
_UNAVAILABLE = "本轮待核意见暂时无法核对，请重开原任务。正式清单仍可单独查看。"


def _require(value, message=_UNAVAILABLE):
    if not value:
        raise ApiError(ErrorCode.REQUEST_CONFLICT, message, 409)


def _digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def filename(task_id):
    return ".review-" + check_id(task_id, "taskId") + ".json"


def _path(store, project, tid):
    parent = store.project_root(project) / RESULTS_DIR
    path = parent / filename(tid)
    _require(path.resolve() == path and path.is_relative_to(store.root) and not path.is_symlink())
    if path.exists():
        _require(path.is_file() and path.lstat().st_nlink == 1)
    return path


def _anchor(pipeline, row):
    """Attach exactly the same location IDs as formal evidence, or withhold the row."""
    from .ai.semantic import validate_referral
    from .locator import validate_anchors
    if not validate_referral(row):
        return False
    for source in (row["source"], *row["related"]):
        # Repeat the quote check against this local index on journal replay.
        # A PDF paragraph can span several lines, whereas a cell is exact.
        uid, excerpt = source["unitId"], source["excerpt"]
        loc = pipeline.query.index.get_unit(uid)
        text = getattr(pipeline.prose.get(uid), "text", "")
        if not loc or (excerpt not in loc.excerpt and
                       (source["locator"] in ("table_cell", "material") or excerpt not in text)):
            return False
        pipeline._attach_location(source)
        if not source.get("locationId") or not source.get("excerpt") or not source.get("positionText"):
            return False
    return not validate_anchors([row], pipeline.query)[0]["problems"]


def _exclude(stats, number, code, reason):
    if number:
        stats["rejected"] += number
        stats["exclusions"].append({"code":code, "reason":reason, "count":number})


def capture(store, task, pipeline, meta):
    """Remove referral details before coverage is journaled or exposed to history."""
    stats = meta.get("candidateReview")
    if not isinstance(stats, dict):
        return
    candidates = stats.pop("pending", [])
    stats["pending"] = 0
    if not candidates:
        return
    rows = []
    seen = set()
    try:
        for row in candidates:
            try:
                if row.get("id") not in seen and _anchor(pipeline, row):
                    rows.append(row)
                    seen.add(row["id"])
            except (AttributeError, ValueError, TypeError, IndexError, KeyError):
                continue
        _exclude(stats,len(candidates)-len(rows),"anchor","原文位置未通过最终核验")
        if rows:
            path = _path(store, task["projectId"], task["taskId"])
            path.parent.mkdir(mode=0o700, exist_ok=True)
            value = {key: task[key] for key in IDS[:3]}
            value.update(items=rows, revision=0, decisions={})
            fingerprint = _digest(rows)
            atomic_write_json(path, value)
            task["triageDigest"] = fingerprint
            stats["pending"] = len(rows)
    except (ApiError, OSError, RuntimeError, ValueError):
        # A full disk or invalid storage path must never promote unchecked rows
        # or insert a raw model response into the formal list.
        remainder = stats["returned"] - stats["admitted"] - stats["rejected"]
        _exclude(stats, remainder, "storage", "待核意见未能安全保存")


def _open(store, identity):
    pid, tid, version, rid = (check_id(identity.get(k), k) for k in IDS)
    task = store.verify_task_ownership(pid, tid)
    if not task or any(task.get(k) != identity[k] for k in IDS) or task.get("status") not in ("partial","completed"):
        raise ApiError(ErrorCode.NOT_FOUND, "请从原项目打开对应的审查记录。", 404)
    result = load_result(store, pid, rid)
    _require(saved_list_ready(result, task))
    stats = result["coverage"].get("modelReview", {}).get("candidateReview", {})
    path = _path(store, pid, tid)
    if not stats.get("pending"):
        return task, stats, path, {"items": [], "decisions": {}, "revision": 0}
    try:
        val = read_json(path)
        _require(all(val[k] == identity[k] for k in IDS[:3]) and val.get("resultId",rid) == rid)
        rows = val["items"]
        _require(isinstance(rows, list) and len(rows) == stats["pending"]
                 and _digest(rows) == task.get("triageDigest"))
        keys = {row["id"] for row in rows}
        _require(len(keys) == len(rows) and isinstance(val["decisions"],dict)
                 and type(val["revision"]) is int and val["revision"] >= 0
                 and all(k in keys and v in DECISIONS for k,v in val["decisions"].items()))
    except (KeyError, AttributeError, TypeError, ValueError, OSError, RecursionError):
        raise ApiError(ErrorCode.IO_ERROR, _UNAVAILABLE, 409) from None
    return task, stats, path, val


def _list(identity, stats, state):
    return {**identity, "revision": state["revision"], "exclusions":stats.get("exclusions", []),
            "items":[{**row, "decision":state["decisions"].get(row["id"],"pending")}
                     for row in state["items"]]}


def handle(store, action: str, body: dict[str,Any]):
    if action not in FIELDS or not isinstance(body,dict) or set(body) != FIELDS[action]:
        raise ApiError(ErrorCode.INVALID_REQUEST, "请核对待核意见和操作。")
    identity = {k:body[k] for k in IDS}
    if action == "list":
        _, stats, _, state = _open(store,identity)
        return _list(identity, stats, state)
    # Use the same interprocess lock as the recycle bin, including whole-project
    # purges. No rendering or net requests are made under the lock.
    with store.registry_change():
        task, stats, path, state = _open(store,identity)
        _require(type(body["revision"]) is int and body["revision"] == state["revision"], _STALE)
        if action == "decide":
            cid, decision = body["candidateId"],body["decision"]
            if (not isinstance(decision,str) or decision not in DECISIONS or not isinstance(cid,str)
                    or not any(item["id"]==cid for item in state["items"])):
                raise ApiError(ErrorCode.INVALID_REQUEST, "请选择本轮待核意见及有效的判断。")
            if state["decisions"].get(cid,"pending") != decision:
                if decision == "pending":
                    state["decisions"].pop(cid, None)
                else:
                    state["decisions"][cid] = decision
                state["revision"] += 1
                state["resultId"] = identity["resultId"]
                atomic_write_json(path, state)
            return _list(identity, stats, state)
        fmt, group = body["format"], body["filter"]
        if fmt not in ("xlsx","docx") or not isinstance(group,str) or group not in ("all",*DECISIONS):
            raise ApiError(ErrorCode.INVALID_REQUEST, "请选择核验范围与文件格式。")
        rows = [row for row in _list(identity,stats,state)["items"]
                if group == "all" or row["decision"] == group]
        if not rows:
            raise ApiError(ErrorCode.INVALID_REQUEST, "当前筛选下没有可导出的待核意见。")
    from .triage_export import render
    return render(fmt, task, rows, group, state["revision"]), len(rows)


def evidence_row(store, identity, candidate_id):
    if not isinstance(candidate_id,str) or not _ID.fullmatch(candidate_id):
        return None
    _, _, _, state = _open(store,identity)
    return next((item for item in state["items"] if item["id"]==candidate_id),None)
