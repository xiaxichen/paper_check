"""Version-bound review agents for long manuscripts.

Only the coordinator touches task state and local files. Workers receive the
selected passages, not file paths, tool access, model credentials or other tasks.
The receipt journal is kept separate from the final numbered issue list.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .. import progress
from ..store import atomic_write_json, read_json
from ..adapters import SubtaskDispatcher


class ReviewPaused(Exception):
    """A coordinator pause. No unit failure, retry or final result is emitted."""


_DISPATCHER = ContextVar("chapter_dispatcher", default=None)


def current_dispatcher():
    return _DISPATCHER.get()


def pause_before_request():
    """A worker can still be rendering a page or preparing text after pause was accepted."""
    dispatcher = current_dispatcher()
    if dispatcher is not None and dispatcher.paused():
        raise ReviewPaused()


@dataclass(frozen=True)
class Assignment:
    number: int
    start: int
    end: int
    work: Any
    signature: str


def fingerprint(value: Any) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def _run(worker, item):
    start = time.time_ns()
    try:
        data = worker(item)
        status = data.get("status", "completed")
    except ReviewPaused:
        raise
    except TimeoutError:
        data, status = {"reason":"核对超时，等待补查", "retryable": True}, "failed"
    except Exception:
        # Never copy arbitrary provider exceptions, paths or untrusted text to logs.
        data, status = {"reason":"本分组核查异常，保留其他分组的结果"}, "failed"
    return data, {"startedNs": start, "finishedNs": time.time_ns(), "status": status}


def _parallelism():
    raw = os.environ.get("PAPERCHECK_PARALLELISM","3")
    return max(1, min(int(raw), 6)) if raw in {"1","2","3","4","5","6"} else 3


class ChapterReview(SubtaskDispatcher):
    """Bounded fan-out with a receipt per chapter and at most two repairs."""

    def __init__(self, task: dict, cache: Path, save: Callable, paused: Callable = lambda: False):
        self.task = task
        self.path = cache/"agent-receipts"
        self.save = save
        self.paused = paused

    @contextmanager
    def scope(self):
        """Share the task's coordinator with the synchronous reviewer and its workers."""
        token = _DISPATCHER.set(self)
        try:
            yield
        finally:
            _DISPATCHER.reset(token)

    def execute(self, role, assignments, worker, call_limit=None, *, planned_total=None):
        if role not in ("text","semantic","vision"):
            raise ValueError("未知审查角色")
        jobs = list(assignments)
        total = max(len(jobs), planned_total or 0)
        if not total:
            return []
        self.path.mkdir(exist_ok=True,parents=True)
        workers = min(_parallelism(), len(jobs))
        scope = self.task["coverage"].setdefault("chapterReview", {})
        record = scope[role] = {
            "total":total, "workers":workers, "completed":0, "restricted":0,
            "skipped":total-len(jobs),
            "reused":0, "attempts":0, "receipts":[],
        }
        if not jobs:
            return []
        records, finished, pending = {}, {}, []
        # A queued retry is different from a batch that has never run. Keep
        # the last safe receipt even if a later rejection halts the queue.
        failures = {}
        halted = False
        retry_budget = max(0,call_limit-len(jobs)) if call_limit else len(jobs)*2
        for item in jobs:
            key = f"{role}-{item.number:05d}"
            tag = {
                "projectId": self.task["projectId"], "taskId":self.task["taskId"],
                "documentVersion": self.task["documentVersion"],
                "agentId":key, "input":item.signature,
                "start":item.start,"end":item.end,
            }
            path = self.path/(key+".json")
            attempts_file = self.path/"attempts"/(key+".json")
            row = {**tag, "attempts":[]}
            if path.is_file():
                try:
                    saved = read_json(path)
                    if (saved.get("tag")==tag and saved.get("result",{}).get("status")=="completed"
                            and isinstance(saved.get("attempts"),list)
                            and isinstance(saved["result"].get("findings",[]),list)):
                        row.update(status="completed", attempts=saved["attempts"], reused=True)
                        finished[item.number] = saved["result"]
                        record["completed"]+=1
                        record["reused"]+=1
                        retry_budget = max(0,retry_budget - max(0,len(saved["attempts"])-1))
                except (OSError,ValueError,TypeError,AttributeError):
                    pass
            if item.number not in finished and attempts_file.is_file():
                try:
                    prior = read_json(attempts_file)
                    past = prior["attempts"]
                    reply = prior["result"]
                    if (prior.get("tag")==tag and isinstance(past,list) and 0<len(past)<=3
                            and reply.get("status") in ("failed","partial")
                            and all(isinstance(r,dict) and "status" in r for r in past)):
                        row["attempts"] = past
                        retry_pending = prior.get("retryPending") and len(past)<3
                        if retry_pending:
                            failures[item.number] = reply
                        # Every group has a reserved initial call. A queued
                        # retry has already claimed one extra budget slot.
                        retry_budget=max(0,retry_budget-len(past)+int(not retry_pending))
                        if not retry_pending:
                            row.update(status=reply["status"],reason=reply.get("reason",""),reused=True)
                            finished[item.number]=reply
                            record["restricted"]+=1
                            halted = halted or bool(reply.get("stop"))
                except (OSError,KeyError,ValueError,TypeError,AttributeError):
                    pass
            record["attempts"] += len(row["attempts"])
            if item.number not in finished:
                pending.append(item)
            records[item.number] = (tag, row, path)
            record["receipts"].append(row)
        if len(records)!=len(jobs):
            raise ValueError("重复的分组编号")
        self.save("chapters_planned", {"role":role, "total":total, "reused":record["reused"],
                                      "skipped":record["skipped"]})
        # Only resubmit a missing result. A late successful group is awaited; it
        # never causes the caller to submit a duplicate task or a second review.
        pending.reverse()
        running = {}
        deferred = False

        def run(item, retry):
            with self.scope(), progress.batch(role, task=self.task, retry=retry):
                pause_before_request()
                return _run(worker, item)

        with ThreadPoolExecutor(max_workers=workers,thread_name_prefix="review-"+role) as pool:
            while running or pending:
                skipped = record["skipped"]
                while pending and len(running)<workers and not deferred and not self.paused():
                    item = pending.pop()
                    tag, row, path = records[item.number]
                    if halted:
                        if item.number in failures:
                            previous = failures.pop(item.number)
                            row.update(status=previous["status"], reason=previous.get("reason",""))
                            finished[item.number] = previous
                            record["restricted"] += 1
                            atomic_write_json(self.path/"attempts"/path.name, {
                                "tag":tag, "attempts":row["attempts"], "result":previous,
                                "retryPending":False,
                            })
                            continue
                        row["status"] = "skipped"
                        record["skipped"] += 1
                        finished[item.number] = {"status":"skipped", "reason":"服务未就绪，本分组暂停",
                                                 "calls":len(row["attempts"])}
                        continue
                    running[pool.submit(run, item, bool(row["attempts"]))] = item
                if record["skipped"] != skipped:
                    self.save("chapters_skipped", {"role":role, "skipped":record["skipped"]})
                if not running:
                    break
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    item = running.pop(future)
                    tag, row, path = records[item.number]
                    try:
                        result, timing = future.result()
                    except ReviewPaused:
                        # This worker stopped before sending. Journal every other
                        # already-running worker's receipt before acknowledging pause.
                        deferred = True
                        self.save("chapter_deferred", {"role": role, "agentId": tag["agentId"]})
                        continue
                    if role == "semantic" and result.get("diagnostic",{}).get("code") in (
                            "materials","configuration","snapshot","limit","no_text"):
                        timing["submitted"] = False
                    row["attempts"].append(timing)
                    record["attempts"]+=1
                    attempt = len(row["attempts"])
                    result["status"] = timing["status"]
                    if role in ("semantic","vision"):
                        result["calls"] = sum(a.get("submitted", True) for a in row["attempts"])
                    retry = bool(timing["status"]=="failed" and result.get("retryable")
                                 and attempt<3 and retry_budget>0 and not halted)
                    if timing["status"] in ("failed","partial"):
                        atomic_write_json(self.path/"attempts"/path.name, {
                            "tag":tag, "attempts":row["attempts"],"result":result,"retryPending":retry,
                        })
                    if retry:
                        retry_budget -= 1
                        failures[item.number] = result
                        row["status"]="retry_pending"
                        pending.insert(0,item)
                        self.save("chapter_retry", {"agentId":tag["agentId"], "attempt":attempt})
                        continue
                    row["status"] = result["status"] = timing["status"]
                    halted = halted or bool(result.get("stop"))
                    if timing["status"]=="completed":
                        record["completed"]+=1
                        atomic_write_json(path, {"tag":tag,"attempts":row["attempts"],"result":result})
                    else:
                        record["restricted"]+=1
                        row["reason"] = result.get("reason","核查未完成")
                    finished[item.number] = result
                    self.save("chapter_complete", {
                        "agentId":tag["agentId"],"attempt":attempt,"status":timing["status"],
                        "completed":record["completed"],"total":total,
                    })
        record["attempts"] = sum(len(r["attempts"]) for r in record["receipts"])
        if pending or deferred or self.paused():
            raise ReviewPaused()
        return [finished[j.number] for j in jobs]


