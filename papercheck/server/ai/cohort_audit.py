"""Compare explicit participant counts and unadjusted response rates in one report."""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import re

from .ai04_numeric import count_scope
from .findings import CheckResult, make_finding, make_source
from .units import KIND_PARAGRAPH

_EXCLUDE = re.compile(
    r"原计划|计划|估计|预计|目标|约(?:为|有|入组|纳入|收集|采集|剔除|为|计|\s*\d)|近\s*\d|大概|近似|大约|至少|不超过|至多|约数|"
    r"样本量计算|假[设如]|示例|节选|参考文献|引用|既往研究|"
    r"校正|调整后|模型估|加权|累计发生|累积发生|累积风险|人年|人次|事件数|复发次数|重复计|预测|插补|生存估计|"
    r"Kaplan|KM[估法]|置信区间|可信区间|bootstrap|hazard|\bCI\b|Nelson", re.I)
_COUNT = r"(\d{1,8})\s*(?:例|名|人)"
_TOTAL = re.compile(r"(?:共|实际)?(?:随机(?:入组|分组|分配|化)|纳入|入组)(?:受试者|患者)?(?:人数|例数)?\s*(?:共|为|[:：])?\s*"+_COUNT)
_ARM = re.compile(r"(试验|实验|研究|对照|治疗|安慰剂|受试|参比|[A-D甲乙丙丁])组(?:共|为|随机|纳入|[:：])?\s*"+_COUNT)
_PAIR = ({"试验","对照"},{"试验","安慰剂"},{"试验","参比"},{"受试","参比"},{"实验","对照"},{"治疗","对照"},
         {"治疗","安慰剂"},{"研究","对照"},{"A","B"},{"甲","乙"})
_ARMS_SKIP=re.compile(r"亚组|交叉|序列|重叠|重复|脱落|排除|剔除|退出|未分配|失访|未完成|另[设有]|其他|第三组|三组|多组|中间|剂量组|截至|完成|治疗后|期中|分层|符合方案|可评价|多臂")
_ANALYSIS=re.compile(
    r"(?P<label>全分析集|安全性分析集|安全集|符合方案集|意向性治疗集|(?<![A-Za-z])(?:FAS|PPS|ITT|SS)(?![A-Za-z]))"
    r"(?:\s*[（(]\s*(?:FAS|PPS|ITT|SS)\s*[）)])?(?:共计?|实际|包括|包含|总计)?(?:纳入|入组|有)?"
    r"(?:受试者|人数|样本量)?\s*(?:为|[:：=])?\s*"+_COUNT,re.I)
