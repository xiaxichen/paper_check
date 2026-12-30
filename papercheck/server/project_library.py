"""Project intake. A preview never writes into a user's working folder."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import hashlib
import os
import stat
import unicodedata

from . import materials, workspace, workspace_archive as disk
from .models import ApiError, ErrorCode

RESERVED = {".papercheck", "审查结果"}


def conflict(note="工作目录或已提交的材料已变化，请重新打开已提交材料。"):
    return ApiError(ErrorCode.REQUEST_CONFLICT,note,409)


def _identity_matches(info, identity):
    return [info.st_dev,info.st_ino,getattr(info,"st_birthtime_ns",0)] == identity


def _key(s):
    return unicodedata.normalize("NFC",s).casefold()


def _already_here(bound, inputs):
    """WebKit gives bytes and a relative name, never the source Mac URL.
    Match only an unambiguous, identical local copy of the requested name and
    size. Do not ingest, parse, or expose unrelated files. The publisher also
    reopens and verifies in-place files before marking them as committed.
    """
    root, identity = bound
    by_name = defaultdict(list)
    for item in inputs:
        by_name[_key(Path(item["path"]).name),item["size"]].append(item)
    names={name for name,size in by_name}
    candidates = defaultdict(list)
    if not inputs:
        return {}
    flags=os.O_RDONLY|os.O_DIRECTORY|getattr(os,"O_NOFOLLOW_ANY",os.O_NOFOLLOW)
    max_bytes = materials.MAX_TOTAL_BYTES
    checked = 0
    root_fd=os.open(root,flags)
    try:
        if not _identity_matches(os.fstat(root_fd), identity):
            raise conflict()
        for prefix,dirs,files,parent in os.fwalk(".",topdown=True,follow_symlinks=False,dir_fd=root_fd):
            if checked>=materials.MAX_ENTRIES:
                break
            prefix="" if prefix=="." else prefix.removeprefix("./")
            if os.fstat(parent).st_dev!=identity[0] or len(Path(prefix).parts)>=materials.MAX_DEPTH:
                dirs[:]=[]
                continue
            checked+=len(dirs)+len(files)
            def available(name):
                if name.startswith(".") or not prefix and name in RESERVED:
                    return False
                try:
                    entry = os.stat(name,dir_fd=parent,follow_symlinks=False)
                    return entry.st_dev==identity[0] and not materials._local_reason(name,entry)
                except OSError:
                    return False
            dirs[:]=[d for d in sorted(dirs) if available(d)]
            for name in files:
                if _key(name) not in names or not available(name):
                    continue
                rel = unicodedata.normalize("NFC",str(Path(prefix)/name))
                try:
                    info=os.stat(name,dir_fd=parent,follow_symlinks=False)
                    contenders=by_name.get((_key(name),info.st_size),())
                    if not contenders or info.st_size>max_bytes or not stat.S_ISREG(info.st_mode):
                        continue
                    keep=[]
                    for item in contenders:
                        expected=_key(item["path"])
                        if ("/" not in expected or _key(rel)==expected or _key(rel).endswith("/"+expected)
                                or _key(root.name+"/"+rel)==expected):
                            keep.append(item)
                    if not keep:
                        continue
                    max_bytes-=info.st_size
                    with os.fdopen(os.open(name,os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW,
                                           dir_fd=parent),"rb") as f:
                        if materials._stamp(info)!=materials._stamp(os.fstat(f.fileno())):
                            continue
                        h=hashlib.sha256()
                        for part in materials._chunks(f,info.st_size):
                            h.update(part)
                    for item in keep:
                        if h.hexdigest()==item["sha256"]:
                            candidates[item["path"]].append(rel)
                except (OSError,ApiError,ValueError):
                    continue
    finally:
        os.close(root_fd)
    return {p:lst[0] for p,lst in candidates.items() if len(lst)==1}


def latest(bound,project,folder):
    """Read only active submissions. Stale or overwritten files need explicit re-import."""
    revision, rows = disk.active_inventory(*bound, project)
    by_actual = {r["archivedPath"]:r for r in rows}
    data = materials.unpack_directory(bound[0],folder,identity=bound[1],excluded=RESERVED,only=by_actual)
    good, roles = [], {}
    for item in data["items"]:
        saved = by_actual.get(item["path"])
        if not saved or (saved["sha256"],saved["size"])!=(item["sha256"],item["size"]):
            data["skipped"].append({"path":item["path"],"reason":"文件内容已改变，请从工作目录重新导入并提交。"})
            continue
        item["archivedPath"]=item["path"]
        item["path"]=saved["logicalPath"]
        if saved.get("legacyName"):
            item["legacyName"]=saved["legacyName"]
        good.append(item)
        if saved.get("roleExplicit"):
            roles[item["path"]]=saved["role"]
    if disk.active_inventory(*bound,project)[0]!=revision:
        raise conflict()
    good.sort(key=lambda f:(_key(f["path"]), f["path"]))
    data.update(items=good,revision=revision,materialCount=len(rows),catalog=True,roles=roles)
    return data


def scan(bound, project, folder):
    older = disk.inactive_paths(*bound,project)
    data=materials.unpack_directory(bound[0],folder,identity=bound[1],excluded=RESERVED|older)
    data["inPlace"]=True
    _filter_doc_copies(bound,project,data)
    return data


def _filter_doc_copies(bound,project,data):
    """Do not present both an in-place DOC and its managed derivative on rescan."""
    origins = {_key(item["convertedFrom"]["path"]) for item in data["items"] if item.get("convertedFrom")}
    if not origins:
        return
    root = _key(bound[0].name)
    omit = set()
    for row in disk.active_items(*bound,project):
        if source := row.get("legacySource"):
            for prefix in ("",root+"/"):
                if prefix + _key(source) in origins:
                    omit.add((prefix + _key(row["archivedPath"]),row["sha256"]))
    if omit:
        keep = []
        for item in data["items"]:
            if (_key(item["path"]),item["sha256"]) in omit:
                data["skipped"].append({"path":item["path"],"reason":"已从同一 DOC 原稿转换，跳过归档副本。"})
            else:
                keep.append(item)
        data["items"] = keep
        data["fingerprint"] = materials.batch_fingerprint(data["items"])


def filter_rescan(bound,project,data):
    """Treat a full directory selected in Finder like a rescan of that project.

    A single explicitly chosen file is different. Do not discard an unrelated
    file just because it has the same basename as an earlier version.
    """
    if data["kind"]!="folder" or not bound:
        return
    _filter_doc_copies(bound,project,data)
    omitted=disk.excluded_copies(*bound,project)
    if not omitted:
        return
    known=defaultdict(list)
    for path,sha in omitted.items():
        known[sha].append(_key(path))
    root_name=_key(bound[0].name)
    keep=[]
    for item in data["items"]:
        name=_key(item["path"])
        paths=known.get(item["sha256"],())
        exact=next((p for p in paths if name in (p,root_name+"/"+p)
                    or ("/" in name and p.endswith("/"+name))),None)
        if exact:
            label="本项目已生成的审查清单" if exact.startswith("审查结果/") else "该文件已移除或已有后续修订，已跳过历史版本"
            data["skipped"].append({"path":item.get("convertedFrom",item)["path"],"reason":label})
        else:
            keep.append(item)
    if len(keep)!=len(data["items"]):
        data["items"]=keep
        data["fingerprint"]=materials.batch_fingerprint(keep)


def validate_plan(items, included, roles):
    catalog = {f["path"]:f for f in items}
    if (not isinstance(included,list) or not 1<=len(included)<=materials.MAX_FILES or
            not all(isinstance(p,str) and p in catalog for p in included) or
            len(included)!=len(set(included))):
        raise ApiError(ErrorCode.INVALID_REQUEST,"请选择当前预览中的有效材料，清除重复或已失效的条目。")
    if (not isinstance(roles,dict) or any(k not in included or v not in ("report","support","uncertain") or
            v=="report" and not k.lower().endswith((".pdf",".docx")) for k,v in roles.items())):
        raise ApiError(ErrorCode.INVALID_REQUEST,"请确认要提交的文件及用途。Excel 仅支持作为佐证。")
    return [catalog[p] for p in included]


def summarize(files):
    copied=sum(f["disposition"]=="copied" for f in files)
    revised=sum(f["disposition"]=="versioned" for f in files)
    return {"copied":copied,"versioned":revised,"reused":len(files)-copied-revised,"files":files}


def _public(items):
    return [{key:f[key] for key in ("path","archivedPath","sha256","size","disposition")} for f in items]


def submit(bound, project, data, included, roles):
    """Commit the selection or verify the immutable records on a catalog submission."""
    rows = validate_plan(data["items"],included,roles)
    if data.get("catalog"):
        revision, inventory = disk.active_inventory(*bound,project)
        if data["revision"]!=revision:
            raise conflict()
        current={r["logicalPath"]:r for r in inventory}
        if any(r["path"] not in current or current[r["path"]]["sha256"]!=r["sha256"]
               or current[r["path"]]["archivedPath"]!=r["archivedPath"] for r in rows):
            raise conflict()
        # Re-open the paths at commit only, using the pinned directory handle.
        existing={row["path"]:row["archivedPath"] for row in rows}
    elif data.get("inPlace") or data["kind"]=="zip":
        existing={}
    else:
        # Locate the original .doc, never another file already named like a
        # converted copy. Keep these keys paired even for folder uploads.
        inputs=[row.get("convertedFrom",row) for row in rows]
        local=_already_here(bound,inputs)
        existing={row["path"]:local[src["path"]] for row,src in zip(rows,inputs) if src["path"] in local}
    receipt=disk.archive_materials(*bound,project,rows,kind=data["kind"],container=data.get("container",""),
            in_place=bool(data.get("inPlace")),existing=existing,roles=roles,
            expected_revision=data.get("revision") if data.get("catalog") else None)
    version, inventory = disk.active_inventory(*bound,project)
    active={_key(row["archivedPath"]) for row in inventory}
    public=_public(receipt["files"])
    for row in public:
        if _key(row["archivedPath"]) not in active:
            row["retainedLatest"]=True
    return {**summarize(public),"revision":version,"materialCount":len(inventory)}


def associate(task, bound, receipt):
    paths={f["path"] for f in task["materials"]["files"]} if task.get("materials") else {task["originalName"]}
    selected=[item for item in receipt["files"] if item["path"] in paths]
    if len(selected)!=len(paths):
        raise conflict("已提交的材料与报告引用关系不一致。")
    task.update(archivePin=workspace.pin(bound),
                archive={"materials":summarize(selected),"revision":receipt["revision"],
                         "results":{"status":"pending","paths":[],"message":"清单生成后将归档到项目的审查结果目录。"}})
