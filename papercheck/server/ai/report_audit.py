"""Check documentary evidence within one clinical report, without inferring misconduct."""
from __future__ import annotations

import re
from datetime import date

from .findings import CheckResult, make_finding, make_source
from .units import KIND_HEADER, KIND_FOOTER, KIND_TABLE_ROW, KIND_HEADING

_DAY = r"(?:19|20)\d{2}\s*(?:年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|(?:-\s*\d{1,2}\s*-\s*|/\s*\d{1,2}\s*/\s*)\d{1,2})(?!\d)"
_DATES = re.compile(r"(?<![A-Za-z0-9])" + _DAY)
_PERIOD = re.compile(
    r"(?:入组|招募|随访|收集|采集|实施|执行|研究|试验|治疗|采样|观察|筛选|给药)(?:期间|期|时间|日期|时段|周期|起止日期)?"
    r"\s*(?:为|从|自|始于|起于|[：:])?\s*(?P<begin>"+_DAY+r")"
    r"\s*(?:起|开始)?\s*(?:到|至|[-~～–—])\s*(?P<end>"+_DAY+r")"
)
_EVENT = re.compile(r"入组|招募|随访|筛选|研究|采样|检查|采血|访视|试验|给药|日期|截止|数据锁库|获批|签署|纳入|数据库锁定|揭盲")
_NOT_DATE = re.compile(r"(?:编号|版次|版本|注册号|项目号|档案号|批号|批件号|中心号|代码|编码|文号|文献|批次|ID|No\.?)\s*(?:为|是|[:：=])?[\sA-Z#_-]{0,14}$",re.I)
_UNCERTAIN = re.compile(
    r"示例|举例|模板|例如|排版|格式错误|例句|误写|更正为|原记录|错误日期|日期错误|纠正为|模拟情景|"
    r"假设|如若|预期|原计划|拟于|计划于|预计|假如|原定|修正前|版本对照")
_PAIRS = (
    (r"首例(?:受试者|患者|参与者)?入组", r"(?:末例|最后一例)(?:受试者|患者|参与者)?入组"),
    (r"首例(?:受试者|患者|参与者)?入组", r"(?:末例|最后一例)(?:受试者|患者|参与者)?(?:末次|最后一次)(?:访视|随访)"),
    (r"首次给药",r"末次给药"),
)
_DATE_PAIR = [re.compile(a+r"(?:时间|日期)?\s*(?:为|于|[:：])?\s*(?P<begin>"+_DAY+
                         r")\s*[,，;；、]\s*"+b+r"(?:时间|日期)?\s*(?:为|于|[:：])?\s*(?P<end>"+_DAY+r")")
              for a,b in _PAIRS]
_DATE_HEADERS = (
    ("开始日期","结束日期"), ("入组日期","完成日期"), ("入组日期","退出日期"),
    ("首次给药日期","末次给药日期"), ("采样日期","样本接收日期"),
    ("首例入组日期","末例入组日期"), ("首次访视日期","末次访视日期"),
)
_N=r"\s*(\d{1,8})\s*(?:例|名|人)(?:受试者|患者|参与者)?"
_FLOW = re.compile(
    r"(?:共计?|实际|累计)?(?:随机入组|入组|随机化|随机分配)(?:人数|例数)?\s*(?:为|共|[:：])?"+_N+
    r"\s*[,，;；]\s*(?:其中|包括)?\s*(?:"
    r"(?:按方案)?完成(?:全部)?(?:研究|试验|随访|访视)?(?:的受试者)?\s*(?:为|共|[:：])?"+_N+r"|"+_N+r"(?:按方案)?完成(?:全部)?(?:研究|试验|随访|访视)?)"
    r"\s*[,，;；、]\s*(?:其余|其余的|另有|另)?\s*(?:"
    r"(?:提前|中途)?(?:退出|中止)(?:本次)?(?:研究|试验|随访)?\s*(?:为|共|[:：])?"+_N+r"|"+_N+r"(?:提前|中途)?(?:退出|中止)(?:本次)?(?:研究|试验|随访)?)"
    r"(?=\s*(?:[。；;！!\n]|$))")
