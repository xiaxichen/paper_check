"""Cross-view review activity and app / desktop notification handshake.

The journal stores only opaque IDs, outcomes and preferences. A presentation
claim prevents a second interruption; only seeing or dismissing the result
clears the badge. A restart never enrolls old history for OS notifications.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import re
from threading import RLock

from .models import ApiError, ErrorCode
from .progress import snapshot
from .results import saved_list_ready
from .snapshot import _check_id
from .store import (
    PROJECTS_DIR, REGISTRY_NAME, RESULTS_DIR, TASKS_FILE, atomic_write_json, read_json,
)

_ACTIVE = {"queued", "indexing", "reviewing", "aggregating"}
_READY = {"completed", "partial"}
_TERMINAL = _READY | {"failed", "interrupted"}
_FIELDS = ("projectId", "taskId", "documentVersion")
_EVENT = re.compile("notice-[0-9a-f]{32}")
_PREF_DEFAULTS = {
    "notifyOnFinish": True,
    "detailsOpen": False,
    "guideDismissed": False,
    "tourSeen": False,
}
_DAMAGED = (ApiError, OSError, ValueError, TypeError, KeyError, AttributeError,
            OverflowError, RecursionError, RuntimeError)


def _invalid():
    return ApiError(ErrorCode.INVALID_REQUEST, "请打开本次审查对应的提醒。")


def _identity(task):
    return {k: _check_id(task.get(k), k) for k in _FIELDS}


def _key(task):
    return tuple(task[k] for k in _FIELDS)


def _event_id(task):
    # A rejected resume appends a log entry but does not cause a new interruption.
    value = task.get("resultId") if task["status"] in _READY else next((
        ev["sequence"] for ev in reversed(task.get("events") or [])
        if ev.get("eventType") == "status_change" and ev.get("data", {}).get("to") == task["status"]
    ), task.get("sequence", 0))
    data = "\n".join([*_key(task), task["status"], str(value)])
    return "notice-" + hashlib.sha256(data.encode()).hexdigest()[:32]


def _fingerprint(root, path):
    if path.resolve() != path or not path.is_relative_to(root) or not path.is_file():
        raise ValueError("unexpected activity reference")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class ReviewActivity:
    def __init__(self, store):
        self.store = store
        self.path = store.root / "review-activity.json"
        self.lock = RLock()
        self.active = {}
        self.waiters = {}
        self.notices = {}
        self.session = set()
        self.preferences = _PREF_DEFAULTS.copy()
        self.revision = 0
        self._tracked = {}
        self._pending = {}
        self._verified = {}
        self._restore()

    def _task(self, ids):
        try:
            project, tid, version = _key(ids)
            root = self.store.root
            path = root / PROJECTS_DIR / project
            _fingerprint(root, root / REGISTRY_NAME)
            _fingerprint(root, path / TASKS_FILE)
            if self.store.resolve_project_dir(project) != path:
                return None
            task = self.store.verify_task_ownership(project, tid)
            return task if task and _key(task) == (project, tid, version) else None
        except _DAMAGED:
            return None

    def _restore(self):
        if self.path.is_symlink() or not self.path.is_file():
            return
        try:
            state = read_json(self.path)
            if state.get("schema") != 1:
                return
            revision = state.get("revision")
            if type(revision) is int and 0 <= revision < 2**53:
                self.revision = revision
            for k in _PREF_DEFAULTS:
                if type(state.get(k)) is bool:
                    self.preferences[k] = state[k]
            for event in state.get("notices", []):
                try:
                    identity = _identity(event)
                    eid = event["eventId"]
                    if not _EVENT.fullmatch(eid) or event.get("status") not in _TERMINAL:
                        continue
                    rid = event.get("resultId")
                    if event["status"] in _READY:
                        _check_id(rid, "resultId")
                    elif rid is not None:
                        continue
                    self.notices[eid] = {
                        **identity, "eventId": eid, "status": event["status"], "resultId": rid,
                        "claimed": event.get("claimed") is True, "read": event.get("read") is True,
                    }
                except _DAMAGED:
                    continue
            # Reconcile only checkpoints saved by this feature after a real start.
            # Persist all valid markers together, even if recovery is interrupted.
            for marker in state.get("tracked", []):
                try:
                    ids = _identity(marker)
                    self._tracked[_key(ids)] = ids
                except _DAMAGED:
                    continue
            for ids in list(self._tracked.values()):
                try:
                    task = self._task(ids)
                    if task and task["status"] != "queued":
                        self.observe(task, recover=True)
                except _DAMAGED:
                    continue
        except _DAMAGED:
            self.preferences["notifyOnFinish"] = False

    def _persist(self, *, preferences=None, notices=None):
        """Commit before acknowledging a claim, read or preference change."""
        prefs = self.preferences if preferences is None else preferences
        entries = dict(self.notices if notices is None else notices)
        if self.path.is_symlink():
            raise OSError("unexpected symlink")
        # Limit old receipts, keep every unread notice.
        read = [k for k, v in entries.items() if v["read"]]
        for eid in read[:-96]:
            entries.pop(eid)
        atomic_write_json(self.path, {
            "schema": 1, **prefs, "revision": self.revision + 1,
            "tracked": list(self._tracked.values()), "notices": list(entries.values()),
        })
        self.revision += 1
        self.preferences = prefs
        self.notices = entries
        self.session.intersection_update(entries)
        for eid in read[:-96]:
            self._verified.pop(eid, None)

    def forget(self,project,ids=None):
        """Do not resurrect dismissed alerts when records are restored."""
        def removed(k):
            return k[0]==project and (ids is None or k[1] in ids)
        with self.lock:
            events={eid:row for eid,row in self.notices.items() if not removed(_key(row))}
            tracked={k:v for k,v in self._tracked.items() if not removed(k)}
            self._verified = {k:v for k,v in self._verified.items() if k in events}
            self._pending = {k:v for k,v in self._pending.items() if not removed(k)}
            if len(events)!=len(self.notices) or len(tracked)!=len(self._tracked):
                self._tracked=tracked
                self.notices=events
                self.session.intersection_update(events)
                try:
                    self._persist()
                except OSError:
                    # Queries still check the authoritative task and registry.
                    self.revision+=1

    def _result_path(self, task):
        rid = _check_id(task.get("resultId"), "resultId")
        return self.store.root / PROJECTS_DIR / task["projectId"] / RESULTS_DIR / (rid + ".json")

    def _ready(self, task):
        """A readable, correctly bound issue list must exist, including for zero-row results."""
        if task["status"] not in _READY:
            return True
        try:
            file = self._result_path(task)
            _fingerprint(self.store.root, file)
            return saved_list_ready(read_json(file), task)
        except _DAMAGED:
            return False

    @contextmanager
    def submitting(self, project, tid, *, resuming=False):
        """Include commands waiting for the worker lock. Never start unsubmitted drafts."""
        _check_id(project, "projectId")
        _check_id(tid, "taskId")
        task = self.store.verify_task_ownership(project, tid) if self.store.resolve_project_dir(project) else None
        key = None
        if task and task.get("status") == ("interrupted" if resuming else "queued"):
            key = _key(task)
            with self.lock:
                info = {**_identity(task), "originalName": task.get("originalName", ""),
                        "status": "queued", "sequence": task.get("sequence", 0), "resuming": resuming}
                self.waiters[key] = info
                self.revision += 1
        try:
            yield
        finally:
            if key:
                with self.lock:
                    if self.waiters.get(key) is info:
                        self.waiters.pop(key)
                        self.revision += 1

    @contextmanager
    def wait_for_reports(self, tasks):
        """Expose the selected siblings without re-reading tasks.json for each."""
        pending = {_key(t): {**_identity(t), "status": "queued", "originalName":t["originalName"],
                              "sequence":t.get("sequence", 1), "resuming":False} for t in tasks}
        with self.lock:
            self.waiters.update(pending)
            self.revision += 1
        try:
            yield
        finally:
            with self.lock:
                for key, info in pending.items():
                    if self.waiters.get(key) is info:
                        self.waiters.pop(key,None)
                self.revision += 1

    def observe(self, task, *, recover=False):
        """Only called once the worker has saved the associated task."""
        ids = _identity(task)
        key = _key(ids)
        status = task["status"]
        with self.lock:
            self.waiters.pop(key, None)
            self.revision += 1
            if status in _ACTIVE:
                self.active[key] = {
                    **ids, "status": status, "sequence": task.get("sequence", 0),
                    "originalName": task.get("originalName", ""), "progress": snapshot(task),
                }
                if key not in self._tracked:
                    self._tracked[key] = ids
                    for e in self.notices.values():
                        if _key(e) == key and e["status"] == "interrupted":
                            e["read"] = True
                    self._persist()
                return
            if status not in _TERMINAL or key not in self._tracked:
                return
            self.active.pop(key, None)
            if not self._ready(task):
                # Recheck the saved file on refresh. No model work or new submission.
                self._pending[key] = (ids, recover)
                return
            self._pending.pop(key, None)
            self._tracked.pop(key)
            if status == "interrupted" and snapshot(task)["interruptKind"] in ("manual", "exit"):
                self._persist()
                return
            eid = _event_id(task)
            if eid not in self.notices:
                self.notices[eid] = {
                    **ids, "eventId": eid, "status": status, "claimed": False, "read": False,
                    "resultId": task.get("resultId") if status in _READY else None,
                }
                if not recover and self.preferences["notifyOnFinish"]:
                    self.session.add(eid)
            self._persist()

    def _name(self, event):
        """Recheck ownership and readability when task, registry or result changes."""
        try:
            root = self.store.root
            files = [root / REGISTRY_NAME, root / PROJECTS_DIR / event["projectId"] / TASKS_FILE]
            if event["status"] in _READY:
                files.append(self._result_path(event))
            identity = (_key(event), event["status"], event["resultId"])
            stamp = (identity, tuple(_fingerprint(root, f) for f in files))
            eid = event["eventId"]
            cached = self._verified.get(eid)
            if cached and stamp == cached[0]:
                return cached[1]
            task = self._task(event)
            if (not task or task["status"] != event["status"] or _event_id(task) != eid
                    or (task["status"] in _READY and task.get("resultId") != event["resultId"])
                    or not self._ready(task)):
                return None
            name = task.get("originalName", "")
            if not isinstance(name, str):
                return None
            # Store display facts in session memory only, not the notice journal.
            from . import review_summary
            summary = review_summary.summary(task).get("reviewSummary")
            hint = ({"reviewSummary": {k:summary[k] for k in ("legacy","coverageLimited")}}
                    if summary else {})
            self._verified[eid] = (stamp, name, hint)
            return name
        except _DAMAGED:
            return None

    def _event(self, eid):
        if not isinstance(eid, str) or not _EVENT.fullmatch(eid):
            raise _invalid()
        event = self.notices.get(eid)
        name = self._name(event) if event else None
        if event and name is not None:
            return event, name
        raise ApiError(ErrorCode.NOT_FOUND, "该提醒对应的任务已更新，请从审查历史核对。", 404)

    def list(self, *, native=False, event_id=None):
        with self.lock:
            if event_id is not None:
                event, name = self._event(event_id)
                return {"event": {**event, "originalName": name, **self._verified[event_id][2]}}
            for ids, recover in list(self._pending.values()):
                task = self._task(ids)
                if task:
                    self.observe(task, recover=recover)
            activities = []
            for data in [*self.active.values(), *self.waiters.values()]:
                obj = dict(data)
                if native:
                    pause = data.get("progress") and snapshot(data)["pauseRequested"]
                    obj = {**_identity(data), "status": data["status"],
                           "progress": {"pauseRequested": bool(pause)}}
                elif obj.get("progress"):
                    obj["progress"] = snapshot(data)
                activities.append(obj)
            inbox = []
            for eid, entry in reversed(self.notices.items()):
                if entry["read"] or (native and eid not in self.session):
                    continue
                name = self._name(entry)
                if name is None:
                    continue
                item = {k: v for k, v in entry.items() if k != "read"}
                if not native:
                    item["originalName"] = name
                    item.update(self._verified[eid][2])
                inbox.append(item)
            if native:
                return {"active": activities, "unread": inbox, "notifyOnFinish": self.preferences["notifyOnFinish"]}
            return {"revision": self.revision, "active": activities, "unread": inbox, **self.preferences}

    def update(self, action, body):
        with self.lock:
            if action == "preferences":
                if not body or body.keys() - _PREF_DEFAULTS or any(type(v) is not bool for v in body.values()):
                    raise _invalid()
                self._persist(preferences={**self.preferences, **body})
                if not self.preferences["notifyOnFinish"]:
                    self.session.clear()
                return {**self.preferences, "revision": self.revision}
            if action not in ("claim", "read"):
                raise _invalid()
            if action == "claim":
                if set(body) != {"eventId", "channel"} or body.get("channel") not in ("app", "system"):
                    raise _invalid()
            elif set(body) != {"eventId"}:
                raise _invalid()
            event, _ = self._event(body.get("eventId"))
            eid = event["eventId"]
            if action == "claim":
                if (event["claimed"] or event["read"] or
                        body["channel"] == "system" and (not self.preferences["notifyOnFinish"] or eid not in self.session)):
                    return {"claimed": False}
                self._persist(notices={**self.notices, eid: {**event, "claimed": True}})
                return {"claimed": True}
            if not event["read"]:
                self._persist(notices={**self.notices, eid: {**event, "read": True, "claimed": True}})
            return {"read": True}
