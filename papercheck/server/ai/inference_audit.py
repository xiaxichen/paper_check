"""AI22：按报告明示的样本、统计方法、公式和区间核对推断。"""
from __future__ import annotations

from collections import defaultdict, deque
from decimal import Decimal, ROUND_HALF_UP, localcontext
import re

from . import stat_audit as stat
from .ai04_numeric import ParsedTable
from .ai10_ppk import _is_reference_section
from .clinical_tables import _rates
from .findings import CheckResult, make_finding
from .pharm_audit import _Sentence, _half, _scope
from .units import DocumentText, KIND_FOOTNOTE, KIND_PARAGRAPH, KIND_TABLE_ROW


_NUM = stat._DECIMAL
_ASSIGN = r"\s*+(?:(?:为|是|等于|:|=|was|is|of)\s*)?"
_EXAMPLE = re.compile(r"举例|例如|假设为|示意|反例|误写|更正|草稿|示例|旧版|for example|hypothetical", re.I)
_DIFFERENT = re.compile(
    r"另[一外]|不同(?:人群|组别|方法|分析|模型|指标|终点)|分别|亚组|敏感性|混合|校正|调整|估算|"
    r"加权|插补|归一|标准化|小样本|单侧|截断|近似|约为|修正|模型预测|"
    r"adjusted|corrected|weighted|imputed|sensitivity|subgroup|different|one[ -]sided|small sample", re.I)
_MEASURE = re.compile(
    r"(?<![A-Za-z])(?:AUC(?:\s*(?:0\s*[-–~]\s*(?:\d+|∞|inf|t)|τ|inf|last))?|Cmax|Cmin|Tmax)(?![A-Za-z\d])"
    r"|达峰浓度|峰浓度|峰值浓度|血药浓度曲线下面积|曲线下面积|达峰时间", re.I)
_NAMES = {"达峰浓度": "Cmax", "峰浓度": "Cmax", "峰值浓度": "Cmax", "CMAX": "Cmax", "CMIN": "Cmin",
          "TMAX": "Tmax", "血药浓度曲线下面积": "AUC", "曲线下面积": "AUC", "达峰时间": "Tmax"}


def _metrics(text):
    tokens = (re.sub(r"\s+", "", t).upper().replace("–", "-") for t in _MEASURE.findall(text))
    return {_NAMES.get(t, t) for t in tokens}


def _issue(rule, category, reason, refs):
    source, *related = refs
    return make_finding(
        direction="AI22", rule_id=f"AI22-{rule}",
        local_id=f"AI22-{rule}-{source['unitId']}-{source.get('offset', 0)}",
        severity="Error", min_tier="relaxed", category=category,
        source=source, related=related, reason=reason,
    )


def _refs(t: ParsedTable, coords):
    """逐个保留原值与列名。缺失、合并或重复锚点会破坏列对应关系。"""
    if any(key in t.merged_cells for key in coords):
        return ()
    ids = [t.cell_ids.get(key) for key in coords]
    if not all(ids) or len(set(ids)) != len(ids):
        return ()
    return tuple(stat._cell(t, r, c) for r, c in coords)


def _row_refs(t: ParsedTable, r, cols):
    return _refs(t, [(k, c) for k in (r, 0) for c in cols])


def _compact(raw):
    return re.sub(r"\s+", "", raw.translate(stat._WIDTH)).strip("*†‡").replace("µ", "μ")


def _only(rx, text):
    return stat._single(list(rx.finditer(text)))


def _plain(raw):
    return Decimal(raw) if re.fullmatch(_NUM, raw) else None


# 比较顺序即可，避免用一种特定插值法反推样本分位数。
_QUANTILE = re.compile(
    r"最小值|最低值|最大值|最高值|中位数?|第?[一二三123上下]四分位数?|"
    r"(?:下|上)四分位点|第?\d{1,2}(?:百分位数?|%分位数?|分位点)|"
    r"min(?:imum)?|max(?:imum)?|median|Q[123]|P[1-9]\d?|\d{1,2}(?:st|nd|rd|th)percentile", re.I)
_QHEAD = re.compile(rf"(?P<q>{_QUANTILE.pattern})(?:[（(](?P<u>[^()（）]{{1,22}})[）)])?", re.I)
_QVALUE = re.compile(rf"(?<![A-Za-z0-9])(?P<q>{_QUANTILE.pattern})(?![A-Za-z]){_ASSIGN}"
                     rf"(?P<v>{_NUM})(?P<u>\s*(?:%|小时|分钟|天|分|秒|h|min|mg/L|ng/mL))?{stat._END}", re.I)
_Q_SKIP = re.compile(r"分位数?回归|置信|生存|删失|百分位排名|不同时间|预测|区间估计|"
                     r"survival|confidence|censor|quantile regression|Kaplan", re.I)


def _percentile_labels(labels, context):
    """P 开头的编号也可代表受试者。中位数列本身不足以定义这些编号。"""
    codes = {name.upper() for name in labels if re.fullmatch(r"P\d+", name, re.I)}
    if not codes:
        return True
    if re.search(r"编号|个体|各受试者|每位受试者|受试者号|时点|采样时间|患者号|病例号|"
                 r"participant|subject|patient|identifier|time point", context, re.I):
        return False
    return bool(re.search(r"百分位|分位点|分位数|分布|quantile|percentile|distribution", context, re.I)
                or ({"P25", "P75"} <= codes <= {"P25", "P50", "P75"}))


