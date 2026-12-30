"""Recoverable desktop cleanup for personal projects, reviews and catalog entries.

The task list and registry keep their original ordering. Moving an item replaces
one metadata file. Only explicit, second-step purge can remove private files;
the workspace archive only ever changes an index, never a user's documents.
"""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import tempfile

from . import comparisons, workspace, workspace_archive
from .local_files import WINDOWS, check_id, local_path
from .models import ApiError, ErrorCode
from .store import (PROJECTS_DIR, PROJECT_META_FILE, TASKS_FILE, CACHE_DIR, SNAPSHOTS_DIR,
                    RESULTS_DIR, DOC_HISTORY_FILE, atomic_write_json, read_json, utc_now_iso)


_BUSY = {"indexing","reviewing","aggregating"}
_STALE = "所选记录或版本已变化，请刷新后再操作。"
_ID = re.compile(r"trash-[0-9a-f]{32}")


def _check(ok,message=_STALE,status=409):
    if not ok:
        code = (ErrorCode.INVALID_REQUEST if status==400 else ErrorCode.NOT_FOUND if status==404
                else ErrorCode.REQUEST_CONFLICT)
        raise ApiError(code,message,status)


def _marker():
    return {"id":"trash-"+secrets.token_hex(16),"deletedAt":utc_now_iso()}


def _entry(project,kind,item):
    marker=item["_trash"]
    _check(isinstance(marker,dict) and isinstance(marker.get("id"),str) and _ID.fullmatch(marker["id"]))
    if kind=="project":
        name=item.get("name") or project
        description="恢复项目时同时恢复项目内的审查历史和材料清单。"
    else:
        name=item.get("materials",{}).get("main") or item.get("originalName") or "未命名报告"
        stamp=str(item.get("createdAt",""))[:16].replace("T"," ")
        model=item.get("modelIdentity") or {}
        description=" · ".join(str(x) for x in (("审查于 "+stamp) if stamp else "",model.get("model"),
                                  "版本 "+item["documentVersion"][-8:]) if x)
    return {"kind":kind,"projectId":project,"id":marker["id"],"deletedAt":marker["deletedAt"],
            "name":name,"description":description,"restorable":True}


def _root(store,pid,project):
    """Validate even hidden projects. Never derive a private path from client filenames."""
    path=local_path(store.root/PROJECTS_DIR/check_id(pid,"projectId"))
    _check(project.get("dir")==str(path) and path.is_dir() and path.resolve()==path and not path.is_symlink(),
           "本机项目目录已变化，请先核对项目存储。")
    meta=local_path(path/PROJECT_META_FILE)
    _check(meta.is_file() and meta.resolve()==meta and read_json(meta).get("projectId")==pid)
    return path


def _file_records(path):
    _check(path.resolve()==path and not path.is_symlink())
    if not path.exists():
        return []
    _check(path.is_file())
    rows=read_json(path)
    _check(isinstance(rows,list) and all(isinstance(r,dict) for r in rows))
    return rows


def _paths_for_purge(root,selected,remaining):
    def names(tasks,key):
        return {check_id(t[key],key) for t in tasks if t.get(key)}
    def groups(tasks):
        return {check_id(t["materials"]["groupId"],"groupId") for t in tasks if t.get("materials")}
    keep_versions=names(remaining,"documentVersion")
    keep_groups=groups(remaining)
    paths=[]
    from .review_chat import purge_paths
    paths.extend(purge_paths(root, selected))
    from .triage import filename as referral_file
    for task in selected:
        # Capture can finish just before a crash writing the task checkpoint.
        # Recover by the deterministic path, even if the task lacks a digest.
        record = local_path(root/RESULTS_DIR/referral_file(task["taskId"]))
        _check(record.resolve() == record and not record.is_symlink())
        if record.exists():
            _check(record.is_file() and record.lstat().st_nlink == 1)
            try:
                item = read_json(record)
            except (ValueError,RecursionError):
                raise ApiError(ErrorCode.REQUEST_CONFLICT,"待核记录损坏，请先核实原项目。",409) from None
            _check(isinstance(item,dict) and all(
                item.get(k) == task.get(k) for k in ("projectId","taskId","documentVersion")),
                "待核记录归属已变化，请核实项目和版本。")
            paths.append(record)
    for version in names(selected,"documentVersion")-keep_versions:
        _check(version not in keep_groups)
        paths.extend((root/SNAPSHOTS_DIR/version,root/CACHE_DIR/version))
    for key in ("resultId","pendingResultId"):
        for rid in names(selected,key)-names(remaining,"resultId")-names(remaining,"pendingResultId"):
            paths.append(root/RESULTS_DIR/(rid+".json"))
    def references(tasks,group):
        from .material_batches import _reference_name
        return {_reference_name(f) for t in tasks if t.get("materials",{}).get("groupId")==group
                for f in t["materials"]["files"][1:]}
    for group in groups(selected):
        _check(group not in keep_versions)
        if group not in keep_groups:
            paths.append(root/SNAPSHOTS_DIR/group)
        else:
            # Keep inputs pinned by active and recoverable siblings, including
            # requests that share one content-addressed file under two names.
            unused=references(selected,group)-references(remaining,group)
            paths.extend(root/SNAPSHOTS_DIR/group/name for name in unused)
    # A partially deleted group no longer has a complete evidence set. Other
    # manuscripts, including those in trash, retain their own review and inputs.
    for cid in names(selected,"comparisonId"):
        _check(cid.startswith("cmp-"))
        paths.append(root/RESULTS_DIR/cid)
    return list(dict.fromkeys(paths))