_ANALYSIS_LABELS={"全分析集":"FAS","符合方案集":"PPS","安全性分析集":"SS","安全集":"SS","意向性治疗集":"ITT"}
_DATE=re.compile(r"(?:(?:20\d\d)年)?\d{1,2}月\d{1,2}日|20\d\d[-/]\d{1,2}[-/]\d{1,2}")
_BOUNDS=re.compile(r"(?<![\d/／.])(?P<num>\d{1,8})\s*[/／]\s*(?P<den>\d{1,8})\s*[（(]\s*\d+(?:\.\d+)?\s*[%％]\s*[）)]")
_PATIENTS=re.compile(r"(?:应答|缓解|完成|退出|失访|治愈|脱落|随机入组)(?:随访|访视|试验|研究)?(?:者|率|人数|人数比例|的受试者|患者数|例数|病例数)?(?:共|为|是|[:：=])?$|(?:受试者|患者)(?:比例|占比)(?:共|为|是|[:：=])?$")
_NOT_COUNT=re.compile(r"率比|比值|生物利用度|变异系数|相对剂量|人均|次数|较基线|筛选率|暴露量|百分比变化|基线变化|依从性|服药量|剂量强度|超额|日期|时间为")
_REF = re.compile(r"(?<!附)表\s*(\d+(?:[.-]\d+)*)(?!\d)")
_VISIT=re.compile(r"第\s*(\d+)\s*(周|天|日|月|次访视)")
_PROP=re.compile(
    r"(?P<group>试验|实验|对照|治疗|安慰剂|受试|参比|[A-D甲乙丙丁])组(?:的)?"
    r"(?P<what>应答|缓解|有效|完成|脱落|失访|响应|退出|治愈)(?:率|比例)\s*(?:为|是|[:：=])?\s*"
    r"(?P<rate>\d{1,3}(?:\.\d{1,6})?)\s*[%％]\s*[（(]\s*(?P<num>\d{1,8})\s*[/／]\s*(?P<den>\d{1,8})\s*[）)]"
)
_NUM=re.compile(r"^(?:0|[1-9]\d{0,7})(?:人|例|名)?$")
_PERCENT=re.compile(r"^(\d{1,3}(?:\.\d{1,6})?)\s*([%％]?)$")
_BASE = re.compile(r"总例数|总人数|组内总例数|受试者人数|总样本量|样本量|分母|例数|N|n")
_OTHER_BASE = re.compile(r"可评|可分析|有记录|有效分母|有效人数|符合方案|排除|非缺失|实际观察|实际接受|矫正|调整|校正|人次|加权|修正|估计|风险集|按.+为分母|per.protocol|adjusted",re.I)
_QUALIFIERS = re.compile(
    r"(?:研究|试验|队列|中心|方案|药物|制剂|阶段|数据集)(?:编号|版本)?[：:#_-]?"
    r"(?:[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*|[甲乙丙丁一二三四五六七八九十])"
    r"|(?:[甲乙丙丁ABCD]|试验|治疗|安慰剂|低剂量|高剂量|中剂量|研究|对照|参比|受试|[A-Z]\d+|\d+|活性|暴露)组"
    r"|成人|儿童|青少年|老年|新生儿|亚组|男性|女性|肾功能不全|肝功能不全|全体|国内|国际|"
    r"(?:\d+(?:\.\d+)?(?:mg|μg|µg|ng|g|mg/kg)|第[一二三四五六七八九十\d]+(?:期|阶段|周期|天|周|日|个月|月|次))")

def _identity(text):
    compact=re.sub(r"\s+","",text)
    return set(_QUALIFIERS.findall(compact)) | set(_DATE.findall(compact))

_METRIC = re.compile(r"(应答|缓解|有效|完成|脱落|失访|响应|退出|治愈)(?:率|比例)(?:[（(]?[%％][）)]?)?")

def _quote(unit,match):
    ref=unit.to_source(excerpt=unit.text[max(0,match.start()-28):match.end()+22].strip())
    ref["offset"]=match.start()
    return ref

_OBS_COUNT = r"(?:血(?:浆|药)?|药物)?浓度(?:观测值|采样记录|观测记录|记录|数据|测量值|样本)"
_RAW = re.compile(r"(?:收集|采集|汇总|获得)(?:了)?[^，；。！？]{0,24}?"+_OBS_COUNT+
                  r"(?:共计?|为|合计|有|[:：])?\s*(\d{1,9})\s*条\s*[，,；;。]\s*(?:其中|共)?"
                  r"(?:剔除|排除|删除|去除)(?:了|共)?\s*(\d{1,9})\s*条")
_KEPT = re.compile(r"(?:最终|实际)?(?:纳入建模|纳入分析|用于建模|用于模型拟合|用于分析)(?:的)?(?:"+_OBS_COUNT+
                   r")?(?:共计?|为|合计|有|[:：])?\s*(\d{1,9})\s*条")
_STAGES = re.compile(r"追加|补充|复测|合并|筛选后|分组|预测|验证|不同|另有|多次|进一步|再剔除|另剔除|以及|多阶段|"
                     r"仅(?:用|纳入|考虑|选)|其中取|其余|抽取|预留|选取|留作|留出|抽样|分配|部分用于|按比例|划分|"
                     r"组别|剂量组|对照组|试验组|患者组|模拟|多期|第[一二三四五六1-9]周期|研究\s*[A-Za-z0-9甲乙]|亚组")

