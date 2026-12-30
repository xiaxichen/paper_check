"""Consented, model-only report comparisons over immutable indexes.

A prior local-only authorization never grants permission to send data to a model.
Old saved results can still be inspected and exported offline.
"""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import threading

from .local_files import check_id
from .models import ApiError, ErrorCode
from .round_evidence import actual_report, evidence_for
from .store import atomic_write_json, read_json, utc_now_iso

_READY = {"completed","partial","failed"}
_LISTS = ("findings","agreements","pending")
_LOCK = threading.RLock()
_ACTIVE = {}
_ARCHIVES = threading.Lock()


def _digest(data):
    return sha256(json.dumps(data,sort_keys=True,separators=(",",":"),ensure_ascii=False,
                             allow_nan=False).encode("utf-8")).hexdigest()


def _require(ok, message="请在原项目重新选择本次互查。", code=409):
    if not ok:
        raise ApiError(ErrorCode.NOT_FOUND if code==404 else
                       ErrorCode.INVALID_REQUEST if code==400 else ErrorCode.REQUEST_CONFLICT,message,code)


def _safe(path):
    _require(path.resolve()==path and not path.is_symlink(),"互查记录位置已变化，请检查项目。")
    return path


def _read(path):
    if not _safe(path).exists():
        return {}
    try:
        obj = read_json(path)
    except (ValueError, RecursionError):
        return {}
    return obj if isinstance(obj,dict) else {}


def _sealed(path, key):
    """Discard stale segments after an index or algorithm change."""
    try:
        obj = _read(path)
        if obj.get("key")==key and _digest(obj["body"])==obj.get("digest"):
            return obj["body"]
    except (KeyError,ValueError,TypeError):
        pass
    return None


def _save(path,key,body,*,exclusive=False):
    atomic_write_json(_safe(path),{"key":key,"digest":_digest(body),"body":body},exclusive=exclusive)


def _export_row(item):
    """Avoid silent truncation of a dense evidence list in an Excel cell.

    Both formats receive the same version. The stored result always retains
    all occurrences. The first positions cover every participating member.
    """
    from .exporter import _format_related
    refs = item["related"]
    size = 0
    for n,ref in enumerate(refs):
        size += len(_format_related([ref],[]).encode("utf-16-le"))//2 + 12
        if size > 30000:
            return {**item, "related":refs[:n],
                    "checkedScope":[*item["checkedScope"],
                        f"对照位置较多。已列 {n} / {len(refs)} 处，其余请在本轮互查清单中查看。"]}
    return item