@contextmanager
def _transaction(store):
    """Stage removals on the same filesystem. Roll back on a failed index write."""
    pending=None
    with ExitStack() as undo:
        def retire(path):
            nonlocal pending
            path=local_path(path)
            _check(path.resolve()==path and path.is_relative_to(store.root/PROJECTS_DIR)
                   and not path.is_symlink() and not path.is_mount(),"本机数据目录指向已变化，保留回收站记录。")
            if not path.exists():
                return
            _check(path.is_dir() or path.is_file())
            def inaccessible(exc):
                raise exc
            immutable=getattr(stat,"UF_IMMUTABLE",0) | getattr(stat,"SF_IMMUTABLE",0)
            device=path.stat().st_dev
            _check(os.access(path.parent,os.W_OK|os.X_OK) and
                   not getattr(path.lstat(),"st_flags",0)&immutable,
                   "应用数据暂时只读，请恢复权限后重试。")
            if path.is_dir():
                for top,dirs,files in os.walk(path,followlinks=False,onerror=inaccessible):
                    _check(os.access(top,os.W_OK|os.R_OK|os.X_OK),
                           "应用数据暂时只读，仍保留在回收站。请恢复权限后重试。")
                    for name in dirs+files:
                        sub=local_path(Path(top)/name)
                        info=sub.lstat()
                        _check((stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                               and info.st_dev==device and not getattr(info,"st_flags",0)&immutable
                               and (not WINDOWS or stat.S_ISDIR(info.st_mode) or info.st_nlink==1),
                               "目录内存在链接、只读项或挂载点，保留回收站记录。")
            if pending is None:
                pending=Path(tempfile.mkdtemp(prefix=".trash-purge-",dir=store.root))
                undo.callback(pending.rmdir)
            staged=pending/secrets.token_hex(16)
            os.rename(path,staged)
            undo.callback(os.rename,staged,path)

        yield undo,retire
        undo.pop_all()
    if pending:
        def unlock_windows(func,name,exc):
            target=local_path(Path(name))
            if (not WINDOWS or not target.is_relative_to(pending) or not target.is_file()
                    or target.lstat().st_nlink!=1):
                raise exc
            target.chmod(stat.S_IREAD|stat.S_IWRITE)
            func(name)
        if WINDOWS:
            shutil.rmtree(pending,onexc=unlock_windows)
        else:
            shutil.rmtree(pending)


class TrashService:
    def __init__(self,service,batches,activity,queue):
        self.service=service
        self.store=service.store
        self.batches=batches
        self.activity=activity
        self.queue=queue
        self._saving=Counter()

    @contextmanager
    def saving(self,pid):
        """Reserve an output action without blocking model work or directory changes."""
        with self.activity.lock:
            self.service.ensure_project(check_id(pid,"projectId"))
            self._saving[pid]+=1
        try:
            yield
        finally:
            with self.activity.lock:
                self._saving[pid]-=1
                if not self._saving[pid]:
                    del self._saving[pid]

    def _idle(self,pid,tasks):
        from .review_chat import busy_for
        _check(not busy_for(self.store,pid,tasks),"正在查证，请先停止回答或等回答完成。")
        _check(not self._saving[pid],"项目正在保存清单，请稍后再整理。")
        keys={r["taskId"] for r in tasks}
        live=[*self.activity.active.values(),*self.activity.waiters.values()]
        _check(not any(t.get("status") in _BUSY for t in tasks) and not any(
            t.get("projectId")==pid and t.get("taskId") in keys for t in live),
            "所选内容正在审查或排队，请等任务完成或暂停后再整理。")
        _check(not any((pid,t.get("batchRequest")) in self.queue.reserved for t in tasks),
               "本批审查尚在交接，请稍后再试。")
        related={t["comparisonId"] for t in tasks if t.get("comparisonId")}
        if related:
            folder=self.store.root/PROJECTS_DIR/pid/RESULTS_DIR
            _check(not any(Path(k[0]).parent==folder and Path(k[0]).name in related for k in comparisons._ACTIVE),
                   "关联互查正在进行，请等互查完成或暂停。")

    def _items(self,pid,registry):
        items=[]
        for p,record in registry.items():
            if "_trash" in record:
                entry=_entry(p,"project",record)
                try:
                    _root(self.store,p,record)
                except (ApiError,OSError,ValueError,RuntimeError):
                    entry["restorable"]=False
                items.append(entry)
        if pid:
            self.service.ensure_project(pid)
            path=_root(self.store,pid,registry[pid])
            for t in _file_records(path/TASKS_FILE):
                if "_trash" in t and t["projectId"]==pid:
                    items.append(_entry(pid,"review",t))
            try:
                bound=workspace.target(self.store,pid)
                if bound:
                    items.extend(workspace_archive.list_trashed_materials(*bound,pid))
            except (ApiError,OSError):
                # A disconnected workspace must not hide private reviews.
                return items,"工作目录暂时不可用。重新连接后可查看其中的材料。"
        return items,""

    def list(self,pid):
        if pid!="":
            check_id(pid,"projectId")
        with workspace.BINDINGS:
            entries,note=self._items(pid,self.store.load_registry())
        return {"projectId":pid,"items":sorted(entries,key=lambda i:i["deletedAt"],reverse=True),
                **({"notice":note} if note else {})}

    def _move(self,pid,body,registry):
        check_id(pid,"projectId")
        self.service.ensure_project(pid)
        record=registry[pid]
        root=_root(self.store,pid,record)
        kind=body.get("kind")
        keys=body.keys()-{"kind","projectId"}
        if kind=="project" and keys=={"createdAt"}:
            _check(body.get("createdAt") and body["createdAt"]==record["createdAt"])
            tasks=_file_records(root/TASKS_FILE)
            self._idle(pid,tasks)
            record["_trash"]=_marker()
            record["generation"]=secrets.token_hex(16)
            item=_entry(pid,kind,record)
            self.store.save_registry(registry)
            self.batches.invalidate_catalog(pid,all_previews=True)
            self.activity.forget(pid)
            return [item]
        if kind=="review" and keys=={"reviews"}:
            chosen=body["reviews"]
            _check(isinstance(chosen,list) and chosen,"请先选择审查记录。",400)
            wanted=set()
            for row in chosen:
                _check(isinstance(row,dict) and set(row)=={"taskId","documentVersion"},status=400)
                wanted.add((check_id(row["taskId"],"taskId"),check_id(row["documentVersion"],"documentVersion")))
            _check(len(wanted)==len(chosen),status=400)
            with self.store.edit_tasks(pid) as rows:
                selected=[t for t in rows if t["projectId"]==pid and "_trash" not in t
                          and (t["taskId"],t["documentVersion"]) in wanted]
                _check(len(selected)==len(wanted))
                self._idle(pid,selected)
                for t in selected:
                    t["_trash"]=_marker()
                entries=[_entry(pid,kind,r) for r in selected]
            self.activity.forget(pid,{key[0] for key in wanted})
            return entries
        if kind=="material" and keys=={"previewId","fingerprint","paths"}:
            current=self.batches.previews.get(check_id(body["previewId"],"previewId"))
            bound=workspace.bound_folder(self.service,pid)
            _check(current and current.project==pid and current.directory==bound and current.data.get("catalog")
                   and body["fingerprint"]==current.data["fingerprint"],"请重新打开本项目已提交的材料后再移除。")
            catalog={r["path"]:r for r in current.data["items"]}
            paths=body["paths"]
            _check(isinstance(paths,list) and paths and all(isinstance(p,str) and p in catalog for p in paths)
                   and len(set(paths))==len(paths),"请选择本项目已提交的材料，去掉重复或失效的条目。",400)
            actual={catalog[p]["archivedPath"] for p in paths}
            selected=[t for t in _file_records(root/TASKS_FILE)
                      if any(r["path"] in paths for r in t.get("materials",{}).get("files",[]))
                      or any(r["archivedPath"] in actual for r in
                             t.get("archive",{}).get("materials",{}).get("files",[]))]
            self._idle(pid,selected)
            entries=workspace_archive.trash_materials(*bound,pid,revision=current.data["revision"],
                                                     selected=[catalog[p] for p in paths])
            self.batches.invalidate_catalog(pid,all_previews=True)
            return entries
        _check(False,"请选择审查记录、项目或已提交材料。",400)

    def _change(self,pid,body,registry,purge):
        fields={"projectId","ids","confirm"} if purge else {"projectId","ids"}
        _check(set(body)==fields and (not purge or body["confirm"] is True),
               "彻底删除前请再次确认所选范围。" if purge else "请从回收站选择要恢复的内容。",400)
        identities=body["ids"]
        _check(isinstance(identities,list) and identities and
               all(isinstance(i,str) and _ID.fullmatch(i) for i in identities) and
               len(set(identities))==len(identities),"请选择有效的回收站条目。",400)
        available,_=self._items(pid,registry)
        by_id={entry["id"]:entry for entry in available}
        _check(len(available)==len(by_id) and all(i in by_id for i in identities))
        selected=[by_id[i] for i in identities]
        _check(purge or all(i["restorable"] for i in selected),"原文件或目录已变化，请核对后再恢复。")
        projects={v["projectId"] for v in selected if v["kind"]=="project"}
        reviews={v["id"] for v in selected if v["kind"]=="review"}
        materials=[v["id"] for v in selected if v["kind"]=="material"]
        targets={p:_root(self.store,p,registry[p]) for p in projects}
        for project,root in targets.items():
            self._idle(project,_file_records(root/TASKS_FILE))
        bound=workspace.bound_folder(self.service,pid) if materials else None

        with ExitStack() as locks:
            if reviews:
                locks.enter_context(self.store._project_write_lock(pid))
                root=_root(self.store,pid,registry[pid])
                rows=_file_records(root/TASKS_FILE)
                chosen=[r for r in rows if r["projectId"]==pid and r.get("_trash",{}).get("id") in reviews]
                _check(len(chosen)==len(reviews))
                self._idle(pid,chosen)
                chosen_ids={t["taskId"] for t in chosen}
            with _transaction(self.store) as (undo,retire):
                if reviews:
                    if purge:
                        keep=[r for r in rows if r["taskId"] not in chosen_ids]
                        prior=self.store.retired_requests(pid)
                        retired_requests=prior | {self.store.request_identity(r["requestId"]) for r in chosen
                                                  if r.get("requestId")}
                        ledger=root/".retired-requests.json"
                        atomic_write_json(ledger,sorted(retired_requests))
                        undo.callback(atomic_write_json,ledger,sorted(prior))
                        for path in _paths_for_purge(root,chosen,keep):
                            retire(path)
                        history=_file_records(root/DOC_HISTORY_FILE)
                        if history:
                            self.store.save_doc_history(pid,[r for r in history if r["taskId"] not in chosen_ids])
                            undo.callback(atomic_write_json,root/DOC_HISTORY_FILE,history)
                        retired={t["comparisonId"] for t in chosen if t.get("comparisonId")}
                        keep=[dict(r) for r in keep]
                        for t in keep:
                            if t.get("comparisonId") in retired:
                                t.pop("comparisonId",None)
                                t.pop("comparisonMembers",None)
                                t["comparisonUnavailable"]=True
                    else:
                        keep=[{k:v for k,v in t.items() if k!="_trash"} if t["taskId"] in chosen_ids
                              else t for t in rows]
                    self.store.save_tasks(pid,keep)
                    undo.callback(atomic_write_json,root/TASKS_FILE,rows)
                if projects:
                    if purge:
                        # A workspace's preserved archive index belongs to its
                        # original project ID. A new project can reuse the name,
                        # never its authorization or its material trash keys.
                        retired=self.store.retired_projects()
                        updated=retired | {self.store.project_identity(p) for p in projects}
                        atomic_write_json(self.store.retired_file,sorted(updated))
                        undo.callback(atomic_write_json,self.store.retired_file,sorted(retired))
                    changed={p:dict(r) for p,r in registry.items()}
                    for project,path in targets.items():
                        if purge:
                            retire(path)
                            del changed[project]
                        else:
                            changed[project].pop("_trash")
                    self.store.save_registry(changed)
                    undo.callback(self.store.save_registry,registry)
                if materials:
                    # The archive's own atomic index commit comes last. A failure
                    # here rolls back the private projects, histories and files.
                    workspace_archive.change_trashed_materials(*bound,pid,ids=materials,purge=purge)
        for project in projects:
            self.batches.invalidate_catalog(project,all_previews=True)
            self.activity.forget(project)
        if materials:
            self.batches.invalidate_catalog(pid,all_previews=True)
        if reviews:
            self.activity.forget(pid,chosen_ids)
        return selected

    def apply(self,action,body):
        pid=body.get("projectId")
        if pid!="":
            check_id(pid,"projectId")
        # Hold the same short gates used to hand work to a new runner. An
        # active task is rejected immediately; never interrupt a running review.
        with (self.batches.lock,workspace.BINDINGS,self.queue.gate,self.activity.lock,
              comparisons._LOCK,self.store.registry_change() as registry):
            if action=="move":
                items=self._move(pid,body,registry)
            else:
                _check(action in ("restore","purge"),status=400)
                items=self._change(pid,body,registry,action=="purge")
        return {"projectId":pid,"changed":len(items),"items":items}
