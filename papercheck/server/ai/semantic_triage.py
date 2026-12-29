"""Local review receipts. Only verified excerpts may accompany a referral."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict
from decimal import Decimal


PENDING = {
    "omission": "引文涉及相关方法或结果，文内未见明确列项要求。请核实是否适用及其他章节有无说明。",
    "professional_rule": "同处已有本机专业缺项提示。请核实本条的适用范围及其他章节说明。",
    "relation": "引文可定位，涉及的对象、指标或统计口径是否对应仍需核实。",
    "series_source": "实测读数可定位，附近另有模拟、预测或共用说明。请核实这些读数的来源。",
}

# Never persist str(exc). A library error or a malformed provider field can
# include arbitrary text even when the validator usually raises a fixed string.
EXCLUSIONS = {
    "invalid": "字段或证据编号无效",
    "quote": "引文未匹配原文",
    "location": "引文位置有歧义",
    "column": "表格引文未唯一定位到单元格，请核对对应列",
    "header": "同一行有重复读数，所指列缺少对应表头引文",
    "number": "引文或理由中的数字未通过核对",
    "safety": "含外部地址、敏感信息或操作指令",
    "allegation": "涉及主观指控",
    "rewrite": "理由含改写方案",
    "reference": "缺少可核实的专业依据",
    "evidence": "缺少独立对照",
    "relation": "引文间缺少可核实的关联",
    "series": "数据来源或实测数列未通过核对",
    "scope": "缺少本批报告原文",
    "image": "页图证据未通过核对",
}


def exclusion_code(exc: Exception) -> str:
    if not isinstance(exc, ValueError):
        return "invalid"
    reason = str(exc)
    for code, label in EXCLUSIONS.items():
        if label == reason:
            return code
    for code, term in (
        ("header", "表头"), ("number", "截断|数值|数字"), ("column", "列号|单元格"),
        ("location", "归属|位置|段内"), ("allegation", "主观定性"),
        ("safety", "操作指令|字符格式"), ("reference", "文内依据"),
        ("relation", "共同的对象"), ("series", "实测|数列|测量|记录来源"),
        ("evidence", "对照|两端证据|相同引文"), ("scope", "与本批报告原文"),
        ("image", "页图|读图|转录行|原图|图表|交叉引用"),
    ):
        if re.search(term, reason):
            return code
    return "invalid"


def candidate_summary(admitted: int, pending: list, excluded: Counter) -> dict:
    rejected = sum(excluded.values())
    return {
        "returned": admitted + len(pending) + rejected,
        "admitted": admitted, "pending": pending, "rejected": rejected,
        "exclusions": [
            {"code": code, "reason": EXCLUSIONS[code], "count": count}
            for code, count in excluded.items() if count
        ],
    }


def summarize_candidates(replies) -> dict:
    """Combine final batch receipts once, excluding superseded attempts."""
    admitted = 0
    pending = []
    excluded = Counter()
    for reply in replies:
        if reply.get("status") not in ("completed", "partial"):
            continue
        admitted += len(reply.get("findings", ()))
        summary = reply.get("candidateReview") or {}
        pending.extend(summary.get("pending", ()))
        for item in summary.get("exclusions", ()):
            code = item.get("code", "")
            excluded[code if code in EXCLUSIONS else "invalid"] += item["count"]
    return candidate_summary(admitted, pending, excluded)


def pending_item(finding: dict, number: int, index: int, code: str) -> dict:
    # Rebuild from the locally validated finding. In particular, never carry
    # model-supplied flags, URLs, IDs, suggested edits or branch metadata.
    return {
        "id": f"candidate-{number}-{index}",
        **{key: finding[key] for key in ("category", "reason", "source", "related")},
        "checkCode": code, "checkReason": PENDING[code],
    }


_NUMERIC = re.compile(r"([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*([%‰]?)")


def _numbers(text):
    text = unicodedata.normalize("NFKC", text).replace("−", "-")
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)
    return {(Decimal(value), unit) for value, unit in _NUMERIC.findall(text)}


def verify_numbers(citations, anchors, batch, category, reason):
    """Check provider-supplied literal readings against the cited evidence.

    Accept simple, independently reproducible differences and column totals.
    Never treat a number from another passage or an assumed denominator as proof.
    """
    if category in {"前后矛盾", "结论与明细", "图题冲突", "终点一致性"} and (
        any(r.get("value") not in (None, "") for r in citations) or
        re.search(r"(?:人数|例数|数值|数字|读数|数量|金额).{0,15}(?:差异|不一致|冲突|相差|矛盾|有别)", reason)
    ):
        from .vision_checks import _validate_values
        _validate_values(citations, category, reason)
    text = re.sub(r"(?<![A-Za-z0-9])(?:U\d+|M\d+R\d+)(?![A-Za-z0-9])", "", reason)
    claims = _numbers(text)
    if not claims:
        return
    readings = [_numbers(s["excerpt"]) for s in anchors]
    actual = set().union(*readings)
    if claims <= actual:
        return
    if re.search(r"相差|差值|difference", text, re.I) and len(actual)==2:
        (a, u), (b, v) = actual
        if u == v:
            actual.add((abs(a - b), u))
    if re.search(r"合计|小计|总计|相加|合并|汇总", text):
        columns = defaultdict(dict)
        for ref, anchor in zip(citations, anchors):
            unit = batch[ref["id"]][0]
            address = unit.cell_positions.get(anchor["unitId"])
            if unit.table_key is None or not address or address[0]==0:
                continue
            value = anchor["excerpt"].strip()
            if re.fullmatch(r"\d{1,12}",value):
                columns[unit.table_key, address[1]][address[0]] = int(value)
        for (table, _), values in columns.items():
            if len(values) < 2:
                continue
            n = sum(values.values())
            actual.add((Decimal(n), ""))
            for (other, _), denominator in columns.items():
                d = sum(denominator.values())
                if table == other and values.keys() == denominator.keys() and 0 <= n <= d and d:
                    actual.add((Decimal(n) * 100 / d, "%"))
    if claims - actual:
        raise ValueError(EXCLUSIONS["number"])
