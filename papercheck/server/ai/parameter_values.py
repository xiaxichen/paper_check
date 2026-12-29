"""Compare declared PBPK quantities only within matching scenarios and dimensions.

An explicit equality in the current report is required. These conversions
use ordinary mass, volume and time factors. They do not infer clinical targets.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

from .units import TextUnit


_ASSIGN = re.compile(
    r"(?<![A-Za-z0-9_／/])(?P<name>CL\s*[/／]\s*F|V\s*[/／]\s*F|CL|V|F|表观清除率|清除率|"
    r"表观分布容积|分布容积|半衰期|t1/2|AUC(?:0[-–](?:t|inf|∞|\d+))?|Cmax|Cmin)"
    r"(?![A-Za-z0-9_／/])\s*(?:[（(]\s*(?P<prefix>[^）)\n]{1,30})\s*[)）])?\s*"
    r"(?:[=＝]|为)\s*(?P<number>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?:[eE][+-]?\d{1,3})?)"
    r"(?![\d.]?\d|[.]\.)"
    r"(?:\s*(?P<suffix>(?:[pnumμµ]?g\s*[·*∙⋅]\s*(?:h|min|s)|[pnumμµ]?g|m?L|h|min|s|小时|分钟|[％%])"
    r"(?:\s*[/／]\s*(?:m?L|h|min|s|kg)){0,2})(?![a-zA-Z/／]))?", re.I,
)
_SPECIFIC = re.compile(
    r"(?:模型(?:版本)?|版本)(?:号|为)?[：:]?[vV]?\d+(?:\.\d+)*|(?:PPK|PBPK)-[vV]\d+(?:\.\d+)*"
    r"|(?:队列|研究|场景|情景|制剂|试验|中心)(?:[A-Z0-9]+|[甲乙丙丁一二三四五六七八九十])"
    r"|(?<![a-zA-Z0-9])S[-_]?\d+|(?:甲|乙|丙|丁|[A-Z]|治疗|对照|安慰剂|高剂量|低剂量)组"
    r"|成人|儿童|老年|健康|患者|血清|血浆|全血|尿液|肝|肾|体外|体内|静脉|口服"
    r"|(?:单次|多次|重复|连续|稳态)给药|空腹|餐后|首剂|末剂|预测值?|实测值?|观测值?"
    r"|算术均值|几何均值|中位数|游离|总浓度|(?<!\d)\d+(?:\.\d+)?(?:mg|μg|ug)(?:/kg)?"
)
_NAMES = {"表观清除率":"CL/F","清除率":"CL","表观分布容积":"V/F","分布容积":"V",
          "半衰期":"T1/2", "CMAX":"Cmax","CMIN":"Cmin"}
_TIME = {"h":Decimal(1),"min":Decimal(1)/60,"s":Decimal(1)/3600}
_VOL = {"l":Decimal(1),"ml":Decimal("0.001")}
_MASS = {"g":Decimal("1e9"),"mg":Decimal("1e6"),"ug":Decimal("1e3"),
         "ng":Decimal(1),"pg":Decimal("0.001")}


@dataclass(frozen=True)
class Quantity:
    unit: TextUnit
    parameter: str
    dimension: str
    scale: Decimal
    displayed: str
    suffix: str
    value: Decimal
    scope: tuple[str, ...]
    offset: int

    @property
    def label(self):
        return (self.displayed+" "+self.suffix).strip()


def _normal(s):
    return (re.sub(r"\s+","",s).casefold().replace("μ","u").replace("／","/")
            .replace("小时","h").replace("分钟","min").replace("％","%"))


def _factor(param, suffix):
    s=_normal(suffix)
    per_kg=s.endswith("/kg")
    s=s.removesuffix("/kg")
    if not suffix:
        return ("ratio" if param=="F" else "unspecified"),Decimal(1)
    if param=="F" and s=="%":
        return "ratio",Decimal(".01")
    if s in _VOL:
        return ("volume/kg" if per_kg else "volume"),_VOL[s]
    if s in _TIME and not per_kg:
        return "time",_TIME[s]
    if "/" not in s:
        return None
    top, bottom=s.rsplit("/",1)
    if top in _VOL and bottom in _TIME:
        return ("flow/kg" if per_kg else "flow"),_VOL[top]/_TIME[bottom]
    if not per_kg and bottom in _VOL:
        if top in _MASS:
            return "concentration",_MASS[top]/(_VOL[bottom]*1000)
        parts = re.split(r"[·*∙⋅]",top)
        if len(parts)==2 and parts[0] in _MASS and parts[1] in _TIME:
            return "exposure",_MASS[parts[0]]*_TIME[parts[1]]/(_VOL[bottom]*1000)
    return None


def quantities(unit):
    for m in _ASSIGN.finditer(unit.text):
        param=_normal(m["name"]).upper()
        param=_NAMES.get(param,param)
        prefix,suffix=m["prefix"] or "",m["suffix"] or ""
        if prefix and suffix and _normal(prefix)!=_normal(suffix):
            continue
        if param=="F" and re.search(r"[/／]\s*$", unit.text[:m.start()]):
            continue
        # Skip ranges, formula terms, non-equivalent units and candidate fits.
        tail=unit.text[m.end():m.end()+24].lstrip()
        if re.match(r"[-–—~～至≈±×÷*/=]|[a-zA-Zμµ]",tail):
            continue
        suffix=suffix or prefix
        conversion=_factor(param,suffix)
        if not conversion:
            continue
        before=re.split(r"[。；;\n]",unit.text[max(0,m.start()-100):m.start()])[-1]
        after=re.split(r"[，,。；;\n]",unit.text[m.end():m.end()+36])[0]
        prefix_text=re.sub(r".*?[\d)]\s*(?:m?L/h|ng/mL)?[，,]", "", before, flags=re.I)
        near = re.sub(r"\s+","",prefix_text+after)
        if re.search(r"敏感性|区间|范围|候选|备选|假定|假设|例如|上限|下限|调整前后",near):
            continue
        if re.search(r"初始值?|初估|初始估计|起始值",near):
            phase="初始"
        elif re.search(r"优化值|优化后",near) and "最终" not in near:
            phase="优化"
        else:
            phase="最终"
        direct=_SPECIFIC.findall(re.sub(r"\s+","",before+after))
        heading=_SPECIFIC.findall(re.sub(r"\s+","",unit.section or ""))
        scope=tuple(sorted(set(direct+heading+[phase])))
        try:
            value=Decimal(m["number"].replace(",",""))
        except InvalidOperation:
            continue
        yield Quantity(unit,param,conversion[0],conversion[1],m["number"],suffix,value,scope,m.start("number"))


def compare(left,right):
    """Return an auditable explanation or an empty string when quantities agree."""
    converted=right.value*right.scale/left.scale
    if abs(converted-left.value) <= Decimal("1e-20")*max(abs(left.value),abs(converted)):
        return ""
    for shown,other in ((left,right),(right,left)):
        rounding = re.search(r"(?:按|保留|精确到)\s*([一二三四五六七八九两0-9])\s*位小数",shown.unit.text)
        if not rounding:
            continue
        code = rounding[1].replace("两","二")
        places = int(code) if code.isdigit() else "零一二三四五六七八九".index(code)
        target = other.value*other.scale/shown.scale
        try:
            if target.quantize(Decimal(1).scaleb(-places),rounding=ROUND_HALF_UP)==shown.value:
                return ""
        except InvalidOperation:
            continue
    if left.scale!=right.scale:
        translated = format(converted, ".12g")
        if "." in translated and "e" not in translated:
            translated = translated.rstrip("0").rstrip(".")
        conversion=f"后者换算为 {translated} {left.suffix or '（无量纲）'}。"
    else:
        conversion=""
    return (f"同一模型参数 {left.parameter} 在两处分别为 {left.label} 和 {right.label}。"
            +conversion+"按相同条件核对，两个数值不一致。")