_FLOW_EXCLUDE = re.compile(r"预计|计划|假设|模拟|依从性|失访|死亡|继续随访|仍在|尚有|正在|截至|截止|中期|期中|治疗组|安慰剂组|对照组|亚组|其他去向|另行|交叉设计|未完成")
_SKIP_SECTION = re.compile(r"参考文献|目录|[Rr]eferences|[Bb]ibliography|附录索引")
_FINAL_STUDY = re.compile(r"临床试验总结报告|临床研究总结报告|临床试验结题报告|临床研究结题报告|完成了全部随访|本(?:项)?(?:研究|试验)(?:现)?已(?:经)?(?:结束|完成|结题)")
_EXCLUDE_GAP = re.compile(r"期中分析|中期分析|方案摘要|节选|摘录|研究方案草案|统计分析计划书|主要终点.{0,18}(?:变更|调整为|改为|修订|另行报告|不在本报告|待揭盲|另见|另附)|(?:变更|修订).{0,12}主要终点|未到达分析时点|另见报告")
_OUTCOMES = {
    "PFS":r"(?<![A-Za-z])PFS(?![A-Za-z0-9])|无进展生存(?:期|时间)?",
    "OS":r"(?<![A-Za-z])OS(?![A-Za-z0-9])|总生存(?:期|时间)?|总体生存(?:期|时间)?",
    "ORR":r"(?<![A-Za-z])ORR(?![A-Za-z0-9])|客观缓解率|客观反应率",
    "DCR":r"(?<![A-Za-z])DCR(?![A-Za-z0-9])|疾病控制率",
    "HbA1c":r"(?<![A-Za-z])HbA1c(?![A-Za-z0-9])|糖化血红蛋白",
}
_ENDPOINTS = {k:re.compile(p,re.I) for k,p in _OUTCOMES.items()}
_PRIMARY = re.compile(r"(?:方案(?:预设|规定)|预设|本研究的?|本试验的?)?(?:的)?主要(?:疗效|研究|评价)?终点(?:指标)?\s*(?:为|是|[:：])\s*([^。；;，,\n]{1,62})")
_RESULT_HEADING = re.compile(r"(?:^|[\s.、#])[疗药有安研主临次观随]?[^\s]{0,7}(?:结果|疗效评价|有效性评价|有效性分析)|\bresults?\b",re.I)
_BIB_HEAD=re.compile(r"^(?:#+\s*)?(?:\d+(?:\.\d+)*[.、\s]*)?(?:参考文献|references|bibliography)\s*[:：]?$",re.I)
_CITATION=re.compile(r"[\[［]\s*([1-9]\d{0,2}(?:\s*[,，、]\s*[1-9]\d{0,2}){0,8})\s*[\]］]")
_BIB_ITEM=re.compile(r"^\s*[\[［](\d{1,3})[\]］]\s*\S")
_DOI = re.compile(r"\b10\.\d{4,9}/[-._;()/:a-z\d]+",re.I)

def _parsed(value):
    try:
        return date(*map(int,re.findall(r"\d+",value)))
    except (TypeError, ValueError, OverflowError):
        return None

def _near(unit, start, stop):
    result=unit.to_source(excerpt=unit.text[max(0,start-20):stop+20].strip())
    result["offset"]=start
    return result

def _record(result, code, category, reason, source, related=(), *, error=False, scope=()):
    result.findings.append(make_finding(
        direction="AI18", local_id=f"AI18-{len(result.findings)+1:03d}", rule_id="AI18-"+code,
        severity="Error" if error else "Warning", min_tier="relaxed" if error else "standard",
        category=category, source=source, related=list(related), checked_scope=list(scope), reason=reason,
    ))

