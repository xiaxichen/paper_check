"""Clinical object labels shared by the manuscript and attachment checks.

Extract only explicit labels. A unique title or header may fill a missing
label. A list of candidates in a header is insufficient to select one row.
"""
from __future__ import annotations

import re
from itertools import islice, product


_ID = r"(?:[甲乙丙丁戊己庚辛壬癸一二三四五六七八九十]|[A-Za-z]\d*|\d+)"
_GROUP = re.compile(
    rf"(?<![a-zA-Z0-9])({_ID}|对照|安慰剂|试验|实验|治疗|低剂量|中剂量|高剂量|成人|儿童|验证|建模)"
    rf"\s*(?:组|队列)|(?:队列|组别)\s*({_ID})(?![A-Za-z0-9])"
)
_STUDY = re.compile(
    r"(?:研究|试验|Study)\s*(?:编号|号)?\s*[:：#]?\s*"
    r"([甲乙丙丁一二三四五六七八九十]|[A-Za-z]{1,8}[-_]?\d+(?:-\d+)*|[A-Za-z]|\d+)"
    r"(?![A-Za-z\d]|\s*(?:组|队列|条|例|份|项|年))",
    re.I,
)
_VERSION = re.compile(r"(?<![a-z])(?:v(?:ersion)?\.?|版本)\s*(\d+(?:\.\d+)*)", re.I)
_PARAM = re.compile(
    r"(?:肝脏?|肾脏?|肝内在|肝固有|内在|固有|全身|系统|总|胆汁|血浆)?清除率"
    r"|(?:肝|肾|肠|门静脉|肝脏|肾脏)?血流量|(?:表观|中央室|外周室)?分布容积"
    r"|(?:肠道)?吸收(?:速率)?常数|(?:血浆)?蛋白结合率|游离分数|生物利用度|组织分配系数"
    r"|(?:肠道)?通透性|溶解度|(?:肝|肾|肠)参数"
    r"|(?<![A-Za-z])(?:CL(?:_?(?:int|h|r|renal|hepatic))?|Vd|Vss|Vmax|Km|Ka|Kp|fu|Fa|Fg|Fh|Peff)(?![A-Za-z])"
    r"|参数\s*(?:[甲乙丙丁]|[a-zA-Z]\d*|\d+)(?![a-zA-Z\d])", re.I
)
_ANALYTE = re.compile(r"母药|原形药|代谢物\s*(?:M\d+|[甲乙丙丁A-Z])?|分析物\s*(?:[甲乙丙丁]|[A-Za-z]\d*|\d+)")
_STAGE = re.compile(r"原始(?:数据集?|分析集|集)|最终(?:建模集?|分析集?|数据集?)|(?:筛选|清洗|建模|处理)[前后]|第[一二三四五\d]+阶段")
_EXCEPTION = re.compile(r"除(?:了)?([^，,；。]{1,36}?)以?外|(?:不含|不包括|排除在外的)([^，,；。]{1,24})")
_ALL = {
    "group": r"(?:各|每|所有|全部|全体|其余|其他)(?:个|一)?(?:组|队列)|分组一致",
    "study": r"(?:各|所有|全部)(?:项)?(?:研究|试验)",
    "parameter": r"(?:各|所有|全部)(?:项)?(?:关键)?参数",
    "analyte": r"(?:各|所有|全部)(?:种)?分析物",
    "version": r"(?:各|所有|全部)(?:个)?版本",
    "stage": r"(?:各|所有|全部)(?:个)?阶段",
}


