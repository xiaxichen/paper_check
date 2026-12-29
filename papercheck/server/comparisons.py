"""Opt-in, project-local report comparisons over immutable review indexes.

One durable receipt per segment and one immutable result per member set. The
comparison path has no model, native file chooser or external data provider.
"""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import threading

from .local_files import check_id
from .models import ApiError, ErrorCode
from .round_evidence import actual_report, evidence_for, fact_source, main_rows, stored_indexes
from .store import atomic_write_json, read_json, utc_now_iso

_SEGMENT = 500
_FACT_LIMIT = 50_000
_REV = "cmp-2"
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

    def run(self,stop):
        from .ai.comparison_facts import compare_facts, extract_segment
        self.root.mkdir(mode=0o700,parents=True,exist_ok=True)
        facts,limits = [],[]
        done = reused = segments = readable = 0
        for member,task in enumerate(self.tasks,1):
            label = actual_report(task)
            if stop.is_set():
                return
            self.save_progress(done,"正在提取 · "+label,segments,reused,limits)
            if task["status"]=="failed":
                limits.append(label+" · 逐稿审查失败，本次未核实。")
                done += 1
                continue
            if task["status"]=="partial":
                model = task.get("coverage",{}).get("modelReview",{})
                extra = ""
                if model.get("status")=="partial":
                    extra = f"模型已调用 {model.get('calls',0)} 次。"
                    if "上限" in str(model.get("reason","")):
                        extra += "已达到本轮上限，后续原文未完成模型复核。"
                limits.append(label+" · 逐稿审查受限，仅核对可读范围。"+extra)
            try:
                data,query = stored_indexes(self.store,task)
                rows,lookup,spans = main_rows(data,query)
            except (ValueError,TypeError,KeyError,IndexError,OSError,RuntimeError,ApiError):
                limits.append(label+" · 快照或索引校验失败，请重新选稿。")
                done += 1
                continue
            if not rows:
                limits.append(label+" · 未读到可核实的正文或表格。")
                done += 1
                continue
            if len(facts)>=_FACT_LIMIT:
                limits.append(f"{label} · 已达到 {_FACT_LIMIT} 条事实的核对上限，本稿未核实。")
                done += 1
                continue
            context = {}
            good = False
            for offset in range(0,len(rows),_SEGMENT):
                if stop.is_set():
                    return
                chunk = rows[offset:offset+_SEGMENT]
                final = offset+len(chunk)==len(rows)
                key = _digest([_REV,self.key,member,task["documentVersion"],task["resultId"],
                               offset,context,chunk,final])
                path = self.root / f"m{member:02}-s{offset:08}.json"
                receipt = _sealed(path,key)
                if receipt is None:
                    found = extract_segment(chunk,context,final=final)
                    receipt = {"facts":found[:_FACT_LIMIT+1],"context":context}
                    _save(path,key,receipt)
                else:
                    context = receipt["context"]
                    reused += 1
                segments += 1
                remaining = _FACT_LIMIT-len(facts)
                for fact in receipt["facts"][:remaining]:
                    try:
                        source = fact_source(task,fact,lookup,spans,query)
                    except (ValueError,KeyError,TypeError):
                        problem = label+" · 有数据缺少原文定位，已从互查中排除。"
                        if problem not in limits:
                            limits.append(problem)
                        continue
                    facts.append({**fact, "taskId":task["taskId"], "reportPath":label,
                                  "documentVersion":task["documentVersion"], "source":source})
                good = True
                self.save_progress(done,f"{label} · 已读 {offset+len(chunk)} / {len(rows)} 个单元",
                                   segments,reused,limits)
                if len(receipt["facts"])>remaining or (len(facts)==_FACT_LIMIT and not final):
                    limits.append(f"{label} · 达到 {_FACT_LIMIT} 条事实上限，第 {offset+1} 单元起部分数据待核。")
                    break
            readable += int(good)
            done += 1
            del rows,lookup,data,query
        if stop.is_set():
            return
        self.save_progress(done,"正在按研究与统计口径汇总。",segments,reused,limits)
        output = compare_facts(facts) if readable>=2 else {}
        verified_members = {f["taskId"] for f in facts}
        for t in self.tasks:
            if t["taskId"] not in verified_members and not any(note.startswith(actual_report(t)+" ·") for note in limits):
                limits.append(actual_report(t)+" · 未抽取到可用于互查的明确数据，请核对范围。")
        obj = self.base()
        for category, prefix in zip(_LISTS, ("F","A","P")):
            for i,item in enumerate(output.get(category,[]),1):
                # Show every member before its repeated occurrences. Keep every
                # occurrence available for exact source navigation.
                proof, extra, distinct = [], [], set()
                for fact in item.get("evidence",[]):
                    if anchor := fact.get("source"):
                        target = proof if anchor["taskId"] not in distinct else extra
                        target.append(anchor)
                        distinct.add(anchor["taskId"])
                proof.extend(extra)
                if not proof:
                    if item.get("reason"):
                        limits.append(item["reason"])
                    continue
                obj[category].append({"id":f"{prefix}{i:02d}","ruleId":"CROSS-REPORT",
                    "comparisonKey":item["key"],"reason":item["reason"],"severity":item["severity"],
                    "category":"前后矛盾" if category=="findings" else "一致" if category=="agreements" else "待确认",
                    "source":proof[0],"related":proof[1:],"checkedScope":[],"references":[],
                    "minTier":"relaxed" if item["severity"]=="Error" else "standard"})
        if len(verified_members)<2 or readable<2:
            status,message = "unverified","可核实的主报告不足两份，本次未核实。"
            obj["findings"] = []
        elif limits:
            status,message = "partial","已在可读范围完成互查，另有受限材料。"
        else:
            status,message = "completed","已完成本机互查。"
        obj.update(status=status,message=message,done=done,segments=segments,reused=reused,
                   limitations=list(dict.fromkeys(limits)),savedAt=utc_now_iso(),factCount=len(facts),
                   resultId="cross-"+self.key[:32],modelCalls=0)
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
        scope = f"仅本机互查 · {len(names)} 份主报告 · " + "、".join(names)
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
        return {"header":header,"findings":rows,"findingsCount":len(rows),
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
                self.start(group)
        except (ApiError,OSError,ValueError,KeyError,RuntimeError):
            # Single-report results are already saved. The group view offers
            # independent recovery even if the worker could not be launched.
            return

    def start(self,group):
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
            stop = threading.Event()
            _ACTIVE[group.active_key] = stop
            def work():
                try:
                    group.run(stop)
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
                threading.Thread(target=work,daemon=True,name="papercheck-local-comparison").start()
            except Exception:
                _ACTIVE.pop(group.active_key,None)
                raise

    def command(self,project,cid,action,rid=None):
        group = self.group(project,cid)
        if action=="resume":
            self.start(group)
        elif action=="pause":
            with _LOCK:
                if stop:=_ACTIVE.get(group.active_key):
                    stop.set()
        elif action=="archive":
            group.archive(rid)
        else:
            _require(False,code=404)
        return group.view()