def _rank(label):
    label = label.lower()
    if label.startswith(("min", "最小", "最低")):
        return 0
    if label.startswith(("max", "最大", "最高")):
        return 100
    if label.startswith(("med", "中位")):
        return 50
    if label.startswith("q") or "四分位" in label:
        return 25 if re.search(r"一|下|1", label) else 75 if re.search(r"三|上|3", label) else 50
    return int(re.search(r"\d+", label)[0])


def _inversion(items):
    # 元素为 (分位名称, 值, 单位, 证据索引)。
    if len(items) < 2 or len({i[2] for i in items}) != 1 or len({_rank(i[0]) for i in items}) != len(items):
        return None
    ordered = sorted(items, key=lambda i: _rank(i[0]))
    for a, b in zip(ordered, ordered[1:]):
        if a[1] - _half(a[1]) > b[1] + _half(b[1]):
            unit = a[2]
            return (f"同一组的{a[0]}为 {a[1]}{unit}，高于{b[0]} {b[1]}{unit}。"
                    "按分位水平从低到高排列，数值应保持相等或递增。请核对原始汇总及列名。", a[3], b[3])
    return None


def _quantile_table(t, matrix, context):
    if _Q_SKIP.search(context) or _DIFFERENT.search(context):
        return
    for vertical in (False, True):
        labels = [row[0] for row in matrix] if vertical else matrix[0]
        heads = [(i, m) for i, key in enumerate(labels) if (m := _QHEAD.fullmatch(key))]
        if not _percentile_labels([h["q"] for _, h in heads], context):
            continue
        if len(heads) < 2 or (all(re.fullmatch(r"[PQ]\d+", h["q"], re.I) for _, h in heads)
                              and not re.search(r"分位|分布|quantile|percentile|distribution", context, re.I)):
            continue
        for k in range(1, len(matrix[0]) if vertical else len(matrix)):
            group = matrix[0][k] if vertical else matrix[k][0]
            if _Q_SKIP.search(group) or _DIFFERENT.search(group):
                continue
            items = []
            for i, h in heads:
                coord = (i, k) if vertical else (k, i)
                raw = matrix[coord[0]][coord[1]]
                if m := re.fullmatch(rf"({_NUM})(%?)", raw):
                    unit = h["u"] or m[2]
                    if m[2] and unit != m[2]:
                        continue
                    items.append((h["q"], Decimal(m[1]), unit, coord))
            if conflict := _inversion(items):
                reason, a, b = conflict
                headers = [(i, 0) if vertical else (0, j) for i, j in (a, b)]
                if refs := _refs(t, [a, b, *headers]):
                    yield _issue("QUANTILE-ORDER", "统计报告", reason, refs)


def _quantile_text(s):
    if len(s.text) > 220 or _Q_SKIP.search(s.text) or _DIFFERENT.search(s.text):
        return None
    matches = list(_QVALUE.finditer(s.text))
    if not _percentile_labels([m["q"] for m in matches], s.text):
        return None
    if len(matches) < 2 or not re.search(r"分位|最[大小高低]|中位|median|max|min|percentile", s.text, re.I):
        return None
    if any(re.sub(r"[\s，,、（）()]|和|及|与|\band\b", "", s.text[x.end():y.start()], flags=re.I)
           for x, y in zip(matches, matches[1:])):
        return None
    if conflict := _inversion([(m["q"], Decimal(m["v"]), (m["u"] or "").strip(), m) for m in matches]):
        reason, a, b = conflict
        refs = s.quote("较低分位", a.start(), a.end(), a.start("v")) + s.quote(
            "较高分位", b.start(), b.end(), b.start("v"))
        return _issue("QUANTILE-ORDER", "统计报告", reason, refs)
    return None


# 发生人数是去重后的受试者人数，事件次数和人时发生率另有分母。
_RATE_SKIP = re.compile(
    r"累积|累计|人年|人月|人日|人时|人次|例次|暴露|密度|重复事件|事件次数|复发次数|生存|删失|竞争风险|"
    r"Kaplan|KM(?:法|估计)|person[- ]?(?:years?|months?|days?)|exposure|cumulative|incidence density|"
    r"另一分母|不同分母|按实际|可评价人数|估计发生率|模型估计", re.I)
_BASE = re.compile(r"(?:组内|各组|每组|本组)?(?:受试者总数|总受试者数|组内人数|总人数|总例数|"
                   r"分析集人数|样本量|患者总数|分母|N|total(?:participants|subjects|patients)|groupsize)"
                   r"(?:[（(](?:例|人|名|N)[)）])?", re.I)
_EVENT = re.compile(r"(?P<event>[\u3400-\u9fffA-Za-z-]{1,20}?)(?:发生)?(?:人数|例数|受试者数|患者数)"
                    r"(?:[（(](?:人|例|名)[)）])?|(?:participants|subjects|patients)with(?P<en>[a-z-]{1,24})", re.I)
_RATE = re.compile(r"(?P<name>[\u3400-\u9fffA-Za-z-]{0,20}?)(?:发生率|发生比例|发生百分比|incidence(?:rate)?)"
                   r"(?:[（(]?%[）)]?)?", re.I)
