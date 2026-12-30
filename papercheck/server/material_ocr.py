"""Local Vision for explicitly selected, image-only PDF reference pages.

A review sends text only. Evidence and follow-up questions replay the sealed
transcription from that round and never start another recognizer.
"""
from __future__ import annotations

from hashlib import sha256
import json
import re
import sys

import pymupdf

from .local_files import check_id, publish_file, reading
from .store import CACHE_DIR

_MIN_SCORE = .5
_MAX_BYTES = 32 * 1024**2
_UNREADABLE = "扫描页未取得可靠文字，请核对原页。"
_UNAVAILABLE = "本机扫描文字识别不可用，请核对原页。"
_UNCERTAIN = "扫描页有识别把握不足或字符易混淆的文字，相关文字未送审，请核对原页。"
_LOST = "本轮扫描文字记录缺失或已变化，请核对原页。"
_LIMIT = "扫描文字超过本轮保留范围，相关文字未送审，请核对原页。"


def eligible_image(page):
    """Match the main parser's visible raster regions, including inline images."""
    for item in page.get_image_info():
        rect = (pymupdf.Rect(item["bbox"]) * page.rotation_matrix) & page.rect
        if rect.width >= 32 and rect.height >= 15:
            return True
    return False


def _claim(task, path):
    """Never infer consent from a model profile, word parser version or OS."""
    if (task.get("materialOcr") is not True or task.get("fullReview") is not True
            or task.get("modelCallLimit") != "all" or task.get("reviewMode") != "ai-only"
            or task.get("wordTablesVersion") != 2 or not path.lower().endswith(".pdf")):
        return None
    from .word_tables import bound_version
    if bound_version(task) != 2:
        return None
    for entry in task["materials"]["files"][1:]:
        if entry["path"] == path:
            return {"task": task["taskId"], "version": task["documentVersion"],
                    "scope": task["scopeGrant"], "path": path, "sha256": entry["sha256"]}
    return None


def _file(store, task, digest):
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError(_LOST)
    folder = store.resolve_project_dir(task["projectId"])
    if not folder:
        raise ValueError(_LOST)
    version = check_id(task["documentVersion"], "documentVersion")
    file = folder / CACHE_DIR / version / ("reference-ocr-" + digest + ".json")
    if file.resolve() != file:
        raise ValueError(_LOST)
    return file


def _metadata(task, path):
    files = task.get("coverage", {}).get("materials", {}).get("files", [])
    return next((f.get("ocr") for f in files if f.get("path") == path), None)


def _load(store, task, claim, meta, stamps=None, stamp=None):
    digest = meta["digest"]
    file = _file(store, task, digest)
    before = stamp(file) if stamp else None
    with reading(file) as src:
        data = src.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES or sha256(data).hexdigest() != digest:
        raise ValueError(_LOST)
    if stamp:
        if stamp(file) != before:
            raise ValueError(_LOST)
        stamps[file] = before
    saved = json.loads(data)
    if saved["claim"] != claim or not claim:
        raise ValueError(_LOST)
    return saved["pages"]


def frozen_ocr(store, task, entry, stamps, stamp):
    """Read-only history. A lost record leaves the native text layer available."""
    path = entry["path"]
    meta = _metadata(task, path)
    if not meta or not (claim := _claim(task, path)):
        return None
    evidence = ReferenceOcr(store, task, claim)
    try:
        evidence.saved = _load(store, task, claim, meta, stamps, stamp)
    except Exception:
        evidence.saved = {}
    return evidence


def review_ocr(store, task, path, pause, previous=None):
    if sys.platform != "darwin":
        return None
    claim = _claim(task, path)
    if not claim:
        return None
    evidence = ReferenceOcr(store, task, claim, pause)
    # Keep the same positions when a resume or repair reuses prior receipts.
    if previous and (meta := _metadata(previous, path)):
        prior = _claim(previous, path)
        if prior and prior["sha256"] == claim["sha256"]:
            try:
                evidence.saved = _load(store, previous, prior, meta)
            except Exception:
                evidence.saved = {}
    return evidence


def _recognize(engine, page, index):
    # Main PDF scans and references use the same resolution limits and
    # annotation-free Vision helper. Do not reconstruct a table from OCR order.
    engine._read_scans(page, index)
    if any(area.reason == "ocr_unavailable" for area in index.restrictedAreas):
        return [], _UNAVAILABLE
    uncertain = [area.bbox.rect() for area in index.restrictedAreas if area.bbox]
    rows = []
    for line in index.textLines:
        text = " ".join(line.text.split())
        if (line.source != "ocr" or not text or not line.confidence
                or not _MIN_SCORE <= line.confidence <= 1
                or any(box.intersects(line.bbox.rect()) for box in uncertain)):
            continue
        rows.append([text, line.confidence])
    if len(rows) != len(index.textLines) or uncertain and index.textLines:
        return rows, _UNCERTAIN
    return rows, _UNREADABLE if not rows or index.restrictedAreas else ""


class ReferenceOcr:
    def __init__(self, store, task, claim, pause=None):
        self.store = store
        self.task = task
        self.claim = claim
        self.pause = pause
        self.saved = None
        self.status = {}

    def verify(self, path, data):
        if path != self.claim["path"] or sha256(data).hexdigest() != self.claim["sha256"]:
            raise ValueError(_LOST)

    def scan(self, engine, page, index):
        number = index.pageNo
        self.status[number] = _UNREADABLE
        if self.saved is not None:
            rows, reason = self.saved.get(str(number), ([], _LOST))
        elif self.pause is None or sys.platform != "darwin":
            rows, reason = [], _UNAVAILABLE
        else:
            self.pause()
            rows, reason = _recognize(engine, page, index)
            self.pause()
        self.status[number] = reason
        return rows, reason

    def seal(self, rows):
        """Keep only OCR blocks that passed the global material memory limit."""
        if not self.status:
            return None
        pages = {str(n): [[], reason] for n, reason in self.status.items()}
        for row in rows:
            if row.get("source") == "ocr":
                pages[str(row["pageNo"])][0].append([row["text"], row["confidence"]])
        for blocks in pages.values():
            if not blocks[0] and not blocks[1]:
                blocks[1] = _LIMIT
        data = json.dumps({"claim": self.claim, "pages": pages}, ensure_ascii=False,
                          separators=(",", ":"), allow_nan=False).encode()
        if len(data) > _MAX_BYTES:
            raise ValueError(_LIMIT)
        digest = sha256(data).hexdigest()
        file = _file(self.store, self.task, digest)
        try:
            publish_file(file, lambda stream: stream.write(data), readonly=True)
        except FileExistsError:
            with reading(file) as source:
                if source.read(len(data) + 1) != data:
                    raise ValueError(_LOST)
        return {"engine": "macOS Vision", "digest": digest,
                "pages": [int(n) for n, (r, _) in pages.items() if r],
                "partialPages": [int(n) for n, (r, issue) in pages.items() if r and issue],
                "failedPages": [int(n) for n, (r, _) in pages.items() if not r],
                "blocks": sum(len(r) for r, _ in pages.values())}
