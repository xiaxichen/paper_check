"""Resolve one saved review member for offline, read-only Office preview.

The client supplies identities only. A filename is a display label, never a
source path. No folder scan, live workspace, renderer or model is involved.
"""
from __future__ import annotations

from hashlib import sha256
import os
from pathlib import Path

from . import materials
from .local_files import check_id, reading
from .locator import LOCATOR_MATERIAL, LOCATOR_SECTION_PARA, LOCATOR_TABLE_CELL, VALID_LOCATOR_KINDS
from .material_batches import _digest, _reference_name
from .models import ApiError, ErrorCode
from .results import load_result, saved_list_ready
from .round_evidence import physical_paths, stored_indexes
from .store import CACHE_DIR, RESULTS_DIR, SNAPSHOTS_DIR, TASKS_FILE

_IDS = ("projectId", "taskId", "documentVersion", "resultId")


def _require(ok, reason="清单、定位或快照已变化"):
    if not ok:
        raise ApiError(ErrorCode.REQUEST_CONFLICT, reason + "，请使用原文回看。", 409)


def _verify_file(path: Path, entry: dict, *, collect=True) -> bytes:
    """Verify bytes on the opened file handle. Stream an unrequested main report."""
    size = entry["size"]
    _require(type(size) is int and size > 0)
    if size > materials.MAX_FILE_BYTES:
        raise ApiError(ErrorCode.TOO_LARGE, "文件超过 200 MiB，请使用原文回看。", 413)
    _require(path.resolve(strict=True) == path)
    with reading(path) as stream:
        info = os.fstat(stream.fileno())
        _require(info.st_nlink == 1 and info.st_size == size)
        if collect:
            content = stream.read(size + 1)
            _require(len(content) == size and sha256(content).hexdigest() == entry["sha256"])
            return content
        digest = sha256()
        for chunk in materials._chunks(stream, size):
            digest.update(chunk)
        _require(not stream.read(1) and digest.hexdigest() == entry["sha256"])
        return b""


def _verify_word_anchor(data, loc):
    """Validate the exact coordinates. False denotes a navigation-only label."""
    detail = loc.detail
    if loc.kind == LOCATOR_SECTION_PARA and detail["paragraphNo"]:
        number = detail["paragraphNo"]
        _require(number > 0 and loc.locationId == f"loc-docx-para-{number}")
        paragraph = data["paragraphs"][number - 1]
        _require(paragraph["paragraphNo"] == number and paragraph["text"] == loc.excerpt)
    elif loc.kind == LOCATOR_SECTION_PARA:
        # Section references are stored with paragraphNo=0. Use this specific
        # section's range instead of selecting the first matching heading.
        number = detail["sectionNo"]
        _require(number>0 and loc.locationId==f"loc-docx-sec-{number}")
        section = data["sections"][number-1]
        _require(section["sectionNo"]==number and section["heading"]==loc.excerpt)
        para = section["paragraphRange"][0]
        if not section.get("level"):
            return False
        _require(type(para) is int and 1 <= para <= len(data["paragraphs"]))
        paragraph = data["paragraphs"][para-1]
        _require(paragraph["paragraphNo"] == para and paragraph["sectionNo"] == number)
        # The parser uses this label when a Heading is empty (including a
        # heading whose hidden runs were removed). A literal title with the
        # same spelling still has to match the real paragraph below.
        if (loc.excerpt == "(未命名)" and not paragraph["text"].strip()
                and paragraph.get("style","").startswith("Heading")):
            return False
        _require(paragraph["text"] == loc.excerpt)
        detail["paragraphNo"] = para
    elif loc.kind == LOCATOR_TABLE_CELL:
        from .word_tables import verified_path
        number, row, col = detail["tableNo"], detail["row"], detail["col"]
        _require(all(type(v) is int for v in (number,row,col)) and number > 0 and row >= 0 and col >= 0
                 and loc.locationId == f"loc-docx-cell-{number}-{row}-{col}")
        table = data["tables"][number - 1]
        _require(table["tableNo"] == number and table["data"][row][col].strip() == loc.excerpt and
                 verified_path(data["tables"],number)==detail.get("tablePath",""))
    return True


