"""Authorized, snapshot-bound PDF transcription for the full review.

The page reader records raw observations. The only opinion-producing step is
the normal per-target review, with the corresponding original pages attached.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
import threading

from .. import pdfvision
from ..adapters import LocalModelGateway, ModelRequestError, full_request, verified_model_matches
from ..locator import save_locator_index
from ..models import ApiError, ErrorCode
from ..review_diagnostics import ReviewFormatError, diagnostic
from ..review_scope import require_permission
from ..snapshot import _check_id, sha256_of_file
from ..store import atomic_write_json, read_json
from . import review_tools, vision_checks
from .chapters import Assignment, ReviewPaused, fingerprint, pause_before_request
from .findings import CheckResult
from .vision_records import PREFIX, READER_INSTRUCTIONS, decode_pages, page_record, visual_units, write_pages

_PROTOCOL = "pdf-review/7"
_RESTRICTED = "图表仍有未读清的内容，请按原页核对。"
_BUDGET = "本轮请求上限已达到，部分页图尚未送审。"
_PAGE_ACK = "本页尚未取得图文复核回执。"
_STOP = {"http_401", "http_402", "http_403", "snapshot", "configuration", "thinking_rejected",
         "materials", "access", "sensitive"}


def _stamp(path):
    s = path.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _page_list(pages):
    numbers = sorted(set(pages))
    spans = []
    for n in numbers:
        if spans and spans[-1][1] + 1 == n:
            spans[-1][1] = n
        else:
            spans.append([n, n])
    result = "、".join(str(i) if i == j else f"{i}–{j}" for i, j in spans[:12])
    return result + (" 等" if len(spans) > 12 else "")


def page_evidence(store, results, project, query):
    """Look up an existing result by all four IDs, including successful zero-finding drafts."""
    if (
        set(query) - {"taskId", "resultId", "documentVersion", "page", "preview"}
        or any(not isinstance(v, list) or len(v) != 1 for v in query.values())
        or query.get("preview", ["page"]) != ["page"]
    ):
        raise ApiError(ErrorCode.INVALID_REQUEST, "请从本轮结果查看 PDF 读图记录。")
    project = _check_id(project, "projectId")

    def param(k):
        return _check_id(query.get(k, [""])[0], k)

    tid, rid, version = param("taskId"), param("resultId"), param("documentVersion")
    task = store.verify_task_ownership(project, tid)
    if (
        not task
        or task.get("pdfVision") is not True
        or task.get("format") != "pdf"
        or task.get("resultId") != rid
        or task.get("documentVersion") != version
        or task.get("status") not in {"completed", "partial"}
    ):
        raise ApiError(ErrorCode.NOT_FOUND, "读图记录与本轮任务不匹配。", 404)
    if not re.fullmatch("[1-9][0-9]{0,6}", param("page")):
        raise ApiError(ErrorCode.INVALID_REQUEST, "页码无效。")
    number = int(param("page"))
    result = results.reload(project, rid)
    identity = {"projectId": project, "taskId": tid, "resultId": rid, "documentVersion": version}
    if not all(result.get(k) == v for k, v in identity.items()):
        raise ApiError(ErrorCode.INVALID_REQUEST, "清单与原稿版本不符。")
    info = result.get("coverage", {}).get("pdfVision") or {}
    detail = next((d for d in info.get("details", []) if d.get("page") == number), {})
    digest = detail.get("recordHash")
    folder = store.cache_dir(project) / version
    try:
        if not digest or folder.resolve() != folder or not folder.is_relative_to(store.root):
            raise ValueError()
        record = page_record(folder, task, number, digest)
        if "preview" in query:
            path = folder / "page-images" / f"page-{number:04d}.png"
            if (
                path.resolve() != path
                or not path.is_file()
                or not detail.get("previewHash")
                or sha256_of_file(path) != detail["previewHash"]
            ):
                raise ValueError()
            return path
        return {**identity, **record}
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        raise ApiError(ErrorCode.NOT_FOUND, "未找到本页有效读图记录，请查阅原稿。", 404) from None


def _read_prompt(pages):
    units = [{"id": f"U{p}", "text": f"原稿第 {p} 页。请按原页转录，并标明本页内容类型。"} for p in pages]
    return {"messages": [{"role": "system", "content": READER_INSTRUCTIONS},
                         {"role": "user", "content": json.dumps({"units": units}, ensure_ascii=False)}]}


def _receipt_diagnostic(receipt):
    """Recover only bounded local messages from worker records."""
    if receipt.get("status") == "skipped":
        return diagnostic("skipped")
    saved = receipt.get("diagnostic")
    code = saved.get("code") if isinstance(saved, dict) else None
    return diagnostic(code or receipt.get("reason") or "unknown")


class RequestMeter:
    """Persist reservations before a worker can send. Count confirmed sends separately."""

    def __init__(self, task, cache, limit):
        self.path = cache / "pdf-requests.json"
        self.identity = {k: task.get(k) for k in (
            "projectId", "taskId", "documentVersion", "sourceSha256", "modelBinding",
            "thinkingMode", "termRevision", "scopeGrant")}
        self.limit = limit
        self.lock = threading.Lock()
        self.rows = []
        if self.path.resolve() != self.path:
            raise ValueError("页图请求记录位置异常。")
        if self.path.exists():
            data = read_json(self.path)
            if (data.get("identity") != self.identity or data.get("limit") != self.limit
                    or not isinstance(data.get("items"), list) or len(data["items"]) > self.limit
                    or any(type(r.get("page")) is not int or type(r.get("sent")) is not bool
                           for r in data["items"])):
                raise ValueError("页图请求记录与本轮不符。")
            self.rows = data["items"]

    def _save(self):
        atomic_write_json(self.path, {"identity": self.identity, "limit": self.limit, "items": self.rows})

    def reserve(self, page):
        with self.lock:
            pause_before_request()
            if len(self.rows) >= self.limit:
                return None
            row = {"page": page, "sent": False}
            self.rows.append(row)
            self._save()
            return row

    def submitted(self, row, answer=None):
        with self.lock:
            row["sent"] = True
            if answer:
                row["usage"] = review_tools.usage(answer)
            self._save()

    def count(self):
        with self.lock:
            return sum(r["sent"] for r in self.rows)


class PDFReview:
    """The model sees the actual selected pages, regardless of captions or document vocabulary."""

    def __init__(self, pipeline, task, parsed):
        self.pipe, self.task = pipeline, task
        self.snapshot = pipeline.snapshot
        self.config = task["modelConfigId"]
        self.gateway = LocalModelGateway(task)
        self.pages = {x["pageNo"]: x for x in parsed["pages"]}
        # Parsed regions can improve the precision of a local highlight only.
        # Every authorized page is independently transcribed by the model.
        regions = {p["page"]: p for p in pdfvision.plan_pages(parsed)}
        self.plan = {n: regions.get(n, {"page": n, "regions": [], "kinds": ["layout"]})
                     for n in self.pages}
        self.limit = task.get("modelCallLimit", "all")
        self.read_limit = (3 * len(self.pages) if self.limit == "all"
                           else min(3 * len(self.pages), max(1, self.limit // 2)))
        self.coverage = task["coverage"].setdefault("pdfVision", {
            "enabled": True, "status": "pending", "limit": self.limit,
            "totalPages": len(self.pages), "plannedPages": list(self.pages),
            "estimatedCalls": len(self.pages) * 2, "calls": 0, "readCalls": 0,
            "reviewedPages": [], "unreviewedPages": list(self.pages),
            "failedPages": [], "reason": "", "details": [],
        })
        self.meter = RequestMeter(task, pipeline.path.parent, self.read_limit)
        self.records = {}
        self.missing = set()
        self.read_diagnostic = None
        self.render_stamp = None
        self.reused = False
        self._native = [u for u in pipeline.doc.units if not u.unit_id.startswith(PREFIX)]
        # Aggregation can resume directly from a sealed round.
        if self.coverage.get("receiptHash"):
            self._load_records(task, self.coverage)
            self._install()

    def _guard(self):
        require_permission(self.task)
        if not verified_model_matches(self.task):
            raise ModelRequestError("模型身份变更")
        if self.snapshot.resolve() != self.snapshot or _stamp(self.snapshot) != self.render_stamp:
            raise ModelRequestError("原稿快照已变更，停止发送。")

    def images(self, pages):
        self._guard()
        if not 1 <= len(pages) <= 3 or any(n not in self.plan for n in pages):
            raise ReviewFormatError("page_receipt")
        try:
            images = [pdfvision.render_png(self.snapshot, n) for n in pages]
        except (OSError, ValueError, RuntimeError):
            raise ReviewFormatError("image") from None
        self._guard()
        return images

    def _read_job(self, job):
        n = job.work
        if n in self.records:
            page = self.records[n]
            return {"status": "partial" if page["status"] == "unclear" else "completed", "page": page}
        row = None
        try:
            images = self.images([n])
            data = _read_prompt([n])
            row = self.meter.reserve(n)
            if row is None:
                return {"status": "skipped", "reason": _BUDGET, "diagnostic": diagnostic("limit")}
            with full_request(self.task["modelBinding"], data, lambda: self.meter.submitted(row),
                              32768 if self.task.get("thinkingMode") == "enabled" else 8192):
                pause_before_request()
                answer = self.gateway.complete_pdf(self.config, data, images)
            self.meter.submitted(row, answer)
            page = decode_pages(answer.get("content"), [n])[n]
        except (TimeoutError, ModelRequestError, ReviewFormatError) as exc:
            code = "timeout" if isinstance(exc, TimeoutError) else exc.code
            if row is not None and (code.startswith("http_") or code == "thinking_rejected"
                                    or getattr(exc, "usage", None)):
                self.meter.submitted(row, {"usage": getattr(exc, "usage", {})})
            reason = diagnostic(code)
            transient = (code in ("timeout", "connection", "disconnected", "empty_text",
                                  "invalid_json", "http_408", "http_429") or code.startswith("http_5"))
            return {"status": "failed", "diagnostic": reason,
                    "reason": getattr(exc, "detail", "") or reason["title"],
                    "stop": code in _STOP, "retryable": transient}
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            return {"status": "failed", "reason": "本页未取得结构完整的图文转录。",
                    "diagnostic": diagnostic("image"), "retryable": True}
        unclear = page["status"] == "unclear"
        return {"status": "partial" if unclear else "completed", "page": page,
                "reason": page.get("missing", _RESTRICTED) if unclear else ""}

    def _install(self):
        rows = visual_units(self.pipe, self.plan, self.records, self.pages)
        index = getattr(self.pipe.doc, "term_index", None)
        if index:
            for unit in rows:
                unit.term_ranges = index.ranges(unit.text)
        self.pipe.doc.units = sorted([*self._native, *rows], key=lambda u: u.page)
        if rows:
            save_locator_index(self.pipe.store, self.task["projectId"], self.pipe.query.index)

    def _load_records(self, task, coverage):
        version = _check_id(task["documentVersion"], "documentVersion")
        directory = self.pipe.store.cache_dir(task["projectId"]) / version
        for item in coverage["details"]:
            n = item["page"]
            if n in self.plan and item.get("recordHash"):
                try:
                    self.records[n] = page_record(directory, task, n, item["recordHash"])
                except (OSError, ValueError, KeyError, TypeError, RecursionError):
                    if task["taskId"] != self.task["taskId"]:
                        raise ValueError("原轮页图回执校验失败，未重发页图。") from None
                    # An interrupted transcription can be restored from the
                    # independent, version-bound worker receipt. Until then
                    # explicitly remove the page from every success total.
                    item.update(status="failed", reason="页图转录记录暂时无法读取。")
                    item.pop("recordHash", None)
                    coverage.update(status="partial", reason=item["reason"])
                    for field in ("reviewedPages", "transcribedPages", "verifiedTranscriptionPages"):
                        coverage[field] = [k for k in coverage.get(field, []) if k != n]
                    for field in ("failedPages", "unreviewedPages"):
                        coverage[field] = sorted({n, *coverage.get(field, [])})

    def _input(self):
        return fingerprint([_PROTOCOL, self.task["sourceSha256"], self.task["modelBinding"],
                            self.task.get("thinkingMode"), self.task.get("termRevision"),
                            self.task["includeHidden"], self.plan,
                            [(u.unit_id, u.page, u.kind, u.text, u.cells) for u in self._native]])

    def _seal(self):
        path = self.pipe.path.parent / "pdf-verified.json"
        if path.resolve() != path:
            raise ValueError("页图回执位置异常。")
        record = {"owner": self.task["taskId"], "version": self.task["documentVersion"],
                  "grant": self.task["scopeGrant"], "input": self._input(),
                  "coverage": {k: v for k, v in self.coverage.items() if k != "receiptHash"}}
        atomic_write_json(path, record)
        self.coverage["receiptHash"] = fingerprint(record)

    def _reuse(self):
        """Rebind only the same frozen page transcripts, never the provider's answers as new ones."""
        project = self.task["projectId"]
        tid = _check_id(self.task["repairOf"], "taskId")
        old = self.pipe.store.verify_task_ownership(project, tid)
        if (not old or old.get("status") != "partial" or old.get("taskId") != tid
                or old.get("reviewMode") != "ai-only" or old.get("pdfVision") is not True
                or old.get("sourceSha256") != self.task["sourceSha256"]
                or old.get("modelBinding") != self.task["modelBinding"]
                or old.get("thinkingMode") != self.task.get("thinkingMode")):
            raise ValueError("页图补查来源异常。")
        version = _check_id(old["documentVersion"], "documentVersion")
        source = Path(old["snapshotPath"])
        path = self.pipe.store.cache_dir(project) / version / "pdf-verified.json"
        if (version == self.task["documentVersion"] or source.resolve() != source
                or source.parent != self.pipe.store.snapshots_dir(project) / version
                or sha256_of_file(source) != self.task["sourceSha256"]
                or path.resolve() != path or not path.is_relative_to(self.pipe.store.root)):
            raise ValueError("页图版本异常。")
        data = read_json(path)
        if (fingerprint(data) != old["coverage"]["pdfVision"]["receiptHash"]
                or data["owner"] != tid or data["version"] != version
                or data["grant"] != old["scopeGrant"] or data["input"] != self._input()):
            raise ValueError("页图绑定异常。")
        self._load_records(old, data["coverage"])
        self.coverage.update(data["coverage"], calls=0, readCalls=0, usage={}, reusedFrom=tid)
        self.reused = True
        self._persist()

    def _persist(self):
        hashes = write_pages(self.pipe, self.task, self.plan, self.records)
        for item in self.coverage.get("details", []):
            page = item["page"]
            if page in hashes:
                item["recordHash"] = hashes[page]
            path = self.pipe.path.parent / "page-images" / f"page-{page:04d}.png"
            if path.resolve() == path and path.is_file():
                item["previewHash"] = sha256_of_file(path)
            else:
                item.pop("previewHash", None)
        self._install()
        self._seal()

    def review(self):
        require_permission(self.task)
        self.render_stamp = _stamp(self.snapshot)
        if sha256_of_file(self.snapshot) != self.task["sourceSha256"]:
            raise ModelRequestError("原稿快照已变更，停止发送。")
        self._guard()
        if self.task.get("repairOf"):
            self._reuse()
        else:
            self._read()
        return CheckResult("semantic"), {
            "calls": self.meter.count(), "status": self.coverage["status"],
            "reason": self.coverage["reason"],
            **({"diagnostic": self.read_diagnostic} if self.read_diagnostic else {}),
        }

    def _read(self):
        jobs = [Assignment(i, n, n, n, fingerprint([_PROTOCOL, self.task["scopeGrant"], n]))
                for i, n in enumerate(self.plan, 1)]
        self.coverage.update(status="running", plannedReadBatches=len(jobs))
        replies = self.pipe.dispatcher.execute(
            "vision", jobs[:self.read_limit], self._read_job,
            call_limit=self.read_limit, planned_total=len(jobs))
        details, failed = [], []
        for i, job in enumerate(jobs):
            reply = replies[i] if i < len(replies) else {"status": "skipped", "reason": _BUDGET}
            n, page = job.work, reply.get("page")
            if page and page["page"] == n:
                self.records[n] = page
            elif reply["status"] == "failed":
                failed.append(n)
            if reply.get("diagnostic"):
                issue = _receipt_diagnostic(reply)
                if not self.read_diagnostic or issue.get("code") in _STOP:
                    self.read_diagnostic = issue
            blocks = page.get("blocks", []) if page else []
            role = page.get("pageRole", "") if page else ""
            reason = (page.get("missing") or _RESTRICTED) if page and page["status"] == "unclear" else ""
            if not page:
                reason = _BUDGET if i >= self.read_limit else _receipt_diagnostic(reply)["title"]
            details.append({"page": n, "status": "pending" if page and page["status"] != "unclear"
                            else reply["status"], "reason": reason,
                            "pageRole": role, "kinds": [role] if role else list(dict.fromkeys(
                                b["kind"] for b in blocks)), "captionDirectory": role == "directory",
                            "blocks": len(blocks), "rows": sum(len(b["rows"]) for b in blocks)})
        self.coverage.update(details=details, failedPages=failed,
                             transcribedPages=sorted(n for n, r in self.records.items() if r["blocks"]),
                             verifiedTranscriptionPages=sorted(n for n, r in self.records.items()
                                                               if r["status"] != "unclear"))
        self.progress()
        self._persist()

    def validate_sources(self, anchors):
        if any(a["unitId"].startswith(PREFIX) and a["page"] in self.missing for a in anchors):
            from .semantic import EvidenceError
            raise EvidenceError("image")
        vision_checks.validate_sources(anchors, self.pipe.query.index, self.records)

    def progress(self):
        self.coverage["readCalls"] = self.meter.count()
        if self.coverage.get("status") in ("pending", "running"):
            self.coverage["calls"] = self.meter.count()
            self.coverage["readBatches"] = self.task["coverage"].get("chapterReview", {}).get(
                "vision", {}).get("completed", 0)

    def finish(self, history, reused, verified):
        """A transcription alone is insufficient. Require a received, confirmed page review."""
        current = [h for h in history[reused:] if h.get("imagePages")]
        acknowledged, missing = set(), {}
        for h in history:
            acknowledged.update(h.get("checkedPages", []))
            missing.update({int(k): v for k, v in h.get("unreadablePages", {}).items()})
        good = set(self.coverage["verifiedTranscriptionPages"]) & acknowledged & verified - set(missing)
        errors = {n: diagnostic(h["code"])["title"] for h in history if not h.get("parsed")
                  for n in h.get("imagePages", ())}
        for item in self.coverage["details"]:
            n = item["page"]
            if n in good:
                item.update(status="completed", reason="")
            elif n in self.records:
                item.update(status="partial", reason=missing.get(n) or errors.get(n) or item["reason"] or _PAGE_ACK)
        pending = set(self.plan) - good
        self.coverage.update(
            status="partial" if pending else "completed",
            reviewedPages=sorted(good), unreviewedPages=sorted(pending),
            auditAcknowledgedPages=sorted(acknowledged), auditUnreadablePages=sorted(missing),
            textBatches=len(current), coveredTextBatches=sum(bool(h.get("checkedPages")) for h in current),
            unreviewedTextPages=sorted(set(self.plan)-verified),
            calls=self.meter.count() + sum(h["sent"] for h in current),
            usage=review_tools.total_usage([*self.meter.rows, *current]),
            reason=f"第 {_page_list(pending)} 页图文尚未完整复核。" if pending else "")
        self._seal()

    def failure(self):
        self.coverage.update(status="failed", reason="图文核对未完整执行，请查看原稿。")
        return {"status": "failed", "reason": self.coverage["reason"],
                "calls": self.coverage.get("calls", 0),
                "diagnostic": self.read_diagnostic or diagnostic("image")}
