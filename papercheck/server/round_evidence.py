"""Read-only access to a finished report. Never reparse or rewrite a prior round."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
import re

from .locator import LocatorQuery, load_locator_index
from .local_files import check_id
from .models import ApiError
from .position import format_location
from .snapshot import sha256_of_file
from .store import read_json


def actual_report(task):
    logical = task.get("materials",{}).get("main", task["originalName"])
    return physical_paths(task).get(logical,logical)


def physical_paths(task):
    return {f["path"]:f["archivedPath"] for f in
            task.get("archive",{}).get("materials",{}).get("files",[])}


def stored_indexes(store,task,*,verify_snapshot=True):
    """Bind original source, task, locator and parse files to one frozen member."""
    project = check_id(task["projectId"], "projectId")
    version = check_id(task["documentVersion"], "documentVersion")
    if verify_snapshot:
        snapshot = Path(task["snapshotPath"])
        if (snapshot.parent != store.snapshots_dir(project)/version or snapshot.resolve()!=snapshot
                or snapshot.stat().st_size != task["sizeBytes"]
                or sha256_of_file(snapshot)!=task["sourceSha256"]):
            raise ValueError("原稿快照不匹配")
    folder = store.cache_dir(project)/version
    parse = folder/"parse-index.json"
    path = folder/"locator-index.json"
    if any(p.resolve()!=p or not p.is_file() for p in (path,parse)):
        raise ValueError("缺少本轮索引")
    data = read_json(parse)
    index = load_locator_index(store,project,version)
    if (not index or index.documentVersion!=version or (index.taskId and index.taskId!=task["taskId"])
            or (index.snapshotSha256 and index.snapshotSha256 != task["sourceSha256"])
            or index.format != task["format"] or data.get("documentVersion")!=version
            or data.get("snapshotSha256")!=task["sourceSha256"]):
        raise ValueError("索引与本轮不符")
    return data, LocatorQuery(index)


def _document(data,query):
    """Same prose/table interpretation as the manuscript checks, with no writes."""
    from .ai.pipeline import _pdf_lines, _docx_paragraphs, _add_tables
    from .ai.units import _assign_sections, DocumentText, KIND_FOOTNOTE
    spans = {}
    if query.index.format=="pdf":
        units,positions = _pdf_lines(data, query.index, spans)
    else:
        units,positions = _docx_paragraphs(data,query.index),{}
    _add_tables(data,query.index,units,positions)
    units.sort(key=lambda u:(u.page,u.line_start,u.kind==KIND_FOOTNOTE))
    doc = DocumentText(units=units,page_count=data["totalPageCount"])
    _assign_sections(doc)
    return doc,spans


def main_rows(data,query):
    from .ai.material_review import _main_rows
    doc,spans = _document(data,query)
    rows,lookup = _main_rows(SimpleNamespace(doc=doc,query=query))
    for row in rows:
        unit = lookup[row["location"]]
        row["section"] = unit.section or ""
        if unit.table_caption_id and (title:=query.index.get_unit(unit.table_caption_id)):
            row["section"] = (row["section"]+" "+title.excerpt).strip()
    return rows, lookup, spans


def cited_location(fact,lookup,spans,query):
    """Move a wrapped quotation's anchor to the actual PDF line with its number."""
    location = fact["location"]
    if location in spans and location in lookup:
        value = str(fact.get("value",""))
        text = lookup[location].text
        candidate = re.search(r"(?<![\d.])"+re.escape(value)+r"(?![\d.])",text) if value else None
        if candidate:
            location = next((key for offset,key in reversed(spans[location]) if offset<=candidate.start()),location)
    anchor = query.locate(location)
    if not anchor.found or anchor.kind == "material":
        raise ValueError("主报告证据无法定位")
    return anchor


def fact_source(task, fact, lookup, spans, query):
    anchor = cited_location(fact,lookup,spans,query)
    path = actual_report(task)
    location = anchor.locationId
    unit = lookup.get(fact["location"])
    text = unit.text if unit else anchor.excerpt
    # Never put a normalized number, synthetic header or algorithmic paraphrase
    # in an evidence slot. Keep the row and the actual cell/line separately.
    source = {**anchor.detail,"locationId":location,"locator":anchor.kind,
              "taskId":task["taskId"], "documentVersion":task["documentVersion"],
              "reportPath":path, "excerpt":text, "anchorText":anchor.excerpt,
              "memberPath":task["materials"]["main"], "sourceSha256":task["sourceSha256"]}
    source["checkedValue"] = str(fact.get("value",""))
    source["positionText"] = format_location(source)
    return source


def evidence_for(store,task,source):
    """Resolve a server-owned evidence slot. Never accept a client-provided path."""
    base = {"reportPath":source.get("reportPath") or source.get("materialPath") or actual_report(task),
            "reviewExcerpt":source.get("excerpt",""),"taskId":task["taskId"],
            "documentVersion":task["documentVersion"],"displayText":source.get("positionText","")}
    missing = {**base,"found":False,"reason":"当前版本的定位或原文校验未通过，以下为本轮保存的摘录。"}
    try:
        if any(source.get(k,task.get(k))!=task.get(k) for k in ("taskId","documentVersion","sourceSha256")):
            return missing
        _,query = stored_indexes(store,task)
        loc = query.locate(source.get("locationId",""))
        if not loc.found or loc.documentVersion!=task["documentVersion"]:
            return missing
        if "anchorText" in source and source["anchorText"]!=loc.excerpt:
            return missing
        if source.get("materialPath"):
            if (loc.detail.get("materialPath")!=source["materialPath"] or
                    loc.detail.get("materialPosition")!=source.get("materialPosition")
                    or loc.excerpt!=source["excerpt"]):
                return missing
            from .material_batches import reference_sources
            names = physical_paths(task)
            if not any(names.get(path,path)==source["materialPath"] for file,path in reference_sources(store,task)):
                return missing
        return {**loc.to_dict(),**base,"displayText":base["displayText"] or loc.displayText,"found":True}
    except (ValueError, TypeError, KeyError, OSError, ApiError, RuntimeError):
        return missing
