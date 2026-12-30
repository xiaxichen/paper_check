"""Auditable decimal arithmetic shared by manuscript review and evidence chat.

Callers establish the authorized source/fragment first. This module binds one
literal to that exact source, and evaluates a fixed operation on those literals.
It never scores a finding, supplies a missing value or executes an expression.
"""
from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
from math import isqrt, prod
import re

from . import semantic


OPERATIONS = {
    "sum": "求和", "subtract": "相减", "difference": "求差", "multiply": "乘积",
    "divide": "相除", "ratio": "比值", "percent": "百分比", "percent_change": "百分比变化",
    "mean": "平均值", "weighted_mean": "加权均值", "geometric_mean": "几何均值",
    "median": "中位数", "sd": "样本标准差", "cv": "样本变异系数",
}
_PAIR = {"difference", "divide", "ratio", "percent", "percent_change"}
_NUMBER = re.compile(
    r"[+\-−]?(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+)"
    r"(?:[eE][+\-−]?[0-9]{1,2})?[％%]?"
)
_MISSING = "原始数值格式无效，请按原文完整保留正负号、千分位、小数和百分号。"
_BOUNDARY = "原始数值的数字边界不完整，请核对正负号、千分位、小数、指数和百分号。"


class InvalidCalculation(ValueError):
    """A static, display-safe explanation. No document or command content."""


def number(raw):
    if not isinstance(raw, str) or not 0<len(raw)<=48 or not _NUMBER.fullmatch(raw):
        raise InvalidCalculation(_MISSING)
    return Decimal(raw.rstrip("%％").replace("−","-").replace(",",""))


def _intact(raw, text, start):
    """Check the selected occurrence including neighbours outside the quote."""
    if not semantic._intact_occurrence(raw, text, start):
        return False
    end=start+len(raw)
    # Include a sign, exponent, thousands separator or percent unit even if
    # the quote starts mid-value and another copy elsewhere would pass.
    if start and (text[start-1].isdigit() or text[start-1] in ".,_"
                  and start>1 and text[start-2].isdigit()):
        return False
    if start and (text[start-1]=="_" or text[start-1].isascii() and text[start-1].isalpha()):
        # An attached ASCII identifier, e.g. ID20 or 1E-20.
        return False
    if raw[:1] in {"+","-","−"} and text[:start].rstrip().endswith(("<",">","<=",">=","≤","≥","±","−","+","-")):
        return False
    if end<len(text) and (text[end].isdigit() or text[end] in "_‰%％⁺⁻"):
        return False
    if text[max(0,start-16):start].rstrip().endswith("^") or text[end:end+16].lstrip().startswith("^"):
        return False
    if text[end:end+1] in ("-","_") and re.match(r"[a-zA-Z][a-zA-Z0-9]*\d",text[end+1:end+32]):
        return False
    return True


def number_literals(text, start=0, end=None):
    """Yield actual, fully visible numeric tokens and offsets, never a cut edge."""
    for match in _NUMBER.finditer(text,start,len(text) if end is None else end):
        if match.end()-match.start()<=48 and _intact(match[0],text,match.start()):
            yield match.start(),match[0]


def source_literal(text, start, quote, raw, offset=None):
    """Preserve the original spelling. Only a uniquely proved comma may be restored."""
    if type(raw) is int and abs(raw)<10**48:
        raw=str(raw)
    number(raw)
    if "," in quote and "," not in raw:
        equivalents=[literal for _,literal in number_literals(text,start,start+len(quote))
                     if literal.replace(",","")==raw]
        if len(equivalents)==1:
            raw=equivalents[0]
        elif any("," in value for value in equivalents) and not (
                type(offset) is int and offset>=0 and quote.startswith(raw,offset)):
            raise InvalidCalculation("引文内有多处同值，须逐字保留原始数值并指定起点。")
    return raw,locate_value(text,start,quote,raw,offset)


def locate_value(text, start, quote, raw, offset=None):
    """Return a verified offset relative to quote. A position is never guessed."""
    number(raw)
    if (not isinstance(quote,str) or not quote.strip() or start<0 or not text.startswith(quote,start)
            or offset is not None and (type(offset) is not int or offset<0)):
        raise InvalidCalculation("原始数值的引文或起点与原文位置不符。")
    if offset is not None:
        if not quote.startswith(raw,offset):
            raise InvalidCalculation("原始数值与引文内指定的起点不符，请核对数值起点。")
        if not _intact(raw,text,start+offset):
            raise InvalidCalculation(_BOUNDARY)
        return offset
    found=None
    i=quote.find(raw)
    while i>=0:
        if _intact(raw,text,start+i):
            if found is not None:
                raise InvalidCalculation("同一引文多次出现该数值，请指定数值起点或缩小引文。")
            found=i
        i=quote.find(raw,i+1)
    if found is None:
        if raw in quote:
            raise InvalidCalculation(_BOUNDARY)
        raise InvalidCalculation("引文中缺少逐字吻合的原始数值，请按原文抄录完整数字。")
    return found


