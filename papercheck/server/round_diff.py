"""Compare completed, unfiltered results without changing past reviews.

Identity, content and location are separate. An absent opinion can only become
resolved with an affirmative check of the same object in the new round.
"""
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
from .round_evidence import (actual_report, evidence_for, stored_indexes,
                             physical_paths, _document)
from .store import read_json

_STATES = ("新增","仍存在","已解决","证据变化","本次未核实")
_CLINICAL = {"AI12-GAP-GAP-BLQ-HANDLING","AI12-GAP-GAP-PARAM-SOURCE","AI11-B05-SENSITIVITY-MISSING"}
_FILE_ERRORS = (ApiError,OSError,KeyError,TypeError,ValueError,RuntimeError,AttributeError,IndexError)


def _norm(text):
    return re.sub(r"\s+","",unicodedata.normalize("NFKC",str(text))).casefold()


def _refs(row):
    return [row["source"],*row.get("related",[])]


def _id(row):
    rule = row["ruleId"]
    if row.get("valueScope"):
        return _digest(row["valueScope"])
    if row.get("comparisonKey"):
        return _digest([rule,row["comparisonKey"]])
    if row.get("gapObject"):
        obj = {k:v for k,v in row["gapObject"].items() if k!="missing"}
        if rule=="MATERIAL-POLICY":
            rule = "AI12-GAP-GAP-PARAM-SOURCE" if obj.get("parameter") else "AI12-GAP-GAP-BLQ-HANDLING"
        return _digest([rule,obj])
    # Legacy and open-ended comments receive no speculative resolution.
    # Match a recurring assertion even when section or line numbers moved.
    def topic(src):
        sentence = re.sub(r"(?<![a-zA-Z\d-])[-+]?\d+(?:[.,]\d+)*", "#",_norm(src.get("excerpt","")))
        return src["logicalPath"],sentence
    return _digest([rule,row["category"],sorted(topic(r) for r in _refs(row))])


def _fingerprint(row):
    return _digest([row.get("materialGap"), sorted(
        (s["logicalPath"],s.get("materialPosition") or (
           f"表{s.get('tableNo')}行{s.get('row')}列{s.get('col')}" if s.get("row") is not None else ""),
         _norm(s.get("checkedValue") or s.get("excerpt","")))
        for s in _refs(row))])


def _logical(task):
    return task.get("materials",{}).get("main") or task["originalName"]


