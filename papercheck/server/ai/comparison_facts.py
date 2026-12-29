"""Local cross-report counts and explicitly stated participant dispositions.

Extraction needs only the previous heading and an unfinished exclusion clause.
The caller owns document identity, selection, receipts and source verification.
"""
from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import re

from ..material_read import _CODE, _codes, _ids, _key
from .material_facts import (
    _EXCLUDE, _NON_SUBJECT, _PEOPLE, _PREFIX_UNIT, _VALUE, _compact, _count_name, _measurement, _scope,
)
from .subject_audit import _NOT_ACTUAL, _SETS, _TOKEN


_DATE = re.compile(r"(?:(?:[12]\d{3}年)?\d{1,2}月(?:\d{1,2}[日号]?|底|末)?|[12]\d{3}[-./]\d{1,2}(?:[-./]\d{1,2})?)")
_CUTOFF = re.compile(r"(?:截至|截止|数据截点|锁库日|统计时点)(?:至|到|日期|日|为|是|:)*")
_ISSUE = re.compile(r"签发|签署|出具日期|报告日期|版本日期|修订日")
_HEADING = re.compile(r"(?:摘要|结果|研究结果|分析结果|讨论|结论|总体|合计|总计|受试者去向)[:。]?")
_SET = re.compile(r"分析集|分析人群|纳入分析|进入分析|有效样本")
_FLOW = re.compile(r"表观清除率|清除率|(?<![a-z])cl(?:/f|h|r)?(?![a-z0-9_-])")
_BARE = re.compile(
    r"(?:人数|例数|受试者数|入组数?|纳入数?|入选|筛选数?|完成数?|脱落数?|排除数?|剔除数?|"
    r"分析集|fas|pps|itt|ss|pks|观测数|记录数|清除率|cl(?:/f|h|r)?)"
    r"(?:共计?|合计|总计|为|是|有|[:=()|]|n)*$")
_UNSAFE = re.compile(r"未(?:被)?排除|未剔除|未进入|未完成|未达到|并非|并未|不仅|不只|不含|假如|原为|更正前|修正前|人次|例次")
_EXCLUDED = re.compile(r"排除|剔除")
_ONLY = re.compile(r"(?:仅|只)(?:有|共|计)?(?:排除|剔除|\d+(?:例|人|名|位).{0,10}(?:排除|剔除))")
_REST = re.compile(r"(?:其余|剩余|余下)(?:\d+(?:例|人|名|位))?(?:受试者|患者|人员|病例|人)?"
                   r"(?:均|全部|全都|悉数|都)+(?:被|已)?(?:进入|纳入|计入|入|属于)")
_AMBIGUOUS = "研究号待确认"
_ANALYSIS = "分析集人数"
_ENROLLED = "入组人数"
_EXCLUSION = "排除人数"
_LINK = "去向说明"
_CLAUSES = re.compile(r"，|(?<!\d),|,(?!\d{3}(?!\d))|(?<=[例人名位])(?:、|(?=其余|剩余|余下))")
_METRIC = re.compile(r"入组|入选|纳入|完成|脱落|筛查|筛选|随机|退出|失访|排除|剔除|建模|分析|"
                     r"受试者|人数|例数|观察|采样|采血|观测|记录|样本|清除率|共|合计|总计|[a-z]")


def _study(text):
    normalized = _key(text)
    ids = _ids(normalized) | _codes(normalized)
    return next(iter(ids)) if len(ids) == 1 else "?" if ids else ""


def _without_id(text):
    # Preserve a separator where a study identifier preceded a group or CL.
    return _compact(_CODE.sub("|", _key(text))).replace("研究编号|", "|").replace("试验编号|", "|")


def _cutoff(text):
    if not _CUTOFF.search(text):
        return ""
    dates = set()
    for marker in _CUTOFF.finditer(text):
        date = _DATE.match(text, marker.end())
        if not date:
            return "?"
        parts = [str(int(n)) for n in re.findall(r"\d+", date[0])]
        dates.add("-".join(parts) + ("月底" if date[0].endswith(("底", "末")) else ""))
    return next(iter(dates)) if len(dates) == 1 else "?"