_NON_EVENT = re.compile(r"入组|随机|筛选|年龄|男性|女性|完成|脱落|失访|退出|剔除|排除|治疗组|对照组|给药|"
                        r"依从|分析集|安慰剂|剂量|分母|总数|样本|人群|治疗人数|安慰剂|有效|应答|访视")


def _event_name(raw):
    # 保留严重程度和事件名称，只规整句法成分与明确的缩写。
    key = re.sub(r"^(?:发生|出现|有)(?:了)?|的$", "", raw).casefold()
    return {"ae": "不良事件", "sae": "严重不良事件"}.get(key, key)


def _event_rates(t, matrix, context):
    headers = matrix[0]
    base = stat._single([i for i, h in enumerate(headers) if _BASE.fullmatch(h)])
    rate = stat._single([(i, m) for i, h in enumerate(headers) if (m := _RATE.fullmatch(h))])
    if base is None or not rate or _RATE_SKIP.search(context) or _DIFFERENT.search(context):
        return
    c, label = rate
    counts = [(i, m) for i, h in enumerate(headers) if i not in {base, c} and (m := _EVENT.fullmatch(h))]
    if len(counts) != 1:
        return
    n, event = counts[0]
    name = event["event"] or event["en"]
    if _NON_EVENT.search(headers[n]) or (label["name"] and _event_name(label["name"]) != _event_name(name)):
        return
    if (not label["name"] and re.search(r"(?:全部|所有|总体|任何|任一)不良事件(?:的)?(?:发生率|发生比例)", t.caption)
            and _event_name(name) != "不良事件"):
        return
    if not (name in {"发生", "事件", "不良事件", "发生事件", "发生不良事件", "AE", "TEAE"}
            or event["en"] or label["name"] or "发生" in headers[n]
            or name in t.caption or re.search(r"不良事件|不良反应|按组内受试者总数计算发生率", context)):
        return
    # 复用 AI10 实际会报的定位集合，避免对同一格重复报告。
    covered = {item["source"]["unitId"] for item in _rates(t, [re.sub(r"\s+", "", h) for h in t.header])}
    for r, row in enumerate(matrix[1:], 1):
        if (t.cell_ids.get((r, c)) in covered or _RATE_SKIP.search(" ".join(row))
                or _DIFFERENT.search(" ".join(row))):
            continue
        total, cases = (re.fullmatch(r"(\d{1,9})(?:人|例|名)?", row[i]) for i in (base, n))
        pct = re.fullmatch(r"(\d{1,3}(?:\.\d{1,8})?)(%?)", row[c])
        if not total or not cases or not pct or not (pct[2] or "%" in headers[c]):
            continue
        a, b, p = Decimal(cases[1]), Decimal(total[1]), Decimal(pct[1])
        if not b or a > b or abs(a * 100 - p * b) <= _half(p) * b:
            continue
        refs = _row_refs(t, r, [c, n, base])
        if refs:
            expected = (a * 100 / b).quantize(Decimal(1).scaleb(p.as_tuple().exponent), rounding=ROUND_HALF_UP)
            yield _issue("EVENT-RATE", "计算错误",
                         f"按本组发生人数和总人数计算，{a} / {b} × 100% 按表内精度约为 {expected}%，"
                         f"表内发生率为 {p}%。请核对原始人数、分母和百分比。", refs)


# AI14 处理通用或同句阈值。这里只连接相邻两句，且第一句明确限定一个主要终点。
_PRIMARY = re.compile(r"主要(?:疗效|评价|研究)?(?:终点|指标)|首要终点|primary (?:endpoint|outcome)", re.I)
_ENDPOINT_SKIP = re.compile(
    r"次要|多个|共同主要|共同首要|安全性|联合主要|次级|中期|期中|期末|分层|ITT\b|PPS\b|FAS\b|"
    r"secondary|co[- ]?primary|exploratory|interim|safety|noninferiority", re.I)


def _primary_level(method, result):
    if (not _PRIMARY.search(method.text) or stat._LEVEL.search(result.text)
            or stat._P.search(method.text) or stat._CRITERION.search(result.text)):
        return None
    text = method.text + " " + result.text
    scopes = [_scope(re.sub(r"试验组(?:与|和)对照组", "两组", t)) for t in (method.text, result.text)]
    if (_ENDPOINT_SKIP.search(text) or _DIFFERENT.search(text)
            or stat._SKIP_DECISION.search(text.replace("预先规定", "").replace("预规定", ""))
            or scopes[0] != scopes[1]):
        return None
    level = _only(stat._LEVEL, method.text)
    p, claim = _only(stat._P, result.text), _only(stat._CLAIM, result.text)
    if not level or not p or not claim or stat._p_rule(p) or not stat._same_result(result.text, p, claim):
        return None
    # “主要终点”后接一般的组间比较可沿用水准。具体命名的人群、终点与时窗须另行核对。
    remainder = _PRIMARY.sub("", method.text[:level.start()] + method.text[level.end():])
    remainder = re.sub(r"规定|分析|检验|预先|指定|采用|设定|预设|(?:was )?specified|for|endpoint", "", remainder, flags=re.I)
    if stat._NEUTRAL_LEVEL.sub("", remainder):
        return None
    body = _PRIMARY.sub("", stat._P.sub("", stat._CLAIM.sub("", result.text)))
    if re.sub(r"组间|比较|试验组|对照组|两组|治疗组|与|和|的|双侧|双尾|检验|结果|显示|差异|提示|为|"
              r"[\s，,（）：:()=]|(?:the|between|groups?|comparison|was|is|difference|result|for|two[ -]sided)\b",
              "", body, flags=re.I):
        return None
    reason = stat._decision_reason(p, stat._probability(level), bool(claim["yes"]), claim[0])
    if reason:
        return _issue("PRIMARY-ALPHA", "统计核对", "主要终点的检验结论与预设水准冲突。" + reason,
                      result.quote("主要终点 P 值与结论", focus=p.start("number"))
                      + method.quote("主要终点检验水准", focus=level.start("number")))
    return None


