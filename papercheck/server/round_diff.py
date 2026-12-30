"""Compare saved record fields and locations without re-judging the report."""
from __future__ import annotations

from collections import Counter, defaultdict
from functools import cached_property
import re
import unicodedata

from .comparisons import _Group, _require
from .local_files import check_id
from .material_batches import _digest, reference_sources
from .models import ApiError
from .position import format_location
from .results import load_result, saved_list_ready
from .round_evidence import (actual_report, evidence_for, material_matches, stored_indexes,
                             physical_paths)

_STATES = ("新增","两轮均有","仅前轮列出","记录变化","本次未核实")
_FILE_ERRORS = (ApiError,OSError,KeyError,TypeError,ValueError,RuntimeError,AttributeError,IndexError)


def _norm(text):
    return re.sub(r"\s+","",unicodedata.normalize("NFKC",str(text))).casefold()


def _refs(row):
    return [row["source"],*row.get("related",[])]


def _id(row):
    # Pair rows by their explicit coordinates, not by inferred topic, numbers or diagnosis.
    def place(src):
        return [src["logicalPath"], src.get("materialPosition"), src.get("sectionNo"),
                src.get("paragraphNo"), src.get("pageNo"), src.get("indexLineNo"),
                src.get("tableNo"), src.get("row"), src.get("col"),
                src.get("figureNo"), src.get("footnoteNo")]
    return _digest([row["category"],[place(r) for r in _refs(row)]])


def _fingerprint(row):
    return _digest([row["severity"], row.get("reason"), [r.get("excerpt") for r in _refs(row)]])


def _logical(task):
    return task.get("materials",{}).get("main") or task["originalName"]


def _source(task,raw):
    _require(isinstance(raw,dict) and all(raw.get(k,task.get(k))==task.get(k)
             for k in ("projectId","taskId","documentVersion","resultId","sourceSha256")),
             "清单引文与本轮记录不符，请核对项目和稿件版本。")
    source = dict(raw)
    source.update(taskId=task["taskId"],documentVersion=task["documentVersion"])
    if material := source.get("materialPath"):
        # Older records sometimes labelled an attachment-first citation with
        # the main report name. The verified material path owns this slot.
        source.pop("reportPath",None)
        names = {v:k for k,v in physical_paths(task).items()}
        source["logicalPath"] = names.get(material,material)
    else:
        source.setdefault("reportPath",actual_report(task))
        source["logicalPath"] = _logical(task)
    source["positionText"] = format_location(source)
    return source


def _item(task,row):
    value = {k:row[k] for k in ("id","ruleId","severity","category","reason","gapObject","materialGap",
                                "comparisonKey","valueScope") if k in row}
    value.setdefault("ruleId","legacy")
    value.setdefault("category","待核对")
    value.setdefault("severity","Warning")
    value["source"] = _source(task,row["source"])
    value["related"] = [_source(task,r) for r in row.get("related",[])]
    return value