def _conditions(text):
    # Mask quantities first: otherwise 入组118 and 完成研究105 become 组118
    # and 研究105, creating a different scope for each displayed count.
    clean = re.sub(r"\d+(?:\.\d+)?(?:例|人|名|位|条|份)", "|", _DATE.sub("", text))
    clean = re.sub(r"(入组|分组|完成研究|完成试验)(?=\d)", r"\1|", clean)
    clean = re.sub(r"(?:研究|试验)(?=[甲乙丙丁a-z]\d?组)", "|", clean)
    labels = _scope(clean)
    for group in re.finditer(r"([甲乙丙丁a-z])(?:、|及|和|与)([甲乙丙丁a-z])组", clean):
        labels.update(part + "组" for part in group.groups())
    if re.search(r"(?<![a-z])clh(?![a-z])", text):
        labels.add("肝")
    if re.search(r"(?<![a-z])clr(?![a-z])", text):
        labels.add("肾")
    labels.update(re.findall(r"第[一二三四五六七八九十\d]+批(?:次)?", text))
    labels.update(re.findall(r"初筛|中期|期中|筛选期|治疗期|随访期", text))
    def canonical(label):
        if re.fullmatch(r"第?[1-9](?:阶段|周期|批|期)", label):
            number = int(label.removeprefix("第")[0])
            return "第" + "零一二三四五六七八九"[number] + label.removeprefix("第")[1:]
        return label.upper() if label.endswith("组") or label.startswith("队列") else label
    return sorted({canonical(x) for x in labels})


def _axis(label):
    if label.startswith("队列"):
        return "队列"
    for suffix in ("组", "阶段", "周期", "批次", "批", "期", "周", "天", "访视", "均值"):
        if label.endswith(suffix):
            return suffix
    return label


def _analysis(text):
    names = {_SETS[token] for m in _TOKEN.finditer(text) for token in m.groups() if token}
    if names:
        return next(iter(names)) if len(names) == 1 else "?"
    return "分析集" if _SET.search(text) else ""


def _source(row, field, ordinal, fragment):
    raw = str(field["value"] if field else row["text"])
    excerpt = raw.strip() if len(raw) <= 360 else fragment.strip()
    result = {"location": (field or {}).get("location") or row["location"], "excerpt": excerpt,
              "offset": raw.find(excerpt), "order": ordinal}
    if field:
        result.update(rowLocation=row["location"], label=field.get("label", ""))
    return result


def _base(context, source, analysis=""):
    study, cutoff = context.get("study", ""), context.get("cutoff", "")
    conditions = context.get("conditions", [])
    issues = []
    if not study or study == "?":
        issues.append(_AMBIGUOUS)
    if cutoff == "?" or (not cutoff and context.get("signed")):
        issues.append(("仅见签发或版本日期，" if context.get("signed") else "") + "统计时点待确认")
    version = context.get("dataVersion","")
    if version=="?":
        issues.append("数据版本待确认")
    if analysis == "?":
        issues.append("分析集待确认")
    for suffix in ("组", "阶段", "周期", "批"):
        if sum(label.endswith(suffix) for label in conditions) > 1:
            issues.append("人群或阶段待确认")
    if sum(label.startswith("队列") for label in conditions) > 1:
        issues.append("队列待确认")
    labels = [study if study and study != "?" else _AMBIGUOUS, *conditions]
    if cutoff:
        labels.append("截至" + cutoff)
    if version:
        labels.append("数据版本"+version)
    cohort = "、".join(labels)
    scope = cohort + ("、" + analysis if analysis else "")
    return dict(source, study=study, cutoff=cutoff, cohort=cohort, scope=scope, dataVersion=version,
                conditions="、".join(conditions), analysisSet=analysis, uncertainty="。".join(issues))