_CI = re.compile(rf"(?<![.\d])(?P<level>\d{{1,2}}(?:\.\d{{1,2}})?)\s*%\s*"
                 rf"(?:(?:对称(?:的)?|symmetric\s+)?Wald\s*)?(?:置信区间|CI|confidence\s*interval)"
                 rf"\s*+(?:(?:为|是|:|=|,|，|was|is|of)\s*+)?{stat._PAIR}{stat._END}", re.I)
_DIFF = r"(?:均值(?:之)?差(?:值)?|均数差|平均值之差|mean difference|difference in means)"
_DIFF_VALUE = re.compile(rf"(?P<label>{_DIFF})(?:的?点估计(?:值)?)?{_ASSIGN}(?P<x>{_NUM}){stat._END}", re.I)
_WALD = re.compile(r"Wald", re.I)
_SYMMETRIC = re.compile(r"对称|两侧.{0,8}同一标准误|同一标准误.{0,12}两侧|symmetric|same standard error", re.I)
_WALD_SKIP = re.compile(r"非对称|不对称|不采用|未采用|未使用|未构造|并非|不是|并未|而非|未按|比值|对数|反变换|几何|转换|"
                        r"asymmetric|not symmetric|not use|log[- ]|transform|ratio", re.I)
_MEASURE_UNIT = r"(?:分|天|小时|分钟|秒|岁|次|kg|mg|mmHg|ng/mL|mmol/L|cm|h|days?|points?)"


def _wald_reason(x, lo, hi):
    if lo >= hi or abs(2 * x - lo - hi) <= 2 * _half(x) + _half(lo) + _half(hi):
        return None
    return (f"原文明确采用对称 Wald 区间。两端中点 ({lo} + {hi}) / 2 = {(lo + hi) / 2}，"
            f"与均值差 {x} 在报告精度下仍有差异。请核对点估计和对应的两端数值。")


def _wald_text(previous, result):
    if not _DIFF_VALUE.search(result.text):
        return None
    method = result if _WALD.search(result.text) else previous
    if not method or not (_WALD.search(method.text) and _SYMMETRIC.search(method.text)):
        return None
    text = method.text + " " + result.text
    if _WALD_SKIP.search(text) or _DIFFERENT.search(text) or stat._CI_METHOD.search(text):
        return None
    if method is not result and (not re.search(_DIFF, method.text, re.I) or _CI.search(method.text)
                                 or (_scope(method.text) - _scope(result.text) - {"试验组", "对照组"})):
        return None
    diff, ci = _only(_DIFF_VALUE, result.text), _only(_CI, result.text)
    if not diff or not ci or ci["lp"] or ci["hp"] or diff.end() >= ci.start():
        return None
    bridge = result.text[diff.end():ci.start()]
    unit = re.fullmatch(rf"\s*(?P<u>{_MEASURE_UNIT})?\s*[,，(（\s]+(?:其|对应的|with (?:a )?)?", bridge, re.I)
    suffix = re.match(rf"\s*({_MEASURE_UNIT})", result.text[ci.end():], re.I)
    if not unit or (suffix and unit["u"] and unit["u"].lower() != suffix[1].lower()):
        return None
    if reason := _wald_reason(*map(Decimal, (diff["x"], ci["lo"], ci["hi"]))):
        refs = result.quote("均值差", diff.start(), diff.end(), diff.start("x"))
        refs += result.quote("均值差的置信区间", ci.start(), ci.end(), ci.start("lo"))
        refs += method.quote("明示的对称 Wald 算法", focus=_WALD.search(method.text).start())
        return _issue("WALD-CENTER", "统计核对", reason, refs)
    return None


def _wald_table(t, matrix, method, context):
    if not method or not (_WALD.search(method.text) and _SYMMETRIC.search(method.text)
                          and re.search(_DIFF, method.text, re.I)):
        return
    if _WALD_SKIP.search(context) or _DIFFERENT.search(context) or stat._CI_METHOD.search(context):
        return
    headers = matrix[0]
    point = stat._column(headers, r"(?:组间)?(?:均值差|均数差|meandifference)")
    interval = stat._column(headers, r"\d{1,2}%(?:Wald)?(?:CI|置信区间|confidenceinterval)")
    if point is None or interval is None:
        return
    for r, row in enumerate(matrix[1:], 1):
        if _DIFFERENT.search(" ".join(row)) or _WALD_SKIP.search(" ".join(row)):
            continue
        x = _plain(row[point])
        ci = re.fullmatch(stat._PAIR, row[interval], re.I)
        if x is None or not ci or ci["lp"] or ci["hp"]:
            continue
        reason = _wald_reason(x, Decimal(ci["lo"]), Decimal(ci["hi"]))
        if reason and (refs := _row_refs(t, r, [point, interval])):
            yield _issue("WALD-CENTER", "统计核对", reason, refs + method.quote("对称 Wald 方法"))