class _Round:
    def __init__(self,store,project,kind,identity,tasks,*,later):
        self.store,self.project,self.kind = store,project,kind
        self.issues = []
        self.limits = []
        self.record = {}
        self.identity = identity
        self.by_id = {}
        self._checked = {}
        if kind=="report":
            _require(identity in tasks,code=404)
            self._report(tasks[identity],later)
        else:
            self._comparison(identity)
        self.buckets = defaultdict(list)
        for issue in self.issues:
            self.buckets[_id(issue)].append(issue)

    def _report(self,task,later):
        _require(task["projectId"]==self.project,code=404)
        _require(task["status"] in ("completed","partial") or (later and task["status"]=="failed"),
                 "请选择已有清单的前轮，等待本次审查结束后再查看变化。")
        self.task = task
        self.by_id = {task["taskId"]:task}
        self.logical = [_logical(task)]
        self.meta = dict(id=self.identity,originalName=actual_report(task),
                         resultId=task.get("resultId",""),createdAt=task["createdAt"],
                         documentVersion=task["documentVersion"],status=task["status"])
        if task["status"]=="failed":
            self.limits.append("本轮解析或审查失败，保留原轮问题等待核实。")
            return
        self.record = load_result(self.store,self.project,task["resultId"])
        _require(saved_list_ready(self.record,task),"清单与任务版本不一致，请重新选择。")
        if task.get("reviewMode")=="ai-only":
            _require(task.get("materials")==self.record.get("materials"),"本轮已选材料与清单不一致，请核对原记录。")
        self.issues = [_item(task,row) for row in self.record["findings"]]
        if task["status"]!="completed":
            self.limits.append("本轮部分完成，缺失的旧意见留待核实。")
            model = self.record.get("coverage",{}).get("modelReview",{})
            if model.get("status")=="partial" and "上限" in model.get("reason",""):
                self.limits.append("已达模型审查批次上限，部分原文未核实。")

        for r in self.record.get("coverage",{}).get("materials",{}).get("limited",[]):
            self.limits.append(f"{r['path']} · {r['reason']}")

    def _comparison(self,identity):
        group = _Group(self.store,self.project,identity)
        record = group.saved()
        _require(record,"请先完成这两轮的主报告互查。")
        self.record = record
        self.by_id = {t["taskId"]:t for t in group.tasks}
        self.logical = sorted(_logical(t) for t in group.tasks)
        self.meta = dict(id=identity,originalName="主报告互查 · "+"、".join(self.logical),
                         resultId=record["resultId"],createdAt=record["savedAt"],
                         documentVersion=identity,status=record["status"])
        self.limits.extend(record["limitations"])
        for key in ("findings",):
            for raw in record[key]:
                row = dict(raw)
                proof = []
                for source in _refs(raw):
                    t = self.by_id.get(source["taskId"])
                    _require(t and t["documentVersion"]==source["documentVersion"] and
                             source["sourceSha256"]==t["sourceSha256"],code=404)
                    proof.append(_source(t,source))
                row.update(source=proof[0],related=proof[1:])
                self.issues.append(row)

    def _indexes(self,task):
        tid = task["taskId"]
        if tid not in self._checked:
            self._checked[tid] = None
            try:
                self._checked[tid] = stored_indexes(self.store,task)
            except _FILE_ERRORS:
                pass
        return self._checked[tid]

    @cached_property
    def attachments(self):
        try:
            return {path for file,path in reference_sources(self.store,self.task)}
        except _FILE_ERRORS:
            return set()

    def valid(self,row):
        for src in _refs(row):
            task = self.by_id[src["taskId"]]
            saved = self._indexes(task)
            if not saved:
                return False
            loc = saved[1].index.get_unit(src.get("locationId",""))
            if not loc or loc.documentVersion!=task["documentVersion"] or src["documentVersion"]!=task["documentVersion"]:
                return False
            if "anchorText" in src and src["anchorText"]!=loc.excerpt:
                return False
            if loc.kind=="material" or src.get("materialPath") or src.get("locator")=="material":
                if self.kind!="report" or not material_matches(task,src,loc,self.attachments):
                    return False
            elif src.get("excerpt") and loc.excerpt and loc.kind!="table_cell":
                a,b = _norm(src["excerpt"]),_norm(loc.excerpt)
                if a not in b and b not in a:
                    return False
        return True



