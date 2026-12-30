"""浏览器接入。仅接收当前稿件字节，按任务版本回查真实索引。"""

from __future__ import annotations

import tempfile
from pathlib import Path
from urllib.parse import unquote

from .locator import LocatorQuery, load_locator_index
from .local_files import WINDOWS, valid_windows_name
from .models import ApiError, ErrorCode
from .snapshot import MAX_FILE_BYTES, SUPPORTED_FORMATS, _check_id
from .store import read_json


def accept_upload(handler, service, config_id: str, lock, *, batches=None):
    """不用浏览器推测绝对路径。逐块暂存，制作快照后立即清理。"""
    headers = handler.headers
    try:
        name = unquote(headers.get("X-Papercheck-Name", ""), errors="strict")
    except UnicodeDecodeError:
        raise ApiError(ErrorCode.INVALID_REQUEST, "文件名编码无效，请重新选稿。") from None
    suffix = Path(name).suffix.lower()
    valid_name = valid_windows_name(name) if WINDOWS else len(name.encode("utf-8")) <= 255
    if (not name or not valid_name or name != Path(name).name
            or "\\" in name or any(ord(ch) < 32 for ch in name)
            or suffix[1:] not in SUPPORTED_FORMATS | {"doc"}):
        raise ApiError(ErrorCode.INVALID_REQUEST, "请选择单个有效的 PDF、DOC 或 DOCX 文件。")
    try:
        length = int(headers.get("Content-Length", "0"))
    except ValueError:
        length = 0
    if length <= 0 or length > MAX_FILE_BYTES:
        raise ApiError(ErrorCode.INVALID_REQUEST, "文件为空或超过 200 MiB。")
    project = _check_id(headers.get("X-Papercheck-Project"), "projectId")
    request = _check_id(headers.get("X-Papercheck-Request"), "requestId")
    budget = headers.get("X-Papercheck-Call-Limit", "24")
    if budget not in ("24","96","240","all"):
        raise ApiError(ErrorCode.INVALID_REQUEST,"请重新选择长稿审查上限。")
    vision = headers.get("X-Papercheck-Pdf-Vision", "0")
    if vision not in ("0", "1") or sum(k.lower() == "x-papercheck-pdf-vision" for k in headers) > 1:
        raise ApiError(ErrorCode.INVALID_REQUEST, "请重新选择是否启用 PDF 图文审查。")
    with lock:
        token = service.store.project_token(project)
        generation = batches.generations.get(project,0) if batches is not None else None
        service.ensure_project(project)
    with tempfile.TemporaryDirectory(prefix="papercheck-upload-") as stage:
        src = Path(stage) / ("report" + suffix)
        with src.open("xb") as f:
            remaining = length
            while remaining:
                chunk = handler.rfile.read(min(1024 * 1024, remaining))
                if not chunk:
                    raise ApiError(ErrorCode.INVALID_REQUEST, "接收文件时连接中断。")
                f.write(chunk)
                remaining -= len(chunk)
        if suffix == ".doc":
            from .materials import stage_doc
            copy = stage_doc(src, name, Path(stage))
            src, name = copy["file"], copy["path"]
        if suffix == ".pdf":
            from .pdfparse import PDFParseEngine
            PDFParseEngine(service.store).validate_snapshot(src)
        else:
            from .docxparse import DocxParseEngine
            DocxParseEngine(service.store).validate_snapshot(src)
        with lock:
            if (token!=service.store.project_token(project) or
                    (batches is not None and batches.generations.get(project,0)!=generation)):
                raise ApiError(ErrorCode.REQUEST_CONFLICT,"读取期间项目已变化，请重新选稿。",409)
            task, created = service.create_review(
                project, request, str(src), config_id, uploaded_name=name, model_call_limit="all" if budget=="all" else int(budget),
                pdf_vision=vision == "1",
            )
            service.record_doc_history(task)
            return task, created