def run_text_chapters(doc, dispatcher: ChapterReview):
    """Local chapter agents check words. Fragment boundaries remain a whole-document pass."""
    from .ai02_text import TextChecker
    from .findings import CheckResult
    from .rules import first_defined_terms
    from .units import KIND_HEADING, TEXTUAL_KINDS

    groups, group = [], []
    length = 0
    for unit in doc.units:
        if group and (length+len(unit.text)>12000 or len(group)>=100 or
                      (unit.kind==KIND_HEADING and length>4000)):
            groups.append(group)
            length, group = 0, []
        group.append(unit)
        length+=len(unit.text)
    if group:
        groups.append(group)
    if len(groups)<2:
        return TextChecker().check(doc)
    terms = first_defined_terms("\n".join(u.text for u in doc.units))
    chunks = [Assignment(n,g[0].page,g[-1].page,g,fingerprint(
        ["text:v1",[(u.unit_id,u.kind,u.text) for u in g], sorted(terms)]))
        for n,g in enumerate(groups,1)]

    def examine(job):
        check = TextChecker()
        partial = CheckResult("AI02")
        for u in job.work:
            if u.kind in TEXTUAL_KINDS and not u.unread:
                check._check_unit(u,terms,partial)
        for f in partial.findings:
            f["localId"]=f"ch{job.number}-"+f["localId"]
        return partial.to_dict()

    receipts=dispatcher.execute("text",chunks,examine)
    result=CheckResult("AI02")
    if not any(r["status"]=="completed" for r in receipts):
        raise RuntimeError("各章文字审查均未完成")
    for i, receipt in enumerate(receipts,1):
        if receipt["status"]=="completed":
            result.findings.extend(receipt.get("findings",[]))
        else:
            result.restricted_gaps.append({"reason":f"第 {i} 组文字审查受限"})
    TextChecker()._check_fragment(doc,result)
    result.notes.append(f"文字审查分 {len(groups)} 组，残句按原稿顺序跨章回查。")
    return result