def _time_and_flow(unit, result):
    text=unit.text
    if not re.search(r"\d",text) or _UNCERTAIN.search(text):
        return
    if _EVENT.search(text):
        for match in _DATES.finditer(text):
            before=text[max(0,match.start()-40):match.start()]
            after=text[match.end():match.end()+14]
            if (_NOT_DATE.search(before) or re.match(r"[-_/]*[A-Za-z]",after)
                    or not _EVENT.search(before[-24:]+after)):
                continue
            if _parsed(match[0]) is None:
                _record(result,"INVALID-DATE","日期核对",f"「{match[0]}」超出公历的有效日期范围，请复核月、日或年份。",
                        _near(unit,*match.span()),error=True)
        for pattern in [_PERIOD,*_DATE_PAIR]:
            for match in pattern.finditer(text):
                first,last=_parsed(match["begin"]),_parsed(match["end"])
                if first and last and first>last:
                    _record(result,"TIME-ORDER","时间顺序",
                            f"「{match['begin']}」晚于「{match['end']}」，文中同一时段的起止顺序与日期相反。",
                            _near(unit,*match.span()),error=True)
    if _FLOW_EXCLUDE.search(text):
        return
    for m in _FLOW.finditer(text):
        total,done,left=(int(s) for s in m.groups() if s)
        difference=total-done-left
        if not difference or not total:
            continue
        detail = ("尚有 "+str(difference)+" 人的去向需核对" if difference>0
                  else "两类人数合计超过入组数 "+str(-difference)+" 人，请核对是否存在交叉计数")
        _record(result,"DISPOSITION","人数去向",
                f"入组 {total} 人，完成和退出合计 {done} + {left} = {done+left} 人。{detail}。"
                "请对照同一截止日的完整去向分类。",_near(unit,*m.span()))

def _table_dates(tables, result):
    for t in tables:
        if _UNCERTAIN.search(t.caption or "") or re.search(r"示意|格式|空白|计划", t.caption or ""):
            continue
        header=[re.sub(r"\s+","",col) for col in t.header]
        for c,col in enumerate(header):
            if not re.fullmatch(r"(?:入组|访视|采集|数据截止|给药|采样|完成|开始|结束|退出|样本接收|末次给药|首次给药|首次访视|末次访视|末例入组|首例入组)?日期",col):
                continue
            for n,row in enumerate(t.rows,1):
                if c>=len(row) or (n,c) not in t.cell_ids or (n,c) in t.merged_cells:
                    continue
                raw=row[c].strip()
                if _DATES.fullmatch(raw) and not _parsed(raw):
                    _record(result,"INVALID-DATE","日期核对",f"表中{col}「{raw}」超出公历的有效日期范围。",
                            make_source(page=t.page,excerpt=row[c],unit_id=t.cell_ids[n,c],locator="table_cell"),error=True)
        for start,end in _DATE_HEADERS:
            if header.count(start)!=1 or header.count(end)!=1:
                continue
            a,b=header.index(start),header.index(end)
            for n,row in enumerate(t.rows,1):
                if max(a,b)>=len(row) or not all((n,c) in t.cell_ids and (n,c) not in t.merged_cells for c in (a,b)):
                    continue
                left,right=row[a].strip(),row[b].strip()
                if not (_DATES.fullmatch(left) and _DATES.fullmatch(right)):
                    continue
                first,last=_parsed(left),_parsed(right)
                if not (first and last and first>last):
                    continue
                def ref(col):
                    return make_source(page=t.page,excerpt=row[col],unit_id=t.cell_ids[n,col],locator="table_cell",note=header[col])
                _record(result,"TIME-ORDER","时间顺序",
                        f"同一行的{start} {left} 晚于{end} {right}。请核对两项记录及其时间口径。",
                        ref(a),[ref(b)],error=True)