def _fixed_pages(folder: Path, version: str, crumb: dict, cache: dict):
    """Load one complete range of the saved layout, including continuation pages.

    A single malformed page invalidates this preview only. Keep the original
    excerpt available. Bound per-card work even for corrupted line coordinates.
    """
    first = crumb["page"]
    last = crumb.get("endPage",first)
    start = crumb["line"]
    end = crumb.get("endLine",start)
    if (not all(type(i) is int and i>0 for i in (first,last,start,end))
            or last<first or (first==last and end<start) or (last>first and "endLine" not in crumb)):
        raise ValueError("Invalid anchor range")
    if last-first>=32:
        raise OverflowError("Long preview")
    pages = []
    for number in range(first,last+1):
        if number not in cache:
            file = folder / "review-layout" / f"{number}.json"
            view = read_json(file) if file.is_file() and file.resolve()==file else None
            if (not isinstance(view,dict) or view.get("version")!=version or view.get("page")!=number
                    or type(view.get("count")) is not int or view["count"]<last
                    or not isinstance(view.get("lines"),list) or not view["lines"]
                    or not all(isinstance(line,dict) and isinstance(line.get("text"),str)
                               for line in view["lines"])):
                raise ValueError("Invalid preview page")
            cache[number] = {k:view[k] for k in ("version","page","count","lines")}
        current = cache[number]
        if pages and current["count"]!=pages[0]["count"]:
            raise ValueError("Inconsistent preview")
        pages.append(current)
    if start>len(pages[0]["lines"]) or end>len(pages[-1]["lines"]):
        raise ValueError("Missing line in preview")
    if first==last:
        return pages[0]
    return {**pages[0],"continuationPages":pages[1:]}


def _checked_word_image(store, task, location, number):
    """Never show a cached PNG just because its ordinal matches."""
    from .round_evidence import stored_indexes
    from .word_images import verified, line_matches, read_preview, placed_image, _name
    data, query = stored_indexes(store, task)
    unit = query.index.get_unit(location)
    if not unit or unit.kind != "figure" or unit.figureNo != number:
        raise ValueError
    fig = placed_image(data, unit)
    visual = verified(data, fig, task)
    if unit.zone == "figure":
        if not line_matches(visual, unit):
            raise ValueError
    elif (unit.locationId != f"loc-docx-fig-{number}" or unit.excerpt != fig["caption"]
          or unit.paragraphNo != fig["paragraphNo"]):
        raise ValueError
    folder = store.cache_dir(task["projectId"]) / task["documentVersion"]
    read_preview(folder, number, visual)
    return folder / _name(number, visual["paragraphNo"])