def _source(task,raw):
    source = dict(raw)
    source.update(taskId=task["taskId"],documentVersion=task["documentVersion"])
    if material := source.get("materialPath"):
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
        self.positive = defaultdict(list)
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
        self.issues = [_item(task,row) for row in self.record["findings"]]
        if task["status"]!="completed":
            self.limits.append("本轮部分完成，缺失的旧意见留待核实。")
            model = self.record.get("coverage",{}).get("modelReview",{})
            if model.get("status")=="partial" and "上限" in model.get("reason",""):
                self.limits.append("已达模型审查批次上限，部分原文未核实。")
        if later:
            self._matches()

    def _matches(self):
        t = self.task
        mat = t.get("materials",{})
        if len(mat.get("files",[]))<2:
            return
        cov = self.record["coverage"].get("materials",{})
        self.limits.extend(f"{r['path']} · {r['reason']}" for r in cov.get("limited",[]))
        if cov.get("trackingLimited"):
            self.limits.append("相符证据较多，超过留存范围的旧问题待核实。")
        check = cov.get("valueCheck")
        if not check:
            self.limits.append("缺少同范围数值核对记录，保留未复核的旧意见。")
            return
        try:
            if (check!=t["coverage"]["materials"].get("valueCheck") or check["version"]!=1
                    or mat["fingerprint"]!=self.record["materials"]["fingerprint"]):
                raise ValueError
            file = self.store.cache_dir(self.project)/t["documentVersion"]/"material-checks.json"
            if not file.is_file() or file.resolve()!=file:
                raise ValueError
            info = read_json(file)
            if (check["digest"]!=_digest(info) or info["version"]!=check["version"]
                    or len(info["agreements"])!=check["count"] or info["materialFingerprint"]!=mat["fingerprint"]
                    or any(info[k]!=t[k] for k in ("projectId","taskId","documentVersion","sourceSha256"))):
                raise ValueError
            for match in info["agreements"]:
                row = _item(t,{**match,"valueScope":match["scope"],"ruleId":"MATERIAL-VALUE",
                               "severity":"一致","category":"数值核实"})
                self.positive[_id(row)].append(row)
        except _FILE_ERRORS:
            self.positive.clear()
            self.limits.append("新轮数值核对记录缺失或校验失败，本次未核实。")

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
        for key in ("findings","agreements"):
            for raw in record[key]:
                row = dict(raw)
                proof = []
                for source in _refs(raw):
                    t = self.by_id.get(source["taskId"])
                    _require(t and t["documentVersion"]==source["documentVersion"] and
                             source["sourceSha256"]==t["sourceSha256"],code=404)
                    proof.append(_source(t,source))
                row.update(source=proof[0],related=proof[1:])
                if key=="findings":
                    self.issues.append(row)
                else:
                    row["severity"] = "一致"
                    self.positive[_id(row)].append(row)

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
            if not loc or src["documentVersion"]!=task["documentVersion"]:
                return False
            if "anchorText" in src and src["anchorText"]!=loc.excerpt:
                return False
            if src.get("materialPath"):
                if (src["logicalPath"] not in self.attachments or loc.excerpt!=src.get("excerpt")
                        or loc.materialPath!=src["materialPath"] or loc.materialPosition!=src.get("materialPosition")):
                    return False
            elif src.get("excerpt") and loc.excerpt and loc.kind!="table_cell":
                a,b = _norm(src["excerpt"]),_norm(loc.excerpt)
                if a not in b and b not in a:
                    return False
        return True

    @cached_property
    def document(self):
        saved = self._indexes(self.task)
        if saved:
            return _document(*saved)[0]

    def clinical(self,old):
        if old["ruleId"] not in _CLINICAL or not old.get("gapObject"):
            return None
        rule = old["ruleId"].split("-")[0]
        if not any(e.get("unitId")==rule and e.get("status")=="completed" and
                   e.get("documentVersion")==self.task["documentVersion"] for e in self.task.get("executions",[])):
            return None
        from .ai.round_clinical import positive_evidence
        if not self.document:
            return None
        ids = positive_evidence(old,self.document)
        if not ids:
            return None
        refs = []
        for uid in dict.fromkeys(ids):
            loc = self._indexes(self.task)[1].locate(uid)
            if not loc.found:
                return None
            text = next((u.text for u in self.document.units if u.unit_id==uid),loc.excerpt)
            refs.append(dict(loc.detail,locationId=uid,excerpt=text,anchorText=loc.excerpt,locator=loc.kind))
        return _item(self.task,dict(ruleId=old["ruleId"],severity="已说明",category="专业核实",
                            reason="主稿保留原对象，本次已定位对应说明。",source=refs[0],related=refs[1:]))

    def resolution(self,old,key):
        if self.meta["status"]=="failed":
            return None,"新轮解析或审查失败，原问题保留。"
        if self.kind=="report":
            names = {f["path"] for f in self.task.get("materials",{}).get("files",[])}
            if any(src.get("materialPath") and src["logicalPath"] not in names for src in _refs(old)):
                return None,"本轮未选入原关联材料，无法核实原问题。"
        if self.meta["status"]!="completed":
            return None,"本轮存在读取或检查受限，缺少同范围完整复核。"
        if old.get("materialGap")=="conflict":
            return None,"前轮佐证有互斥说明，本轮尚缺各方处理方式一致的证据。"
        matches = self.positive.get(key,[])
        new = matches[0] if len(matches)==1 else None
        if not matches and self.kind=="report":
            new = self.clinical(old)
        if not new:
            return None,"本轮缺少唯一、同口径的相符证据。请核对检查范围与原文。"
        if self.kind=="comparison" and not {s["logicalPath"] for s in _refs(old)}.issubset(
                {s["logicalPath"] for s in _refs(new)}):
            return None,"原冲突成员尚未全部提供同口径数据。"
        if not self.valid(new):
            return None,"本轮相符证据的位置或快照校验失败。"
        return new,new["reason"]