def _endpoint_gap(units, result, restricted):
    # A search for absence only makes sense in a completed report with a visible result section.
    if not any(_FINAL_STUDY.search(u.text) for u in units) or any(_EXCLUDE_GAP.search(u.text) for u in units):
        return
    result_start=next((i for i,u in enumerate(units)
        if u.kind==KIND_HEADING and _RESULT_HEADING.search(u.text)),None)
    if result_start is None:
        return
    before=units[:result_start]
    after=units[result_start+1:]
    if not any(u.kind!=KIND_HEADING and len(u.text.strip())>=10 for u in after):
        return
    declared=[]
    for u in before:
        for match in _PRIMARY.finditer(u.text):
            if re.search(r"(?:次要|共同|多个|包括|复合|替代|探索性|示例|假设|并非|不是|若|原定|双重|待确定)",u.text):
                continue
            keys=[k for k,p in _ENDPOINTS.items() if p.search(match[1])]
            if len(keys)==1 and not re.search(r"(?:及|和|或|、)",match[1]):
                declared.append((keys[0],u,match))
    if len({s[0] for s in declared})!=1:
        return
    metric,unit,match=declared[0]
    # Suppress generic and redefined endpoints, alternate outcomes, and explained absence.
    aliases=_ENDPOINTS[metric]
    if any(aliases.search(u.text) or re.search(r"主要(?:疗效|研究|评价)?终点|未达分析时点|另行披露|另行提交|数据尚未成熟",u.text) for u in units[result_start:]):
        return
    if restricted:
        result.restricted_gaps.append({"reason":f"存在无法完整核对的内容，主要终点 {metric} 的报告情况待核实。"})
        return
    _record(result,"ENDPOINT-GAP","报告遗漏",
            f"方案段写明主要终点 {metric}，自结果章节起未检出该指标及已识别的同义名称。请核对结果、别名或未报告原因。",
            _near(unit,*match.span()),scope=[f"从「{units[result_start].text[:80]}」起至正文及附录末尾的可读内容，不含参考文献"])

def _sensitivity_gap(units,result,restricted):
    if not any(re.search(r"PBPK|生理药代动力学",u.text,re.I) for u in units):
        return
    conclusion=re.compile(
        r"敏感(?:性)?分析(?:的)?(?:结果)?(?:表明|证实|显示|证明|说明|支持).{0,21}?"
        r"(?:稳健|结论可靠|鲁棒|不敏感|影响很小|无明显影响|影响有限)")
    exceptions=re.compile(r"另行|另见|详见|附卷|另卷|单独提交|参见|节选|摘要版|初步|未开展|"
        r"计划|仅作说明|模拟示例|不适用|否定|是否|假设|未证实|示例|[“‘]|文献")
    trigger=None
    for u in units:
        text=u.text
        if "敏感" in text and (exceptions.search(text) or re.search(r"将(?:对|开展|执行|报告)|拟对|承诺",text)):
            return
        if (u.kind!=KIND_HEADING and conclusion.search(text)):
            trigger=trigger or u
        if re.search(r"(?:改变|变动|变化|升高|增加|下降|降低|范围|调整|上下调|倍数|倍|±|上调|下调)",text) and re.search(
              r"(?:敏感性|基准值|参数|清除率|渗透|溶解|AUC|Cmax|暴露)",text,re.I) and re.search(r"\d",text):
            return
        if re.search(r"敏感性分析",text) and re.search(r"图\s*\d|表\s*\d|附录|[0-9]+(?:倍|%)|最小值|最大值",text):
            return
    if not trigger:
        return
    if restricted:
        result.restricted_gaps.append({"reason":"文稿部分内容受限，敏感性分析的细节是否报告仍需核对。"})
        return
    _record(result,"SENSITIVITY-SCOPE","报告遗漏",
            "文中依据敏感性分析作出判断，但在可读内容中未找到参数扰动范围及相应输出变化，请核对稳健性结论的依据。",
            trigger.to_source(excerpt=trigger.text[:320]),scope=["正文、表格、图题、脚注及同稿附录的可读文字"])