class _Group:
    def __init__(self,store,project,group):
        self.store = store
        self.project = check_id(project,"projectId")
        self.id = check_id(group,"comparisonId")
        _require(store.resolve_project_dir(project) and group.startswith("cmp-"),code=404)
        members = [r for r in store.load_tasks(project) if r.get("comparisonId")==group]
        _require(members,code=404)
        self.tasks = sorted(members,key=lambda r:r["materials"]["main"])
        _require(2<=len(members)<=10 and len({t["sourceSha256"] for t in members})==len(members))
        manifest = [{"path":r["materials"]["main"],**{k:r[k] for k in ("taskId","documentVersion","sourceSha256")}}
                    for r in self.tasks]
        for t in members:
            _require(t["projectId"]==project and t.get("comparisonMembers")==manifest
                     and t.get("batchRequest") and t["batchRequest"]==members[0]["batchRequest"]
                     and t.get("archivePin")==members[0].get("archivePin"),
                     "互查成员或原始版本已变化，请重新核对范围。")
        self.key = _digest([project,group,manifest,members[0]["batchRequest"]])
        self.root = _safe(store.results_dir(project)/group)
        self.active_key = (str(self.root), self.key)
        self.result = self.root/"result.json"
        self.receipt = self.root/"archive.json"
        self.progress = self.root/"state.json"

    @property
    def ready(self):
        return all(t["status"] in _READY for t in self.tasks)

    def members(self):
        return [dict(path=t["materials"]["main"], reportPath=actual_report(t),
                     revision=t.get("archive",{}).get("revision"),
                     **{k:t[k] for k in ("taskId","documentVersion","sourceSha256","status")}) for t in self.tasks]

    def saved(self,rid=None):
        obj = _sealed(self.result,self.key)
        if obj is None:
            _require(not self.result.exists(), "互查结果校验失败，请保留原轮并重新提交。")
            _require(rid is None, "互查清单尚未生成。")
            return None
        _require(obj.get("projectId")==self.project and obj.get("comparisonId")==self.id
                 and (rid is None or obj["resultId"]==rid),code=404)
        return obj

    def base(self):
        return dict(projectId=self.project,comparisonId=self.id,resultId="",members=self.members(),
                    total=len(self.tasks),done=0,limitations=[],findings=[],agreements=[],pending=[],
                    archive={"status":"unbound"},pairCount=len(self.tasks)*(len(self.tasks)-1)//2)

    def view(self):
        obj = self.saved()
        if obj:
            from .context_view import comparison_contexts
            rows = [item for k in _LISTS for item in obj[k]]
            obj["contexts"] = comparison_contexts(self.store, self.tasks, rows)
            if self.tasks[0].get("archive"):
                receipt = _sealed(self.receipt,self.key)
                if not receipt:
                    with _LOCK:
                        active = self.active_key in _ACTIVE
                    receipt = ({"status":"pending","message":"正在保存两份互查清单。"} if active else
                               {"status":"failed","message":"应用已保留互查清单，请重试归档。"})
                obj["archive"] = receipt
            return obj
        view = self.base()
        if any(t.get("comparisonMode") != "ai" or t.get("reviewMode") != "ai-only" for t in self.tasks):
            return dict(view, status="unverified", message="这是旧版仅本机互查。请重新选择主报告并确认 AI 互查范围。")
        view.update(reviewMode="ai-only", modelIdentity=self.tasks[0].get("modelIdentity",{}),
                    thinkingMode=self.tasks[0].get("thinkingMode"))
        if not self.ready:
            missing = [actual_report(t) for t in self.tasks if t["status"] not in _READY]
            view.update(status="waiting",done=len(self.tasks)-len(missing),
                        message="等待逐稿审查。已中断的主稿可从历史继续。",limitations=["待审查 · "+p for p in missing])
            return view
        last = _read(self.progress)
        if last.get("key")==self.key:
            view.update({k:last[k] for k in ("done","message","segments","reused","limitations") if k in last})
        with _LOCK:
            active = self.active_key in _ACTIVE
        if active:
            view["status"] = "running"
            view.setdefault("message","正在汇总主报告中的可比数据。")
        else:
            view.update(status="interrupted",message=last.get("failure") or "等待继续互查，已完成段会自动复用。")
        return view

    def save_progress(self,done,message,segments=0,reused=0,limitations=(),failure=""):
        atomic_write_json(_safe(self.progress), dict(key=self.key,done=done,message=message,segments=segments,
                          reused=reused,limitations=list(limitations),failure=failure))

    def run(self,stop,model_id=None):
        from .ai.cross_reports import compare
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        obj=compare(self,stop,model_id)
        if obj is None:
            return
        obj.update(savedAt=utc_now_iso(), resultId="cross-"+self.key[:32])
        if stop.is_set():
            return
        # No late receipt can mutate another round or an already published result.
        fresh = _Group(self.store,self.project,self.id)
        _require(fresh.key==self.key and fresh.members()==self.members())
        with _LOCK:
            if stop.is_set() or self.saved():
                return
            _save(self.result,self.key,obj,exclusive=True)
        self.archive(obj["resultId"])

    def export_data(self,rid,tier="strict"):
        from .models import TIER_ORDER
        _require(isinstance(tier,str) and tier in TIER_ORDER,"请选择有效的审查档位。",400)
        obj = self.saved(check_id(rid,"resultId"))
        names = [m["reportPath"] for m in obj["members"]]
        rows = [_export_row(f) for f in obj["findings"]
                if TIER_ORDER.index(f["minTier"])<=TIER_ORDER.index(tier)]
        errors = sum(f["severity"]=="Error" for f in rows)
        origin = "旧版本机互查"
        if obj.get("reviewMode") == "ai-only":
            identity = obj.get("modelIdentity") or {}
            origin = (f"AI 互查 · {identity.get('model','')} · 发起 {obj.get('modelCalls',0)} 次 · "
                      f"确认 {obj.get('confirmedSegments',0)}/{obj.get('plannedSegments',0)} 组")
        scope = f"{origin} · {len(names)} 份主报告 · " + "、".join(names)
        scope += f"。一致 {len(obj['agreements'])} 项，待确认 {len(obj['pending'])} 项。"
        notes = list(obj["limitations"])
        if obj["status"]!="completed":
            notes.insert(0,obj["message"])
        # Pending scope decisions are disclosed in metadata, not counted as errors.
        notes.extend(dict.fromkeys(i["reason"] for i in obj["pending"]))
        notes_text = "\n".join(notes)
        if len(notes_text)>14000:
            notes_text = notes_text[:13900]+"…其余待核范围请在应用内查看。"
        header = {"originalName":"主报告互查","documentVersion":self.id,"tier":tier,
                  "checkedScope":scope,"restrictedNote":notes_text,
                  "errorCount":errors,"warningCount":len(rows)-errors}
        from .context_view import comparison_contexts
        return {"header":header,"findings":rows,"findingsCount":len(rows),
                "contexts":comparison_contexts(self.store, self.tasks, rows),
                "errorCount":errors,"warningCount":len(rows)-errors}

    @staticmethod
    def _export(data,fmt,output):
        from . import exporter
        _require(fmt in ("docx","xlsx"),"请选择 Excel 或 Word。",400)
        doc = (exporter._build_xlsx if fmt=="xlsx" else exporter._build_docx)(data)
        try:
            doc.save(output)
        finally:
            if hasattr(doc,"close"):
                doc.close()

    def download(self,rid,fmt,tier="strict"):
        from io import BytesIO
        data = self.export_data(rid,tier)
        buffer = BytesIO()
        self._export(data,fmt,buffer)
        return buffer.getvalue(),data["findingsCount"]

    def archive(self,rid):
        if not self.tasks[0].get("archive"):
            _require(self.saved(check_id(rid,"resultId")))
            return
        with _ARCHIVES:
            obj = self.saved(check_id(rid,"resultId"))
            try:
                receipt = self._publish(obj)
            except Exception:
                receipt = {"status":"failed","paths":[],
                           "message":"清单已保存在应用中。请检查原工作目录与写入权限后重试归档。"}
            _save(self.receipt,self.key,receipt)

    def _publish(self,obj):
        import tempfile
        from zipfile import ZipFile
        from . import workspace, workspace_archive
        from .project_outputs import _correct_target
        data = self.export_data(obj["resultId"])
        bound = _correct_target(self.store,self.tasks[0])
        _require(bound)
        when = obj["savedAt"][:19].replace("T"," ").replace(":","")
        folder = f"{when} 主报告互查 [{self.id[-8:]}]"
        fields = {"members":obj["members"],"comparisonId":self.id,"tier":"strict","status":obj["status"],
                  "errors":data["errorCount"],"warnings":data["warningCount"],"savedAt":obj["savedAt"]}
        with tempfile.TemporaryDirectory(prefix="papercheck-comparison-") as tmp:
            files = {}
            for fmt in ("xlsx","docx"):
                path = Path(tmp)/("主报告互查清单."+fmt)
                self._export(data,fmt,path)
                with ZipFile(path) as z:
                    _require(z.testzip() is None)
                files[path.name] = path
            with workspace.BINDINGS:
                _require(all(_correct_target(self.store,t)==bound for t in self.tasks))
                paths = workspace_archive.write_result_pair(*bound,self.project,folder=folder,files=files,
                        task_id=self.id,result_id=obj["resultId"],metadata=fields)
        return {"status":"saved","folder":str(Path(next(iter(paths.values()))).parent),
                "paths":list(paths.values()),"message":"互查 Excel 和 Word 已单独保存到工作目录。"}

    def evidence(self,rid,fid,index):
        obj = self.saved(check_id(rid,"resultId"))
        _require(isinstance(index,str) and len(index)<=7 and index.isascii() and index.isdecimal(),
                 "请选择清单中的证据位置。",400)
        item = next((item for k in _LISTS for item in obj[k] if item["id"]==fid),None)
        _require(item,code=404)
        proofs = [item["source"], *item["related"]]
        _require(int(index)<len(proofs),code=404)
        source = proofs[int(index)]
        task = next((t for t in self.tasks if t["taskId"]==source["taskId"]
                     and t["documentVersion"]==source["documentVersion"]
                     and t["sourceSha256"]==source["sourceSha256"]),None)
        _require(task,code=404)
        return evidence_for(self.store,task,source)


class Comparisons:
    def __init__(self,store):
        self.store = store

    def group(self,project,group):
        return _Group(self.store,project,group)

    def busy(self):
        with _LOCK:
            return any(Path(key[0]).is_relative_to(self.store.root) for key in _ACTIVE)

    def after_review(self,project,task):
        try:
            group = self.group(project,task["comparisonId"])
            if group.ready:
                from .adapters import model_binding
                # A later member may have been resumed with a new session for the
                # original binding, while earlier immutable results keep an expired id.
                selected = next((t["modelConfigId"] for t in group.tasks
                                 if t.get("modelBinding") and model_binding(t.get("modelConfigId"))==t["modelBinding"]),None)
                if selected:
                    self.start(group,selected)
        except (ApiError,OSError,ValueError,KeyError,RuntimeError):
            # Single-report results are already saved. The group view offers
            # independent recovery even if the worker could not be launched.
            return

    def start(self,group,model_id=None):
        _require(group.ready,"请先完成或恢复组内逐稿审查。")
        with _LOCK:
            # A delayed resume may have been queued before its project or one
            # member moved to trash. Acquire a new claim under the removal gate.
            live = self.group(group.project,group.id)
            _require(live.key==group.key and live.ready and live.members()==group.members(),
                     "互查成员或版本已变化，请刷新后重新选择。")
            group = live
            if group.active_key in _ACTIVE or group.saved():
                return
            from .review_scope import require_permission, require_comparison
            for task in group.tasks:
                require_comparison(task)
                _require(task.get("comparisonMode") == "ai" and task.get("reviewMode") == "ai-only",
                         "旧版互查仅支持回看，请重新勾选并授权 AI 互查。")
                require_permission({**task,"modelConfigId":model_id or task["modelConfigId"]})
            stop = threading.Event()
            _ACTIVE[group.active_key] = stop
            def work():
                try:
                    group.run(stop,model_id) if model_id is not None else group.run(stop)
                except Exception:
                    try:
                        last = _read(group.progress)
                        group.save_progress(last.get("done",0),"本轮停止在最近一个已保存段。",
                            last.get("segments",0),last.get("reused",0), last.get("limitations",[]),
                            "互查已中断，请确认本机空间及项目文件后继续。")
                    except (OSError,ApiError,ValueError,TypeError):
                        pass
                finally:
                    with _LOCK:
                        if _ACTIVE.get(group.active_key) is stop:
                            _ACTIVE.pop(group.active_key)
            try:
                threading.Thread(target=work,daemon=True,name="papercheck-ai-comparison").start()
            except Exception:
                _ACTIVE.pop(group.active_key,None)
                raise

    def command(self,project,cid,action,rid=None,*,model_id=None):
        group = self.group(project,cid)
        if action=="resume":
            _require(model_id is None or isinstance(model_id, str),"请重新选择本轮使用的模型。",400)
            self.start(group,model_id) if model_id is not None else self.start(group)
        elif action=="pause":
            with _LOCK:
                if stop:=_ACTIVE.get(group.active_key):
                    stop.set()
        elif action=="archive":
            group.archive(rid)
        else:
            _require(False,code=404)
        return group.view()
