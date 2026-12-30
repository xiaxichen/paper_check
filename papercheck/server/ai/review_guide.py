"""Model-selected checks and verified cross-window evidence for full review.

This module only validates citations, schedules reads and describes what reached
the model. It does not diagnose clinical issues, grade findings or infer a
domain from keywords. The local source map remains the sole address authority.
"""
from __future__ import annotations

from collections import defaultdict
import json

from . import clinical_review, review_tools, semantic
from .review_plan import size


_METHOD = """
先核对报告用途、定义、分析集、时点、单位和版本。对数值差异，检查分母、舍入、缺失、例次与去重；怀疑计算有误时调取对应记录再复算。对结论查支持证据和可能推翻它的原文，留意方向、条件和外推范围。对缺项查附录和佐证中的同义说明，材料未读或依据不足请标 uncertain，避免把未读取写成确实遗漏。
position 为本机预标位置，cellAddresses 是表格各实际列的格址。不要推算坐标。同一段或同一格内重复的引文，可延长逐字引文或给 occurrence（从 1 起），也可用 offset（片段内或指定格内的起始字符，从 0 起）。〔公式 …〕和〔文本框 …〕为线性转录标记，OCR 识别可能有误，排版、符号或图形存疑时说明局限。
可在 assessment.facts 中指出后续要跨章核对的关键原文，每批最多 8 处。如 {"topic":"分析集人数","id":"U3","quote":"连续原文"}，表格指定 column。topic 仅作查找线索。outline 是本轮位置目录，priorFacts 是已核对的原文索引；实际引文仍须来自本批 units 或 context，其他原文用 lookups 调阅。query 每次指定一个短的原样词组；多项条件分别查，找不到时可换同义表述，或按目录编号调取前后段落。
"""
_REASONING = """
给专家的判断要可复核，避免空泛提醒。文内同口径的明确矛盾、可确定的数值错误可列 Error。适用条件、推断范围、未排除的替代解释等需专业判断时，通常列标准档 Warning。涉及数据复用的线索须查共用来源、模拟和预测说明，未证实的完整性线索列为标准档 Warning。不得宣称造假。相同事实合并，独立问题分别列出。对实质性矛盾、数字和专业判断请在对应意见附 reviewBasis 对象，含 criterion（比较口径或承诺）、alternative（查过的合理解释或反证）、limitation（尚缺的信息）。每项限简短可验证说明，不要描述内部思考过程。缺少具体差异或仅猜测时，先查原文。
"""


def instructions(budget):
    if budget>=size(_METHOD+_REASONING):
        return _METHOD+_REASONING
    if budget>=size(_METHOD):
        return _METHOD
    return ""


def selection(assessments):
    return clinical_review.selected_skills([key for row in assessments for key in row.get("clinicalSkills",())])


def assessment_extra(raw, evidence, valid_refs):
    """Only a model-selected, literally grounded statement enters the index."""
    if not isinstance(raw,dict):
        return {}
    row={}
    selected=clinical_review.selected_skills(raw.get("clinicalSkills"))
    if selected:
        row["clinicalSkills"]=selected
    facts=raw.get("facts")
    if not isinstance(facts,list):
        return row
    accepted=[]
    for ref in facts[:8]:
        if not isinstance(ref,dict) or not isinstance(ref.get("id"),str) or ref["id"] not in valid_refs:
            continue
        try:
            semantic._evidence(ref,evidence)
            topic=semantic.safe_text(ref.get("topic"),limit=60)
            semantic.safe_text(ref.get("quote"),limit=240)
        except semantic.EvidenceError:
            continue
        item={k:ref[k] for k in ("id","quote","column","offset","occurrence") if k in ref}
        accepted.append(dict(item,topic=topic))
    if accepted:
        row["facts"]=accepted
    if len(accepted)<len(facts):
        row["unverifiedHints"]=len(facts)-len(accepted)
    return row


def detail_requests(parsed, targets, requests):
    """Group optional card reads by real target. Never execute a document-supplied path."""
    raw=parsed.get("skillRequests",[])
    if not isinstance(raw,list) or len(raw)>12:
        raise ValueError("skill requests")
    keys={t.key for t in targets}
    grouped=defaultdict(list)
    for item in raw:
        if not isinstance(item,dict) or item.keys()-{"targetId","skills"}:
            raise ValueError("skill requests")
        key=item.get("targetId")
        if key is None and len(keys)==1:
            key=next(iter(keys))
        ids=item.get("skills")
        if (not isinstance(key,str) or key not in keys or not isinstance(ids,list)
                or not 1<=len(ids)<=4 or not all(isinstance(k,str) for k in ids)):
            raise ValueError("skill requests")
        grouped[key].extend(ids)
    for key,ids in grouped.items():
        chosen=clinical_review.selected_skills(ids)
        op={"status":"completed","skills":chosen}
        if set(ids)!=set(chosen):
            op={"status":"unavailable","skills":[],"reason":"未识别的专业技能。请按已提供的目录选择。"}
        requests.setdefault(key,{})["skills"]=[op]