def _quantity(text, match, context, source, *, structured=False):
    before, after = text[:match.start()], text[match.end():]
    number, suffix = match["num"], match["unit"] or ""
    prefix = _PREFIX_UNIT.findall(before)
    before = _PREFIX_UNIT.sub("", before)
    unit = suffix or (prefix[0] if prefix else "")
    if not structured and not unit and not _BARE.search(before):
        return
    if after.startswith(("余", "多", "左右", "以上", "以下", "至", "-", "×", "÷", "倍", "~")):
        return
    local = before + "|" + after
    if _UNSAFE.search(text) or _EXCLUDE.search(local) or _NOT_ACTUAL.search(text):
        return
    if structured and re.search(r"年龄|性别|百分比|比率|占比|置信区间|受试者编号|(?:年龄|岁|%)\)", local):
        return
    if flow := _FLOW.search(before):
        bridge = re.sub(r"(?:几何|算术)?(?:平均值?|均值|中位数|中位值)", "", before)
        if not structured and not _BARE.search(bridge):
            return
        metric = "表观清除率" if flow[0] in ("cl/f", "表观清除率") else "清除率"
        result = _base(context, source, _analysis(local) or context.get("analysis", ""))
        shown = unit.replace("ml", "mL").replace("l/", "L/")
        result.update(metric=metric, value=number, unit=shown, dimension="flow")
        conversion = _measurement("CL", unit)
        if not conversion or (suffix and prefix and suffix != prefix[0]):
            result["uncertainty"] = "清除率单位或换算依据待确认"
        else:
            dimension, factor = conversion
            # The shared factor divides by rounded 1/60. All supported flow
            # conversions are terminating decimals in L/h.
            scale = factor.quantize(Decimal(".000001")).normalize()
            value = Decimal(number)
            result.update(dimension=dimension, normalizedUnit="L/h" + ("/kg" if dimension.endswith("/kg") else ""),
                          normalizedValue=str(value * scale), precision=str(Decimal(1).scaleb(value.as_tuple().exponent) * scale))
        return result

    amount = Decimal(number)
    if amount > 10 ** 10 or amount != int(amount):
        return
    analysis = _analysis(local)
    if not analysis and context.get("remaining") and re.fullmatch(r"(?:共计?|合计|总计|计|人数为?|结果为?)", before):
        analysis = context["remaining"]
    if unit in ("条", "次", "份", "个", "record", "records") or re.search(r"观测(?:条数|数)|记录数", local):
        metric = _count_name(local, unit) or "观测记录数"
        if not re.search(r"观测|记录|采样|采血|样本|records?", local):
            return
        dimension = "records"
    elif unit and not _PEOPLE.fullmatch(unit):
        return
    else:
        dimension = "people"
        if _EXCLUDED.search(local):
            metric, analysis = _EXCLUSION, ""
        elif _NON_SUBJECT.search(local) or re.search(r"发生|事件|不适|症状|不良|并发症|失访率|缺席",local):
            return
        elif analysis:
            # A count *within* the analysis population can be a completion or
            # withdrawal count. Retain the set as context, not as the metric.
            if re.search(r"脱落|退出|中途终止|失访|withdrawn|dropped",local):
                metric = "脱落人数"
            elif re.search(r"完成(?:试验|研究|随访)?|completed",local):
                metric = "完成人数"
            elif re.search(r"随机化|随机分组|随机分配",local):
                metric = "随机分组人数"
            elif re.search(r"其中|子集|亚组|接受|用药|服用|使用|发生|出现|反应|疗效|缓解|达到",local):
                return
            else:
                metric = _ANALYSIS
        else:
            metric = _count_name(local, unit)
            analysis = context.get("analysis", "")
            if analysis and (metric == "受试者总数" or not metric and re.fullmatch(
                    r"(?:共计?|总计|合计|数量|例数|人数|数值|为|n|[|:=])*", before)):
                metric = _ANALYSIS
            if not metric and (re.search(r"(?:共|合计|总计|总共|计)$", before) and unit):
                metric = "受试者总数"
            if not metric:
                return
    result = _base(context, source, analysis)
    result.update(metric=metric, value=str(int(amount)), unit=unit or ("人" if dimension == "people" else "条"),
                  dimension=dimension)
    if metric == "受试者总数":
        result["uncertainty"] = "人数所属的入组、完成或分析范围待确认"
    return result


