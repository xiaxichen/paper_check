"""Reconcile explicitly linked events within one subject, visit, or protocol.

Dates are local civil dates. Do not infer time zones, fasting windows, consent
requirements, or what the study regards as day one.
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import re

from .findings import CheckResult,make_finding,make_source
from .report_audit import _DATES,_parsed
from .units import KIND_PARAGRAPH, KIND_HEADER, KIND_FOOTER

_STAMP=re.compile(
    r"(?<![\dA-Za-z])(?:(?P<year>(?:19|20)\d{2})\s*(?P<sep>[-/年])\s*)?"
    r"(?P<month>\d{1,2})\s*(?:[-/月])\s*(?P<day>\d{1,2})(?!\d)\s*日?"
    r"(?:\s*(?:上午|下午|凌晨|中午|晚上)?\s*(?P<hour>\d{1,2})\s*[:：]\s*(?P<minute>\d{2})(?![:：\d]))?")
_NEXT=re.compile(r"(?:次日|翌日|第二天|当天|当日|同日)\s*(\d{1,2})\s*[:：]\s*(\d{2})(?![:：\d])")
_DAY_RULE=re.compile(
    r"(?:首次|首剂|第一次)(?:用药|给药)(?:当天|当日|日|日期)?\s*(?:为|是|计作|定义为|记为|视为|算作|作为)"
    r"(?:研究|试验|治疗)?(?:第)?\s*(?P<origin>0|1|一|零)\s*[天日]")
_STUDY_DAY=re.compile(r"(?:研究|试验|治疗)第\s*(\d{1,4})\s*[日天]")
_ELAPSED=re.compile(
    r"(?:距(?:离)?(?:首次|上次|本次)?给药|(?:服药|给药|用药)(?:后|至采样)|实际间隔|实际经过时间|实际采样间隔)"
    r"(?:的|实际|已经|已|经过|历时|采样|间隔|时间|时长|距今|约){0,6}\s*(?:为|是|[:：=])?\s*"
    r"(?P<number>\d{1,4}(?:\.\d{1,3})?)\s*(?P<unit>小时|分钟|min(?:utes?)?|h(?:ours?)?)(?![A-Za-z\d])",re.I)
_FIRST=re.compile(r"首次(?:给药|用药|服药)|首剂|第一次(?:给药|用药|服药)")
_DOSE=re.compile(r"给药|服药|用药|首剂")
_SAMPLE=re.compile(r"采血|采样|采集|抽取.{0,6}血|取样|留取")
_FOLLOW=re.compile(r"复诊|随访|返院|访视|采血|采样|取样|复查")
_PERSON=re.compile(r"(?:受试者|试验参与者|患者|志愿者|编号|Subject|participant)\s*(?:编号|ID|号)?\s*[：:#]?\s*"
                   r"([A-Za-z]{0,7}[-_]?\d[\dA-Za-z_-]{0,15})(?![A-Za-z0-9_-]|\s*(?:人|名|年|例|岁|月|小时|周|天))",re.I)
_SUBJECT_CODE=re.compile(
    r"(?:受试者|参与者|患者|志愿者)\s*([甲乙丙丁戊己庚辛壬癸A-Z])(?=于|在|经|接受|给药|采|返|[，,])"
    r"|(?<![a-zA-Z0-9])([A-Za-z]{1,6}[-_]?\d+(?:[-_]\d+)?)\s*(?=于|在|给药|采[血样]|返院|首次|访视)")
_UNCERTAIN=re.compile(
    r"假设|预计|计划|拟于|拟在|名义|目标|理论|估算|允许|窗口|时间窗|采样窗|访视窗|模拟|预设时点|排程|示例|举例|如若|假如|"
    r"时区|夏令时|标准时|当地时间|当地时刻|北京时间|上午|下午|凌晨|中午|晚上|"
    r"误写|修订前|更正|参考文献|另一次|另一位|前一次|其余受试者|另外|另组|约|左右|大致|近似|大约|"
    r"重复给药|下一剂|多次给药|第二次给药|洗脱|静滴|滴注|输注|输液|泵注|持续给药|"
    r"延迟|延期|提前|推迟|补访|顺延|推后|延后|补做|延误|偏离|调整至|错过|"
    r"偏差|早于|晚于|前后|±|不详|未知|校正|记录错误|"
    r"未实际|未给药|未进行|未采集|因故未|没有|尚未|取消|暂定|改期|暂缓|资料缺失|编号变更|回顾性|"
    r"不(?:用|按|作为|计入)|非首剂|(?<!\d)\d+\s*[:：]\s*\d{2}\s*[:：]\s*\d{2}|UTC|GMT|timezone|am\b|pm\b",re.I)
_NEGATIVE_RULE=re.compile(r"不|否|未按|未将|并非|仍待|尚待|采用其他|重新|替代|次日|第2天|第二天")
_DATA_ID = re.compile(r"注册号|批号|版本号|研究编号|试验编号|批件|文号|药品编号|受试者编号为\s*\d{4}[-/]")
_PERIOD=re.compile(r"(?:第[一二三四五六七八九十\d]+(?:周期|阶段|疗程)|周期\s*\d+|[甲乙丙丁A-D]组|"
                   r"(?:研究|试验|中心)\s*(?:[A-Z0-9][A-Z0-9_-]*|[甲乙丙丁]))")
_CONSENT=re.compile(r"^(?:首次)?(?:已)?(?:签署|签订)?(?:书面)?知情同意(?:书)?(?:签署|签订|获得)?(?:时间|日期|日)$|^ICF(?:签署)?日期$",re.I)
_DRUG=re.compile(r"^(?:首次给药|首次用药|首次服药|首剂给药|第一剂给药)(?:时间|日期|日)$")
_PLAN=re.compile(r"(?:签署|完成|取得).{0,10}知情同意(?:书)?.{0,6}(?:后|方可|才可|才能).{0,16}(?:给药|接受研究药物|用药|服药)"
                 r"|(?:给药|用药|服药)前.{0,12}(?:签署|取得|获取|完成).{0,8}知情同意")
_CONSENT_EXCEPT=re.compile(r"补签|再次签署|二次知情|重新签署|复签|代理人|豁免|延迟知情|紧急|事后|既往用药|重新知情|修订版|追认|监护人")
_LIMIT=120

@dataclass
class _Event:
    unit:object
    text:str
    offset:int
    def ref(self):
        source=self.unit.to_source(self.text)
        source["offset"]=self.offset
        return source

def _sentences(doc):
    for unit in doc.units:
        if (unit.kind!=KIND_PARAGRAPH or unit.unread or
                re.search(r"附注说明|参考文献|文献综述|示例|流程模板|模拟方案",unit.section or "")):
            yield None
            continue
        for m in re.finditer(r"[^。！？;\n；]+",unit.text):
            text=m[0].strip()
            if not text or len(text)>350 or _UNCERTAIN.search(text):
                yield None
                continue
            # Permit a second, explicitly dated event after a comma in this same sentence.
            cut=re.search(r"[,，]\s*(?=(?:该受试者|该患者)?(?:于|在)?(?:次日|翌日|(\d{4}\s*年)?\d{1,2}\s*月|\d{4}[-/]))",text)
            offset=m.start()+len(m[0])-len(m[0].lstrip())
            if cut and _STAMP.search(text[:cut.start()]):
                yield _Event(unit,text[:cut.start()],offset)
                yield _Event(unit,text[cut.end():],offset+cut.end())
            else:
                yield _Event(unit,text,offset)

def _coherent(events):
    parts=[item.text for item in events]
    if any(_UNCERTAIN.search(text) or _DATA_ID.search(text) for text in parts):
        return False
    people={re.sub(r"\s+","",i).upper() for text in parts for i in _PERSON.findall(text)}
    people.update((a or b).upper() for s in parts for a,b in _SUBJECT_CODE.findall(s))
    periods={re.sub(r"\s+","",i).upper() for text in parts for i in _PERIOD.findall(text)}
    return len(people)<=1 and len(periods)<=1 and len({a.unit.section for a in events})==1

def _stamp(s,prior=None, *, clock=False):
    from datetime import timedelta
    dates=list(_STAMP.finditer(s))
    short=list(_NEXT.finditer(s))
    if not dates and prior and clock and len(short)==1:
        m=short[0]
        if int(m[1])>=24 or int(m[2])>=60:
            return
        delta=1 if m[0].startswith(("次日","翌日","第二天")) else 0
        return (prior+timedelta(days=delta)).replace(hour=int(m[1]),minute=int(m[2]))
    if len(dates)!=1 or short:
        return
    m=dates[0]
    if (not m["year"] and not prior) or (clock and m["hour"] is None):
        return
    if not m["year"] and "月" not in m[0]:
        return
    if prior and not m["year"] and int(m["month"])<prior.month:
        return   # A year boundary needs an explicit year.
    try:
        return datetime(int(m["year"] or prior.year),int(m["month"]),int(m["day"]),
                        int(m["hour"] or 0),int(m["minute"] or 0))
    except ValueError:
        return

def _emit(result,rule,category,main,refs,reason,warning=False):
    if len(result.findings)>=_LIMIT:
        if not result.restricted_gaps:
            result.restricted_gaps.append({"reason":"时间线线索超过 120 条，超出部分留待核对。"})
        return
    result.findings.append(make_finding(
        direction="AI24",local_id=f"AI24-{len(result.findings)+1}",rule_id="AI24-"+rule,
        severity="Warning" if warning else "Error",min_tier="standard" if warning else "relaxed",
        category=category,source=main,related=refs,reason=reason))

def _tables(doc,tables,result):
    context=[u for u in doc.units if not u.unread and u.kind not in (KIND_HEADER,KIND_FOOTER)]
    if _CONSENT_EXCEPT.search(" ".join(u.text for u in context)):
        return
    plans=[u for u in context if _PLAN.search(u.text) and not _UNCERTAIN.search(u.text)]
    for t in tables:
        if _UNCERTAIN.search(t.caption):
            continue
        heads=[re.sub(r"\s+","",h) for h in t.header]
        first=[i for i,h in enumerate(heads) if _CONSENT.fullmatch(h)]
        second=[i for i,h in enumerate(heads) if _DRUG.fullmatch(h)]
        if len(first)!=1 or len(second)!=1:
            continue
        i,j=first[0],second[0]
        for n,row in enumerate(t.rows,1):
            if not all(c<len(row) and (n,c) in t.cell_ids and (n,c) not in t.merged_cells and (0,c) not in t.merged_cells for c in (i,j)):
                continue
            a,b=(row[c].strip() for c in (i,j))
            if not (_DATES.fullmatch(a) and _DATES.fullmatch(b)):
                continue
            consent,dosing=_parsed(a),_parsed(b)
            if not (consent and dosing and consent>dosing):
                continue
            def ref(col):
                return make_source(page=t.page,excerpt=row[col],unit_id=t.cell_ids[n,col],locator="table_cell",note=heads[col])
            other=[ref(i)]
            # A declared order is an additional reason to check, never an allegation.
            if len(plans)==1 and plans[0].page==t.page:
                other.append(plans[0].to_source(excerpt=plans[0].text[:280]))
            _emit(result,"CONSENT-DATE","时间顺序",ref(j),other,
                  f"同一行首次给药记录 {b} 早于知情同意日期 {a}，相差 {(consent-dosing).days} 天。"
                  "请核对签署日期、给药记录和是否为同一版本。",
                  warning=not (len(other)>1 and "首次" in heads[i]))

def _study_day(events,result):
    if len(events)<3:
        return
    definition,baseline,last=events[-3:]
    rule=_DAY_RULE.search(definition.text)
    N=_STUDY_DAY.search(last.text)
    if not rule or not N or not _FIRST.search(baseline.text) or not _FOLLOW.search(last.text):
        return
    if (_NEGATIVE_RULE.search(definition.text) or not _coherent([definition,baseline,last])
            or not re.search(r"自然日|日历日|日历天|每天|按日|逐日",definition.text)):
        return
    start=_stamp(baseline.text)
    stop=_stamp(last.text,start) if start else None
    if not start or not stop or stop<start:
        return
    day=int(N[1])
    origin=1 if rule["origin"] in ("一","1") else 0
    expected=(stop.date()-start.date()).days+origin
    if expected!=day:
        _emit(result,"CALENDAR-DAY","日期核对",last.ref(),[definition.ref(),baseline.ref()],
              f"按文中约定，首次给药为第 {origin} 天。{start.date()} 至 {stop.date()} 相隔 {expected-origin} 个自然日，"
              f"该次访视应为第 {expected} 天，原文写第 {day} 天。")

def _elapsed(events,result):
    if len(events)<2:
        return
    last=events[-1]
    candidates=list(_ELAPSED.finditer(last.text))
    if len(candidates)!=1 or not re.search(r"实际|间隔|经过|历时|距(?:离)?(?:本次|首次|上次)?给药|已过",last.text):
        return
    inline=_SAMPLE.search(last.text) and _stamp(last.text,datetime(2000,1,1),clock=True)
    if inline:
        dose,draw=events[-2:]
    elif len(events)>=3:
        dose,draw=events[-3:-1]
    else:
        return
    if (not _DOSE.search(dose.text) or not _SAMPLE.search(draw.text) or
           not _coherent(events[-2:] if inline else events[-3:])):
        return
    a=_stamp(dose.text,clock=True)
    b=_stamp(draw.text,a,clock=True) if a else None
    if not a or not b or b<a or (b-a).days>=30:
        return
    value=candidates[0]
    reported=Decimal(value["number"])
    minutes=int((b-a).total_seconds())//60
    divisor=60 if value["unit"].lower().startswith(("h","小时")) else 1
    half=Decimal("0.5").scaleb(reported.as_tuple().exponent)
    # Retain one minute for endpoints recorded at minute precision.
    if abs(reported*divisor-minutes) <= half*divisor+1:
        return
    _emit(result,"ELAPSED","时间间隔",last.ref(),[dose.ref()]+([] if draw is last else [draw.ref()]),
          f"按给药和采样时刻计算，{a:%Y-%m-%d %H:%M} 至 {b:%Y-%m-%d %H:%M} "
          f"相隔 {minutes//60} 小时 {minutes%60} 分钟，文中报告 {value['number']} {value['unit']}。请核实经过时间和计时起点。")

def check_timeline_audit(doc,tables=()):
    result=CheckResult("AI24")
    _tables(doc,tables,result)
    recent=[]
    for part in _sentences(doc):
        if part is None:
            recent=[]
            continue
        if recent and (part.unit.section!=recent[-1].unit.section or part.unit.page-recent[0].unit.page>1):
            recent=[]
        recent=(recent+[part])[-3:]
        if _STUDY_DAY.search(part.text):
            _study_day(recent,result)
        if _ELAPSED.search(part.text):
            _elapsed(recent,result)
    return result