def _join(before,after):
    items = []
    def add(state,reason,old=None,new=None):
        items.append({"id":f"D{len(items)+1:02}","state":state,"reason":reason,"before":old,"after":new})

    def addition(new):
        if before.meta["status"]!="completed":
            return add("本次未核实","前轮覆盖不完整，无法确认本轮是否首次出现。",None,new)
        if before.kind=="report":
            old_files = {f["path"] for f in before.task.get("materials",{}).get("files",[])}
            required = {r["logicalPath"] for r in _refs(new) if r.get("materialPath")}
            if required-old_files:
                return add("本次未核实","前轮缺少关联材料，无法确认本轮是否首次出现。",None,new)
            if required and (not required.issubset(before.attachments)
                             or before.record["coverage"].get("materials",{}).get("limited")):
                return add("本次未核实","前轮相关材料读取受限或快照校验失败。",None,new)
        if not after.valid(new):
            return add("本次未核实","本轮原文位置暂时无法核实。",None,new)
        return add("新增","前轮清单未列出此位置的同类意见。",None,new)

    for key,prior in before.buckets.items():
        available = list(after.buckets.get(key,[]))
        by_fingerprint = defaultdict(list)
        for row in available:
            by_fingerprint[_fingerprint(row)].append(row)
        paired = set()
        unmatched = []
        for old in prior:
            identical = by_fingerprint.get(_fingerprint(old))
            if not identical:
                unmatched.append(old)
                continue
            new = identical.pop(0)
            paired.add(id(new))
            if before.valid(old) and after.valid(new):
                add("两轮均有","两轮都列出了相同位置、依据与内容的意见。",old,new)
            else:
                add("本次未核实","两轮均有记录，部分原文位置或材料快照校验未通过。",old,new)
        available = [r for r in available if id(r) not in paired]
        if len(unmatched)==len(available)==1:
            old,new = unmatched[0],available[0]
            if before.valid(old) and after.valid(new):
                add("记录变化","同一位置的引文、说明或级别有所变化，请对照两轮原始记录。",old,new)
            else:
                add("本次未核实","两轮存在同一问题的线索，原文位置或快照校验未通过。",old,new)
            continue
        for old in unmatched:
            if len(prior)!=1 or available:
                add("本次未核实","同口径有多条候选，无法唯一对应，请核实。",old)
                continue
            if not before.valid(old):
                add("本次未核实","旧轮证据暂时无法核实，保留原清单摘录。",old)
                continue
            if after.meta["status"]!="completed":
                add("本次未核实","本轮覆盖尚有缺项，保留旧意见供核实。",old)
            else:
                add("仅前轮列出","本轮清单未列出此处意见。是否已修正，请回看原文或请 AI 再查证。",old)
        for new in available:
            if unmatched:
                add("本次未核实","同口径有多个旧问题，无法唯一对应。",None,new)
            else:
                addition(new)
    for key,rows in after.buckets.items():
        if key not in before.buckets:
            for row in rows:
                addition(row)
    return items


def round_diff(store,body,*,evidence=False):
    project = check_id(body.get("projectId"),"projectId")
    _require(store.resolve_project_dir(project),code=404)
    kind = body.get("kind")
    _require(kind in ("comparison","report"),"请选择单稿或互查轮次。",400)
    older,newer = (check_id(body.get(n),n) for n in ("beforeId","afterId"))
    _require(older!=newer,"请选择不同的两轮。",400)
    tasks = {t["taskId"]:t for t in store.load_tasks(project) if t.get("projectId")==project}
    left = _Round(store,project,kind,older,tasks,later=False)
    right = _Round(store,project,kind,newer,tasks,later=True)
    _require(left.logical==right.logical,"请选同一逻辑主稿或成员相同的两轮互查。")
    order = {tid:i for i,tid in enumerate(tasks)}
    _require(max(order[i] for i in left.by_id) < min(order[i] for i in right.by_id),
             "请将较早提交的轮次放在前面。",400)
    items = _join(left,right)
    if evidence:
        side,index = body.get("side"),body.get("index")
        _require(side in ("before","after") and type(index) is int and index>=0,
                 "请从两轮对照中选择原文位置。",400)
        row = next((r[side] for r in items if r["id"]==body.get("itemId")),None)
        _require(row and index<len(_refs(row)),code=404)
        src = _refs(row)[index]
        task = (left if side=="before" else right).by_id[src["taskId"]]
        return evidence_for(store,task,src)
    counts = Counter(i["state"] for i in items)
    limits = ["前轮 · "+msg for msg in left.limits] + ["本轮 · "+msg for msg in right.limits]
    if kind=="report":
        paths = lambda r:{f["path"] for f in r.task.get("materials",{}).get("files",[])}-set(r.logical)
        missing = paths(left)-paths(right)
        if missing:
            limits.append("本轮未选入原有佐证 · "+"、".join(sorted(missing)))
        if left.task.get("modelIdentity")!=right.task.get("modelIdentity"):
            limits.append("两轮使用的模型不同，请结合检查范围评估意见变化。")
    return dict(projectId=project,kind=kind,beforeId=older,afterId=newer,before=left.meta,after=right.meta,
                items=items,counts={s:counts[s] for s in _STATES},limitations=limits)