def _data_version(raw):
    # A typesetting revision carries no data-version assertion.
    text = re.sub(r"(?:排版|版式|打印|格式)(?:修订|版本|版|稿)*[:：]?v?\d+(?:\.\d+)*", "", _compact(raw))
    versions = set(re.findall(r"(?<![a-z])(?:版本[:：]?v?|v)(\d+(?:\.\d+)*)(?![a-z\d])", text))
    return "V"+next(iter(versions)) if len(versions)==1 else "?" if versions else ""


def _switch_study(context, study):
    if not study or study==context.get("study"):
        return
    if context.get("study"):
        context.update(conditions=[], cutoff="", signed=False, analysis="", dataVersion="")
        context.pop("remaining",None)
    # A section may declare its stage, version or cutoff before the first ID.
    context["study"] = study


def _update(context, study, text, raw=""):
    _switch_study(context,study)
    if version := _data_version(raw):
        context["dataVersion"] = version
    if cutoff := _cutoff(text):
        context["cutoff"] = cutoff
    if _ISSUE.search(text):
        context["signed"] = True
    if conditions := _conditions(text):
        axes = {_axis(label) for label in conditions}
        context["conditions"] = sorted(conditions + [old for old in context.get("conditions", []) if _axis(old) not in axes])


def _table(row, state):
    fields = row["fields"]
    base = dict(state)
    descriptors = [row["text"]]
    for field in fields:
        label, value = _compact(field.get("label", "")), str(field["value"])
        if label in ("组别", "队列", "阶段", "研究编号", "截止日", "数据截止日"):
            descriptors.append(label + value)
    raw = " | ".join(descriptors)
    _update(base, _study(raw), _without_id(raw),raw)
    for field in fields:
        value = _compact(str(field["value"]))
        if not _VALUE.fullmatch(value):
            continue
        label = field.get("label", "")
        clean = _without_id(label)
        context = dict(base)
        _update(context, _study(label), clean,label)
        text = clean + "|" + value
        source = _source(row, field, state["order"], str(field["value"]))
        fact = _quantity(text, _VALUE.match(text, len(clean)+1), context, source, structured=True)
        if fact:
            yield fact


def _finish_exclusion(state, context, text, source):
    previous = state.pop("exclusion")
    destination = _analysis(text)
    if (destination and destination != "?" and _REST.search(text)
            and not (_UNSAFE.search(text) or _NOT_ACTUAL.search(text) or _EXCLUDE.search(text))):
        link = _base(context, source)
        if previous["cohort"] == link["cohort"] and not link["uncertainty"]:
            previous["destination"] = destination
            context["remaining"] = destination
            if (source["location"], source["excerpt"]) != (previous["location"], previous["excerpt"]):
                yield dict(link, metric=_LINK, value=destination, unit="", dimension="people", destination=destination)
    yield previous


