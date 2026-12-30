"""Read-only access to a finished report. Never reparse or rewrite a prior round."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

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
    required = task.get("reviewMode") == "ai-only"
    if (not index or index.documentVersion!=version or len(index.units)!=len(index._unit_map)
            or (required or index.taskId) and index.taskId!=task["taskId"]
            or (required or data.get("taskId")) and data.get("taskId")!=task["taskId"]
            or (required or index.snapshotSha256) and index.snapshotSha256 != task["sourceSha256"]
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


def material_matches(task, source, unit, verified_paths):
    """A quotation may be part of a cell. Its locator always hashes the full stored value.

    Check the selected path, frozen membership and original physical address before
    comparing the literal quote. Identical text in a different column, file or
    document version can never supply the evidence for this position.
    """
    if (not unit or unit.kind!="material" or source.get("locator","material")!="material"
            or unit.documentVersion!=task["documentVersion"]
            or unit.locationId!=source.get("locationId") or source.get("unitId",unit.locationId)!=unit.locationId
            or not unit.materialPath or unit.materialPath!=source.get("materialPath")
            or not unit.materialPosition or unit.materialPosition!=source.get("materialPosition")):
        return False
    meta = task.get("materials") or {}
    names = physical_paths(task)
    logical = [entry["path"] for entry in meta.get("files",[])[1:]
               if names.get(entry["path"],entry["path"])==unit.materialPath]
    if (len(logical)!=1 or logical[0] not in verified_paths
            or source.get("logicalPath",logical[0])!=logical[0]):
        return False
    quote = source.get("excerpt")
    if not isinstance(quote,str) or not quote.strip() or not isinstance(unit.excerpt,str) or quote not in unit.excerpt:
        return False
    key = "\0".join((task["documentVersion"],meta["fingerprint"],logical[0],unit.materialPosition,unit.excerpt))
    if unit.locationId!="mat-"+sha256(key.encode()).hexdigest()[:32]:
        return False
    if quote!=unit.excerpt and any(c.isdigit() for c in quote):
        from .ai.semantic import _intact_number
        return _intact_number(quote.strip(),unit.excerpt)
    return True


def evidence_for(store,task,source):
    """Resolve a server-owned evidence slot. Never accept a client-provided path."""
    base = {"reportPath":source.get("materialPath") or source.get("reportPath") or actual_report(task),
            "reviewExcerpt":source.get("excerpt",""),"taskId":task["taskId"],
            "documentVersion":task["documentVersion"],"displayText":source.get("positionText","")}
    missing = {**base,"found":False,"reason":"当前版本的定位或原文校验未通过，以下为本轮保存的摘录。"}
    try:
        if any(source.get(k,task.get(k))!=task.get(k)
               for k in ("projectId","taskId","documentVersion","resultId","sourceSha256")):
            return missing
        _,query = stored_indexes(store,task)
        loc = query.locate(source.get("locationId",""))
        if not loc.found or loc.documentVersion!=task["documentVersion"]:
            return missing
        if "anchorText" in source and source["anchorText"]!=loc.excerpt:
            return missing
        if loc.kind=="material" or source.get("materialPath") or source.get("locator")=="material":
            from .material_batches import reference_sources
            paths = {path for _,path in reference_sources(store,task)}
            if not material_matches(task,source,query.index.get_unit(loc.locationId),paths):
                return missing
        return {**loc.to_dict(),**base,"displayText":base["displayText"] or loc.displayText,"found":True}
    except (ValueError, TypeError, LookupError, AttributeError, OSError, ApiError, RuntimeError):
        return missing
