"""Read-only tools for the full review. Every operand must come from this request."""
from __future__ import annotations

from decimal import Decimal, DecimalException, localcontext
from math import prod
import re

from . import semantic

_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,31}")
_NUMBER = re.compile(r"[+\-−]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+)")
_OPERATIONS = ("sum", "subtract", "multiply", "divide", "percent", "mean")
MAX_TOOL_REQUESTS = 12
MAX_READS = 12
MAX_ROUNDS = 3


def _operand(ref, evidence):
    semantic._evidence(ref, evidence)
    quote = ref["quote"]
    raw = ref.get("value", quote.strip())
    if (not isinstance(raw, str) or len(raw) > 48 or not _NUMBER.fullmatch(raw)
            or raw not in quote or not semantic._intact_number(raw, quote)):
        raise ValueError("operand")
    return ({"id": ref["id"], "quote": quote, "value": raw,
             **({"column": ref["column"]} if "column" in ref else {})},
            Decimal(raw.replace("−", "-").replace(",", "")))


def calculate(request, evidence):
    """Perform only arithmetic named by the model. No formula language or executable text."""
    key, op = request.get("id"), request.get("operation")
    if not isinstance(key, str) or not _ID.fullmatch(key) or op not in _OPERATIONS:
        return {"status": "unavailable", "reason": "无法识别计算编号或运算。"}
    result = {"id": key, "operation": op, "status": "unavailable"}
    args = request.get("operands")
    if not isinstance(args, list) or not 1 <= len(args) <= 32:
        return {**result, "reason": "缺少可核实的原始输入或输入项过多。"}
    if op in ("subtract", "divide", "percent") and len(args) != 2:
        return {**result, "reason": "缺少分子或分母。" if op != "subtract" else "需要两个操作数。"}
    try:
        inputs, numbers = zip(*(_operand(r, evidence) for r in args))
        result["operands"] = list(inputs)
        if op in ("divide", "percent") and numbers[1] == 0:
            return {**result, "reason": "分母为零，未取得结果。"}
        with localcontext() as ctx:
            ctx.prec = 50
            if op == "sum":
                value = sum(numbers)
            elif op == "subtract":
                value = numbers[0] - numbers[1]
            elif op == "multiply":
                value = prod(numbers)
            elif op == "mean":
                value = sum(numbers) / len(numbers)
            else:
                value = numbers[0] * (100 if op == "percent" else 1) / numbers[1]
            result.update(status="completed", value=format(value, "f"), unit="%" if op == "percent" else "")
    except (ValueError, TypeError, KeyError, DecimalException):
        result.update(reason="原始数值或位置未通过核验，请补充对应的逐字引文和列号。")
    return result


def _lookup(request, plan):
    """Literal search over the approved immutable index. Never opens paths or other documents."""
    keys = request.get("ids")
    query = request.get("query")
    if (isinstance(keys, list) and query is None and 0 < len(keys) <= MAX_READS
            and all(isinstance(k, str) and k in plan.fragments for k in keys)):
        return {"status": "completed", "ids": list(dict.fromkeys(keys))}
    if not keys and isinstance(query, str) and query.strip() and len(query) <= 160:
        try:
            semantic.safe_text(query)
        except semantic.EvidenceError:
            return {"status": "unavailable", "ids": [], "reason": "请限定在本轮原文中查找。"}
        matches = []
        for key in (*plan.main_parts, *plan.material_parts):
            if query in plan.fragments[key][1]:
                matches.append(key)
                if len(matches) > MAX_READS:
                    break
        return {"status": "completed", "ids": matches[:MAX_READS], "more": len(matches) > MAX_READS}
    return {"status": "unavailable", "ids": [], "reason": "请提供本轮有效编号或一段查找原文。"}


def resolve(data, targets, evidence, plan):
    """Partition tool responses by target. Only that target needs a follow-up request."""
    by_target = {}
    known = {t.key: t for t in targets}
    for field in ("lookups", "calculations"):
        rows = data.get(field, [])
        if not isinstance(rows, list) or len(rows) > MAX_TOOL_REQUESTS:
            raise ValueError("tool")
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("tool")
            key = row.get("targetId")
            if key is None:
                if len(known) == 1:
                    key = next(iter(known))
                elif field == "calculations" and isinstance(row.get("operands"), list):
                    keys = [r.get("id") for r in row["operands"] if isinstance(r, dict)]
                    key = next((k for k in keys if isinstance(k, str) and k in known), None)
            if not isinstance(key, str) or key not in known:
                raise ValueError("target")
            result = _lookup(row, plan) if field == "lookups" else calculate(row, evidence)
            by_target.setdefault(key, {}).setdefault(field, []).append({**result, "targetId": key})
    return by_target


def usage(reply):
    """Only expose actual nonnegative usage counters from the provider."""
    numbers = reply.get("usage")
    if not isinstance(numbers, dict):
        return {}
    return {k: numbers[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens")
            if type(numbers.get(k)) is int and numbers[k] >= 0}


def total_usage(rows):
    observed = {}
    for row in rows:
        for k, n in usage(row).items():
            observed[k] = observed.get(k, 0) + n
    return observed