def _labels(text: str) -> dict[str, list[str]]:
    text = re.sub(rf"({_ID})[、和及与]({_ID})\s*(组|队列)", r"\1\3、\2\3", text)
    text = re.sub(r"([甲乙丙丁])([甲乙丙丁])(组|队列)", r"\1\3、\2\3", text)
    text = re.sub(r"([肝肾])[、和及与]([肝肾])(清除率|血流量|参数)", r"\1\3、\2\3", text)
    fields = {
        "group": [f"{a or b}组" for a, b in _GROUP.findall(text)],
        "study": ["研究" + v.upper() for v in _STUDY.findall(text) if not re.fullmatch(r"v\d+", v, re.I)],
        "version": ["V" + v for v in _VERSION.findall(text)],
        "parameter": [re.sub(r"\s|脏", "", p) for p in _PARAM.findall(text)],
        "analyte": [re.sub(r"\s", "", a) for a in _ANALYTE.findall(text)],
        "stage": _STAGE.findall(text),
    }
    return {k: list(dict.fromkeys(v)) for k, v in fields.items() if v}


def extract_scopes(text: str, context: str = "") -> list[dict[str, str]]:
    """Return one object per explicit value, or [{}] for unqualified text."""
    fields = _labels(_EXCEPTION.sub("", text))
    if context:
        for key, values in _labels(context).items():
            if len(values) == 1 and not re.search(_ALL[key], text):
                fields.setdefault(key, values)
    # Bound a pathological list of labels in one undelimited OCR row.
    # Ordinary rows have only one changing dimension (e.g. 肝、肾清除率).
    return [dict(zip(fields, values)) for values in islice(product(*fields.values()), 64)]


def scope_compatible(target: dict, candidate: dict, text: str = "") -> bool:
    """Check explicit dimensions. Additional rule-specific keys are ignored."""
    for match in _EXCEPTION.finditer(text):
        excluded = extract_scopes(match.group(1) or match.group(2))
        if any(obj and all(target.get(k) == v for k, v in obj.items()) for obj in excluded):
            return False
    for key, universal in _ALL.items():
        if not target.get(key):
            continue
        if candidate.get(key):
            if candidate[key].casefold() != target[key].casefold():
                return False
        elif not re.search(universal, text):
            return False
    return True


def scope_matches(target: dict, text: str, context: str = "") -> bool:
    return any(scope_compatible(target, obj, text) for obj in extract_scopes(text, context))


def clauses(text: str):
    """Keep shared predicates and exceptions together, separate new assertions."""
    for sentence in re.split(r"[。；;！？!?\n]", text):
        part = ""
        for fragment in re.split(r"(?<=[，,])", sentence):
            if part and not re.search(r"(?:除.{1,36}外|不含.{1,16})[，,]$", part):
                labels = _labels(fragment)
                if labels and (labels.keys() & _labels(part).keys() or re.search(
                        r"BLO?Q|低于定量下限|拟合|估算|来源|取自|估计|排除", part, re.I)):
                    yield part
                    part = ""
            part += fragment
        if part.strip():
            yield part


_UNSURE = re.compile(
    r"是否|待确认|待核实|待补|另行确定|尚未(?:明确|确定|说明|决定)|未(?:说明|交代|注明|明确|给出)(?:如何|其)?"
    r"(?:处理|排除|纳入|剔除|填充)|尚不清楚|不详|未知|拟考虑|计划|拟(?:按|以|用|采用|将|排除|取自)"
    r"|能否|暂未|并非|未(?:用|以|按|采用|排除|剔除)|不(?:再|应|能)?(?:按|以|作为|记为|采用)|需确认|禁止|排除以"
)
_HANDLING = re.compile(
    r"替代|代入|替换|排除|剔除|未纳入|不纳入|未参与|不参与|计入|设为|置为|删去|删失|似然|M[1-7]\s*法"
    r"|LLOQ\s*/\s*2|(?:以|按|记作|记为|视作|视为|作为)\s*(?:零(?:值)?|0(?:\.0+)?)(?:计|处理|纳入|$|[，,])"
    r"|(?:填充|填补|插补)(?:值)?\s*(?:设为|为|是|取|[:：])?\s*(?:\d|LLOQ|定量下限)", re.I
)