# 几何均值仅在报告要求直接相除时比较。模型调整后的均值比可能另有计算依据。
_TEST = r"(?:受试制剂|试验制剂|受试药品|test(?: formulation| product)?|(?<![a-z])T(?![a-z]))"
_REF = r"(?:参比制剂|对照制剂|参比药品|reference(?: formulation| product)?|comparator|(?<![a-z])R(?![a-z]))"
_GM = r"(?:几何均值|几何平均值?|geometric\s*mean|GM)"
_GMR = rf"(?:{_GM}(?:之)?比(?:值)?|geometric\s*mean\s*ratio|ratio of geometric means|GMR)"
_DIR = (r"(?:[TR]\s*[/／÷]\s*[TR])")
_DIR_TERM = r"\s*(?:[/／÷]|除以|divided by|over)\s*"
_FORWARD = re.compile(rf"{_TEST}{_DIR_TERM}{_REF}|{_TEST}\s*(?:为|作|作为)分子.{{0,8}}{_REF}\s*(?:为|作|作为)分母", re.I)
_REVERSE = re.compile(rf"{_REF}{_DIR_TERM}{_TEST}|{_REF}\s*(?:为|作|作为)分子.{{0,8}}{_TEST}\s*(?:为|作|作为)分母", re.I)
_DIRECT = re.compile(r"直接(?:相除|计算|求比|取比|作商)|相除计算|除以|分子.{0,20}分母|"
                     r"divid(?:e|ing|ed)|direct(?:ly)? (?:ratio|calculation)", re.I)
_GMR_SKIP = re.compile(
    r"最小二乘|对数差|模型估计|混合模型|几何最小|算术均值|校准|剂量标准|效价|含量校|同步区间|"
    r"least[ -]squares|LSM|mixed model|model[ -]based|potency|normalized|ANCOVA|ANOVA", re.I)
_NO_DIRECT = re.compile(
    r"不|未|否|无需|无须|并非|而非|非直接|非按|禁止|拒绝|避免|排除|弃用|放弃|改用|废止|作废|撤销|"
    r"\b(?:not|no|never|without|avoid|instead of|rather than|abandoned|discarded)\b", re.I)
_GIVEN_GMR = re.compile(
    rf"(?:{_GMR}(?:\s*[（(]\s*{_DIR}\s*[)）])?|(?<![a-z]){_DIR}){_ASSIGN}"
    rf"(?P<n>{_NUM})(?P<pct>\s*%)?{stat._END}", re.I)
_GM_UNIT = r"(?:[pnmuµμ]?g(?:\s*[·⋅*]\s*(?:h|min))?\s*/\s*m?L|h|min|s|小时|分钟)"
_GM_VALUE = re.compile(
    rf"(?P<role>{_TEST}|{_REF})(?:\s*[（(][TR][)）])?\s*(?:的)?\s*(?:{_MEASURE.pattern})?\s*"
    rf"{_GM}{_ASSIGN}(?P<n>{_NUM})\s*+(?P<u>{_GM_UNIT})?(?=\s*(?:$|[,，、（()）]|and\b))", re.I)
_CONDITION = re.compile(
    r"空腹|餐后|进食|禁食|单次|多次|重复给药|稳态|成人|儿童|老年|健康|患者|女性|男性|"
    r"(?:试验|研究|队列)\s*(?:编号|代号|号)?\s*[:：#]?\s*(?:[甲乙丙丁一二三四五六]|[a-z0-9]+(?:[-_][a-z0-9]+)*)|"
    r"第\s*[一二三四五六七八九十\d]+\s*(?:周期|阶段|周|天|次)|(?:周期|阶段)\s*[一二三四五六七八九十\d]+|"
    r"\b(?:study|trial|cohort|period|cycle|phase)\s+(?:[a-z0-9]+(?:[-_][a-z0-9]+)*)|"
    r"\b(?:first|second|third|fourth)\s+(?:period|cycle|phase)\b|"
    r"(?<![\d.])\d+(?:\.\d+)?\s*(?:mg|μg)(?![/·⋅*])|fasted|fed|steady state", re.I)


def _conditions_match(texts):
    groups = [{re.sub(r"\s+", "", s).casefold() for s in _CONDITION.findall(t)} for t in texts]
    if len({frozenset(g) for g in groups if g}) > 1:
        return False
    labels = set().union(*groups)
    return all(sum(bool(re.fullmatch(pattern, name, re.I)) for name in labels) <= 1 for pattern in (
        r"空腹|禁食|餐后|进食|fasted|fed", r"成人|儿童|老年", r"男性|女性", r"患者|健康",
        r"试验.+|研究.+|study.+|trial.+", r"队列.+|cohort.+",
        r"第.+|周期.+|阶段.+|(?:first|second|third|fourth)?(?:period|cycle|phase).*",
        r"\d.*(?:mg|μg)", r"单次|重复给药|多次|稳态",
    ))


def _gm_formula(text):
    return bool(_DIRECT.search(text) and not _NO_DIRECT.search(text)
                and (re.search(_GM, text, re.I) or _direction(text)))


def _direction(text):
    f, r = bool(_FORWARD.search(text)), bool(_REVERSE.search(text))
    return None if f == r else ("T/R" if f else "R/T")