def _observation_flow(unit, following, result):
    if "浓度" not in unit.text or len(unit.text)>500:
        return
    roots=list(_RAW.finditer(unit.text))
    if len(roots)!=1:
        return
    raw=roots[0]
    destination=unit if _KEPT.search(unit.text,raw.end()) else following
    if not destination or destination.section!=unit.section or destination.page-unit.page not in (0,1):
        return
    sentence=unit.text if unit is destination else unit.text+" "+destination.text
    if (len(sentence)>650 or _EXCLUDE.search(sentence) or _STAGES.search(sentence) or
            len(re.findall(r"剔除|删除|排除|去除",sentence))!=1 or len(re.findall(r"\d+\s*条",sentence))!=3):
        return
    dests=list(_KEPT.finditer(destination.text))
    if len(dests)!=1:
        return
    kept=dests[0]
    # An explicitly stated change of population, visit or study invalidates a subtraction.
    left_scope=_identity(unit.text[:raw.end()])
    right_scope=_identity(destination.text[(raw.end() if unit is destination else 0):kept.end()])
    if right_scope and right_scope!=left_scope:
        return
    total,removed,final=int(raw[1]),int(raw[2]),int(kept[1])
    if total-removed!=final:
        _add(result,"OBSERVATION-FLOW","计算错误",_quote(destination,kept),[_quote(unit,raw)],
             f"按文中收集与剔除的浓度记录核算，{total} − {removed} = {total-removed} 条，"
             f"报告的最终记录为 {final} 条。请核对是否另有调整或漏记的步骤。")

def _add(result,code,category,main,other,detail,warning=False):
    result.findings.append(make_finding(direction="AI20",rule_id="AI20-"+code,
        local_id=f"AI20-{len(result.findings)+1}",severity="Warning" if warning else "Error",
        min_tier="standard" if warning else "relaxed",category=category,
        source=main,related=other,reason=detail))

def _cell(t,row,col):
    return make_source(page=t.page,unit_id=t.cell_ids[row,col],excerpt=t.rows[row-1][col],
                       locator="table_cell",note=t.header[col])

def _tally(totals, parts, result):
    one,two=totals,parts
    text=one.text if one is two else one.text+" "+two.text
    if len(text)>420 or _EXCLUDE.search(text) or _ARMS_SKIP.search(text):
        return
    if not re.search(r"平行|随机分|仅分为|两组|分为[二2]组", text):
        return
    totals=list(_TOTAL.finditer(one.text))
    arms=list(_ARM.finditer(two.text))
    if len(totals)!=1 or len(arms)!=2 or {m[1] for m in arms} not in _PAIR:
        return
    if one is not two and (not re.match(r"^(?:其中|分为|分别为|两组分别为)",two.text.strip()) or
                           _ARM.search(one.text) or _TOTAL.search(two.text)):
        return
    if one is two and totals[0].start()>=arms[0].start():
        return
    bridge=one.text[totals[0].end():]
    if one is two:
        bridge=one.text[totals[0].end():arms[0].start()]
    else:
        bridge+=" "+two.text[:arms[0].start()]
    bridge=re.sub(r"[\s。；;，,、:：]","",bridge)
    for marker in ("受试者","患者","参与者","采用","进行","双盲","随机","平行组","平行","设计","分为",
                   "仅","两组","二组","2组","共","分别","其中","包括","为","分配至","分配","至","入组"):
        bridge=bridge.replace(marker,"")
    if bridge or not re.fullmatch(r"(?:受试者|患者|参与者)?[\s，,、和与；;。]+",two.text[arms[0].end():arms[1].start()]):
        return
    if len(re.findall(r"\d+\s*(?:人|例|名)",text))!=3:
        return
    count,a,b=int(totals[0][1]),int(arms[0][2]),int(arms[1][2])
    if count!=a+b:
        explicit=bool(re.search(r"仅分为|分为[二两2]组|两个组|两组|两臂",text))
        _add(result,"ARM-SUM","人数去向",_quote(one,totals[0]),[_quote(two,m) for m in arms],
             f"列出的{arms[0][1]}组与{arms[1][1]}组共 {a} + {b} = {a+b} 人，总数写为 {count} 人，差 {abs(count-a-b)} 人。"
             "请核对分组是否列全及计数范围。",warning=not explicit)