def _bibliography(doc, result, restricted):
    # Only match explicitly numbered, bracket-style bibliographies with consistent item starts.
    units=doc.units
    starts=[i for i,u in enumerate(units) if _BIB_HEAD.fullmatch(u.text.strip())]
    if len(starts)!=1:
        return
    start=starts[0]
    refs={}
    for u in units[start+1:]:
        if u.kind==KIND_HEADING and not _BIB_ITEM.match(u.text):
            break
        if u.unread or u.kind in (KIND_HEADER,KIND_FOOTER,KIND_TABLE_ROW):
            continue
        m=_BIB_ITEM.match(u.text)
        if not m:
            # Mixed numbering, a merged bibliography paragraph or a separate appendix.
            if re.match(r"^\s*(?:\d+[.、)]|附录|appendix\b)",u.text,re.I):
                return
            continue
        if len(_BIB_ITEM.findall(u.text))!=1 or re.search(r".+\[\d+\]",u.text[1:]):
            return
        key=int(m[1])
        if not 1<=key<=999:
            continue
        old=refs.get(key)
        if old:
            left,right=_DOI.search(old.text),_DOI.search(u.text)
            if left and right and left[0].casefold().rstrip(".")!=right[0].casefold().rstrip("."):
                _record(result,"CITATION-CLASH","引文编号",f"参考文献 [{key}] 对应两个不同 DOI，请核对文内引用所指的条目。",
                        u.to_source(u.text[:240]), [old.to_source(old.text[:240])])
        refs[key]=u
    if not refs or min(refs)!=1 or restricted:
        return
    listed=set(refs)
    seen=set()
    for u in units[:start]:
        if u.unread or u.kind in (KIND_HEADER,KIND_FOOTER,KIND_TABLE_ROW) or _SKIP_SECTION.search(u.section or ""):
            continue
        for m in _CITATION.finditer(u.text):
            left=u.text[:m.start()].rstrip()
            if not re.search(r"文献|引用|参见|报道|研究|指南|资料|显示|认为|支持|证实|指出|发现|依据|引自|说明书|手册|共识|综述|建议|来源|(?:et al|reported|cited)\.?",left[-35:],re.I):
                continue
            if re.search(r"区间|置信|可信|范围|(?:CI|PI|CrI|IQR|range)\b|数组|代码|剂量|标记|单位|坐标|矩阵|示例",left[-36:],re.I):
                continue
            missing=[int(x) for x in re.findall(r"\d+",m[1]) if int(x) not in listed|seen]
            if not missing:
                continue
            seen.update(missing)
            _record(result,"CITATION-GAP","引文编号",
                    "正文引用编号 "+ "、".join(map(str,missing))+"，在本稿方括号编号的参考文献表中未找到对应条目，请核对编号或条目是否遗漏。",
                    _near(u,*m.span()),scope=[f"参考文献区 {len(listed)} 个已识别编号，未查询外部文献库"])

def check_report_audit(doc, tables=(), *, restricted=False):
    result=CheckResult("AI18")
    incomplete=restricted or any(u.unread for u in doc.units)
    readable=[]
    in_bib=False
    for unit in doc.units:
        if _BIB_HEAD.fullmatch(unit.text.strip()):
            in_bib=True
        elif unit.kind==KIND_HEADING:
            in_bib=False
        if unit.unread or in_bib or unit.kind in (KIND_HEADER,KIND_FOOTER) or _SKIP_SECTION.search(unit.section or ""):
            continue
        readable.append(unit)
        if unit.kind!=KIND_TABLE_ROW:
            _time_and_flow(unit,result)
    _table_dates(tables,result)
    _endpoint_gap(readable,result,incomplete)
    _sensitivity_gap(readable,result,incomplete)
    _bibliography(doc,result,incomplete)
    return result
