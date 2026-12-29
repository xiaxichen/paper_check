"""AI21：按本稿明示的条件核对清除率换算、预测比值和全称达标结论。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
import re

from .ai04_numeric import ParsedTable
from .ai10_ppk import (_DIRECTION_RE, _QUANTITY_RE, _calculate_ratio, _is_reference_section,
                       _ratio_direction, identify_report_type)
from .findings import CheckResult, make_finding, make_source
from .parameter_values import quantities
from .units import (DocumentText, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH,
                    KIND_TABLE_CAPTION, KIND_TABLE_ROW, TextUnit)


_WIDTH = str.maketrans("０１２３４５６７８９．％＝／：［］−Ｌｍｈｉｎ", "0123456789.%=/:[]-Lmhin")
_NUMBER = r"(?:[1-9]\d{0,2}(?:,\d{3}){1,2}|\d{1,9})(?:\.\d{1,9})?"
_END = r"(?!\d|[.,]\d|[eE][+-]?\d|\s*(?:[%±×*/÷~～–—]|[至到-]\s*\d))"
_BREAK = re.compile(r"[。；;！？!?\n]|\.(?!\d)")
_EXAMPLE = re.compile(r"例如|示例|举例|假设|假定|勘误|误写|更正|原稿|旧版|已修订|假如|示意|for example|hypothetical", re.I)
_METRIC = re.compile(
    r"(?<![A-Za-z])(?:AUC(?:\s*(?:0\s*[-–~]\s*(?:\d+|∞|inf|t)|τ|inf|last))?|Cmax|Cmin|"
    r"Tmax|CL(?:/F)?|T1/2)(?![A-Za-z\d])|(?:肝|肾|表观)?清除率|峰浓度|达峰时间|半衰期", re.I)
_SCOPE = re.compile(
    r"(?:模型(?:版本)?|版本|研究|试验|场景|情景|队列|制剂|人群|药物|中心|模型编号)"
    r"\s*(?:号|为)?[:：]?\s*(?:[A-Z]\d*(?:\.\d+)*(?![A-Z])|\d+(?:\.\d+)*|[甲乙丙丁一二三四五六])|"
    r"(?<![a-z0-9])(?:v|S)\s*[-_]?\d+(?:\.\d+)*|(?:[A-Z甲乙丙丁]|对照|试验|安慰剂|[高中低]剂量)组|"
    r"儿童|老年|成人|青年|健康|患者|男性|女性|肝功能|肾功能|血清|血浆|全血|尿液|空腹|餐后|静脉|口服|"
    r"单次给药|多次给药|重复给药|稳态|首剂|末剂|游离|母药|代谢物|第\s*\d+\s*(?:周|日|天|周期)|"
    r"(?<![\d.])(?:\d+(?:\.\d+)?)\s*(?:mg|μg|ug)(?:/kg)?(?![A-Za-z/·])|"
    r"(?:model|version|scenario|cohort|group|study)\s+(?:[a-z]\d*|\d+)(?:\.\d+)*(?![a-z0-9])|"
    r"\b(?:healthy|patients?|adults?|elderly|children|pediatric|fasted|fed|oral|intravenous|plasma|serum)\b", re.I)
_SPECIAL = re.compile(
    r"敏感性|候选|备选|初始|起始|基础模型|基准模型|替代模型|优化前|优化后|重新拟合|模型更新|修订|"
    r"不同(?:模型|人群|队列|场景|情景)|未(?:采用|使用|基于)相同|并非同一|另(?:一|外)|其他人群|"
    r"单独分析|归一|标准化|校正|调整|仅供参考|仅作参考|约数|"
    r"体重|体表面积|公斤|每千克|kg|BSA\b|m[²2]|分位|中位数|几何均值|算术均值|"
    r"sensitivity|candidate|baseline model|initial|alternative|normalized|normalised|adjusted|"
    r"allometric|weight|geometric mean|arithmetic mean|median|different (?:model|population)", re.I)


def _scope(text: str) -> frozenset[str]:
    return frozenset(re.sub(r"\s+", "", x).casefold() for x in _SCOPE.findall(text))


def _metrics(text: str) -> set[str]:
    return {re.sub(r"\s+", "", x).upper().replace("–", "-").replace("~", "-")
            for x in _METRIC.findall(text)}


def _decimal(value: str) -> Decimal:
    return Decimal(value.replace(",", ""))


def _half(value: Decimal) -> Decimal:
    return Decimal("0.5").scaleb(value.as_tuple().exponent)


@dataclass(frozen=True)
class _Sentence:
    unit: TextUnit
    start: int
    text: str

    def quote(self, note: str, begin=0, end=None, focus=None) -> tuple[dict, ...]:
        """原句按原始行切回，主锚点落到被核对的数字，关联锚点保留其余原文。"""
        u = self.unit
        a, b = self.start + begin, self.start + (len(self.text) if end is None else end)
        target = self.start + focus if focus is not None else a
        lines = u.sub_lines if len(u.sub_lines) > 1 and " ".join(u.sub_lines) == u.text else (u.text,)
        parts, pos = [], 0
        for line in lines:
            left, right = max(a, pos), min(b, pos + len(line))
            pos += len(line) + 1
            if left < right:
                main = left <= target < right
                ref = dict(u.to_source(excerpt=u.text[left:right], note=note), offset=target if main else left)
                parts.insert(0 if main else len(parts), ref)
        return tuple(parts)


def _finding(rule: str, reason: str, evidence: tuple[dict, ...]):
    source, *related = evidence
    return make_finding(
        direction="AI21", rule_id=f"AI21-{rule}",
        local_id=f"AI21-{rule}-{source['unitId']}-{source.get('offset', 0)}",
        severity="Error", min_tier="relaxed",
        category="结论与明细" if rule == "ACCEPTANCE-ALL" else "计算错误",
        source=source, related=related, reason=reason,
    )


# 用 mL/h 的整倍数比较，避免 h 与 min 的循环小数影响舍入边界。
_FLOW = (r"(?:(?-i:m?[Ll])\s*(?:/\s*(?:min|hr|h)|[·⋅∙*]\s*(?:min|hr|h)\s*(?:-1|⁻¹))|"
         r"(?:毫升|升)\s*/\s*(?:小时|分钟))")
_FLOW_VALUE = re.compile(rf"(?<![+\-\d.,])(?P<n>{_NUMBER})\s*(?P<u>{_FLOW})"
                         r"(?![A-Za-z0-9]|[\s]*(?:[/·⋅∙*×±%~～–—]|[-至到]\s*\d))", re.I)
_CL = re.compile(r"(?<![a-z0-9_/])(?:表观清除率|清除率|TVCL|CL\s*/\s*F|CL|(?:apparent )?clearance)"
                 r"(?![A-Za-z0-9/])(?:\s*[（(]\s*(?:TVCL|CL(?:\s*/\s*F)?)\s*[)）])?", re.I)
_CL_IGNORE = re.compile(
    r"肌酐|内在|肝清除|肾清除|器官清除|透析|肾小球|非肾|预测值?|实测值?|观测值?|个体|"
    r"上限|下限|区间|范围|置信|比值|截断|取整|近似|约|大概|左右|接近|≈|血流|流量|流速|输注|输液|"
    r"renal|hepatic|creatinine|individual|observed|predicted|range|interval|approx|about|roughly|blood flow|infusion", re.I)
_CONVERT = re.compile(r"换算|折合|折算|相当于|等于|即为?|对应|等效|equivalent|convert(?:ed)?|same population", re.I)
_TYPICAL = re.compile(r"典型|TVCL|typical", re.I)
_ELLIPTIC = re.compile(
    r"\s*(?:按(?:相同|同一)人群)?(?:该值|该参数|其)?(?:单位换算|换算|折算|折合|相当于|等于|即|equivalent to|converted to)"
    r"(?:后)?(?:为|是|成|=|:)?\s*", re.I)


def _flow(unit: str) -> tuple[str, int]:
    compact = re.sub(r"\s+", "", unit.replace("毫升", "mL").replace("升", "L").replace(
        "小时", "h").replace("分钟", "min")).casefold()
    ml, minute = compact.startswith("m"), "min" in compact
    return (("mL" if ml else "L") + ("/min" if minute else "/h"),
            (1 if ml else 1000) * (60 if minute else 1))


def _conversion(left: str, lu: str, right: str, ru: str) -> str | None:
    a, b = _decimal(left), _decimal(right)
    label_a, factor_a = _flow(lu)
    label_b, factor_b = _flow(ru)
    if a <= 0 or b <= 0 or factor_a == factor_b:
        return None
    if abs(a * factor_a - b * factor_b) <= _half(a) * factor_a + _half(b) * factor_b:
        return None
    converted = a * factor_a / factor_b
    display = format(converted, ".12g")
    if "." in display and "e" not in display:
        display = display.rstrip("0").rstrip(".")
    relation = "=" if Decimal(display) * factor_b == a * factor_a else "≈"
    return (f"按 1 L = 1000 mL、1 h = 60 min 换算，同一清除率的 {left} {label_a} "
            f"{relation} {display} {label_b}。原文另列为 {right} {label_b}，"
            "计入两处的显示精度后仍有差异。请核对单位及换算结果。")


@dataclass(frozen=True)
class _Clearance:
    sentence: _Sentence
    value: re.Match
    parameter: str

    def ref(self, note: str) -> tuple[dict, ...]:
        return self.sentence.quote(note, focus=self.value.start("n"))


def _clearance_points(s: _Sentence, previous: _Clearance | None):
    if _CL_IGNORE.search(s.text):
        return []
    hits, prefix, parameter = [], 0, ""
    for m in _FLOW_VALUE.finditer(s.text):
        before = s.text[prefix:m.start()]
        labels = list(_CL.finditer(before))
        if len(labels) == 1:
            label = labels[0]
            if not re.fullmatch(r"\s*+(?:的?典型值|估计值)?\s*+(?:为|是|=|:|was|is|of|换算为|折合为)?\s*", before[label.end():], re.I):
                return []
            parameter = "CL/F" if re.search(r"表观|apparent|/\s*F", label[0], re.I) else "CL"
        elif not labels and previous and not parameter and _ELLIPTIC.fullmatch(before):
            parameter = previous.parameter
        # 缺省参数名只允许纯换算短语或括号内的第二种单位。其间若有新名词则放弃配对。
        elif labels or not parameter or not (_ELLIPTIC.fullmatch(before.lstrip("，,（( "))
                                             or re.fullmatch(r"\s*[（(=]\s*", before)):
            return []
        hits.append(_Clearance(s, m, parameter))
        prefix = m.end()
    return hits


def _covered_parameter(a: _Clearance, b: _Clearance) -> bool:
    """AI11 已在 PBPK 稿中比较同一参数、量纲和条件的两处原赋值。"""
    keys = []
    for point in (a, b):
        offset = point.sentence.start + point.value.start("n")
        prior = next((v for v in quantities(point.sentence.unit) if v.offset == offset), None)
        if not prior:
            return False
        keys.append((prior.parameter, prior.dimension, prior.scope))
    return keys[0] == keys[1]


def _check_conversion(a: _Clearance, b: _Clearance, legacy: bool):
    one, two = a.sentence.text, b.sentence.text
    if a.parameter != b.parameter:
        return None
    if a.sentence is not b.sentence:
        if not _ELLIPTIC.fullmatch(two[:b.value.start()]) and (
                _scope(one) != _scope(two) or bool(_TYPICAL.search(one)) != bool(_TYPICAL.search(two))):
            return None
        if not (_CONVERT.search(two) or all(re.search(r"最终模型|final model", t, re.I) for t in (one, two))):
            return None
        evidence = b.ref("换算后的清除率") + a.ref("清除率原值")
    else:
        between = one[a.value.end():b.value.start()]
        if _scope(between) or not (_CONVERT.search(between) or re.fullmatch(r"\s*[（(=]\s*", between)):
            return None
        evidence = b.ref("清除率及换算值")
    reason = _conversion(a.value["n"], a.value["u"], b.value["n"], b.value["u"])
    if reason and not (legacy and _covered_parameter(a, b)):
        return _finding("CLEARANCE-UNIT", reason, evidence)
    return None


# 预测量、实测量及商分别匹配。先移走除式，防止把分母后面的数字误读成实测量。
_ASSIGN = r"\s*(?:(?:为|是|等于|=|:|was|is|of)\s*)?"
_GIVEN = re.compile(rf"\s*+(?:的)?(?:比值|倍数误差|ratio)?{_ASSIGN}(?P<n>{_NUMBER}){_END}"
                    r"(?![a-z]|[\s]*(?:ng|mg|μg|mL|L/))", re.I)
_FOLD = re.compile(rf"(?:倍数误差|fold error){_ASSIGN}(?P<n>{_NUMBER}){_END}", re.I)
_RAW_VALUE = re.compile(
    rf"(?:{_METRIC.pattern}\s*)?(?P<name>预测值?|实测值?|观测值?|(?:predicted|observed)(?: value)?)"
    rf"\s*+(?:{_METRIC.pattern})?{_ASSIGN}(?P<n>{_NUMBER}){_END}"
    r"(?:\s*(?P<u>(?!and\b|with\b)[A-Za-zμµ][A-Za-zμµ\d/·*⋅∙²⁻¹-]*))?", re.I)
_DEFINITION = re.compile(r"定义|计算方式|计算公式|比值方向|分子|按下式|defined|definition|calculated as", re.I)
_OTHER_RATIO = re.compile(r"合用|单用|联合用药|绝对(?:倍数)?误差|平均倍数|均方|误差范围|差值|变化率|"
                          r"区间估计|相对误差|倒数|反向|对数|AAFE|GMFE|absolute fold|mean fold|reciprocal", re.I)
_MULTIPLE = re.compile(
    r"不同|分别|各自|另一|而|但|对比|相比|混合|(?:组|队列|场景|情景)[^，,]{0,16}[，,].{0,30}(?:组|队列|场景|情景)", re.I)
_LIMIT = re.compile(rf"(?<![a-z\d.,/\-–—])(?P<low>{_NUMBER})\s*(?:至|到|[-~～–—,，]|to|and)\s*"
                    rf"(?P<high>{_NUMBER}){_END}", re.I)
_CRITERION = re.compile(r"规定|预设|预先|事先|界定|要求|验收|可接受|接受(?:域|区间|标准|范围)|"
                        r"(?:合格|判定)(?:区间|标准|范围)|(?:应|需|须)(?:在|位于|处于|落在|落入)|"
                        r"predefined|pre[- ]?specified|acceptance|must be", re.I)
_PASS = re.compile(
    r"(?:结果(?:显示|表明)|可见|因此|综上)?(?:上述|以上|所列)?(?:所有|各项|全部|各个|各|两项)?(?:的)?"
    r"(?:(?:模型|药代动力学|药代|PK)?(?:预测|评价|评估|验证)?(?:指标|参数|预测值|预测结果)?(?:的)?(?:比值|倍数误差)?)?"
    r"(?:均|都|皆|一律|全部|全都)?(?:已|完全)?"
    r"(?:达标|通过(?:验收|评估)?|合格|可接受|(?:符合|满足)(?:本稿|本研究|预设|规定|接受|验收|可接受|评价)*(?:条件|要求|标准|范围)|"
    r"(?:在|处于|落在|落入|位于)(?:本稿|本研究|预设|规定|接受|验收|可接受|评价|的)*(?:区间|范围|接受域)内)|"
    r"all\s+(?:(?:predicted|evaluation|prediction|model)\s+)?(?:metrics|parameters|ratios)"
    r"\s+(?:passed|met (?:the )?(?:acceptance )?criteria|(?:were )?within (?:the )?"
    r"(?:(?:predefined|prespecified|acceptance) )?(?:range|limits)|were acceptable)", re.I)
_EXCEPTION = re.compile(
    r"不|未|无|否|并非|仅|除(?!以)|部分|其余|其他|少数|多数|大多|个别|之外|例外|可能|预计|有望|拟|若|假如|"
    r"应当|应在|须|必须|需要|尚待|参考|文献|常用|通常|建议|置信|可信|CI\b|如果|希望|目标|计划|"
    r"期望|假定|历史|以往|既往|原标准|才(?:能|可)|的比例|达标率|通过率|合格率|条件下|"
    r"\b(?:not|none|except|some|only|most|should|may|if|would|must|typically|expected|previous)\b", re.I)
_UNSET = re.compile(r"未(?:规定|明确|预设)|无(?:预设|明确)|不(?:使用|采用|适用)|缺少|参考|文献|常用|通常|建议|"
                    r"置信|可信|CI\b|分位|示例|可考虑|拟定|过往|历史|曾用|not (?:defined|specified)", re.I)
_RATIO_TERM = re.compile(r"比值|倍数误差|ratio|fold error", re.I)
_LIMIT_WORDS = re.compile(
    r"比值|倍数误差|的|之|预设|可接受|接受|验收|合格|判定|规定|标准|范围|区间|域|均|皆|都|"
    r"应当|应|必须|须|需|介于|处于|位于|落在|落入|在|定为|设为|为|是|"
    r"\b(?:ratio|fold error|acceptance|predefined|range|interval|limits?|criteria|criterion|"
    r"must|shall|should|be|between|within|from|of|was|is|to|set)\b|[\s:=(（\[【]", re.I)
_LIMIT_TAIL = re.compile(
    r"\s*[\]】)）]?\s*(?:$|[，,）)]|之间|以内|之内|范围内|区间内|倍(?:之间|以内|之内|$|[，,]))", re.I)


@dataclass(frozen=True)
class _Boundary:
    direction: str
    low: Decimal
    high: Decimal
    metrics: set[str]
    scope: frozenset[str]
    refs: tuple[dict, ...]


@dataclass(frozen=True)
class _RatioValue:
    direction: str
    metric: str
    value: Decimal
    scope: frozenset[str]
    refs: tuple[dict, ...]


def _boundary(s: _Sentence, definition) -> _Boundary | None:
    if not _CRITERION.search(s.text) or _UNSET.search(s.text):
        return None
    # 只取明确跟在除式或已定义比值之后的无量纲区间。访视窗、日期及剂量范围均不提供阈值。
    exprs = list(_DIRECTION_RE.finditer(s.text))
    terms = exprs or (list(_RATIO_TERM.finditer(s.text)) if definition else [])
    if len(terms) != 1:
        return None
    marker = terms[0].end()
    matches = [m for m in _LIMIT.finditer(s.text, marker)
               if m.start() - marker <= 72 and _LIMIT_TAIL.match(s.text, m.end())
               and not _LIMIT_WORDS.sub("", s.text[marker:m.start()])]
    if len(matches) != 1:
        return None
    limit = matches[0]
    low, high = _decimal(limit["low"]), _decimal(limit["high"])
    if not 0 < low < high:
        return None
    direction = _ratio_direction(s.text)
    refs = s.quote("稿件规定的接受范围", focus=limit.start("low"))
    if not direction and definition and not exprs:
        direction, sources = definition
        refs += sources
    if direction:
        return _Boundary(direction, low, high, _metrics(s.text), _scope(s.text), refs)
    return None


def _ratio_error(pred: str, obs: str, stated: str, direction: str) -> str | None:
    ratio = _calculate_ratio(pred, obs, stated, direction)
    if not ratio or ratio.numerator <= 0 or ratio.denominator <= 0:
        return None
    a, b, c = ratio.numerator, ratio.denominator, ratio.stated
    da, db, dc = _half(a), _half(b), _half(c)
    # 对正量直接交叉相乘，保留三个显示值各自的半个末位单位。
    with localcontext() as context:
        context.prec = 60
        if a - da <= (c + dc) * (b + db) and a + da >= (c - dc) * (b - db):
            return None
        formula = "预测值/实测值" if direction == "pred/obs" else "实测值/预测值"
        return ratio.reason(direction).replace(direction, formula) + "请核对分子、分母和比值列。"


def _unit(text: str | None) -> str:
    return re.sub(r"[*⋅∙]", "·", text or "").replace("µ", "μ")


def _raw_ratio(s: _Sentence, at: int, end: int, number: re.Match, direction: str,
               definition, legacy: bool):
    """返回复算是否有效以及该项是否已有比值问题，避免再派生全称矛盾。"""
    text = s.text[:at] + " " * (end - at) + s.text[end:]
    values = list(_RAW_VALUE.finditer(text))
    if not values:
        return True, None
    if len(values) != 2 or len(_metrics(text)) > 1 or _MULTIPLE.search(text):
        return False, None
    # 三个值都要属于开头声明的人群和场景。比值前若切换对象，即使前两项一致也跳过。
    spans = sorted([m.span() for m in values] + [(at, end)])
    shared = _scope(text[:spans[0][0]])
    for (_, left), (right, _) in zip(spans, spans[1:]):
        bridge = text[left:right]
        local = _scope(bridge)
        if local and local != shared:
            return False, None
        bridge = _METRIC.sub("", _SCOPE.sub("", bridge))
        if re.sub(r"[，,、:（）()\s]|的|其|相应|所列|对应|报告|计算得到|以及|和|与|\b(?:the|and|with)\b",
                  "", bridge, flags=re.I):
            return False, None
    tail_scope = _scope(text[spans[-1][1]:])
    if tail_scope and tail_scope != shared:
        return False, None
    fields = {("pred" if m["name"].lower().startswith(("预测", "pred")) else "obs"): m for m in values}
    if len(fields) != 2:
        return False, None
    pred, obs = fields["pred"], fields["obs"]
    if any(re.match(r"\s*(?:[/·⋅∙*]|(?:min|h)\s*/)", text[m.end():], re.I) for m in values):
        return False, None
    if _unit(pred["u"]) != _unit(obs["u"]) or min(_decimal(pred["n"]), _decimal(obs["n"])) <= 0:
        return False, None
    if not (reason := _ratio_error(pred["n"], obs["n"], number["n"], direction)):
        return True, None
    if legacy:
        prior = list(_QUANTITY_RE.finditer(s.text))
        if len(prior) == 3 and {m["label"].replace("观测", "实测") for m in prior} == {"预测值", "实测值", "比值"}:
            return False, None
    evidence = s.quote("原稿所列比值", at, end, number.start("n"))
    for m, label in ((pred, "预测值"), (obs, "实测值")):
        evidence += s.quote(label, m.start(), m.end(), m.start("n"))
    if definition and definition[0] == direction:
        evidence += definition[1]
    return False, _finding("RATIO-DIRECTION", reason, evidence)


def _ratios(s: _Sentence, definition, legacy: bool):
    if _OTHER_RATIO.search(s.text) or _CRITERION.search(s.text):
        return [], None
    reports = []
    for expr in _DIRECTION_RE.finditer(s.text):
        if number := _GIVEN.match(s.text, expr.end()):
            reports.append((expr.start(), number, "pred/obs" if expr["forward"] else "obs/pred"))
    if not reports and definition and not _DIRECTION_RE.search(s.text):
        reports = [(m.start(), m, definition[0]) for m in _FOLD.finditer(s.text)]
    if not reports:
        return [], None
    values, previous, scope = [], 0, _scope(s.text)
    for at, number, direction in reports:
        if len(reports) == 1:
            valid, problem = _raw_ratio(s, at, number.end(), number, direction, definition, legacy)
            if not valid:
                return [], problem
        names = list(_METRIC.finditer(s.text, previous, at))
        previous = number.end()
        if not names or len(_metrics(s.text[names[0].start():at])) != 1:
            continue
        name = names[-1]
        metric = next(iter(_metrics(name[0])))
        refs = s.quote("原文指标比值", name.start(), number.end(), number.start("n"))
        values.append(_RatioValue(direction, metric, _decimal(number["n"]), scope, refs))
    return values, None


def _all_pass(s: _Sentence, limits: list[_Boundary], values: list[_RatioValue]):
    # 全句主语必须是比值、药代指标或紧接明细的简略总括。其他验收对象和均值另行判断。
    if _EXCEPTION.search(s.text) or not limits:
        return None
    at = max(s.text.rfind("，"), s.text.rfind(",")) + 1
    if at and not (_DIRECTION_RE.search(s.text[:at]) or re.fullmatch(
            r"\s*(?:因此|综上|由此可见|结果显示|结果表明)[，,]", s.text[:at])):
        return None
    subject = _DIRECTION_RE.sub("比值", s.text[at:]).strip()
    if not re.search(r"所有|各项|各个|全部|均|都|皆|一律|\ball\b", subject, re.I):
        return None
    if not _PASS.fullmatch(subject if subject.lower().startswith("all ") else re.sub(r"\s+", "", subject)):
        return None
    named, scope = _metrics(s.text), _scope(s.text)
    direction = _ratio_direction(s.text)
    violations, proof, seen = [], [], set()
    for row in values:
        if ((named and row.metric not in named) or row.scope != scope or row.value <= 0
                or (direction and direction != row.direction)):
            continue
        rules = [rule for rule in limits if rule.direction == row.direction and rule.scope == row.scope
                 and (not rule.metrics or row.metric in rule.metrics)]
        if len({(r.low, r.high) for r in rules}) != 1:
            continue
        rule, x = rules[-1], row.value
        if x + _half(x) < rule.low or x - _half(x) > rule.high:
            metric = {"CMAX": "Cmax", "CMIN": "Cmin", "TMAX": "Tmax"}.get(row.metric, row.metric)
            violations.append(f"{metric} 的比值 {x:f} 超出本稿规定的 [{rule.low:f}, {rule.high:f}]")
            for ref in (*rule.refs, *row.refs):
                key = ref["unitId"], ref.get("offset"), ref["excerpt"]
                if key not in seen:
                    seen.add(key)
                    proof.append(ref)
    if violations:
        extra = f"等共 {len(violations)} 项" if len(violations) > 3 else ""
        return _finding("ACCEPTANCE-ALL", "，".join(violations[:3]) + extra + "，与全部达标的结论冲突。请核对指标范围和结论。",
                        s.quote("全部达标的结论", focus=at) + tuple(proof))
    return None


def _cells(table: ParsedTable, r: int, cols: list[int]) -> tuple[dict, ...]:
    coords = [(row, col) for row in (r, 0) for col in cols]
    ids = [table.cell_ids.get(key) for key in coords]
    if not all(ids) or len(set(ids)) != len(ids):
        return ()
    refs = []
    for row, col in coords:
        loc = table.cell_ids[row, col]
        text = (table.rows[row - 1] if row else table.header)[col]
        source = make_source(page=table.page, unit_id=loc, excerpt=text, locator="table_cell",
                             note="原表数值或指标" if row else "相应列名")
        refs.append(dict(source, locationId=loc, tableNo=table.source_table_no, row=row, col=col))
    return tuple(refs)


def _table(t: ParsedTable, notes: str):
    """只在同一行横向复算；三列实测、预测、比值的既有检查由 AI11 负责。"""
    headers = [h.translate(_WIDTH).strip() for h in t.header]
    context = " ".join([t.caption, *headers, notes])
    if not t.cell_ids or _SPECIAL.search(context) or _EXAMPLE.search(context):
        return
    names = [i for i, h in enumerate(headers) if re.fullmatch(
        r"参数|指标|评价指标|药代(?:动力学)?参数|PK(?:指标|参数)|metric|parameter|endpoint", h, re.I)]
    metric = names[0] if len(names) == 1 else None
    flow = []
    for col, header in enumerate(headers):
        m = re.fullmatch(rf"(?P<name>(?:典型)?(?:表观清除率|清除率|TVCL|CL/F|CL))?\s*"
                         rf"[（(\[]?\s*(?P<u>{_FLOW})\s*[）)\]]?", header, re.I)
        if m:
            flow.append((col, m["name"], m["u"]))
    ratio = [i for i, h in enumerate(headers) if _ratio_direction(h) and not re.search(
        r"区间|置信|下限|上限|误差|%|CI\b|interval|bound", h, re.I)]
    other = [i for i, h in enumerate(headers) if i not in ratio and re.search(
        r"实测|预测|观测|比值|验收|接受|达标|通过|predicted|observed|ratio", h, re.I)]
    for r, row in enumerate(t.rows, 1):
        if len(row) != len(headers):
            continue
        fields = [v.strip().translate(_WIDTH) for v in row]
        if _SPECIAL.search(" ".join(fields)):
            continue
        label = fields[metric] if metric is not None else ""
        if len(flow) == 2 and not _CL_IGNORE.search(context + " " + label):
            (i, name, lu), (j, second, ru) = flow
            if name != second or (not name and (metric is None or not _CL.search(label)
                                                or re.search(r"变化|斜率|差值|偏差|增量|误差|百分比", label))):
                continue
            if not all(re.fullmatch(_NUMBER, fields[c]) for c in (i, j)):
                continue
            reason = _conversion(fields[i], lu, fields[j], ru)
            refs = _cells(t, r, [j, i] + ([metric] if metric is not None else []))
            if reason and refs:
                yield _finding("CLEARANCE-UNIT", reason, refs)
        if len(ratio) == 1 and not other and metric is not None and len(_metrics(label)) == 1:
            c = ratio[0]
            if not re.fullmatch(_NUMBER, fields[c]):
                continue
            refs = _cells(t, r, [c, metric])
            if refs:
                yield _RatioValue(_ratio_direction(headers[c]), next(iter(_metrics(label))),
                                  _decimal(fields[c]), _scope(" ".join([t.caption, *fields])), refs)


def _events(doc: DocumentText, tables: list[ParsedTable]):
    """标题、未读段和引用区切断就近关系。按文内锚点插入结构化表格。"""
    anchors = {}
    for t in tables:
        if t.unit_id:
            anchors[t.unit_id] = t
        for (row, col), loc in t.cell_ids.items():
            if col == 0:
                anchors[loc] = t
    seen = set()
    section = None
    for u in doc.units:
        key = u.section, u.section_no
        if u.unread or _is_reference_section(u) or u.kind == KIND_HEADING or key != section:
            yield None
            section = key
        if u.unread or _is_reference_section(u):
            if u.unit_id in anchors:
                seen.add(id(anchors[u.unit_id]))
            continue
        if u.unit_id in anchors:
            table = anchors[u.unit_id]
            if id(table) not in seen:
                seen.add(id(table))
                yield table
            continue
        if u.kind == KIND_TABLE_CAPTION:
            yield None
            continue
        if u.kind != KIND_PARAGRAPH and not (u.kind == KIND_TABLE_ROW and not re.search(r"\t|\s{2,}", u.text)):
            continue
        text = u.text.translate(_WIDTH)
        pos = 0
        for match in _BREAK.finditer(text):
            if match.start() > pos:
                yield _Sentence(u, pos, text[pos:match.start()])
            pos = match.end()
        if pos < len(text):
            yield _Sentence(u, pos, text[pos:])
    for t in tables:
        if id(t) not in seen:
            seen.add(id(t))
            yield None
            yield t


def check_pharm_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """只依赖原稿的方向、参数和接受域。缺少可回查的前提时安静跳过。"""
    result = CheckResult("AI21")
    legacy = identify_report_type(doc).report_types[0] in ("pbpk", "mixed")
    notes = {}
    for u in doc.units:
        if not u.unread and not _is_reference_section(u) and (
                u.kind == KIND_FOOTNOTE or re.match(r"^(?:表注|注)\s*[：:]", u.text)):
            notes.setdefault(u.page, []).append(u.text)
    notes = {page: " ".join(items) for page, items in notes.items()}
    excluded = {page for page, message in notes.items() if _SPECIAL.search(message)}
    limits, values = [], []
    previous = definition = None
    since_rule = 0
    for event in _events(doc, tables):
        if event is None or since_rule >= 16:
            definition = None
            limits, values, since_rule = [], [], 0
        if event is None:
            previous = None
            continue
        if isinstance(event, ParsedTable):
            previous = None
            has_ratios = False
            for item in _table(event, notes.get(event.page, "")):
                if isinstance(item, _RatioValue):
                    if limits:
                        values.append(item)
                        has_ratios = True
                else:
                    result.findings.append(item)
            if not has_ratios:
                values = []
            continue
        s = event
        text = s.text
        since_rule += 1
        if (s.unit.text[s.start + len(text):s.start + len(text) + 1] in {"?", "？"}
                or _EXAMPLE.search(text) or _SPECIAL.search(text) or _SPECIAL.search(s.unit.section or "")
                or s.unit.page in excluded):
            previous = definition = None
            limits, values = [], []
            continue
        points = _clearance_points(s, previous)
        if len(points) == 2:
            if problem := _check_conversion(*points, legacy):
                result.findings.append(problem)
        elif len(points) == 1 and previous and previous.sentence.unit.page == s.unit.page:
            if problem := _check_conversion(previous, points[0], legacy):
                result.findings.append(problem)
        previous = points[0] if len(points) == 1 else None
        if _DEFINITION.search(text) and (direction := _ratio_direction(text)):
            definition = direction, s.quote("原稿比值定义")
            since_rule = 0
        if rule := _boundary(s, definition):
            if values:
                values = []
            limits.append(rule)
            since_rule = 0
            continue
        rows, problem = _ratios(s, definition, legacy)
        if problem:
            result.findings.append(problem)
        if limits:
            values.extend(rows)
            if values and (issue := _all_pass(s, limits, values)):
                result.findings.append(issue)
                values = []
            elif not rows:
                values = []
    return result