def _tables(doc,tables,result):
    by_label=defaultdict(list)
    if any(re.search(r"(?:应答|缓解|有效|失访|响应|退出|完成|治愈)率.{0,30}(?:分母|校正|调整|仅按|排除|可评|加权)|"
                     r"(?:可评|加权|估计|校正|矫正|调整|插补).{0,18}(?:应答|缓解|有效|失访|响应|退出|完成|治愈)率|"
                     r"以.{1,12}(?:分母|基数).{0,18}(?:应答|缓解|有效|失访|响应|退出|完成|治愈)率|"
                     r"^(?:注|表注)[：:].{0,40}(?:可评|分母|校正|加权)",u.text)
           for u in doc.units if not u.unread):
        return by_label
    for table in tables:
        if not table.rows or not table.header or _EXCLUDE.search(table.caption):
            continue
        headers=[re.sub(r"\s+|[（(](?:例|人|名)[）)]","",v) for v in table.header]
        if any(_OTHER_BASE.search(s) for s in (table.caption,*headers)):
            continue
        base=[i for i,h in enumerate(headers) if _BASE.fullmatch(h)]
        rates=[(i,m[1]) for i,h in enumerate(headers) if (m:=_METRIC.fullmatch(h))]
        if len(base)!=1 or not rates:
            continue
        for col,metric in rates:
            count=[i for i,h in enumerate(headers) if re.fullmatch(metric+r"(?:受试者)?(?:数|人数|例数|名数)",h)]
            if len(count)!=1:
                continue
            ix=base[0],count[0],col
            if any((0,c) in table.merged_cells for c in ix):
                continue
            for i,row in enumerate(table.rows,1):
                if any(c>=len(row) or (i,c) not in table.cell_ids or (i,c) in table.merged_cells for c in ix):
                    continue
                n,k,rate=[row[c].strip() for c in ix]
                if not (_NUM.fullmatch(k) and _NUM.fullmatch(n)):
                    continue
                den,num=[int(re.match(r"\d+",z)[0]) for z in (n,k)]
                if not den:
                    continue
                if num>den:
                    _add(result,"TABLE-SUBSET","计算错误",_cell(table,i,ix[1]),[_cell(table,i,ix[0])],
                         f"同一行的{metric}人数 {num} 多于总人数 {den}。请核对分子和分母。")
                    continue
                m=_PERCENT.fullmatch(rate)
                if not m or not (m[2] or re.search(r"[%％]",headers[col])):
                    continue
                observed=Decimal(m[1])
                actual=Decimal(num*100)/den
                half=Decimal("0.5").scaleb(observed.as_tuple().exponent)
                if abs(observed-actual)>half:
                    _add(result,"TABLE-RATE","计算错误",_cell(table,i,col),[_cell(table,i,c) for c in ix[:2]],
                         f"同一行按{metric}人数和总人数核对，{num} ÷ {den} × 100% ≈ {actual:.4f}%，"
                         f"与列出的 {observed}% 超出其末位舍入范围。")
                    continue
                ref=_REF.match(table.caption.strip())
                if (ref and table.printed_label!= "" and headers[0] in {"组别","分组","治疗组","组","组名"}
                        and (i,0) not in table.merged_cells):
                    by_label[ref[1],metric,row[0].strip()].append((table,i,ix,den,num,observed))
    return by_label