def _legacy_material_keys(before,after):
    """A legacy issue has its original reason and paths but no scope object.

    Fall back only for one-to-one recurrence. No historical record is modified,
    and this fallback does not synthesize a positive result.
    """
    def keyed(rows):
        records = defaultdict(list)
        for row in rows:
            if row["ruleId"]=="MATERIAL-VALUE":
                metric = row["reason"].split("在报告中为",1)[0]
                if "在报告中为" not in row["reason"]:
                    metric = re.sub(r"为\s*[+-]?\d+(?:[,.]\d+)*","为#",metric)
                signature = (_norm(metric),tuple(s["logicalPath"] for s in _refs(row)))
                records[signature].append(row)
        return records
    if all(row.get("valueScope") for row in before.issues+after.issues if row["ruleId"]=="MATERIAL-VALUE"):
        return
    prior,later = keyed(before.issues),keyed(after.issues)
    for signature in prior.keys() & later.keys():
        if len(prior[signature])!=1 or len(later[signature])!=1:
            continue
        a,b = prior[signature][0],later[signature][0]
        if a.get("valueScope") and b.get("valueScope"):
            continue
        # A pre-tracking result has no per-cell value tokens. Compare the
        # same literal evidence representation on both sides in memory.
        if not all(s.get("checkedValue") for s in _refs(a)+_refs(b)):
            for s in _refs(a)+_refs(b):
                s.pop("checkedValue",None)
        ka,kb = _id(a),_id(b)
        if ka!=kb and len(before.buckets[ka])==len(after.buckets[kb])==1 and ka not in after.buckets:
            after.buckets[ka] = after.buckets.pop(kb)


def _change_note(old,new):
    if new.get("materialGap")=="conflict":
        return "同一对象的材料仍有冲突，请核对主稿与佐证的最新说明。"
    if new["ruleId"]=="MATERIAL-VALUE":
        changes = []
        for a,b in zip(_refs(old),_refs(new)):
            left,right = a.get("checkedValue"),b.get("checkedValue")
            if not left or not right:
                continue
            location = a.get("materialPosition","主稿")
            destination = b.get("materialPosition","主稿")
            if (left,location)==(right,destination):
                continue
            label = location if location==destination else f"{location} → {destination}"
            changes.append(f"{label} 从 {left} 变为 {right}" if left!=right else f"位置从 {location} 移至 {destination}，仍为 {right}")
        if changes:
            return "。".join(changes)+"。原冲突仍在，请核对。"
    if new["ruleId"] in ("MATERIAL-VALUE","CROSS-REPORT"):
        return "原冲突仍在，数值或原始位置已变化。"
    return "同一问题仍有意见，本轮原文或披露情况有变化。"


def _policy_continuity(before,after):
    # A positive claim added to the main report can change the *rule* that
    # describes the very same unresolved conflict. Compare on common labels,
    # allowing only a uniquely supplied version and no explicit disagreement.
    def signature(row):
        obj = row["gapObject"]
        return tuple(sorted((k,v) for k,v in obj.items() if k not in ("missing","version")))
    def selected(r):
        out = defaultdict(list)
        for row in r.issues:
            if row.get("materialGap")=="conflict" and row.get("gapObject"):
                out[signature(row)].append(row)
        return out
    left,right = selected(before),selected(after)
    for obj in left.keys() & right.keys():
        if not obj or len(left[obj])!=1 or len(right[obj])!=1:
            continue
        old,new = left[obj][0],right[obj][0]
        va,vb = (f["gapObject"].get("version") for f in (old,new))
        if va and vb and va!=vb:
            continue
        a,b = _id(old),_id(new)
        if (a!=b and len(before.buckets[a])==len(after.buckets[b])==1
                and a not in after.buckets and b not in before.buckets):
            after.buckets[a] = after.buckets.pop(b)


def _join(before,after):
    _policy_continuity(before,after)
    _legacy_material_keys(before,after)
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
        return add("新增","前轮覆盖范围内未列此项，本轮首次检出。",None,new)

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
                add("仍存在","两轮均检出此问题，关键证据相同。",old,new)
            else:
                add("本次未核实","两轮均有记录，部分原文位置或材料快照校验未通过。",old,new)
        available = [r for r in available if id(r) not in paired]
        if len(unmatched)==len(available)==1:
            old,new = unmatched[0],available[0]
            if before.valid(old) and after.valid(new):
                add("证据变化",_change_note(old,new),old,new)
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
            new,message = after.resolution(old,key)
            add("已解决" if new else "本次未核实",message,old,new)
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