def blq_handling(text: str, context: str = "") -> bool:
    return bool(re.search(r"BLO?Q|低于定量下限|LLOQ", text + context, re.I)
                and _HANDLING.search(text) and not _UNSURE.search(text))


_CITATION = re.compile(
    r"(?:文献|引文|参考出处|出处)\s*[:：]?\s*(?:[A-Za-z]{2,}|[\[［【]\d+|[一-龥]{2,4}等|\d+)"
    r"|[\[［【]\s*\d+\s*[\]］】]|[a-z]{2,}\s+et al\.?\b", re.I
)
_DATA = re.compile(
    r"取自|来自|来源(?:于|为|是|[:：])|源自|数据集\s*[A-Za-z0-9甲乙丙丁]|(?:利用|采用|使用|基于).{1,28}(?:数据|样本)"
    r"|(?:估计|拟合)(?:所用|使用)?数据(?:为|取|来自|[:：])|library|PubSim|source\s*[:=]", re.I
)
_METHOD = re.compile(
    r"(?:估计|估算|拟合)(?:的)?方法\s*(?:采用|为|是|[:：])|最小二乘|极大似然|最大似然|贝叶斯|"
    r"非线性混合效应|FOCEI?|SAEM|MCMC|(?:采用|通过|使用|按).{1,14}(?:算法|法估计|法拟合)", re.I
)


def parameter_evidence(text: str) -> set[str]:
    """Return the disclosed fields for a single parameter clause."""
    fields = set()
    for part in re.split(r"[，,]", text):
        if re.search(r"初始值|初值|起始值|待补|未(?:给|提供|说明|标|交代|列|明确|知|采用|取自)|不详|缺失|缺少|待定|计划|拟取自|拟采用|尚无", part):
            continue
        if re.search(r"(?:来源|方法)\s*[:：]?\s*(?:无|[-—/]+|NA|N/A)?\s*$", part, re.I):
            continue
        if _CITATION.search(part):
            fields.update(("source", "method"))
        if _DATA.search(part):
            fields.add("source")
        if _METHOD.search(part):
            fields.add("method")
    return fields


def attachment_matches(rule_id: str, target: dict, text: str, context: str = "") -> bool:
    """Validate evidence locally. Never combine unrelated objects in one row."""
    if re.search(r"参考文献|references", context, re.I):
        return False
    for part in clauses(text):
        if not scope_matches(target, part, context):
            continue
        if rule_id.endswith("BLQ-HANDLING") and blq_handling(part, context):
            return True
        if rule_id.endswith("PARAM-SOURCE"):
            missing = target.get("missing", "both")
            needed = {"source", "method"} if missing == "both" else {missing}
            if needed <= parameter_evidence(part):
                return True
    return False


def attachment_policy(rule_id: str, text: str, target: dict | None = None, context: str = "") -> str:
    """Return a comparable, single policy only for unambiguous assertions."""
    policies = set()
    for part in clauses(text):
        if target and not scope_matches(target, part, context):
            continue
        if re.search(r"部分|其余|少数|有时|可能|(?:若|如果).{1,20}则|分别", part):
            continue
        if rule_id.endswith("BLQ-HANDLING") and blq_handling(part, context):
            if re.search(r"排除|剔除|未纳入|不纳入|删去", part):
                policies.add("exclude")
            if re.search(r"替代|替换|代入|插补|填补|以零计", part):
                policies.add("replace")
        if rule_id.endswith("PARAM-SOURCE") and "source" in parameter_evidence(part):
            match = re.search(r"(?:唯一(?:数据)?来源(?:为|是|[:：])|仅(?:取自|来自|来源于))\s*"
                              r"((?:数据集|文献|研究|试验)?\s*[A-Za-z0-9_-]+|(?:数据集|研究|试验)[甲乙丙丁])\s*[,，]?$", part)
            if match:
                policies.add("source:" + re.sub(r"\s", "", match[1]).casefold())
    return next(iter(policies)) if len(policies) == 1 else ""