def _compare_table(unit,index,result):
    if not index or "表" not in unit.text:
        return
    for sentence in re.finditer(r"[^。！？；;\n]+",unit.text):
        refs=_REF.findall(sentence[0])
        if len(refs)!=1 or re.search(r"另附|文献|外部|参见附录|附录表|补充材料",sentence[0]):
            continue
        visit=_VISIT.findall(sentence[0])
        for match in _PROP.finditer(sentence[0]):
            group=match["group"]+"组"
            metric=match["what"]
            rows=index.get((refs[0],metric,group),())
            if len(rows)!=1:
                continue
            table,i,cols,base,num,rate=rows[0]
            if visit!=_VISIT.findall(table.caption) or len(visit)>1 or int(match["den"])!=base:
                continue
            a=_identity((unit.section or "")+" "+sentence[0])-{group}
            b=_identity(table.scope_title+" "+table.caption)-{group}
            if a!=b or re.search(r"相比|比较|另组|其他组|参照组|对比",sentence[0]):
                continue
            stated=int(match["num"])
            value=Decimal(match["rate"])
            if stated>base or abs(Decimal(stated*100)/base-value)>Decimal("0.5").scaleb(value.as_tuple().exponent):
                continue
            if num==stated:
                continue
            source=unit.to_source(sentence[0])
            source["offset"]=sentence.start()+match.start()
            _add(result,"TEXT-TABLE","前后矛盾",source,[_cell(table,i,c) for c in (cols[1],cols[0],cols[2])],
                 f"{group}在正文中为 {stated}/{base}（{value}%），所引表 {refs[0]} 同组为 {num}/{base}（{rate}%）。"
                 f"同一分母下的{metric}人数及百分比不同。")

def check_cohort_audit(doc,tables=()):
    result=CheckResult("AI20")
    by_table=_tables(doc,tables,result)
    claims=defaultdict(list)
    previous=None
    for u in doc.units:
        if (u.unread or u.kind!=KIND_PARAGRAPH or _EXCLUDE.search(u.text) or
            re.search(r"文献|示例|模板|方案设计|病例报告表",u.section or "")):
            previous=None
            continue
        if "组" in u.text:
            _tally(u,u,result)
            if previous and previous.section==u.section and u.page-previous.page in (0,1):
                _tally(previous,u,result)
        _observation_flow(u,None,result)
        if previous and not _KEPT.search(previous.text):
            _observation_flow(previous,u,result)
        previous=u
        if "/" in u.text or "／" in u.text:
            for match in _BOUNDS.finditer(u.text):
                label=re.sub(r"\s+","",u.text[max(0,match.start()-28):match.start()])
                if (not _PATIENTS.search(label) or _NOT_COUNT.search(label) or label.endswith(("/","／"))):
                    continue
                n,d=int(match["num"]),int(match["den"])
                if n>d>0:
                    _add(result,"SUBSET","计算错误",_quote(u,match),[],
                         f"按文内人数分数 {n}/{d}，分子超过分母。请核对人数、重复事件与分母口径。")
        _compare_table(u,by_table,result)
        for m in _ANALYSIS.finditer(u.text):
            label=_ANALYSIS_LABELS.get(m[1],m[1].upper())
            start=max(u.text.rfind(c,0,m.start()) for c in "。；;\n")+1
            window=u.text[max(0,start):m.end()]+re.split(r"[。；;\n]",u.text[m.end():m.end()+120],1)[0]
            # Adjacent values can have different arm/date qualifiers on either side of a comma.
            # Only compare declarations that stand on their own.
            if len(window)>250 or len(list(_ANALYSIS.finditer(window)))!=1:
                continue
            ctx=set(count_scope(u,*m.span()))
            ctx.difference_update({"符合方案","安全性分析集","全分析集"})
            if re.search(r"剔除|排除|修订|更正|调整|前期|后期|更新|另计|包含其中|其中|中期|再次|揭盲|锁库",window):
                continue
            ctx.update(_identity(window))
            ctx.update(_identity(u.section or ""))
            claims[label,tuple(sorted(ctx))].append((int(m[2]),u,m))
    for (label,_),entries in claims.items():
        if len({n for n,_,_ in entries})<2:
            continue
        total,unit,m=entries[0]
        n,u,other=next((x for x in entries if x[0]!=total))
        _add(result,"ANALYSIS-SET","前后矛盾",_quote(unit,m),[_quote(u,other)],
             f"同一分析集 {label} 的人数分别写为 {total} 与 {n}，请核对人群定义、版本及截止日。")
    return result
