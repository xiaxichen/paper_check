"""AI14：核对单个统计报告项，保留原始数字、显示精度和对应锚点。"""

from __future__ import annotations

from collections import defaultdict
from decimal import Decimal
import math
import re

from .ai04_numeric import ParsedTable
from .findings import CheckResult, make_finding, make_source
from .units import DocumentText, KIND_FOOTNOTE, KIND_PARAGRAPH, KIND_TABLE_ROW, TextUnit


# 每个字符一一映射，归一化后的偏移量仍指向原稿。限制位数，避免读到长编码的一部分。
_WIDTH = str.maketrans("０１２３４５６７８９ＰｐＮｎＺｚＨＲＯＣＩ．％＝＜＞－−＋：［］", "0123456789PpNnZzHROCI.%=<>--+:[]")
_DECIMAL = r"[+-]?(?:\d{1,12}(?:\.\d{1,12})?|\.\d{1,12})"
_NUM = _DECIMAL + r"(?:[eE][+-]?\d{1,3})?"
_END = r"(?![A-Za-z_⁰¹²³⁴⁵⁶⁷⁸⁹]|[.,]\d|\s*(?:\d|[%×÷/^／·∙]|[x*]\s*10|[+\-~～–—.]\s*\d))"
_BREAK = re.compile(r"[。；;！？!?\n]|\.(?!\s*\d)")
_REFERENCE = re.compile(r"参考文献|参考资料|references|bibliography", re.I)
_EXAMPLE = re.compile(r"反例|示例|举例|例如|假设为|误写|误印|误报|错写|勘误|举例说明|for example|e\.g\.", re.I)


def _issue(rule: str, reason: str, source: dict, related=()) -> dict:
    warning = rule in {"GRIM-MEAN", "P-ZERO", "P-SIGNIFICANCE", "Z-P", "CI-POINT"}
    evidence = []
    for item in [source, *related]:
        entry = dict(item)
        rest = entry.pop("_otherLines", ())
        evidence.extend([entry, *rest])
    return make_finding(
        direction="AI14", rule_id=f"AI14-{rule}",
        local_id=f"AI14-{rule}-{source['unitId']}-{source.get('offset', 0)}",
        category="统计核对" if rule in {"GRIM-MEAN", "Z-P", "CI-POINT"} else "统计报告",
        severity="Warning" if warning else "Error", min_tier="standard" if warning else "relaxed",
        source=evidence[0], related=evidence[1:], reason=reason,
    )


def _quote(unit: TextUnit, start: int, end: int, note: str, offset: int | None = None) -> dict:
    """PDF 合并行以数值所在行作主位置，每条原始行分别交给定位器。"""
    offset = start if offset is None else offset
    if len(unit.sub_lines) > 1 and " ".join(unit.sub_lines) == unit.text:
        parts, pos = [], 0
        for line in unit.sub_lines:
            left, right = max(start, pos), min(end, pos + len(line))
            pos += len(line) + 1
            if left >= right:
                continue
            main = left <= offset < right
            item = dict(unit.to_source(excerpt=unit.text[left:right], note=note),
                        offset=offset if main else left)
            parts.insert(0 if main else len(parts), item)
        if parts:
            return dict(parts[0], _otherLines=parts[1:])
    return dict(unit.to_source(excerpt=unit.text[start:end], note=note), offset=offset)


def _single(values):
    return values[0] if len(values) == 1 else None


# GRIM 的分母必须来自同一组实际评分。条目取平均与每人总分的分母不同。
_INTEGER = re.compile(
    r"整数(?:计分|评分|打分|分值|得分|总分|项目|分数|量表|条目|作答|数据|取值)|计分步长为?1分|"
    r"(?:评分|计分|得分|总分|分值|分数|取值|作答|回答|数据).{0,12}?(?:整数|整分)|"
    r"integer[ -](?:valued|scor\w*|item\w*|ratings?|responses?|data)", re.I)
_ONE = re.compile(r"单(?:个)?(?:项|题|条目)|每人(?:仅)?一(?:次|个|条)|single[ -]item", re.I)
_LIKERT = re.compile(r"Likert|李克特", re.I)
_MULTI = re.compile(r"条目|量表|多项|多题|[2-9二三四五六七八九十]\s*(?:个)?[题项]|items?|composite", re.I)
_ITEMS = re.compile(r"每(?:人|名受试者|位受试者)(?:均)?(?:完成|回答|填写|评定|有)?\s*(\d{1,4})\s*(?:个)?(?:整数(?:评分)?)?(?:条目|题|项目)")
_ITEM_AVERAGE = re.compile(r"条目(?:的)?(?:等权)?平均(?:分|值)?|条目均分|等权(?:取)?平均|各题(?:的)?平均分")
_SKIP_MEAN = re.compile(
    r"连续|非整数|半分|小数计分|加权|权重|调整|校正|几何|调和|最小二乘|模型|估计|预测|"
    r"变换|标准化|换算|转换|插补|填补|插值|缺失|缺测|缺答|漏答|脱落|排除|剔除|重复测量|"
    r"截尾|截断|取整|舍去|舍入后|取近似|约为|多次|多组|分别|各组|筛选|计划入组|其中|"
    r"[2-9两二三四五六七八九十]\s*(?:个)?单(?:题|项)|\d\s*(?:或|至|到|[-~～–—×/、])\s*\d+\s*(?:名|人|例)|"
    r"组间差|均值差|浓度|年龄|身高|体重|血压|VAS|LSM(?:EAN)?|continuous|weighted|adjusted|"
    r"geometric|least[ -]squares|imput\w*|missing|transformed|trimmed|truncated|model[ -]based", re.I)