def evidence(store, results, task_id: str, query: dict) -> dict:
    def param(key):
        return query.get(key, [""])[0]

    project = _check_id(param("projectId"), "projectId")
    result_id = _check_id(param("resultId"), "resultId")
    task = store.verify_task_ownership(project, task_id)
    if not task or (param("taskId") and task_id != param("taskId")):
        raise ApiError(ErrorCode.NOT_FOUND, "请在原项目中打开审查任务。", 404)
    version = task["documentVersion"]
    if version != param("documentVersion") or result_id != task.get("resultId"):
        raise ApiError(ErrorCode.INVALID_REQUEST, "证据和清单版本不一致，请重开原任务。")
    # A single jump already resolves its own excerpt below. Do not reload
    # every attachment and neighbouring paragraph for this click.
    record = results.query(project, task_id, result_id, None, include_context=False)
    if record.get("documentVersion") != version:
        raise ApiError(ErrorCode.INVALID_REQUEST, "结果与快照版本不一致。")
    row = next((f for f in record["findings"] if f["id"] == param("findingId")), None)
    if row is None and param("findingId").startswith("candidate-"):
        from .triage import evidence_row
        row = evidence_row(store, {"projectId":project, "taskId":task_id,
                                 "documentVersion":version, "resultId":result_id}, param("findingId"))
    if not row:
        raise ApiError(ErrorCode.NOT_FOUND, "该意见不在本次结果中。", 404)
    index = load_locator_index(store, project, version)
    if not index or index.documentVersion != version or (index.taskId and index.taskId != task_id):
        raise ApiError(ErrorCode.NOT_FOUND, "本次审查未保存可用的定位索引。", 404)
    locator = LocatorQuery(index)
    source = locator.locate_source(row["source"])
    related = locator.locate_related(row.get("related") or [])
    outgoing = [e.to_dict() for e in locator.get_ref_edges(source.locationId)]
    incoming = [e.to_dict() for e in locator.get_incoming_edges(source.locationId)]
    loc = param("locationId")
    anchors = {ref.locationId for ref in [source, *related]}
    if loc and loc not in anchors:
        connected = {x["target"].get("locationId") for x in outgoing if x["resolved"]}
        connected.update(x["sourceLocationId"] for x in incoming)
        if loc not in connected:
            raise ApiError(ErrorCode.INVALID_REQUEST, "该位置与本条审查意见无关联。")
        source = locator.locate(loc)
    page_cache = {}

    def detail(ref, submitted):
        data = ref.to_dict()
        # A single paragraph can wrap across several physical PDF lines.
        # Preserve both the locator's own text and the fragment under review.
        if ref.found and submitted.get("locationId") == ref.locationId:
            data["reviewExcerpt"] = submitted.get("excerpt", "")
            if submitted.get("readingParagraph"):
                if section := submitted.get("section"):
                    data["displayText"] += " · " + section
                data["displayText"] += f" · 页内识别第 {submitted['readingParagraph']} 段"
        # A reference scan's page number belongs to its own snapshot.
        if ref.found and ref.kind != "material" and index.format == "pdf" and ref.detail.get("pageNo"):
            from .pdfparse import RENDER_DPI
            data["previewDpi"] = RENDER_DPI
        if ref.found and index.format == "docx":
            folder = store.cache_dir(project) / version
            crumb = ref.detail.get("preview")
            if crumb:
                warning = "固定预览页缺失或版本不符，按章节、段落与原文摘录回查。"
                try:
                    data["reviewPage"] = _fixed_pages(folder,version,crumb,page_cache)
                except OverflowError:
                    warning = "这处内容跨越 32 页以上，按章节、段落与原文摘录回查。"
                except (OSError, ValueError, RecursionError, KeyError, TypeError):
                    pass
                if "reviewPage" not in data:
                    data.update(isFallback=True, previewWarning=warning)
                    data["displayText"] = data["displayText"].split(" · 固定预览第", 1)[0]
                    data["detail"].pop("preview", None)
            number = ref.detail.get("figureNo")
            if ref.detail.get("figureBlock") or number and (task.get("wordImageText")
                                                          or index.coverage.get("wordImageText")):
                try:
                    _checked_word_image(store, task, ref.locationId, number)
                    data.update(figurePreview=True, wordImageVerified=True)
                except (ApiError, OSError, ValueError, LookupError, TypeError, AttributeError):
                    data.update(isFallback=True, previewWarning="未能核实本轮图像或识别记录，请对照原件。")
                    if ref.detail.get("figureBlock"):
                        data["excerpt"] = data.get("reviewExcerpt", "")
            elif number and (folder / "figure-images" / f"figure-{number:04d}.png").is_file():
                data["figurePreview"] = True
        return data

    return {
        "findingId": row["id"], "documentVersion": version, "taskId": task_id,
        "resultId": result_id, "projectId": project, "source": detail(source, row["source"]),
        "related": [detail(r,s) for r,s in zip(related, row.get("related") or [])],
        "edges": {"out": outgoing, "in": incoming},
    }


def preview_path(store, proof, location_id: str) -> Path:
    """Resolve a PNG from a verified finding, never a path supplied by the caller."""
    for ref in [proof["source"], *proof["related"]]:
        if ref.get("locationId") != location_id:
            continue
        cache = store.cache_dir(proof["projectId"]) / proof["documentVersion"]
        if ref.get("previewDpi"):
            image = cache / "page-images" / f"page-{ref['detail']['pageNo']:04d}.png"
        elif ref.get("figurePreview"):
            if ref.get("wordImageVerified") or ref["detail"].get("figureBlock"):
                try:
                    task = store.verify_task_ownership(proof["projectId"], proof["taskId"])
                    if task["documentVersion"] != proof["documentVersion"] or task["resultId"] != proof["resultId"]:
                        raise ValueError
                    image = _checked_word_image(store, task, location_id, ref["detail"]["figureNo"])
                except (ApiError, OSError, ValueError, LookupError, TypeError, AttributeError):
                    raise ApiError(ErrorCode.NOT_FOUND, "本轮原图或识别记录已变化，请对照原件。", 404) from None
            else:
                image = cache / "figure-images" / f"figure-{ref['detail']['figureNo']:04d}.png"
        else:
            continue
        if image.is_file() and image.resolve() == image and image.is_relative_to(store.root):
            return image
    raise ApiError(ErrorCode.NOT_FOUND, "本条意见没有可用的原页图。", 404)