def extract_segment(rows, state, *, final=False):
    """Return JSON facts and advance a JSON-serializable, per-manuscript cursor."""
    facts = []
    for row in rows:
        state["order"] = state.get("order", 0) + 1
        section = row.get("section") or ""
        if section != state.get("section", ""):
            if "exclusion" in state:
                facts.append(state.pop("exclusion"))
            clean = _without_id(section)
            state.update(section=section, conditions=[])
            _update(state, _study(section), clean,section)
            state["analysis"] = _analysis(clean)
        if row.get("fields"):
            if "exclusion" in state:
                facts.append(state.pop("exclusion"))
            facts.extend(_table(row, state))
            continue
        raw = row["text"]
        compact = _without_id(raw)
        if _HEADING.fullmatch(compact):
            state.update(conditions=[], analysis="")
        context = dict(state)
        for part in re.finditer(r"[^。；;！!？?\n]+", raw):
            sentence = part[0]
            for fragment in _CLAUSES.split(sentence):
                if not fragment.strip():
                    continue
                text = _without_id(fragment)
                study = _study(fragment)
                _update(context, study, text,fragment)
                source = _source(row, None, state["order"], fragment)
                if "exclusion" in state:
                    facts.extend(_finish_exclusion(state, context, text, source))
                candidates = []
                if _METRIC.search(text) or _TOKEN.search(text):
                    for match in _VALUE.finditer(text):
                        fact = _quantity(text, match, context, source)
                        if fact:
                            candidates.append(fact)
                if candidates or not _REST.search(text):
                    context.pop("remaining", None)
                if len(candidates) > 1:
                    for fact in candidates:
                        fact["uncertainty"] = "同一句有多个数值，指标与数值对应关系待确认"
                for fact in candidates:
                    if fact["metric"] == _EXCLUSION and not fact["uncertainty"] and _ONLY.search(text):
                        state["exclusion"] = fact
                    else:
                        facts.append(fact)
                _switch_study(state,study)
                if context.get("dataVersion") and not candidates:
                    state["dataVersion"] = context["dataVersion"]
                if _ISSUE.search(text):
                    state["signed"] = True
                if not candidates and len(text) <= 100 and not _NOT_ACTUAL.search(text):
                    if analysis := _analysis(text):
                        context["analysis"] = analysis
                    if _REST.search(text):
                        continue
                    if _CUTOFF.search(text) and not re.search(r"入组|纳入|完成|排除", text):
                        state["cutoff"] = context["cutoff"]
                    if compact.rstrip(":。") != text.rstrip(":"):
                        # An explicit qualifier before the next sentence can
                        # scope a statement within this paragraph, not the next.
                        continue
                    if analysis:
                        state["analysis"] = analysis
                    if _conditions(text) and not re.search(r"入组|排除|纳入|完成", text):
                        state["conditions"] = context["conditions"]
            # Inherit only an introductory qualifier, never another
            # measurement's population, from the preceding sentence.
            local = dict(state)
            preceding = _without_id(sentence)
            if not _VALUE.search(re.sub(r"第[一二三四五六七八九十0-9]+阶段","",preceding)) and len(preceding)<=100:
                if _conditions(preceding):
                    local["conditions"] = context.get("conditions",[])
                if _analysis(preceding):
                    local["analysis"] = context.get("analysis","")
            context = local
    if final and "exclusion" in state:
        facts.append(state.pop("exclusion"))
    return facts


def _member(fact):
    return fact.get("taskId") or fact.get("reportPath")


def _ordered(facts):
    return sorted(facts, key=lambda f: (f.get("reportPath", ""), f.get("order", 0),
                                        f["location"], f.get("offset", 0), f["metric"]))


def _entry(key, reason, evidence, conflict=False):
    return dict(key=key, severity="Error" if conflict else "Warning", reason=reason, evidence=_ordered(evidence))


def _direct(key, facts):
    first = facts[0]
    metric = first["metric"]
    display = {}
    per_member = defaultdict(set)
    low = high = None
    for f in facts:
        value = f["value"]
        unit = f["unit"]
        if "normalizedValue" in f:
            center, radius = Decimal(f["normalizedValue"]), Decimal(f["precision"]) / 2
            low = center - radius if low is None else max(low, center - radius)
            high = center + radius if high is None else min(high, center + radius)
            display[value, unit] = f"{value} {unit}（换算为 {center:f} {f['normalizedUnit']}）"
            value = center
        else:
            display[value] = min(display.get(value, f"{value} {unit}"), f"{value} {unit}")
        per_member[_member(f)].add(value)
    conflict = low >= high if low is not None else len(display) > 1
    values = "、".join(sorted(display.values()))
    reason = f"{first['scope']}的{metric}记载为 {values}。"
    if low is not None:
        reason += "按升与毫升、小时与分钟或秒换算，显示精度区间" + ("无共同交集。" if conflict else "相交。")
    if conflict:
        if any(len(values) > 1 for values in per_member.values()):
            reason += "其中同一主稿列有多个值。"
        reason += "同一口径的数值冲突，请核实原始记录。"
    else:
        reason += "同一口径数值一致。"
    return ("findings" if conflict else "agreements"), _entry(key, reason, facts, conflict)