def _gm_reason(test, ref, ratio, pct, direction):
    a, b = (test, ref) if direction == "T/R" else (ref, test)
    if min(a, b, ratio) <= 0 or (not pct and ratio >= 10):
        return None
    scale = 100 if pct else 1
    with localcontext() as context:
        context.prec = 64
        if ((a - _half(a)) * scale <= (ratio + _half(ratio)) * (b + _half(b)) and
                (a + _half(a)) * scale >= (ratio - _half(ratio)) * (b - _half(b))):
            return None
        expected = (a * scale / b).quantize(Decimal(1).scaleb(ratio.as_tuple().exponent), rounding=ROUND_HALF_UP)
        suffix = "%" if pct else ""
        multiply = " × 100%" if pct else ""
        return (f"按文中直接相除的 {direction} 定义，{a} / {b}{multiply} 按报告精度约为 {expected}{suffix}，"
                f"所列为 {ratio}{suffix}。考虑两个几何均值的舍入后仍有差异，请核对受试与参比制剂的方向。")


def _gm_text(history, result):
    reported = _only(_GIVEN_GMR, result.text)
    if not reported:
        return None
    raw = result if _GM_VALUE.search(result.text) else (history[-1] if history else None)
    if not raw:
        return None
    observations = list(_GM_VALUE.finditer(raw.text))
    if len(observations) != 2:
        return None
    fields = {("T" if re.fullmatch(_TEST, m["role"], re.I) else "R"): m for m in observations}
    if len(fields) != 2 or len({_compact(m["u"] or "") for m in observations}) != 1:
        return None
    sources = [raw] if raw is result else [raw, result]
    if not any(_gm_formula(s.text) for s in sources) and len(history) >= len(sources):
        sources.insert(0, history[-len(sources)])
    text = " ".join(s.text for s in sources)
    direction = _direction(text)
    formula = next((s for s in sources if _gm_formula(s.text)), None)
    if (not direction or not formula or _NO_DIRECT.search(text)
            or _DIFFERENT.search(text) or _GMR_SKIP.search(text) or len(_metrics(text)) > 1
            or not _conditions_match([s.text for s in sources])):
        return None
    reason = _gm_reason(Decimal(fields["T"]["n"]), Decimal(fields["R"]["n"]),
                        Decimal(reported["n"]), bool(reported["pct"]), direction)
    if reason:
        refs = result.quote("报告的几何均值比", reported.start(), reported.end(), reported.start("n"))
        for key, name in (("T", "受试制剂几何均值"), ("R", "参比制剂几何均值")):
            m = fields[key]
            refs += raw.quote(name, m.start(), m.end(), m.start("n"))
        refs += formula.quote("原稿明示的直接计算方式")
        return _issue("GMEAN-RATIO", "计算错误", reason, refs)
    return None


def _gm_table(t, matrix, method, context):
    if (not method or not _gm_formula(method.text) or _GMR_SKIP.search(context) or _NO_DIRECT.search(context)
            or _DIFFERENT.search(context) or not _conditions_match([method.text, t.caption])):
        return
    headers = matrix[0]
    terms = []
    for role in (_TEST, _REF):
        cols = [(i, m["u"] or "") for i, h in enumerate(headers)
                if (m := re.fullmatch(rf"{role}(?:的)?{_GM}(?:[（(](?P<u>{_GM_UNIT})[）)])?", h, re.I))]
        if len(cols) != 1:
            return
        terms.append(cols[0])
    (a, au), (b, bu) = terms
    c = stat._column(headers, rf"(?:{_GMR}(?:[（(]{_DIR}[)）])?|{_DIR})(?:[（(]?%[)）]?)?")
    if c is None or au != bu or not (direction := _direction(method.text + " " + headers[c])):
        return
    for r, row in enumerate(matrix[1:], 1):
        row_text = " ".join(row)
        if (_DIFFERENT.search(row_text) or _GMR_SKIP.search(row_text)
                or len(_metrics(method.text + " " + row_text)) > 1
                or not _conditions_match([method.text, t.caption, row_text])):
            continue
        x, y = _plain(row[a]), _plain(row[b])
        given = re.fullmatch(rf"({_NUM})(%?)", row[c])
        if x is None or y is None or not given:
            continue
        reason = _gm_reason(x, y, Decimal(given[1]), given[2] or "%" in headers[c], direction)
        if reason and (refs := _row_refs(t, r, [c, a, b])):
            yield _issue("GMEAN-RATIO", "计算错误", reason, refs + method.quote("几何均值直接相除"))


# 达标核对须同时具备稿内接受域、同一置信水平的实测区间和明确的阳性判定。
_LEVEL_CI = re.compile(r"(?<![.\d])(?P<level>\d{1,2}(?:\.\d{1,2})?)\s*%\s*"
                       r"(?:置信区间|CI|confidence\s*interval)", re.I)
_BOUNDS = re.compile(rf"{stat._PAIR}{stat._END}", re.I)
_BE_STANDARD = re.compile(r"方案|要求|预设|规定|判据|标准|接受域|须|应|criterion|criteria|require|must|should|pre[- ]?specified", re.I)
_CONTAIN = re.compile(r"落在|落入|位于|处于|包含于|均在|整体在|完全在|接受(?:区间|范围|域)|"
                      r"within|contained in|acceptance (?:interval|limits|range)", re.I)