def _selection(store, task, body, files):
    if "locationId" not in body:
        number = body.get("fileIndex", 0)
        _require(type(number) is int and 0 <= number < len(files), "本轮清单中没有这份材料")
        return number, None
    key = check_id(body["locationId"], "locationId")
    version = task["documentVersion"]
    data, query = stored_indexes(store, task, verify_snapshot=False)
    index = query.index
    _require(data.get("taskId") == index.taskId == task["taskId"]
             and index.snapshotSha256 == task["sourceSha256"])
    loc = query.locate(key)
    _require(loc.found and loc.kind in VALID_LOCATOR_KINDS and loc.documentVersion == version,
             "当前证据与稿件版本不符")
    if loc.kind != LOCATOR_MATERIAL:
        _require(key.startswith("loc-" + task["format"] + "-"))
        if task["format"] == "docx":
            if loc.detail.get("figureBlock"):
                from .evidence_anchor import Anchors
                unit = index.get_unit(key)
                folder = store.resolve_project_dir(task["projectId"]) / CACHE_DIR / version
                _require(Anchors(task, data, folder).verify(unit, loc))
            _require(_verify_word_anchor(data, loc), "该标题是目录导航标记，请选择有文字的原段落")
        return 0, loc
    # Archived display names can differ between revisions. The evidence key
    # is derived from the original logical path, just as in MaterialReview.
    names = physical_paths(task)
    for number, entry in enumerate(files[1:], 1):
        logical = entry["path"]
        if names.get(logical, logical) == loc.detail["materialPath"]:
            identity = "\0".join((version, task["materials"]["fingerprint"], logical,
                                  loc.detail["materialPosition"], loc.excerpt))
            if key == "mat-" + sha256(identity.encode()).hexdigest()[:32]:
                return number, loc
    raise ApiError(ErrorCode.REQUEST_CONFLICT, "本轮佐证位置已变化，请使用原文回看。", 409)


def resolve_snapshot(store, body: dict, *, include_layout=False) -> dict:
    """Return original bytes and server-owned coordinates for one finalized review.

    fileIndex is the real index in materials.files (0 for the main manuscript).
    locationId resolves through the same frozen index as the evidence view, so
    a comparison member can be opened even when it had no individual finding.
    """
    if (not isinstance(body, dict) or set(body) - {*_IDS, "fileIndex", "locationId"}
            or "fileIndex" in body and "locationId" in body):
        raise ApiError(ErrorCode.INVALID_REQUEST, "请从本轮清单或证据位置打开一份文件。")
    try:
        return _source(store, body, include_layout=include_layout)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RuntimeError):
        raise ApiError(ErrorCode.REQUEST_CONFLICT, "本轮快照或定位索引缺失、已变化，请使用原文回看。", 409) from None


def _source(store, body, *, include_layout=False):
    from .word_tables import bound_version
    project, task_id, version, result_id = (check_id(body.get(k), k) for k in _IDS)
    root = store.resolve_project_dir(project)
    _require(root and (root / TASKS_FILE).resolve(strict=True) == root / TASKS_FILE)
    task = store.verify_task_ownership(project, task_id)
    _require(task and all(task.get(k) == body[k] for k in _IDS))
    # Store's accessors also initialize directories. A missing history must
    # remain untouched on this read-only path.
    _require((root / RESULTS_DIR).is_dir() and
             ("locationId" not in body or (root / CACHE_DIR / version).is_dir()))
    result = load_result(store, project, result_id)
    _require(saved_list_ready(result, task))
    meta = task.get("materials")
    _require(meta == result.get("materials"))
    if meta:
        files = meta["files"]
        _require(files and _digest(files) == meta["fingerprint"] and
                 files[0]["path"] == meta["main"] and files[0]["sha256"] == task["sourceSha256"]
                 and files[0]["size"] == task["sizeBytes"])
    else:
        files = [dict(path=task["originalName"], size=task["sizeBytes"], sha256=task["sourceSha256"])]
    number, loc = _selection(store, task, body, files)
    entry = files[number]
    logical = entry["path"]
    name = materials._path(physical_paths(task).get(logical, logical))
    kind = Path(logical).suffix[1:].lower()
    if kind not in ("docx", "xlsx"):
        raise ApiError(ErrorCode.UNSUPPORTED_FORMAT, "离线预览支持 DOCX 和 XLSX，请使用原文回看。")
    _require(Path(name).suffix.lower() == "." + kind)
    snapshots = root / SNAPSHOTS_DIR
    main = Path(task["snapshotPath"])
    _require(main.parent == snapshots / version and main.suffix.lower() == "." + task["format"]
             and Path(files[0]["path"]).suffix.lower() == main.suffix.lower())
    content = _verify_file(main, files[0], collect=number == 0)
    if number:
        folder = snapshots / check_id(meta["groupId"], "groupId")
        content = _verify_file(folder / _reference_name(entry), entry)
    return {
        "content": content, "fileName": name, "fileType": kind,
        **({"wordTablesVersion":bound_version(task)} if include_layout else {}),
        "fileIndex": number, "sha256": entry["sha256"],
        "positionText": loc.displayText if loc else "",
        "detail": loc.detail if loc else {},
        "excerpt": loc.excerpt if loc else "",
        "locationId": loc.locationId if loc else "",
    }