def cards_for(targets, tools, budget):
    cards=[]
    for target in targets:
        chosen,missing=[],False
        for call in tools.get(target.key,()):
            for item in call.get("skills",()):
                if item.get("status")=="completed":
                    chosen.extend(item.get("skills",()))
                else:
                    missing=True
        if missing:
            cards.append({"targetId":target.key,"status":"unavailable","cards":[],
                          "reason":"有未识别的专业技能，请按目录重新选择。"})
        if chosen:
            block=clinical_review.skill_cards(list(dict.fromkeys(chosen)),budget=max(0,min(budget-size(cards)-240,11500)))
            cards.append(dict(targetId=target.key,status="completed" if block else "unavailable",cards=block,
                              **({} if block else {"reason":"可用空间不足，请单独调取一项。"})))
    return cards


def outline(plan):
    """One navigation entry per heading, report, or table; no local path."""
    rows=[]
    seen=set()
    for key,source in plan.sources.items():
        unit=source.unit
        member=key.partition("R")[0] if key.startswith("M") else "main"
        group=(member,unit.table_key or unit.source_section or unit.source_page)
        if group in seen:
            continue
        seen.add(group)
        row={"id":plan.parts[key][0],"file":member,"position":source.marker}
        if unit.source_section:
            row["section"]=unit.source_section
        if unit.source_page:
            row["page"]=unit.source_page
        if source.title and source.title in plan.sources and member=="main":
            title=plan.sources[source.title].unit.text[:85]
            try:
                row["heading"]=semantic.safe_text(title,limit=85)
            except semantic.EvidenceError:
                pass
        rows.append(row)
    return rows