_BE_PASS = re.compile(
    r"(?:达到|符合|满足|通过)(?:了|本|方案|研究|规定|预设|预先|设定|的|所|该|平均){0,12}"
    r"(?:生物等效性?|BE)(?:标准|要求|条件|判据|界值)?|"
    r"(?:判定|认定|证实|证明)(?:两|该|为|制剂|具有|了){0,10}生物等效|"
    r"(?:两(?:种)?制剂|受试制剂与参比制剂)(?:具有|达到|为)?生物等效(?:性)?(?:$|[，,])|"
    r"\b(?:met|satisfied|passed) (?:the )?(?:pre[- ]?specified )?(?:bioequivalence|BE) (?:criteria|criterion|standard)|"
    r"\b(?:were|are) bioequivalent\b", re.I)
_BE_NEGATIVE = re.compile(r"未|不|无|尚|否|难以|缺乏|不足|待|或|假如|如果|若|如能|可能|计划|期望|"
                          r"有望|希望|预期|拟|将来|预计|将达到|假设|据称|争取|目标|目的|要达到|为达到|"
                          r"还需|仍需|既往|历史|其他|文献|参考研究|另一|"
                          r"should|would|could|might|\b(?:not|no|if|may|failed|unlikely|expected|planned|previous)\b", re.I)
_BE_SKIP = re.compile(r"参比标度|尺度化|标度化|高变异|窄治疗|放宽|例外|探索|样本量小|不同|"
                      r"scaled|widened|exception|highly variable|RSABE|SABE|NTI\b", re.I)


def _be_criterion(s):
    if not s or not (_BE_STANDARD.search(s.text) and re.search(_GMR, s.text, re.I)):
        return None
    label = _only(_LEVEL_CI, s.text)
    if not label or _BE_NEGATIVE.search(s.text.replace("should", "")) or _BE_SKIP.search(s.text):
        return None
    pairs = list(_BOUNDS.finditer(s.text, label.end()))
    if len(pairs) != 1:
        return None
    bound = pairs[0]
    bridge = s.text[label.end():bound.start()]
    if len(bridge) > 68 or not _CONTAIN.search(bridge):
        return None
    if re.search(r"点估计|访视|时间|日期|另一|药物浓度|剂量|day|visit|dose|point estimate", bridge, re.I):
        return None
    if not re.match(r"\s*(?:$|[,，)）]|之内|以内|之间|范围内|区间内)", s.text[bound.end():]):
        return None
    return Decimal(label["level"]), bound


def _fraction_range(pair):
    if bool(pair["lp"]) != bool(pair["hp"]):
        return None
    shift = -2 if pair["lp"] else 0
    lo, hi = (Decimal(pair[k]).scaleb(shift) for k in ("lo", "hi"))
    if not 0 < lo < hi or (not shift and hi >= 10):
        return None
    return lo, hi


def _be_reason(name, bound, actual, level):
    target, shown = _fraction_range(bound), _fraction_range(actual)
    if not target or not shown:
        return None
    lo, hi = shown
    violations = []
    for key, end, failure in (("lo", "下限", lo + _half(lo) < target[0]),
                              ("hi", "上限", hi - _half(hi) > target[1])):
        if failure:
            violations.append(f"{end} {actual[key]}{'%' if actual['lp'] else ''}")
    if violations:
        pct = "%" if bound["lp"] else ""
        return (f"{name} 几何均值比的 {level}% 置信区间{'、'.join(violations)}超出本稿接受范围 "
                f"[{bound['lo']}{pct}, {bound['hi']}{pct}]。原文要求整个区间落入该范围，"
                "与已达到生物等效性标准的结论冲突。请核对区间和对应的判定。")
    return None


def _be_text(history, verdict):
    if not history or not _BE_PASS.search(verdict.text) or _BE_NEGATIVE.search(verdict.text):
        return None
    actual = verdict if _CI.search(verdict.text) else history[-1]
    back = 1 if actual is verdict else 2
    if len(history) < back:
        return None
    method = history[-back]
    criterion, pair = _be_criterion(method), _only(_CI, actual.text)
    if not criterion or not pair or criterion[0] != Decimal(pair["level"]):
        return None
    head = actual.text[:pair.start()]
    if not re.search(_GMR, head, re.I):
        return None
    marker = _only(_GIVEN_GMR, head) or _only(re.compile(_GMR, re.I), head)
    if not marker or re.sub(r"[\s,，:（(\[【]|其|对应的|的|\b(?:with|and|a|the)\b", "",
                            head[marker.end():], flags=re.I):
        return None
    texts = [method.text, actual.text, verdict.text]
    text = " ".join(texts)
    names = _metrics(text)
    if (len(names) != 1 or not _metrics(actual.text) or _BE_SKIP.search(text)
            or _DIFFERENT.search(text) or not _conditions_match(texts)
            or (_FORWARD.search(text) and _REVERSE.search(text))):
        return None
    if reason := _be_reason(next(iter(names)), criterion[1], pair, criterion[0]):
        return _issue("BE-INTERVAL", "结论与明细", reason,
                      verdict.quote("生物等效性结论", focus=_BE_PASS.search(verdict.text).start())
                      + actual.quote("报告的几何均值比置信区间", focus=pair.start("lo"))
                      + method.quote("本稿的区间判据", focus=criterion[1].start("lo")))
    return None