def _route(key, enrolled, excluded, analyzed, links):
    evidence = enrolled + excluded + analyzed + links
    amounts = [{int(f["value"]) for f in group} for group in (enrolled, excluded, analyzed)]
    if (any(len(x) != 1 for x in amounts) or len({_member(f) for f in evidence}) < 2
            or not all(f.get("destination") for f in excluded)):
        return "pending", _entry(key, "去向待核。请确认同一批入组人数、唯一排除人数、其余全部进入的分析集及结果。", evidence)
    total, removed, observed = (next(iter(x)) for x in amounts)
    expected = total - removed
    conflict = expected != observed
    reason = (f"{enrolled[0]['scope']}仅排除 {removed} 人，其余全部进入{excluded[0]['destination']}。"
              f"{total} − {removed} ＝ {expected}，报告列 {observed} 人。")
    reason += "去向合计矛盾，请核对入组与分析集人数。" if conflict else "去向合计一致。"
    return ("findings" if conflict else "agreements"), _entry(key, reason, evidence, conflict)


_QUALIFIERS = {"study": "研究号", "dataVersion": "数据版本", "conditions": "阶段、组别或队列", "cutoff": "统计时点",
               "analysisSet": "分析集", "dimension": "量纲或分母"}


def compare_facts(facts):
    """Bucket once by comparable scope. Preserve every occurrence without pairing rows."""
    result = {"findings": [], "agreements": [], "pending": []}
    groups, uncertain = defaultdict(list), defaultdict(list)
    routes, links = defaultdict(list), defaultdict(list)
    qualifiers = defaultdict(set)
    for f in facts:
        metric = f["metric"]
        key = (f["cohort"], metric, f["analysisSet"], f["dimension"])
        if f["uncertainty"]:
            uncertain[key].append(f)
        elif metric in (_EXCLUSION, _LINK):
            (routes if metric == _EXCLUSION else links)[f["cohort"], f.get("destination", "")].append(f)
        else:
            groups[key].append(f)
            for field in _QUALIFIERS:
                qualifiers[metric, field].add(f[field])
    used = set()
    for (cohort, target), excluded in sorted(routes.items()):
        enrolled = (cohort, _ENROLLED, "", "people")
        analyzed = (cohort, _ANALYSIS, target or "分析集", "people")
        key = "|".join((cohort, "受试者去向", target))
        category, item = _route(key, groups.get(enrolled, []), excluded, groups.get(analyzed, []),
                                links.get((cohort, target), []))
        result[category].append(item)
        used.update((enrolled, analyzed))
    for identity, group in sorted(groups.items()):
        key = "|".join(identity)
        if len({_member(f) for f in group}) >= 2:
            category, item = _direct(key, group)
            result[category].append(item)
        elif identity not in used:
            f = group[0]
            differing = "、".join(label for field, label in _QUALIFIERS.items()
                                if len(qualifiers[f["metric"], field]) > 1) or "指标或计量对象"
            qualifier = f"（{f['normalizedUnit']}）" if "normalizedUnit" in f else ""
            reason = (f"{f['scope']}的{f['metric']}{qualifier}仅见于一份主稿。"
                      f"请按{differing}分开核对，待确认同口径出处。")
            result["pending"].append(_entry(key, reason, group))
    for identity, group in sorted(uncertain.items()):
        reason = "。".join(sorted({f["uncertainty"] for f in group})) + "。"
        result["pending"].append(_entry("|".join(identity) + "|待核", reason, group))
    return result