def _format(value):
    if not value:
        return "0"
    text=format(value,"f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _check_dimensions(op, values):
    if op not in OPERATIONS:
        raise InvalidCalculation("无法识别运算。")
    n=len(values)
    if n<1 or n>32:
        raise InvalidCalculation("需要 1 至 32 个带出处的输入值。")
    if op=="subtract" and n<2:
        raise InvalidCalculation("连续相减至少需要两个操作数，按第一个数依次减去后续各数。")
    if op in _PAIR and n!=2:
        if op=="difference" or n>2:
            raise InvalidCalculation("这项运算需要恰好两个操作数。")
        raise InvalidCalculation("缺少分子或分母，请提供两个输入值。")
    if op in ("sd","cv") and n<2:
        raise InvalidCalculation("样本统计需要至少两个观测值。")
    if op=="weighted_mean" and n%2:
        raise InvalidCalculation("每个数值都需要对应的权重，请依次给出数值、权重。")
    pct=[v.endswith(("%","％")) for v in values]
    sets=[pct[::2],pct[1::2]] if op=="weighted_mean" else [pct]
    if any(len(set(group))>1 for group in sets) or op=="multiply" and any(pct):
        raise InvalidCalculation("请核对原始输入的百分号和数值单位，按同一口径复算。")
    if op in ("percent","percent_change","cv"):
        return "%"
    if op in ("ratio","divide") or not pct[0]:
        return ""
    return "百分点" if op in ("subtract","difference","sd") else "%"


def _expression(op, nums, values):
    """Return the exact rational, root degree and explanation (no early rounding)."""
    n=len(nums)
    if op=="sum":
        return sum(nums), 1, " + ".join(values)
    if op in ("subtract","difference"):
        terms=[values[0],*(f"({v})" if v.startswith(("+","-","−")) else v for v in values[1:])]
        return nums[0]-sum(nums[1:]), 1, " − ".join(terms)
    if op=="multiply":
        return prod(nums), 1, " × ".join(values)
    if op in ("divide","ratio","percent"):
        if not nums[1]:
            raise InvalidCalculation("分母为零，未取得结果。")
        factor=100 if op=="percent" else 1
        return nums[0]*factor/nums[1], 1, " ÷ ".join(values) + (" × 100" if factor==100 else "")
    if op=="percent_change":
        baseline, final=nums
        if not baseline:
            raise InvalidCalculation("基线为零，无法计算相对变化百分比。")
        return (final-baseline)*100/baseline, 1, f"({values[1]} − {values[0]}) ÷ {values[0]} × 100"
    if op=="mean":
        return sum(nums)/n, 1, "(" + " + ".join(values) + f") ÷ {n}"
    if op=="weighted_mean":
        weights=nums[1::2]
        if any(w<0 for w in weights) or not sum(weights):
            raise InvalidCalculation("权重须非负且权重总和大于零。")
        total=sum(v*w for v,w in zip(nums[::2],weights))
        terms=" + ".join(f"{x} × {w}" for x,w in zip(values[::2],values[1::2]))
        return total/sum(weights), 1, f"({terms}) ÷ ("+" + ".join(values[1::2])+")"
    if op=="median":
        ordered=sorted(nums)
        middle=n//2
        value=(ordered[middle]+ordered[(n-1)//2])/2
        return value, 1, "中位数(" + "、".join(values) + ")"
    if op=="geometric_mean":
        if min(nums)<=0:
            raise InvalidCalculation("几何均值要求所有输入均大于零。")
        return prod(nums), n, "(" + " × ".join(values) + f")^(1/{n})"
    if op in ("sd","cv"):
        mean=sum(nums)/n
        variance=sum((x-mean)**2 for x in nums)/(n-1)
        expression=f"样本标准差({ '、'.join(values) }，分母 {n-1})"
        if op=="sd":
            return variance, 2, expression
        if mean<=0:
            raise InvalidCalculation("样本变异系数需要正的算术均值。")
        return variance*(100/mean)**2, 2, expression+" ÷ 算术均值 × 100"
    raise InvalidCalculation("无法识别运算。")


def _integer_root(value, degree):
    """Floor of the nonnegative integer root, degree 1..32."""
    if degree==1 or value<2:
        return value
    if degree==2:
        return isqrt(value)
    low=0
    high=1 << ((value.bit_length()+degree-1)//degree)
    while high-low>1:
        middle=(low+high)//2
        if middle**degree<=value:
            low=middle
        else:
            high=middle
    return low


def _rounded(value, degree, places):
    """Compare the exact radicand to the powered midpoint, including ties."""
    scaled=abs(value)*Fraction(10)**(places*degree)
    a,b=scaled.as_integer_ratio()
    floor=_integer_root(a//b,degree)
    # (a/b)^(1/degree) >= floor + 1/2. No log, approximate root or epsilon.
    if a*2**degree >= b*(2*floor+1)**degree:
        floor+=1
    sign=int(value<0 and floor!=0)
    return Decimal((sign,Decimal(floor).as_tuple().digits,-places))


def evaluate(op, operands, digits=None):
    """Inputs must already be attributed. Avoid intermediate display rounding."""
    if not isinstance(op,str) or op not in OPERATIONS:
        raise InvalidCalculation("无法识别运算。")
    if digits is not None and (type(digits) is not int or not 0<=digits<=12):
        raise InvalidCalculation("小数位数请使用 0 至 12 之间的整数。")
    values=[p["value"] for p in operands]
    nums=[Fraction(number(v)) for v in values]
    unit=_check_dimensions(op,values)
    value,degree,formula=_expression(op,nums,values)
    # Determine the leading power of ten exactly, even at a power boundary.
    exponent=Decimal(value.numerator).adjusted()-Decimal(value.denominator).adjusted()
    if value and abs(value)<Fraction(10)**exponent:
        exponent-=1
    exponent //= degree
    if exponent>300:
        raise InvalidCalculation("计算结果过大，请核对输入值与单位。")
    raw=_format(_rounded(value,degree,49-exponent))
    result={"status":"completed","operation":op,"operands":operands,"unit":unit,
            "formula":formula,"rawValue":raw,"value":raw,
            "rounding":"结果最多显示 50 位有效数字。"}
    if digits is not None:
        fixed=_rounded(value,degree,digits)
        result.update(value=format(fixed,"f"),digits=digits,
                      rounding=f"四舍五入，保留 {digits} 位小数。")
    return result