def _be_table(t, matrix, method, context):
    criterion = _be_criterion(method)
    if not criterion or _BE_SKIP.search(context) or _DIFFERENT.search(context):
        return
    headers = matrix[0]
    metric = stat._column(headers, r"评价指标|指标|PK参数|参数|endpoint|parameter")
    gmr = stat._column(headers, rf"(?:{_GMR})(?:[（(]{_DIR}[)）])?(?:[（(]?%[)）]?)?")
    claim = stat._column(headers, r"(?:生物等效性?|BE)(?:结论|判定|评价|结果)|bioequivalence")
    ci = stat._single([c for c, h in enumerate(headers) if (m := _LEVEL_CI.fullmatch(h))
                       and Decimal(m["level"]) == criterion[0]])
    if None in (metric, gmr, claim, ci) or (_FORWARD.search(context) and _REVERSE.search(context)):
        return
    for r, row in enumerate(matrix[1:], 1):
        if _BE_SKIP.search(" ".join(row)) or _DIFFERENT.search(" ".join(row)):
            continue
        if not re.fullmatch(r"通过|达标|达到|满足|符合|等效|生物等效|是|passed|yes|met", row[claim], re.I):
            continue
        names = _metrics(row[metric])
        actual = re.fullmatch(stat._PAIR, row[ci], re.I)
        if (len(names) != 1 or not actual or _metrics(method.text) - names
                or not _conditions_match([method.text, t.caption, " ".join(row)])):
            continue
        reason = _be_reason(next(iter(names)), criterion[1], actual, criterion[0])
        if reason and (refs := _row_refs(t, r, [claim, ci, metric, gmr])):
            yield _issue("BE-INTERVAL", "结论与明细", reason,
                         refs + method.quote("本稿的区间判据", focus=criterion[1].start("lo")))


def _inspect_table(t, method, caption, notes):
    if not t.cell_ids or not t.rows or not t.header or any(len(row) != len(t.header) for row in t.rows):
        return
    matrix = [[_compact(value) for value in row] for row in [t.header, *t.rows]]
    context = " ".join([t.caption, *t.header, notes, method.text if method else ""])
    if _EXAMPLE.search(context):
        return
    yield from _event_rates(t, matrix, context)
    yield from _quantile_table(t, matrix, context)
    for check, signal in ((_wald_table, _WALD), (_gm_table, _DIRECT), (_be_table, _BE_STANDARD)):
        local = caption if caption and signal.search(caption.text) else method
        yield from check(t, matrix, local, context)


def check_inference_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """逐段和逐格核对，标题、未读处、参考文献及表格均切断跨句推断。"""
    result = CheckResult("AI22")
    table_ids, notes, prose = {}, defaultdict(list), []
    for table in tables:
        if table.unit_id:
            table_ids[table.unit_id] = table
        for (r, c), loc in table.cell_ids.items():
            if c == 0:
                table_ids[loc] = table
    for u in doc.units:
        if u.unread or _is_reference_section(u):
            continue
        if u.kind == KIND_FOOTNOTE or re.match(r"^(?:表注|注)\s*[:：]", u.text):
            notes[u.page].append(u.text)
        if (u.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE) or
                (u.kind == KIND_TABLE_ROW and u.unit_id not in table_ids and not re.search(r"\t|\s{2,}", u.text))):
            prose.append(u)
    page_notes = {k: " ".join(parts) for k, parts in notes.items()}
    # 存在全局阈值时，AI14 已统一核对；多重检验和显著性水准分配须单独解释。
    alpha = not any(stat._MULTIPLICITY.search(u.text) for u in prose) and not stat._declared_level(prose)
    readable = {id(u) for u in prose}
    history, seen = deque(maxlen=2), set()
    section = None
    for u in doc.units:
        table = table_ids.get(u.unit_id)
        key = (u.page, u.section, u.section_no)
        if key != section:
            history.clear()
            section = key
        if u.unread or _is_reference_section(u):
            history.clear()
            if table:
                seen.add(id(table))
            continue
        local_notes = page_notes.get(u.page, "")
        if table:
            if id(table) not in seen:
                seen.add(id(table))
                caption = _Sentence(u, 0, u.text.translate(stat._WIDTH)) if u.text == table.caption else None
                result.findings.extend(_inspect_table(table, history[-1] if history else None, caption, local_notes))
            history.clear()
            continue
        if id(u) not in readable or u.kind == KIND_FOOTNOTE:
            history.clear()
            continue
        for start, text in stat._sentences(u):
            if not text.strip():
                continue
            if (len(text) > 450 or _EXAMPLE.search(text) or u.text[start + len(text):start + len(text) + 1] in {"?", "？"}
                    or _DIFFERENT.search(local_notes)):
                history.clear()
                continue
            current = _Sentence(u, start, text)
            before = history[-1] if history else None
            if before and alpha and (issue := _primary_level(before, current)):
                result.findings.append(issue)
            for issue in (_quantile_text(current), _wald_text(before, current),
                          _gm_text(history, current), _be_text(history, current)):
                if issue:
                    result.findings.append(issue)
            history.append(current)
    for table in tables:
        if id(table) not in seen:
            seen.add(id(table))
            result.findings.extend(_inspect_table(table, None, None, page_notes.get(table.page, "")))
    return result
