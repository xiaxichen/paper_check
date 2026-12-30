"""审查进度。用单调时钟计一次阶段经过时间，只持久化已累计的毫秒数。"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone

from .store import atomic_write_json

_STEPS = {
    "queued": ("preparing",), "reading": ("indexing",), "local": ("locating","checking"),
    "ai": ("vision", "semantic"), "saving": ("aggregating",), "finished": ("done",),
}
_PHASE = {"queued": "queued", "indexing": "reading", "reviewing": "local",
          "aggregating": "saving", "completed": "finished", "partial": "finished"}
_RUNNING = ("indexing", "reviewing", "aggregating")
_STAGES = ("reading", "local", "ai", "saving")
_UNITS = {"reading": "pages", "local": "checks", "ai": "batches"}
_ID = ("projectId", "taskId", "documentVersion")
_LOCK = threading.RLock()
_LIVE = {}
_CURRENT = ContextVar("review_clock", default=None)
_HEARTBEAT_SECONDS = 5
logger = logging.getLogger(__name__)


def _now_ms():
    return time.monotonic_ns() // 1_000_000


def _stamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _key(task):
    return tuple(task.get(k) if isinstance(task.get(k), str) else None for k in _ID)


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**53 - 1 else 0


def _timestamp(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo:
                return parsed
        except ValueError:
            pass
    return None


def _times(data, keys):
    return {k: _count(data.get(k)) if isinstance(data, dict) else 0 for k in keys}


def initial():
    return _public({"status": "queued", "progress": {
        "timingAvailable": True, "lastProgressAt": _stamp(), "revision": 1,
    }})


def _legacy_batches(task, coverage):
    """旧版暂停记录仅复用同一项目、任务和稿件版本的唯一分组回执。"""
    groups = coverage.get("chapterReview")
    if not isinstance(groups, dict):
        return {}
    for role in ("semantic", "vision"):
        group = groups.get(role)
        if not isinstance(group, dict):
            continue
        rows = group.get("receipts")
        if not isinstance(rows, list) or not rows or _count(group.get("total")) != len(rows):
            return {}
        seen = set()
        for row in rows:
            if not isinstance(row, dict) or not all(_key(task)) or _key(row) != _key(task):
                return {}
            agent = row.get("agentId")
            if not isinstance(agent, str) or not agent.startswith(role + "-") or agent in seen:
                return {}
            seen.add(agent)
        return {
            "phase": "ai", "step": role, "unit": "batches", "total": len(rows),
            "completed": sum(r.get("status") == "completed" for r in rows),
            "restricted": sum(r.get("status") in ("failed", "partial") for r in rows),
            "skipped": sum(r.get("status") == "skipped" for r in rows),
            "reused": sum(r.get("reused") is True and r.get("status") == "completed" for r in rows),
        }
    return {}


def _public(task):
    """白名单隔离旧记录和模型回执。旧版无计时字段，保留未知状态。"""
    raw = task.get("progress")
    raw = raw if isinstance(raw, dict) else {}
    status = task.get("status")
    coverage = task.get("coverage") if isinstance(task.get("coverage"), dict) else {}
    prior = task.get("interruptedAtPhase") or coverage.get("failedAt")
    if not raw and (status == "reviewing" or status in ("interrupted", "failed") and prior == "reviewing"):
        raw = _legacy_batches(task, coverage)
    phase = raw.get("phase")
    if not isinstance(phase, str) or phase not in _STEPS:
        phase = next((_PHASE[s] for s in (status, prior) if isinstance(s, str) and s in _PHASE), "reading")
    step = raw.get("step") if raw.get("step") in _STEPS[phase] else _STEPS[phase][0]
    unit = raw.get("unit")
    total = _count(raw.get("total")) if unit and unit == _UNITS.get(phase) else 0
    completed = min(total, _count(raw.get("completed")))
    restricted = min(total - completed, _count(raw.get("restricted")))
    processed = completed + restricted
    skipped = min(total - processed, _count(raw.get("skipped")))
    kind = raw.get("interruptKind")
    stage_ms = _times(raw.get("stageMs"), _STAGES)
    stamp = _timestamp(raw.get("lastProgressAt"))
    return {
        "phase": phase, "step": step, "stageMs": stage_ms,
        "stepMs": _times(raw.get("stepMs"), _STEPS["ai"]),
        "elapsedMs": sum(stage_ms.values()), "waitingMs": _count(raw.get("waitingMs")),
        "timingAvailable": raw.get("timingAvailable") is True,
        "unit": unit if total else None, "total": total or None,
        "processed": processed if total else None,
        "completed": completed, "restricted": restricted, "skipped": skipped,
        "reused": min(completed, _count(raw.get("reused"))),
        "inFlight": 0 if phase == "ai" and status not in _RUNNING else None, "retrying": 0,
        "planAdjusted": raw.get("planAdjusted") is True,
        "pauseRequested": status in _RUNNING and raw.get("pauseRequested") is True,
        "interruptKind": kind if kind in ("manual", "exit", "unexpected") else None,
        "lastProgressAt": stamp.isoformat(timespec="milliseconds") if stamp else None,
        "revision": _count(raw.get("revision")),
    }


def snapshot(task):
    """从已提交的同一任务、版本取进度。查询和心跳均不推进回执计数。"""
    p = _public(task)
    if task.get("status") == "queued":
        stamp = _timestamp(p["lastProgressAt"])
        if stamp:
            p["waitingMs"] = max(0, int((datetime.now(timezone.utc) - stamp).total_seconds() * 1000))
    if task.get("status") in _RUNNING and p["phase"] in _STAGES:
        with _LOCK:
            clock = _LIVE.get(_key(task))
            if clock and clock.step == p["step"]:
                clock.read(p)
    return p


class _Clock:
    """仅存于当前进程。并发批次共用一个计时起点，退出后起点失效。"""
    def __init__(self):
        self.step = None
        self.active = self.retrying = 0
        self.pause = None
        self.committed = None
        self.revision = 0
        self.batch_started = None

    def start(self, p):
        self.step = p["step"]
        self.since = _now_ms()
        self.stage_ms = p["stageMs"].get(p["phase"], 0)
        self.step_ms = p["stepMs"].get(self.step, 0)

    def read(self, p):
        delta = max(0, _now_ms() - self.since)
        p["stageMs"][p["phase"]] = self.stage_ms + delta
        if p["phase"] == "ai":
            p["stepMs"][self.step] = self.step_ms + delta
            p.update(inFlight=self.active, retrying=self.retrying)
            if self.batch_started:
                p["lastProgressAt"] = self.batch_started
        p.update(elapsedMs=sum(p["stageMs"].values()), pauseRequested=bool(self.pause),
                 revision=max(p["revision"], self.revision))

    def heartbeat(self, marker, stopped):
        # 原子更新小型运行标记，避免模型慢请求期间重复写入整份任务和报告。
        while not stopped.wait(_HEARTBEAT_SECONDS):
            with _LOCK:
                saved = self.committed
                if not saved or saved["progress"]["step"] != self.step:
                    continue
                p = snapshot(saved)
            try:
                atomic_write_json(marker, {**{k: saved[k] for k in (*_ID, "sequence")},
                                           "stageMs": p["stageMs"]})
            except OSError:
                logger.warning("计时保存点写入失败，保留最近已保存的审查进度。")


@contextmanager
def running(task, marker=None):
    clock = _Clock()
    token = _CURRENT.set(clock)
    with _LOCK:
        _LIVE[_key(task)] = clock
    stopped = threading.Event()
    thread = None
    try:
        if marker:
            thread = threading.Thread(target=clock.heartbeat, args=(marker, stopped),
                                      name="review-clock", daemon=True)
            thread.start()
        yield clock
    finally:
        stopped.set()
        if thread and thread.is_alive():
            thread.join()
        with _LOCK:
            _LIVE.pop(_key(task), None)
        _CURRENT.reset(token)


def committed(task):
    """只保留计时所需的字段，供下次心跳持久化。"""
    with _LOCK:
        clock = _LIVE.get(_key(task))
        if clock:
            clock.committed = ({k: task[k] for k in (*_ID, "sequence", "status", "progress")}
                               if task["status"] in _RUNNING else None)


def recover_time(task, marker):
    """断电恢复仅补入同一保存点的计时，跨进程间隔不计入。"""
    if any(task.get(k) != marker.get(k) for k in (*_ID, "sequence")):
        return
    p = _public(task)
    phase, step = p["phase"], p["step"]
    if phase not in _STAGES:
        return
    saved = _times(marker.get("stageMs"), _STAGES)
    if saved[phase] > p["stageMs"][phase]:
        delta = saved[phase] - p["stageMs"][phase]
        p["stageMs"][phase] += delta
        if phase == "ai":
            p["stepMs"][step] += delta
        p["elapsedMs"] += delta
        task["progress"] = p


def update(task, *, phase=None, step=None, **fields):
    """只由编排线程在阶段变化或真实回执到达时调用。"""
    with _LOCK:
        p = snapshot(task)
        phase = phase or p["phase"]
        step = step or (p["step"] if phase == p["phase"] else _STEPS[phase][0])
        if step != p["step"]:
            p.update(phase=phase, step=step, unit=None, processed=None, total=None,
                     completed=0, restricted=0, skipped=0, reused=0, inFlight=None, retrying=0,
                     planAdjusted=False)
        p.update(fields, lastProgressAt=_stamp(), revision=p["revision"] + 1)
        clock = _LIVE.get(_key(task))
        if clock:
            clock.revision = p["revision"]
            clock.batch_started = None
            if step != clock.step:
                clock.start(p)
        task["progress"] = _public({**task, "progress": p})


def transition(task, status, *, interrupt_kind=None):
    """状态变更前结算上一个阶段。暂停、失败都保留最后动作和分母。"""
    if status in ("interrupted", "failed"):
        update(task, pauseRequested=False, interruptKind=interrupt_kind)
        return
    phase = _PHASE[status]
    if task["status"] == "interrupted" and status == "reviewing":
        if snapshot(task)["phase"] == "ai":
            phase = "ai"
    update(task, phase=phase, pauseRequested=False, interruptKind=None,
           timingAvailable=task["status"] == "queued" or snapshot(task)["timingAvailable"])


def request_pause(task, kind):
    with _LOCK:
        clock = _LIVE.get(_key(task))
        if clock and not clock.pause:
            clock.pause = kind
            clock.revision += 1


@contextmanager
def batch(role, *, task=None, retry=False):
    """记录实际执行中的批次及补查次数，单批和多批共用同一口径。"""
    with _LOCK:
        clock = _LIVE.get(_key(task)) if task else _CURRENT.get()
        if clock and clock.step == role:
            clock.active += 1
            clock.retrying += int(retry)
            clock.revision += 1
            clock.batch_started = _stamp()
        else:
            clock = None
    try:
        yield
    finally:
        if clock:
            with _LOCK:
                clock.active -= 1
                clock.retrying -= int(retry)
                clock.revision += 1