_N = re.compile(r"(?:(?<![a-z0-9_])n\s*(?:=|为|:)|(?:样本量|有效人数|有效例数|有效样本数)\s*(?:为|:|=)?)"
                r"\s*(\d{1,9})(?![.,，]\d|[\d%a-z]|\s*(?:或|至|到|[-~～–—×/、])\s*\d)"
                r"|(?<!\d[,，])(?<![\d.\-])(\d{1,9})\s*(?:人(?!次)|例|名)(?!次)", re.I)
_MEAN = re.compile(rf"(?:平均分|平均值|均值|均分|平均|(?<![a-z])mean|(?<![a-z])M(?=\s*=))\s*"
                   rf"(?:(?:为|是|:|=|was|is)\s*)?(?P<mean>{_DECIMAL}){_END}", re.I)
_SCALE = re.compile(r"(?<![.\d])([+-]?\d{1,5})\s*(?:至|到|-|–|—|~|～|to)\s*([+-]?\d{1,5})"
                    r"\s*(?=分|点|级|整数|[）)\]】]|Likert)", re.I)


def _grim_reason(mean: str, n: int, description: str) -> str | None:
    """两个半单位端点都计入。用整数除法判断舍入区间内是否存在整数总分。"""
    if n <= 0 or _SKIP_MEAN.search(description):
        return None
    single = _ONE.search(description)
    if not (_INTEGER.search(description) or (single and _LIKERT.search(description))):
        return None
    items = 1
    if _ITEM_AVERAGE.search(description) and not single:
        count = _single(_ITEMS.findall(description))
        if not count or not 1 <= int(count) <= 9999:
            return None
        items = int(count)
    elif _MULTI.search(description) and not (single or re.search(r"总分(?:均)?为整数|整数总分", description)):
        return None
    if single and re.search(r"多题|多项|多个条目|多条目|复合|子量表", description):
        return None
    scales = _SCALE.findall(_CI.sub("", description))
    value = Decimal(mean)
    if len(scales) > 1:
        return None
    if scales:
        a, b = map(int, scales[0])
        if a >= b:
            return None
        if value < a or value > b:
            return (f"均值 {mean} 超出文中评分范围 {a} 至 {b} 分。"
                    "请核对原始评分范围、计分方式和均值。")
    digits = -value.as_tuple().exponent
    scale = 10 ** digits
    denominator = n * items
    if denominator >= scale:
        return None
    scaled = int(value * scale)
    lo, hi = (2 * scaled - 1) * denominator, (2 * scaled + 1) * denominator
    divisor = 2 * scale
    if -(-lo // divisor) <= hi // divisor:
        return None
    basis = f"{n} 人 × {items} 个条目，分母为 {denominator}" if items > 1 else f"样本量为 {n}"
    return (f"按整数评分的算术均值核对（GRIM），{basis}。均值 {mean} 保留 {digits} 位小数，"
            f"对应总分应在 [{Decimal(lo) / divisor}, {Decimal(hi) / divisor}] 内，"
            "两端均计入后仍无整数。请核对实际作答人数、条目数、舍入方式和原始汇总。")


# P 值只核对可判定的区间。对“P < 1.2”这类宽松上界，区间中仍有合法值。
_P_LABEL = r"(?<![a-z0-9_Δ∆/])p(?:\s*(?:值|[- ]?value))?"
_P_OP = r"(?:<=|>=|等于|[=<>≤≥:为])"
_SUPER = str.maketrans("⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹", "-+0123456789")
_POWER = r"(?:\s*[×x·∙*]\s*10\s*(?P<power>\^\s*[+-]?\d{1,3}|[+\-]\d{1,3}|[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]{1,3}))?"
_PV = rf"(?P<number>{_NUM}){_POWER}(?P<pct>\s*%)?"
_P = re.compile(rf"{_P_LABEL}\s*(?P<op>{_P_OP})\s*{_PV}{_END}", re.I)
_P_CELL = re.compile(rf"(?:{_P_LABEL}\s*)?(?P<op>{_P_OP})?\s*{_PV}\s*[*†‡]{{0,3}}", re.I)
_OTHER_P = re.compile(r"压力|压强|功率|磷浓度|(?:参数|指数|模型|阶数)\s*p|分配系数|log\s*P|pressure|power\s*P", re.I)
_P_UNIT = re.compile(r"\s*(?:[kMGh]?Pa|mmHg|bar|atm|[mk]?W|mmol|[kmuμ]?g|[μm]?L|h|hr|s|min|kHz|Hz|"
                     r"瓦|帕|毫巴|兆帕|个单位|小时|秒|毫克|分钟)(?![a-z])", re.I)
_LEVEL = re.compile(
    rf"(?:α|(?<![a-z])alpha|(?:显著性|检验)(?:水平|水准)|significance level)\s*"
    rf"(?:(?:设定为|设为|取|为|=|:|of|(?:was |is )?set (?:at|to)|was|is)\s*)?{_PV}{_END}", re.I)
_CRITERION = re.compile(
    rf"{_P_LABEL}\s*<\s*{_PV}\s*(?:时)?(?:视|认为|判定|定义|表明|表示|提示)?"
    r"(?:为)?(?:差异)?(?:有|具有)?统计学意义", re.I)
_CLAIM = re.compile(
    r"(?P<no>(?:没有|无|未见|未发现|未达到?|未能达到?|不具备?|不具有|未具有|未显示出?)统计学(?:意义|显著性)|"
    r"差异(?:无显著性|不显著)|(?:无|未见|没有)显著(?:性)?差异|(?:no|not)\s+statistically significant|"
    r"did not reach statistical significance)|(?P<yes>(?<![未无不])(?:具有|有|达到|显示出?)统计学(?:意义|显著性)|"
    r"差异显著|有显著(?:性)?差异|statistically significant)", re.I)
_SKIP_DECISION = re.compile(
    r"多重|校正|调整|单侧|单尾|门控|守门|序贯|非劣|等效|趋势|名义|未校正|探索性|"
    r"若|如果|假如|定义|规定|但|而|另|分别|相比之下|相反|并非|未必|可能|无法|尚无|无证据|"
    r"未(?:能)?(?:证明|说明|证实)|不足以|不(?:能|足|认为)|"
    r"multiplicity|adjusted|corrected|bonferroni|holm|hochberg|gatekeeping|one[ -](?:sided|tailed)|"
    r"noninferior|equivalence|nominal|however|\bbut\b|if\s+", re.I)
_MULTIPLICITY = re.compile(
    r"多重(?:性|比较|检验)|门控|序贯|α\s*分配|bonferroni|hochberg|holm\b|multiplicity|multiple (?:comparisons|testing)",
    re.I)
_SPECIFIC_SCOPE = re.compile(
    r"主要|次要|亚组|终点|期中|组间|组内|人群|队列|患者|受试者|女性|男性|成人|儿童|老年|"
    r"剂量|安全性|有效性|分析集|[甲乙丙丁A-Z]组|endpoint|outcome|subgroup|population|cohort|"
    r"patients|adults|children|\b(?:ITT|FAS|PPS|PP|SS|men|women|male|female)\b", re.I)
_NEUTRAL_LEVEL = re.compile(
    r"本(?:次)?(?:研究|试验|分析)|所有|全部|各项|统一|采用|使用|设定为?|设为|预设|预先|按|以|均|"
    r"双侧|双尾|统计学?|显著性|假设|检验|水准|水平|为|取|的|"
    r"\b(?:the|a|an|two[ -](?:sided|tailed)|significance|level|of|at|was|set|to|tests?|testing|"
    r"prespecified|used|we|all|analyses|in|this|study|trial)\b|[\s,，:（）()\[\]=]", re.I)


def _probability(m: re.Match) -> Decimal:
    value = Decimal(m["number"])
    if m["power"]:
        value = value.scaleb(int(m["power"].lstrip("^ ").translate(_SUPER)))
    return value.scaleb(-2) if m["pct"] else value


def _p_rule(m: re.Match) -> tuple[str, str] | None:
    value, op = _probability(m), m["op"] or "="
    impossible = ((value < 0 and op not in {">", ">=", "≥"}) or
                  (value > 1 and op not in {"<", "<=", "≤"}) or
                  (value == 0 and op == "<") or (value == 1 and op == ">"))
    if impossible:
        return "P-RANGE", f"文中报告「{m[0]}」。P 值须在 0 到 1 之间，含两端。请核对小数点、符号和统计输出。"
    if value == 0 and op in {"=", ":", "为", "等于", "≤", "<="}:
        return "P-ZERO", (f"此处 P 值写为「{m[0]}」。零可能来自显示精度或数值下溢。"
                          "请查阅更高精度的输出，按实际精度报告数值或上界。")
    return None


def _decision_reason(m: re.Match, level: Decimal, positive: bool, claim: str) -> str | None:
    p, op = _probability(m), m["op"] or "="
    if not (0 <= p <= 1 and 0 < level < 1):
        return None
    if op in {">", "≥", ">="}:
        conflict = positive and (p > level or (op == ">" and p == level))
    elif op in {"<", "≤", "<="}:
        conflict = not positive and (p < level or (op == "<" and p == level))
    else:
        half = Decimal("0.5").scaleb(p.as_tuple().exponent)
        conflict = p - half > level if positive else p + half < level
    if conflict:
        side = "高于" if positive else "低于"
        return (f"按报告的检验水准 α = {level}，此处 P 值「{m[0]}」{side}该水准，"
                f"与「{claim}」的判定有出入。请核对检验对象、适用水准和校正方法。")
    return None


# 双侧标准正态：P = erfc(|Z|/√2)。明确未校正且仅有一对同源统计量时才复算。
_Z = re.compile(rf"(?<![A-Za-z0-9_Δ])z(?:\s*(?:值|(?:检验)?统计量|[- ]?statistic))?\s*"
                rf"(?:=|:|为|was|is)\s*(?P<z>{_DECIMAL}){_END}", re.I)
_TWO = re.compile(r"双侧|双尾|two[ -](?:sided|tailed)", re.I)
_RAW = re.compile(r"(?:未经?|无)(?:进行|做|作)?(?:多重(?:比较|性|检验)?)?(?:校正|调整)|"
                  r"\bun(?:adjusted|corrected)\b|without (?:multiplicity )?(?:adjustment|correction)", re.I)
_Z_OTHER = re.compile(
    r"单侧|单尾|单边|非双侧|连续性|校正|调整|校准|修正|重抽样|置换|模拟|精确|确切|秩和|得分|分数|"
    r"临界|阈值|标准化|协变量|多重|检验水准|显著性水平|分组|分别|另|而|但|假设|示例|"
    r"one[ -](?:sided|tailed)|adjust|correct|exact|permutation|bootstrap|multiplicity|wilcoxon|"
    r"bonferroni|holm|hochberg|mann[ -]whitney|critical|threshold|z[ -]score|"
    r"(?<![a-z])(?:t|f|χ²|χ2|chi-square)\s*(?:[（(]|=)", re.I)


def _z_applicable(context: str) -> bool:
    return bool(_TWO.search(context) and _RAW.search(context)
                and not _Z_OTHER.search(_RAW.sub("", context)))


def _z_reason(raw: str, p: re.Match) -> str | None:
    z, value = abs(Decimal(raw)), _probability(p)
    half = Decimal("0.5").scaleb(z.as_tuple().exponent)
    if z + half > 37 or not 0 < value <= 1:
        return None
    # |Z| 的下界跨过 0 时取 0。保留半舍入边界，并给 erfc 留相对数值余量。
    lo = math.erfc(float(z + half) / math.sqrt(2))
    hi = math.erfc(float(max(z - half, 0)) / math.sqrt(2))
    rounding = Decimal("0.5").scaleb(value.as_tuple().exponent)
    if p["op"] in {"<", "<=", "≤"}:
        pmin, pmax = Decimal(0), value
    elif p["op"] in {">", ">=", "≥"}:
        pmin, pmax = value, Decimal(1)
    else:
        pmin, pmax = value - rounding, value + rounding
    if pmax < Decimal(str(lo * (1 - 1e-12))) or pmin > Decimal(str(hi * (1 + 1e-12))):
        return (f"按文中的双侧未校正 Z 检验复算，Z = {raw} 对应的 P 值约在 "
                f"[{lo:.8g}, {hi:.8g}] 内。考虑 Z 和 P 的报告精度后，该范围与「{p[0]}」仍无交集。"
                "请核对检验统计量、单双侧设定、校正方法和 P 值。")
    return None


# 先核对两端顺序。仅对直接相连的同一比值与常规区间补做点估计核对。
_CI_LABEL = r"(?<![A-Za-z0-9.])(?:\d{1,3}(?:\.\d+)?\s*%\s*)?(?:置信区间|confidence\s*interval|CI(?![A-Za-z]))"
_PAIR = (rf"[\[【(（]?\s*(?:下限\s*[为=:]?\s*)?(?P<lo>{_NUM})(?P<lp>\s*%)?\s*"
         rf"(?:[,，、~～–—-]|至|到|to)\s*(?:上限\s*[为=:]?\s*)?(?P<hi>{_NUM})(?P<hp>\s*%)?"
         r"(?:\s*[\]】)）])?")
_CI = re.compile(rf"{_CI_LABEL}\s*+(?:[(（\[]CI[)）\]]\s*+)?(?:(?:为|是|:|=|,|，|was|is)\s*+)?{_PAIR}{_END}", re.I)
_RATIO = (r"(?<![a-z0-9_])(?:(?:风险比|危险比|风险率比|危险率比|相对风险比?|相对危险度|"
          r"优势比|比值比|比数比|hazard ratio|risk ratio|relative risk|odds ratio)"
          r"(?:\s*[（(]\s*(?:HR|RR|OR)\s*[）)])?|(?-i:HR|RR|OR))(?![a-z])")
_POINT = re.compile(rf"(?P<label>{_RATIO})\s*+(?:(?:的)?点估计(?:值)?\s*)?"
                    rf"(?:(?:为|是|:|=|of|was|is)\s*)?(?P<x>{_NUM}){_END}", re.I)
_CI_METHOD = re.compile(
    r"自助|自举|重抽样|重采样|再抽样|再采样|百分位|百分数法|非中心|偏态|偏差校正|偏倚校正|截断|截尾|"
    r"非对称|偏斜|非参数|轮廓似然|剖面似然|贝叶斯|后验|置换|精确法|"
    r"boot[ -]?strap|resampl|jackknife|percentile|non[ -]?central|non[ -]?parametric|bias[ -]correct|"
    r"truncat|asymmetric|profile[ -]likelihood|bayes|posterior|permutation|\b(?:BCa|HPD|exact)\b", re.I)
_CI_OTHER = re.compile(
    r"调整|校正|修正|校准|对数|插补|变换|转换|加权|模拟|单侧|单边|多重|分别|不同(?:方法|模型|人群|分析)|"
    r"(?:模型|方法)\s*[A-Z甲乙丙丁\d]|其他(?:方法|模型)|另一|另用|来自|另行|另按|相反|反向|倒数|亚组|截取|心率|呼吸率|脉搏|"
    r"adjust|correct|transform|imput|weighted|one[ -]sided|different|other (?:method|model)|"
    r"(?:model|method)\s+[a-z0-9]\b|subgroup|reciprocal|log(?:arithm)?\b|heart rate|respiratory rate|bpm\b", re.I)
_SPREAD_LABEL = (r"(?:(?:标准差|标准误(?:差)?|standard\s+(?:deviation|error))"
                 r"(?:\s*[（(]\s*(?:SD|SEM?)\s*[)）])?|(?<!协)方差|SD|SEM?)")
_SPREAD = re.compile(rf"(?<![A-Za-zΔ∆])(?P<label>{_SPREAD_LABEL})\s*(?:为|是|:|=|was|is)\s*"
                     rf"(?P<num>{_NUM}){_END}", re.I)
_OTHER_SPREAD = re.compile(r"协方差|方差分量|随机效应|差值|变化量|变化值|对数|偏差|估计值|log\s*|delta|change (?:in|of)", re.I)


def _ci_reason(lo: str, hi: str, pct: str = "") -> str | None:
    if Decimal(lo) > Decimal(hi):
        return (f"置信区间的下限 {lo}{pct} 高于上限 {hi}{pct}。"
                "请核对上下限的顺序、正负号和原始统计输出。")
    return None


def _spread_reason(label: str, value: str) -> str | None:
    if Decimal(value) < 0:
        return f"「{label}」报告为 {value}。标准差、标准误和样本方差均应为非负数，请核对符号和列名。"
    return None


def _pair_reason(m: re.Match) -> str | None:
    if bool(m["lp"]) != bool(m["hp"]):
        return None
    return _ci_reason(m["lo"], m["hi"], "%" if m["lp"] else "")


def _point_reason(label: str, point: str, lo: str, hi: str) -> str | None:
    """保留点和近端边界各自的半舍入，再留出两者中较粗的一整个末位单位。"""
    x, a, b = map(Decimal, (point, lo, hi))
    if x <= 0 or a <= 0 or a >= b or a <= x <= b:
        return None
    bound = a if x < a else b
    dx = Decimal(1).scaleb(x.as_tuple().exponent)
    db = Decimal(1).scaleb(bound.as_tuple().exponent)
    if abs(x - bound) <= (dx + db) / 2 + max(dx, db):
        return None
    return (f"「{label}」点估计为 {point}，所列置信区间为 [{lo}, {hi}]。"
            "考虑报告精度后，点估计仍在区间之外。请核对比值方向、分析人群、区间算法和抄录结果。")


def _paired_point(text: str, interval: re.Match) -> re.Match | None:
    if interval["lp"] or interval["hp"] or not re.match(r"(?:90|95|99)(?:\.0+)?\s*%", interval[0]):
        return None
    point = _single(list(_POINT.finditer(text)))
    if not point or point.end() > interval.start():
        return None
    # 中间只容许分隔符和连接词，避免把另一指标、时间点或人群的区间接到前一个数值。
    between = text[point.end():interval.start()]
    if re.sub(r"[\s,，:（(\[【]|其|相应的|对应的|双侧|\b(?:with|and|a|the|two[ -]sided)\b", "", between, flags=re.I):
        return None
    return point


def _sentences(unit: TextUnit):
    text = unit.text.translate(_WIDTH)
    start = 0
    for end in _BREAK.finditer(text):
        if end.start() > start:
            yield start, text[start:end.start()]
        start = end.end()
    if start < len(text):
        yield start, text[start:]


def _nearby_level(unit: TextUnit, start: int, text: str):
    """相邻声明须能完整解析为通用检验水准，含未知限定词时放弃跨句推断。"""
    if len(text) > 140 or _SPECIFIC_SCOPE.search(text) or _SKIP_DECISION.search(text) or _EXAMPLE.search(text):
        return None
    m = _single([*_LEVEL.finditer(text), *_CRITERION.finditer(text)])
    if not m or _NEUTRAL_LEVEL.sub("", text[:m.start()] + text[m.end():]):
        return None
    return _probability(m), _quote(unit, start, start + len(text), "邻近声明的检验水准", start + m.start())


def _declared_level(units: list[TextUnit]) -> tuple[Decimal, dict] | None:
    """仅将全稿统一的明确规则带入其它段落。遇到多个水准或调整方案时仅做局部核对。"""
    levels = set()
    declaration = None
    for unit in units:
        for start, sentence in _sentences(unit):
            if _EXAMPLE.search(sentence):
                continue
            if _MULTIPLICITY.search(sentence):
                return None
            for pattern in (_LEVEL, _CRITERION):
                for m in pattern.finditer(sentence):
                    level = _probability(m)
                    levels.add(level)
                    if len(levels) > 1:
                        return None
                    if _SKIP_DECISION.search(sentence) or _SPECIFIC_SCOPE.search(sentence):
                        continue
                    if (re.search(r"统一|均以|所有|全部|各项|all tests|all analyses", sentence, re.I)
                            and _nearby_level(unit, start, sentence)):
                        declaration = level, _quote(unit, start, start + len(sentence), "文中声明的检验水准",
                                                    start + m.start())
    return declaration


def _same_result(text: str, p: re.Match, claim: re.Match) -> bool:
    """拒绝跨指标拼接，如“终点 A 显著，终点 B 的 P=…” 。"""
    group = r"(?:[A-Z甲乙丙丁]|试验|对照|安慰剂)组"
    compared = re.sub(rf"{group}\s*(?:与|和|及|比|较|vs\.?)\s*{group}", "两组", text)
    if len(re.findall(group, compared)) > 1:
        return False
    if claim.start() < p.start():
        between = text[claim.end():p.start()]
    else:
        between = text[p.end():claim.start()]
    between = _LEVEL.sub("", between)
    return not re.search(r"终点|亚组|组别|剂量|时间点|症状|治疗后|治疗前|基线|指标|第\d+|"
                         r"endpoint|outcome|group [a-z]\b", between, re.I)


def _prose(unit: TextUnit, common, notes: str, previous, allow_adjacent: bool, allow_point: bool):
    adjusted = re.search(r"插补|缺失|加权|调整均值|校正均值|截断|截尾|imput\w*|weighted", unit.text, re.I)
    allow_point = allow_point and not _CI_OTHER.search(unit.text + " " + notes)
    for start, text in _sentences(unit):
        preceding, previous = previous, None
        if _EXAMPLE.search(text):
            continue
        end = start + len(text)
        intervals = list(_CI.finditer(text))
        for m in intervals:
            if re.search(r"心脏指数|心指数|cardiac index|单侧|one[ -]sided", text, re.I):
                continue
            if re.match(r"CI(?!\s*(?:[=:为是]\s*)?[\[【(（])", m[0], re.I):
                continue
            if re.match(r"\s*[,，]\s*[+-]?\d", text[m.end():]):
                continue
            if reason := _pair_reason(m):
                yield _issue("CI-ORDER", reason,
                             _quote(unit, start + m.start(), start + m.end(), "置信区间", start + m.start("lo")))
            elif (allow_point and len(intervals) == 1 and len(text) <= 240
                  and (point := _paired_point(text, m))
                  and (reason := _point_reason(point["label"], point["x"], m["lo"], m["hi"]))):
                yield _issue("CI-POINT", reason,
                             _quote(unit, start + point.start(), start + point.end(), "比值点估计", start + point.start("x")),
                             [_quote(unit, start + m.start(), start + m.end(), "对应置信区间", start + m.start("lo"))])
        if not _OTHER_SPREAD.search(text):
            for m in _SPREAD.finditer(text):
                if reason := _spread_reason(m["label"], m["num"]):
                    yield _issue("NEGATIVE-SPREAD", reason,
                                 _quote(unit, start + m.start(), start + m.end(), "离散程度", start + m.start("num")))
        mean = _single(list(_MEAN.finditer(text)))
        if mean and not adjusted and len(text) <= 240 and not _SKIP_MEAN.search(notes):
            n = _single(list(_N.finditer(text)))
            if (n and not re.search(r"(?:组|队列|亚组|男性|女性|儿童|成人|老年|部分)(?:患者|受试者)?",
                                    text[n.end():mean.start()])
                    and (reason := _grim_reason(mean["mean"], int(n[1] or n[2]), text))):
                yield _issue("GRIM-MEAN", reason, _quote(unit, start, end, "整数评分与均值", start + mean.start("mean")))

        if _OTHER_P.search(text):
            continue
        p_values = list(_P.finditer(text))
        for m in p_values:
            if not _P_UNIT.match(text, m.end()) and (issue := _p_rule(m)):
                yield _issue(*issue, _quote(unit, start + m.start(), start + m.end(), "P 值", start + m.start("number")))
        p = _single(p_values)
        if (p and len(text) <= 180 and _z_applicable(text) and not _Z_OTHER.search(_RAW.sub("", notes))
                and not _p_rule(p) and not _P_UNIT.match(text, p.end()) and not _CRITERION.search(text)):
            z = _single(list(_Z.finditer(text)))
            if z and _same_result(text, p, z) and (reason := _z_reason(z["z"], p)):
                yield _issue("Z-P", reason, _quote(unit, start, end, "双侧 Z 检验与 P 值", start + p.start("number")))
        if _SKIP_DECISION.search(text) or _SKIP_DECISION.search(notes):
            continue
        levels = list(_LEVEL.finditer(text))
        criterion = _CRITERION.search(text)
        if not p_values or criterion:
            if allow_adjacent and (levels or criterion):
                previous = _nearby_level(unit, start, text)
            continue
        claim = _single(list(_CLAIM.finditer(text)))
        if (not claim or not p or _p_rule(p) or _P_UNIT.match(text, p.end())
                or len(levels) > 1 or len(text) > 220 or not _same_result(text, p, claim)):
            continue
        related = []
        if levels:
            level = _probability(levels[0])
        elif preceding or common:
            level, source = preceding or common
            related.append(source)
        else:
            continue
        if reason := _decision_reason(p, level, bool(claim["yes"]), claim[0]):
            yield _issue("P-SIGNIFICANCE", reason,
                         _quote(unit, start, end, "P 值与显著性结论", start + p.start("number")), related)


def _cell(table: ParsedTable, row: int, col: int) -> dict:
    anchor = table.cell_ids[row, col]
    value = (table.rows[row - 1] if row else table.header)[col]
    return dict(make_source(page=table.page, unit_id=anchor, locator="table_cell",
                            excerpt=value, note=table.header[col] if row else "表头"),
                locationId=anchor, tableNo=table.source_table_no, row=row, col=col)


def _column(headers: list[str], pattern: str) -> int | None:
    return _single([i for i, h in enumerate(headers) if re.fullmatch(pattern, h, re.I)])


def _mean_column(headers: list[str]) -> int | None:
    generic = r"(?:算术|条目)?(?:平均分|平均值|均值|均分|mean)(?:\s*(?:[（(](?:分|SD|标准差)[）)]|±\s*(?:SD|标准差)))?"
    return _single([i for i, h in enumerate(headers) if re.fullmatch(generic, h, re.I)
                    or ((_INTEGER.search(h) or (_ONE.search(h) and _LIKERT.search(h)))
                        and re.search(r"平均分|平均值|均值|均分|\bmean\b", h, re.I)
                        and not re.search(r"标准误|区间|下限|上限|中位|检验|差异", h))])


def _table_claim(value: str) -> bool | None:
    if m := _CLAIM.fullmatch(value):
        return bool(m["yes"])
    if value.lower() in {"是", "有", "显著", "yes", "significant"}:
        return True
    if value.lower() in {"否", "无", "不显著", "no", "not significant"}:
        return False
    return None


def _table(table: ParsedTable, caption: TextUnit | None, notes: str, common, allow_point: bool):
    headers = [h.strip().translate(_WIDTH).strip("*†‡ ").strip() for h in table.header]
    title = caption.text.translate(_WIDTH) if caption else ""
    context = " ".join([table.caption, notes, *headers])
    if _EXAMPLE.search(table.caption):
        return
    p_cols = [i for i, h in enumerate(headers)
              if re.fullmatch(rf"(?:(?:调整后?|校正后?|adjusted|corrected)\s*)?{_P_LABEL}",
                              _TWO.sub("", _RAW.sub("", h)).strip(), re.I)]
    z_col = _column(headers, r"Z(?:值|统计量|检验统计量|[- ]statistic)?")
    ci_cols = [i for i, h in enumerate(headers) if re.fullmatch(_CI_LABEL, h, re.I)]
    ratio = _column(headers, _RATIO)
    if sum(bool(re.search(_CI_LABEL, h, re.I)) for h in headers) != 1:
        allow_point = False
    spread_cols = [i for i, h in enumerate(headers) if re.fullmatch(_SPREAD_LABEL, h, re.I)]
    lo = _column(headers, rf"{_CI_LABEL}\s*(?:下限|下界|lower(?: limit| bound)?)")
    hi = _column(headers, rf"{_CI_LABEL}\s*(?:上限|上界|upper(?: limit| bound)?)")
    alpha = _column(headers, r"α|alpha|(?:检验|显著性)(?:水平|水准)")
    claim = _column(headers, r"(?:是否(?:有|具有)?)?统计学(?:意义|显著性)|显著性(?:判定)?|statistical significance")
    size = _column(headers, r"(?:n|样本量|有效人数|有效例数|有效样本数|受试者人数|例数)(?:\s*[（(](?:人|例|名|N)[)）])?")
    mean = _mean_column(headers)
    label = _column(headers, r"指标|项目|量表|评分项目|终点|变量|条目|测量指标|参数|item|outcome")
    for r, row in enumerate(table.rows, 1):
        if len(row) != len(headers):
            continue
        values = [v.strip().translate(_WIDTH) for v in row]
        scope = " ".join([context, *values])

        def report(rule, reason, cols, use_title=False, extra=()):
            # 一个值及其列名共同构成证据。缺列、合并格、重复锚点均放弃该条。
            coords = [(k, c) for k in (r, 0) for c in cols]
            ids = [table.cell_ids.get(coord) for coord in coords]
            if not all(ids) or len(ids) != len(set(ids)):
                return
            source, *related = [_cell(table, *coord) for coord in coords]
            if use_title and caption:
                related.append(caption.to_source(note="表题中的适用条件"))
            yield _issue(rule, reason, source, [*related, *extra])

        for c in p_cols:
            p = _P_CELL.fullmatch(values[c])
            if not p or _OTHER_P.search(table.caption) or (label is not None and _OTHER_P.search(values[label])):
                continue
            if issue := _p_rule(p):
                yield from report(*issue, [c])
                continue
            if (len(p_cols) == 1 and z_col is not None and re.fullmatch(_DECIMAL, values[z_col])
                    and _z_applicable(" ".join([title, headers[c], headers[z_col]]))
                    and not _Z_OTHER.search(_RAW.sub("", scope))
                    and (reason := _z_reason(values[z_col], p))):
                yield from report("Z-P", reason, [c, z_col], bool(title))
            if len(p_cols) != 1 or claim is None or _SKIP_DECISION.search(scope):
                continue
            decision = _table_claim(values[claim])
            if decision is None:
                continue
            cols = [c, claim]
            use_title = False
            extra = []
            if alpha is not None:
                m = re.fullmatch(_PV, values[alpha])
                if not m:
                    continue
                level = _probability(m)
                cols.append(alpha)
            elif m := _single(list(_LEVEL.finditer(title))):
                level, use_title = _probability(m), True
            elif common and not _LEVEL.search(context):
                level, ref = common
                extra.append(ref)
            else:
                continue
            if reason := _decision_reason(p, level, decision, values[claim]):
                yield from report("P-SIGNIFICANCE", reason, cols, use_title, extra)

        if not re.search(r"单侧|心(?:脏)?指数|cardiac index|one[ -]sided", scope, re.I):
            for c in ci_cols:
                m = re.fullmatch(_PAIR, values[c], re.I)
                if not m:
                    continue
                if reason := _pair_reason(m):
                    yield from report("CI-ORDER", reason, [c])
                elif (allow_point and ratio is not None and not (m["lp"] or m["hp"])
                      and re.match(r"(?:90|95|99)(?:\.0+)?\s*%", headers[c])
                      and re.fullmatch(_NUM, values[ratio])
                      and not (_CI_OTHER.search(scope) or _CI_METHOD.search(scope))
                      and (reason := _point_reason(headers[ratio], values[ratio], m["lo"], m["hi"]))):
                    yield from report("CI-POINT", reason, [ratio, c])
            if lo is not None and hi is not None:
                if re.findall(r"[\d.]+", headers[lo]) == re.findall(r"[\d.]+", headers[hi]):
                    a, b = (re.fullmatch(rf"({_NUM})\s*(%?)", values[c]) for c in (lo, hi))
                    if a and b and a[2] == b[2] and (reason := _ci_reason(a[1], b[1], a[2])):
                        yield from report("CI-ORDER", reason, [lo, hi])
        if not _OTHER_SPREAD.search(scope):
            for c in spread_cols:
                if re.fullmatch(_NUM, values[c]) and (reason := _spread_reason(headers[c], values[c])):
                    yield from report("NEGATIVE-SPREAD", reason, [c])

        if mean is None or size is None or _SKIP_MEAN.search(scope):
            continue
        n = re.fullmatch(r"(\d{1,9})\s*(?:人|例|名)?", values[size])
        x = re.fullmatch(rf"({_DECIMAL})\s*(?:分|±\s*{_DECIMAL}|[（(]\s*{_DECIMAL}\s*[）)])?", values[mean])
        if not n or not x:
            continue
        description = title + " " + headers[mean]
        cols = [mean, size]
        if label is not None:
            description += " " + values[label]
            cols.append(label)
        if reason := _grim_reason(x[1], int(n[1]), description):
            yield from report("GRIM-MEAN", reason, cols, bool(title))


def check_stat_audit(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """同一段或同一行内核对统计量。表格仅使用可定位的结构化单元格。"""
    result = CheckResult("AI14")
    by_id = {u.unit_id: u for u in doc.units}
    table_ids = {loc for table in tables for loc in table.cell_ids.values()}
    notes = defaultdict(list)
    units = []
    for u in doc.units:
        if u.unread or not u.text or _REFERENCE.search(u.section or ""):
            continue
        if u.kind == KIND_FOOTNOTE:
            notes[u.page].append(u.text)
        if u.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE) or (
                u.kind == KIND_TABLE_ROW and u.unit_id not in table_ids and not re.search(r"\t|\s{2,}", u.text)):
            units.append(u)
    common = _declared_level(units)
    footnotes = {page: " ".join(parts) for page, parts in notes.items()}
    allow_adjacent = not any(_MULTIPLICITY.search(u.text) for u in units)
    allow_point = not any(_CI_METHOD.search(u.text) for u in units)
    readable = {id(u) for u in units}
    for i, unit in enumerate(doc.units):
        if id(unit) not in readable:
            continue
        previous, regular_ci = None, allow_point
        for j in (i - 1, i + 1):
            if not 0 <= j < len(doc.units):
                continue
            other = doc.units[j]
            if (id(other) not in readable or other.page != unit.page or other.section != unit.section
                    or other.section_no != unit.section_no):
                continue
            if regular_ci and _CI_OTHER.search(other.text) and re.search(
                    r"区间|CI\b|方法|模型|估计|校正|调整|method|estimate|model|confidence", other.text, re.I):
                regular_ci = False
            if j < i and allow_adjacent and other.kind == unit.kind == KIND_PARAGRAPH:
                text = other.text.translate(_WIDTH)
                if _LEVEL.search(text) or _CRITERION.search(text):
                    last = list(_sentences(other))
                    if last:
                        previous = _nearby_level(other, *last[-1])
        result.findings.extend(_prose(unit, common, footnotes.get(unit.page, ""), previous,
                                      allow_adjacent, regular_ci))
    seen = set()
    for table in tables:
        if not table.cell_ids or not table.header or not table.rows:
            continue
        caption = by_id.get(table.unit_id)
        if caption and (caption.unread or _REFERENCE.search(caption.section or "")):
            continue
        if caption and caption.text != table.caption:
            caption = None
        for finding in _table(table, caption, footnotes.get(table.page, ""), common, allow_point):
            if finding["localId"] not in seen:
                result.findings.append(finding)
                seen.add(finding["localId"])
    return result
