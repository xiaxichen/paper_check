"""Compare explicit, local report facts with the user's assigned references.

Index by statistic, conditions and study. Never form all pairs of report and
reference rows. Ambiguous repeat values within one scope are left for review.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import PurePosixPath
import re

from ..material_read import _codes, _ids, _key
from .parameter_values import _factor
from .subject_audit import _NOT_ACTUAL, _SETS, _TOKEN


_NUMBER = r"(?:\d{1,16}(?:\.\d{1,14})?|\.\d{1,14})(?:e[+-]?\d{1,2})?"
_UNIT = (r"(?:[pnumk]?g(?:[·*∙⋅.]?(?:h|min|s))?(?:/m?l(?:[·*∙⋅](?:h|min|s))?)?"
         r"|m?l/(?:h|min|s)|公斤|千克|毫克|微克|克)(?:/kg)?(?:/(?:d|日|天|次))?")
_COUNT_UNIT = r"(?:人|例|位|名|条|份|次|个|subjects?|participants?|records?)"
_VALUE = re.compile(r"(?<![\d.\-<>≤≥±/])(?P<num>" + _NUMBER + r")(?![\d.]\d)"
                    rf"(?P<unit>{_UNIT}|{_COUNT_UNIT})?(?![a-z%/·*±~至\d]|[人例]次)")
_PREFIX_UNIT = re.compile(rf"[（(\[](?P<unit>{_UNIT}|{_COUNT_UNIT})[)）\]]")
_PEOPLE = re.compile(r"(?:人|例|位|名|subjects?|participants?)$")
_PERSON_TERM = re.compile(r"受试者|总例数|总人数|例数|人数|样本量|患者数|subjects?|participants?")
_COUNTS = {
    "入组人数": r"入组|纳入|入选|enrolled",
    "筛选人数": r"筛选|筛查|screened",
    "随机分组人数": r"随机化|随机分组|随机分配|randomi[sz]ed",
    "完成人数": r"完成(?:试验|研究|随访)?|completed",
    "脱落人数": r"脱落|退出|中途终止|失访|withdrawn|dropped",
    "建模人数": r"建模集|纳入建模|进入建模|建模人群|建模受试者",
    "分析集人数": r"最终分析集|分析集|纳入分析|分析人群|有效样本|进入分析",
}
_RECORDS = {
    "采样记录数": r"(?:采样|采血|采集|取样)(?:数据|观测)?记录",
    "浓度观测记录数": r"(?:浓度|血药浓度)(?:数据|观测|测定)?(?:记录|观测值|数据点)|浓度观测数",
    "观测记录数": r"观测记录|观测数据|记录数|记录总数|records?",
    "样本数": r"采样数|样本总数|样本数|血样数|采集样本",
    "采样时点数": r"采样时点|采血时点|采样时间点",
}
_AUC = r"auc(?:[_\(]?(?:0[-~](?:∞|inf|t|\d{1,3}h?)|tau|τ)\)?)?"
_MEASURE = re.compile(
    rf"(?<![a-z])(?:{_AUC}|cmax|cl/f|clint|clh|clr|cl)(?![a-z0-9/]|[-_]\d)|"
    r"表观清除率|清除率|峰浓度|最大血药浓度|体重(?!指数)|给药剂量|剂量(?!组)|用药量")
_ALIASES = {"表观清除率": "CL/F", "清除率": "CL", "clh": "CL", "clr": "CL",
            "峰浓度": "Cmax", "最大血药浓度": "Cmax", "cmax": "Cmax", "给药剂量": "剂量", "用药量": "剂量"}
_BRIDGE = re.compile(r"(?:的|之|实际|共|总计|合计|数量|总数|总量|人数|例数|数|受试者|病例|患者|"
                     r"了|为|是|达|有|包括|包含|入组|纳入|研究|试验|随访|数据|值|计|"
                     r"结果|报告|[:=|()\[\]]|n|observations?)*$")
_EXCLUDE = re.compile(
    r"约|计划|预设|预期|目标|预计|估算|估计需要|申请|拟(?:定|入组|纳入|给药)|将(?:入组|纳入)|"
    r"假设|例如|示例|大约|近似|可能|上下限|上限|下限|不少于|不超过|至多|至少|不低于|低于|高于|"
    r"增至|降至|变化|增量|差值|增长|降幅|范围|区间|置信|中间值|标准差|标准误|变异系数|"
    r"各组|每组|各有|分别|其中每|每人|每例|人均|人次|例次|除外|未纳入|未入组|未完成|"
    r"(?<!\d)[<>≤≥≈±%]|\d(?:[~至]|-(?=\d+\s*(?:人|例|名|mg|kg)))")
_NON_SUBJECT = re.compile(
    r"不良事件|不良反应|发生率|有效率|患病率|缓解|死亡|(?<!纳入)(?<!入组)病例数|疑似病例|异常|阳性|阴性|"
    r"筛选失败|筛查失败|排除|剔除|达标|复测|记录数|采样|浓度观测|采血|样本数|"
    r"样本量计算|已用药|用药人数|依从性|人数占比")
_CONDITIONS = re.compile(
    r"(?:高剂量|中剂量|低剂量|治疗|试验|实验|研究|观察|对照|安慰剂|干预|联合|"
    r"参比|受试|对照药|阳性|阴性|亚|[甲乙丙丁]|(?<![a-z])[a-z]\d?|\d+(?:\.\d+)?(?:mg|ug|g)?|[一二三四五六七八九十])组"
    r"|(?:[甲乙丙丁]|(?<![a-z])[a-z]\d?|\d+)队列"
    r"|(?:组别|组|队列|阶段|场景|情景|制剂|中心|试验|研究|方案|周期)(?:[甲乙丙丁一二三四五六七八九十]|[a-z]\d*|\d+)(?![a-z\d])"
    r"|第?[一二三四五六七八九十ivx\d]+(?:阶段|周期|期|周|天|次给药|访视)"
    r"|基线|给药前|给药后|治疗前|治疗后|单次|多次|重复|稳态|首剂|末剂|空腹|餐后|"
    r"儿童|(?<!完)成人|老年|男性|女性|健康|儿科|血清|血浆|全血|尿液|肝脏?|肾脏?|"
    r"静脉|口服|皮下|体外|体内|预测值?|预测|实测值?|观测值|模拟值|初始|优化后|"
    r"几何平均值?|几何均值|中位数|中位值|算术平均值?|算术均值|平均值?|均值|"
    r"游离|总浓度|每日|每次|每周|每月|qd|bid|tid|qid|"
    r"\d{4}[-./年]\d{1,2}[-./月]\d{1,2}日?|\d+(?:\.\d+)?(?:mg|ug)(?:/kg)?")
_NORMAL_SCOPE = {
    "肝脏": "肝", "肾脏": "肾", "实测值": "实测", "预测值": "预测",
    "观测值": "实测", "几何平均": "几何均值", "几何平均值": "几何均值",
    "算术平均值": "均值", "算术均值": "均值", "算术平均": "均值", "平均": "均值", "平均值": "均值",
    "中位值": "中位数", "实验组": "试验组",
}
_MASS = {"kg": Decimal("1000"), "g": Decimal(1), "mg": Decimal("0.001"),
         "ug": Decimal("0.000001"), "ng": Decimal("0.000000001")}
_UNIT_NAMES = {"毫克": "mg", "微克": "ug", "克": "g", "公斤": "kg", "千克": "kg"}


@dataclass(frozen=True, slots=True)
class _Fact:
    name: str
    scope: tuple
    dimension: str
    study: str
    amount: Decimal
    scale: Decimal
    display: str
    location: str
    excerpt: str
    qualifiers: tuple[str,...] = ()

    @property
    def key(self):
        # The generic subject count is compatible with enrollment only as a
        # warning. Screening, completion and analysis sets retain separate keys.
        metric = "入组人数" if self.name == "受试者总数" else self.name
        return metric, self.scope, self.dimension


def _compact(value):
    s = _key(value).replace("μ", "u").replace("−", "-")
    s = re.sub(r"(?<=\d),(?=\d{3}(?:\D|$))", "", s)
    return re.sub(r"\s+", "", s)


def _scope(s):
    labels = set()
    for code in _CONDITIONS.findall(s):
        if code.endswith("队列"):
            code = "队列" + code[:-2]
        elif code.startswith("组"):
            code = code.removeprefix("组别").removeprefix("组") + "组"
        labels.add(_NORMAL_SCOPE.get(code, code))
    return labels


def _count_name(context, unit):
    if unit in ("条", "份", "个", "次", "record", "records", ""):
        for metric, pattern in _RECORDS.items():
            if re.search(pattern, context):
                return metric
    if (unit and not _PEOPLE.fullmatch(unit)) or _NON_SUBJECT.search(context):
        return None
    sets = {_SETS[m[1]] for m in _TOKEN.finditer(context)}
    if sets:
        if len(sets) == 1:
            return next(iter(sets)) + " 人数"
        return None
    names = {metric for metric, pattern in _COUNTS.items() if re.search(pattern, context)}
    if len(names) > 1 and "入组人数" in names and re.search(r"纳入(?:建模|分析)", context):
        names.discard("入组人数")
    if len(names) == 1:
        return next(iter(names))
    if not names and _PERSON_TERM.search(context):
        return "受试者总数"
    return None


def _measurement(param, unit):
    if not unit:
        return None
    if param in ("剂量", "体重"):
        mass, _, denominator = unit.partition("/")
        if mass not in _MASS or (param == "体重" and denominator):
            return None
        return "mass/" + denominator.replace("天", "d").replace("日", "d"), _MASS[mass]
    if unit.startswith(("ng", "ug", "mg", "pg", "g")):
        unit = re.sub(r"([pnum]?g)(?:[.*∙⋅]?)(h|min|s)/", r"\1·\2/", unit)
        unit = re.sub(r"([pnum]?g)/(m?l)[·*∙⋅](h|min|s)", r"\1·\3/\2", unit)
    conversion = _factor(param, unit)
    expected = "exposure" if param.startswith("AUC") else "concentration" if param == "Cmax" else "flow"
    if conversion and conversion[0].removesuffix("/kg") == expected:
        return conversion
    return None


def _extract(before, after, number, suffix, *, structured, hint):
    """Resolve one displayed quantity. Leave ranges and competing labels unresolved."""
    local = before + after
    if _EXCLUDE.search(local):
        return
    if after.startswith(("余", "多", "左右", "以上", "以下", "至", "-", "×", "÷", "倍", "~")):
        return
    prefix = _PREFIX_UNIT.findall(before)
    if len(set(prefix)) > 1:
        return
    unit = suffix or (prefix[0] if prefix else "")
    before = _PREFIX_UNIT.sub("", before)
    context = before + after
    measures = list(_MEASURE.finditer(before))
    scope = _scope(context + "|" + hint)
    if measures:
        measure = measures[-1]
        if not structured and not _BRIDGE.fullmatch(
                _CONDITIONS.sub("", before[measure.end():])):
            return
        code = measure[0]
        if code in ("clh", "clr"):
            scope.add("肝" if code == "clh" else "肾")
        metric = _ALIASES.get(code, code.upper().replace("(", "").replace(")", "")
                              .replace("_", "").replace("INF", "∞"))
        unit = _UNIT_NAMES.get(unit, unit)
        if prefix and suffix and _UNIT_NAMES.get(prefix[0], prefix[0]) != unit:
            return
        conversion = _measurement(metric, unit)
        if not conversion:
            return
        dimension, scale = conversion
    else:
        if _NOT_ACTUAL.search(before + number + suffix + after):
            return
        if re.search(r"编号|编码|序号|日期|版本|比例|百分比|单价|费用", before[-10:]):
            return
        if not structured and not unit and not re.search(
                r"(?:人数|总数|例数|数目|记录数|样本量|分析集|受试者数?|纳入数?|入组数?|筛选数?|完成数?|脱落数?|退出数?|"
                r"fas|pps|itt|ss|pks)(?:为|共|合计|计|是|有|[:=|()])*$", before):
            return
        metric = _count_name(context, unit)
        # A sheet name may qualify a generic count. It must never turn a
        # different numeric column (age, sex code, date...) into a count.
        if metric == "受试者总数" or (structured and not metric and re.fullmatch(
                r"(?:合计|总计|全部|全体|总数|数量|数值|计数|n|count|人数)*", context)):
            metric = _count_name(hint + "|" + context, unit)
        if not metric:
            return
        dimension, scale = "count", Decimal(1)
    amount = Decimal(number)
    if dimension == "count" and (amount != int(amount) or amount > 10 ** 10):
        return
    shown = unit.replace("ml", "mL").replace("ug", "μg").replace("l/", "L/").replace("/l", "/L")
    yield metric, tuple(sorted(scope)), dimension, amount, scale, number + shown


def _values(row, hint):
    fields = row.get("fields") or []
    if fields:
        for field in fields:
            value = _compact(str(field.get("value", "")))
            match = _VALUE.fullmatch(value)
            if not match:
                continue
            for fact in _extract(_compact(field.get("label", "")), "", match["num"],
                                 match["unit"] or "", structured=True, hint=hint):
                yield fact, field.get("location") or row["location"]
        return
    for sentence in re.split(r"[。；;！？!?\n]", row["text"]):
        if not re.search(r"\d", sentence):
            continue
        normalized = _compact(sentence)
        lead = ""
        for clause in normalized.split(","):
            if len(clause) > 1500:
                continue
            # “A组，纳入118人” and “第一阶段，体重为65kg” keep their scope.
            prefix = _scope(clause)
            if prefix and not re.search(r"\d+(?:人|例|名|位|条|份)", clause) and not _MEASURE.search(clause):
                lead = "|".join(sorted(prefix))
            for m in _VALUE.finditer(clause):
                before, after = clause[:m.start()], clause[m.end():]
                if re.search(r"\d(?:[人例名位条份个]|mg|kg)", before):
                    continue
                for fact in _extract(before, after, m["num"], m["unit"] or "",
                                     structured=False, hint=hint + "|" + lead):
                    yield fact, row["location"]


def _qualifiers(text):
    """Carry explicit data-version and cutoff declarations into a matched pair."""
    compact = _compact(text)
    compact = re.sub(r"(?:排版|版式|打印|格式)(?:修订|版本|版|稿)*[:：]?v?\d+(?:\.\d+)*","",compact)
    values = {}
    versions = set(re.findall(r"(?<![a-z])(?:版本[:：]?v?|v)(\d+(?:\.\d+)*)(?![a-z\d])",compact))
    if versions:
        values["version"] = "版本" + (next(iter(versions)) if len(versions)==1 else "?")
    dates = set(re.findall(r"(?:截至|截止|数据截点|锁库日|统计时点)(?:至|到|日期|日|为|是|:)*"
                           r"((?:\d{4}[-./年])?\d{1,2}(?:[./月\-]\d{1,2}日?|月底|月末|月))",compact))
    if dates:
        values["cutoff"] = "截止" + (next(iter(dates)) if len(dates)==1 else "?")
    return values


def _study_ids(text):
    # Both a labelled study number and a bare protocol code in prose can
    # disambiguate an attachment. Quoted filenames are not study declarations.
    raw = _key(re.sub(r"[^\s《》「」()（）,，；。]+?\.(?:docx|pdf|xlsx)", "", text, flags=re.I))
    return _ids(raw) or _codes(raw)


def _heading_scopes(text):
    compact = _compact(text).strip("。:；; \t")
    if not compact or len(compact)>64:
        return set()
    rest = _CONDITIONS.sub("",compact)
    if rest.strip("|、,-/() "):
        return set()
    return _scope(compact)


def _merge_heading(previous, labels):
    def axis(value):
        if value.startswith("队列"):
            return "队列"
        for suffix in ("组","阶段","周期","期","周","天","访视","均值"):
            if value.endswith(suffix):
                return suffix
        return value
    axes = {axis(x) for x in labels}
    return labels | {x for x in previous if axis(x) not in axes}


def _facts(rows, path=""):
    stem = _key(PurePosixPath(path).stem)
    parsed = [_study_ids(row["text"]) for row in rows]
    studies = {key for values in parsed for key in values} or _codes(stem)
    initial = next(iter(studies)) if len(studies)==1 else ""
    current = initial
    section, qualifiers, sheet = set(), {}, ""
    for row,explicit in zip(rows,parsed):
        text = row["text"]
        this_sheet = row["location"].rsplit("!",1)[0] if "!" in row["location"] else ""
        if this_sheet!=sheet:
            sheet,qualifiers,section,current = this_sheet,{},set(),initial
        if len(explicit)>1:
            current,section,qualifiers = "",set(),{}
            continue
        if explicit and not row.get("fields") and len(text)<=120:
            new = next(iter(explicit))
            if current and new!=current:
                section,qualifiers = set(),{}
            current = new
        study = next(iter(explicit),current)
        labels = _qualifiers(text)
        if not row.get("fields") and len(text)<140 and labels and not re.search(r"\d\s*(?:人|例|名|位|条)",text):
            qualifiers.update(labels)
        if not row.get("fields") and not this_sheet:
            if heads := _heading_scopes(text):
                section = _merge_heading(section,heads)
                continue
            if re.fullmatch(r"(?:摘要|研究目的|研究结果|结果|讨论|结论|总体|合计|总计)", _compact(text).strip(":。")):
                section = set()
        if not re.search(r"\d",text) or (len(studies)>1 and not study):
            continue
        prefix = re.split("[。；;]",text,maxsplit=1)
        local = _merge_heading(section,_heading_scopes(prefix[0])) if len(prefix)>1 else section
        hint = stem + "|" + "|".join(sorted(local))
        if path and this_sheet:
            hint += "|" + _compact(this_sheet)
        for (name, scope, dimension, amount, scale, display), location in _values(row,hint):
            guard = tuple(sorted({**qualifiers,**labels}.values()))
            yield _Fact(name, scope, dimension, study, amount, scale, display, location, text,guard)


def _index(rows, path="", wanted=None):
    groups = defaultdict(dict)
    for fact in _facts(rows, path):
        key = fact.key
        if wanted is not None and key not in wanted:
            continue
        group = groups[key]
        if fact.study not in group:
            group[fact.study] = fact
        else:
            old = group[fact.study]
            if old and (old.qualifiers!=fact.qualifiers or not _agree(old, fact)):
                group[fact.study] = None
    return groups


def _agree(left, right):
    a, b = left.amount * left.scale, right.amount * right.scale
    if a == b:
        return True
    if left.dimension == "count":
        return False
    if abs(a - b) < Decimal("1e-20") * max(abs(a), abs(b)):
        return True
    # Respect the less precise display after unit conversion. Count equality
    # always requires the same integer.
    for coarse, other in ((left, right), (right, left)):
        place = Decimal(1).scaleb(coarse.amount.as_tuple().exponent)
        converted = other.amount * other.scale / coarse.scale
        try:
            if converted.quantize(place, rounding=ROUND_HALF_UP) == coarse.amount:
                return True
        except InvalidOperation:
            pass
    return False


def _finding(left, right, path):
    strict = (left.dimension == "count" and left.name == right.name != "受试者总数"
              and left.study and left.study == right.study)
    scope = [token.upper() if token.endswith("组") else token for token in left.scope]
    if left.study and left.study == right.study:
        scope.insert(0, "研究 " + left.study)
    prefix = "、".join(scope) + "的" if scope else ""
    if left.name == right.name:
        reason = f"{prefix}{left.name}在报告中为 {left.display}，在关联材料中为 {right.display}。"
    else:
        reason = f"报告记载{prefix}{left.name}为 {left.display}，关联材料记载{right.name}为 {right.display}。"
    if left.scale != right.scale:
        converted = right.amount * right.scale / left.scale
        unit = re.sub(r"^" + _NUMBER, "", left.display)
        reason += f"后者按报告单位换算为 {converted:.10g} {unit}。"
    if left.dimension == "count":
        reason += "请核对同一试验的统计范围及原始记录。" if strict else "请确认两处采用的人群范围、统计时点及数据版本。"
    else:
        reason += "请核对两处的计算口径、单位和数据版本。"
    return {"sourceId": left.location, "path": path, "location": right.location,
            "excerpt": right.excerpt, "reason": reason, "severity": "Error" if strict else "Warning"}


def paired_values(main_rows, references):
    """Yield comparable pairs, including agreements for a later full recheck."""
    main = _index(main_rows)
    if not main:
        return
    for ref in references:
        path = ref["path"]
        evidence = _index(ref["rows"], path, main)
        for key, candidates in evidence.items():
            reports = main[key]
            for study, right in candidates.items():
                if not right:
                    continue
                left = reports.get(study)
                if study not in reports and len(reports) == len(candidates) == 1:
                    only = next(iter(reports))
                    if not study or not only:
                        left = reports[only]
                if left:
                    a = {q[:2]:q for q in left.qualifiers}
                    b = {q[:2]:q for q in right.qualifiers}
                    if any(a[k]!=b[k] for k in a.keys() & b.keys()) or any(
                            "?" in q for q in (*left.qualifiers,*right.qualifiers)):
                        continue
                    yield left, right, path, _agree(left, right)


def compare_rows(main_rows: list[dict], references: list[dict]) -> list[dict]:
    """Return one exact row and source location per unambiguous disagreement."""
    return [_finding(left,right,path) for left,right,path,agrees in paired_values(main_rows,references)
            if not agrees]


def value_scope(left, right, path):
    """Logical identity excludes the value, assigned finding ID and physical row."""
    return {"rule":"MATERIAL-VALUE", "path":path, "metric":left.name, "otherMetric":right.name,
            "study":left.study, "otherStudy":right.study,"scope":list(left.scope),
            "dimension":left.dimension, "qualifiers":[list(left.qualifiers),list(right.qualifiers)]}