def selected_rows(rows, budget, number, *, max_rows=32):
    """Sample the front, end and intervening entries, with a rotating start."""
    if not rows or budget<60 or max_rows<=0:
        return []
    count=min(len(rows),max_rows)
    if len(rows)<=count or count<=2:
        keys = (0,len(rows)-1) if count==2 else range(count)
    else:
        keys = dict.fromkeys(
            [0,len(rows)-1]+[((number+i*len(rows)//(count-2))%len(rows)) for i in range(count-2)])
    out=[]
    for n in keys:
        record=rows[n]
        cost=size(record)+6
        if cost<=budget:
            out.append(record)
            budget-=cost
    return out


def prior_facts(rows,plan):
    known=set()
    for item in rows:
        for fact in item.get("facts",()):
            key=fact["id"]
            if key not in plan.fragments:
                continue
            ident=(key,fact.get("column"),fact.get("offset"),fact.get("occurrence"),fact["quote"])
            if ident in known:
                continue
            known.add(ident)
            yield fact


def requested_inputs(parsed, target, targets, evidence):
    """Only retry references that actually occurred in this target's packet."""
    available = {t.key for t in targets}
    selected = {}
    for row in parsed.get("calculations", ()):
        values = row.get("operands")
        if not isinstance(values, list) or len(values)>32:
            continue
        refs = [r["id"] for r in values if isinstance(r,dict) and isinstance(r.get("id"),str)
                and r["id"] in evidence]
        key = row.get("targetId")
        if key is None:
            key = next(iter(available)) if len(available)==1 else next((k for k in refs if k in available),None)
        if key==target:
            selected.update(dict.fromkeys(refs))
    return list(selected)[:32]


def number_inputs(body, evidence, budget, retry_math=False):
    """Supply copyable arguments from the exact transmitted text within budget.

    Make a round-robin pass to avoid spending the whole allowance on the
    first long numeric table. Additional anchors are optional and never
    change the original row, its address or its coverage status.
    """
    if budget<100:
        return
    rows = list(body["units"])
    if retry_math or body.get("lookupResults"):
        rows.extend(body["context"])
    def cost(value):
        return size(json.dumps(value, ensure_ascii=False, separators=(",", ":")))
    overhead = cost({"numberInputs":[]})
    candidates = []
    # Cap both the number of rows inspected and the work for a huge input.
    for row in rows[:96]:
        if row.get("excerpt") or row["id"] not in evidence:
            continue
        values = review_tools.operand_hints(row["id"],evidence[row["id"]],limit=32 if retry_math else 16)
        if values:
            candidates.append((row,values))
    for i in range(max((len(v) for _,v in candidates),default=0)):
        for row,values in candidates:
            if i>=len(values):
                continue
            n=cost(values[i]) + (overhead if "numberInputs" not in row else 1)
            if n<=budget:
                row.setdefault("numberInputs",[]).append(values[i])
                budget-=n
            if budget<75:
                return


def dispatch(data):
    """Capture the projected return after the input budget was applied.

    Only compact counters and already-validated card identifiers enter the
    journal. Dispatch itself is confirmed later via history.sent.
    """
    body=json.loads(data["messages"][1]["content"])
    result={}
    for field, name in (("lookupResults","lookup"),("calculationResults","calculation"),
                        ("skillResults","guidance")):
        for row in body.get(field,()):
            record={"status":row["status"]}
            if name=="lookup":
                record["count"]=len(row["ids"])
            elif name=="guidance":
                record["skills"]=[c["id"] for c in row["cards"]]
            if row.get("reason"):
                record["reason"]=row["reason"]
            result.setdefault(row["targetId"],{}).setdefault(name,[]).append(record)
    return result


def _feedback(attempt, attempts, kind, index, row):
    # Repeated requests may resend the same result to recover an interrupted
    # exchange. Use the best actual projection, not a sum across deliveries.
    request=attempt.get("requestBatch")
    if request is None:
        return {"feedback":"unknown"}
    records=[]
    for entry in attempts:
        if entry[0]<=request:
            continue
        values=entry[1].get(kind,())
        if kind=="guidance":
            offered=next((r for r in values if set(row.get("skills",())).issubset(r["skills"])),None)
            if not offered:
                offered=next((r for r in values if r["status"]=="unavailable"),None)
        else:
            offered=values[index] if index<len(values) else None
        if offered is not None:
            records.append((entry[0],offered))
    if not records:
        return {"feedback":"pending"}
    batch,best=max(records,key=lambda pair:(pair[1]["status"]=="completed",pair[1].get("count",0)))
    result={"feedback":"sent","sentBatch":batch}
    if kind=="lookup":
        result["sentCount"]=best["count"]
        if best["count"]<len(row["ids"]):
            result.update(feedback="partial",reason=best.get("reason","本批仅返回部分查阅结果。"))
    if best["status"]!="completed" and row["status"]=="completed":
        result.update(status="unavailable",reason=best.get("reason","本批未能提供所需材料。"))
    return result


def _location(plan,key,column):
    src=plan.sources[key.partition("P")[0]]
    where=plan.marker(key)
    if column:
        if "!" in src.marker and (src.addresses or {}).get(column):
            where=src.marker.rpartition("!")[0]+"!"+src.addresses[column]
        else:
            where+=f" 第 {column} 列"
    if key.startswith("M"):
        where=f"佐证 {int(key[1:].partition('R')[0])} · {where}"
    return where


def action_rows(state,plan):
    """Keep transport counts and real application outcomes separate."""
    labels={row["id"]:row["name"] for row in clinical_review.catalog()}
    dispatches=defaultdict(list)
    for h in state["history"]:
        if h.get("sent"):
            for key, sent in h.get("toolFeedback",{}).items():
                dispatches[key].append((h["batch"],sent))
    details=[]
    for key,rounds in state.get("tools",{}).items():
        index=defaultdict(int)
        for attempt in rounds:
            for field,kind in (("lookups","lookup"),("calculations","calculation"),("skills","guidance")):
                for row in attempt.get(field,()):
                    item={"kind":kind,"status":row["status"],"reason":row.get("reason",""),
                          "batch":attempt.get("requestBatch")}
                    if kind=="lookup":
                        ids=row.get("ids",[])
                        where=(_location(plan,i,row.get("column")) for i in ids if i in plan.fragments)
                        item.update(count=len(ids),more=bool(row.get("more")),positions=list(dict.fromkeys(where)))
                    elif kind=="calculation":
                        item.update({k:row[k] for k in ("formula","value","unit","rounding") if k in row})
                        item["positions"]=[v["position"] for v in row.get("operands",[]) if v.get("position")]
                    else:
                        item["positions"]=[labels[k] for k in row["skills"] if k in labels]
                    item.update(_feedback(attempt,dispatches[key],kind,index[kind],row))
                    index[kind]+=1
                    details.append(item)
    return sorted(details,key=lambda row: row.get("batch") or 0)


def publish(coverage, state, plan, findings):
    # Persist a snapshot. Opening history never applies today's guidance to
    # a previous trial, and merely requesting a card is not a review decision.
    assessments=state["assessments"]
    methods=selection(assessments)
    for f in findings:
        methods.extend(k for k in f.get("skillIds",()) if k not in methods)
    if methods:
        coverage["clinicalSkills"]=methods
        skills=coverage.setdefault("reviewSkills",{"revision":"3035","skills":[]})
        skills["revision"]="3035"
        by_id={entry["id"]:entry for entry in clinical_review.catalog()}
        for key in methods:
            if key not in by_id:
                continue
            row=by_id[key]
            skills["skills"].append({**row,"status":"selected",
                "findingCount":sum(key in f.get("skillIds",()) for f in findings)})
    actions=sorted([*state.get("pastActions",()),*action_rows(state,plan)],
                   key=lambda item:item.get("batch") or 0)
    for record in actions:
        if record.get("batch") and record["batch"]<=state.get("reused",0):
            record["previousRound"]=True
    coverage["investigation"]={
        "records":actions,
        "verifiedFacts":len(list(prior_facts(assessments,plan))),
        "omittedHints":sum(r.get("unverifiedHints",0) for r in assessments),
        "lookups":sum(r["kind"]=="lookup" for r in actions),
        "calculations":sum(r["kind"]=="calculation" and r.get("status")=="completed" for r in actions),
        "guidanceReads":sum(r["kind"]=="guidance" and r["status"]=="completed" and
                            r["feedback"]=="sent" for r in actions),
        "pending":sum(r["feedback"]=="pending" for r in actions),
        "unavailable":sum(r["status"]!="completed" or r["feedback"]=="partial" for r in actions)}
