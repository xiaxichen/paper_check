"""Evidence checks for visual PDF reviews, independent of network and page rendering."""

from __future__ import annotations

import re
import unicodedata
from collections import Counter

from ..caption_role import DISPLAY_CODE, display_number
from . import semantic
from .vision_records import PREFIX, _fold, _label

_CAPTION_VARIANTS = {
    "图号交叉引用不一致",
    "表号交叉引用不一致",
    "图号不一致",
    "表号不一致",
    "图表编号不一致",
    "图号引用错误",
    "表号引用错误",
}

_NUMBER = re.compile(r"(?<![\d.])[+−-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[Ee][+-]?\d+)?(?!\d|\.\d)")


def flow_counts(block):
    """Count printed nodes, never references to them in a link description.

    The node itself can contain N=, or a table may put the number in a dedicated
    column. A single row can describe multiple parallel arms with equal counts.
    """
    links = re.compile(
        r"连线|连接|关系|指向|去向|来源|上接|下连|分流说明|流向|父节点|子节点|路径|上游|下游|前驱|后继|来源节点|流入|流出|"
        r"\b(?:parent|child|previous|source|next|destination|path|transition|"
        r"branch to|incoming|outgoing|connection|link|edge|route|predecessor|successor)s?\b",
        re.I,
    )
    numbers = re.compile(r"(?i)(?<![a-z])n\s*[=＝]\s*(\d+)(?![.,]\d)")
    dedicated = re.compile(r"人数|例数|样本量|^N$|counts?|number of patients", re.I)
    totals = Counter()
    for row in block["rows"]:
        for name, cell in zip(block["columns"], row):
            # Some renderings put the same "N" on a source path to every
            # downstream node. A directional string is not a new node.
            if links.search(name) or re.search(r"(?:→|←|⇒|↳|⟶|->|<-)\s*\S", cell):
                continue
            values = numbers.findall(cell)
            if values:
                totals.update(values)
            elif dedicated.search(name) and cell.isdigit():
                totals[cell] += 1
    return totals


def normalize_result(row: dict) -> dict:
    """Tolerate a one-element source array, not missing or ambiguous references."""
    if not isinstance(row, dict):
        raise ValueError("候选格式无效")
    out = dict(row)
    if isinstance(row.get("source"), list):
        if len(row["source"]) != 1 or not isinstance(row["source"][0], dict):
            raise ValueError("主引文数量不符")
        out["source"] = row["source"][0]
    category = row.get("category")
    # Ignore all vendor flags: a provider cannot assert that it proved a match.
    out.pop("_printedRef", None)
    if category in _CAPTION_VARIANTS:
        out["category"] = "图题冲突"
        out["_printedRef"] = True
    elif category == "数值矛盾":
        out["category"] = "前后矛盾"
    return out


def _printed(index, unit, quote):
    """A visual title is admissible only when an identical printed caption is present."""
    if not unit.unit_id.endswith("-0") or not _label(quote):
        return None
    targets = [
        t
        for t in index.units
        if t.pageNo == unit.page
        and t.kind == "page_line"
        and t.source != "vision"
        and t.zone != "figure"
        and t.excerpt.strip() == quote.strip()
    ]
    return targets[0] if len(targets) == 1 else None


def check_cross_reference(row, finding, evidence, pipeline, plan, records):
    """An adjacent, differently numbered exhibit may refer to an outside report.
    Only suggest checking the scope when a printed caption and the cited paragraph
    can be tied together by shared subject matter or distinct counts.
    """
    if len(finding["related"]) != 1:
        raise ValueError("缺少唯一的交叉引用目标")
    first = finding["source"]
    target = finding["related"][0]
    caption = target["excerpt"]
    display = re.match(r"^(图|Figure|Fig\.?|表|Table)\s*(" + DISPLAY_CODE + ")", caption, re.I)
    if not display:
        raise ValueError("缺少可验证的图表题名")
    kind = "figure" if display[1].lower().startswith(("图", "fig")) else "table"
    tag = "图" if kind == "figure" else "表"
    prefix = r"(?:图|Figure|Fig\.?)" if kind == "figure" else r"(?:表|Table)"
    cited = re.findall(prefix + r"\s*(" + DISPLAY_CODE + ")", first["excerpt"], re.I)
    if len(cited) != 1 or display_number(cited[0]) == display_number(display[2]):
        raise ValueError("交叉引用编号一致或不唯一")
    n = target["page"]
    unit = evidence[row["source"]["id"]][0]
    if unit.unit_id.startswith(PREFIX) or abs(n - unit.page) > 2 or n not in records or n not in plan:
        raise ValueError("交叉引用缺少同段原文")
    actual = pipeline.query.index.get_unit(target["unitId"])
    if not actual or actual.source == "vision" or actual.excerpt.strip() != caption.strip():
        raise ValueError("图表题名没有落在原稿位置")
    if not any(
        b["kind"] == kind and _fold(b.get("label", "")) == _label(caption) for b in plan[n]["regions"]
    ):
        raise ValueError("图表位置未与题名匹配")
    objects = [
        b for b in records[n]["blocks"] if b["kind"] == kind and _fold(b["label"]) == _fold(caption)
    ]
    if len(objects) != 1:
        raise ValueError("原稿题名与读图记录不一致")
    common_counts = set(re.findall(r"(?<!\d)\d{2,}(?!\d)", unit.text)) & {
        m for q in objects[0]["rows"] for v in q for m in re.findall(r"\b[Nn]\s*=\s*(\d{2,})", v)
    }
    subject = caption[display.end() :].strip()
    terms = semantic._terms(subject) & semantic._terms(unit.text.replace(first["excerpt"], ""))
    if len(common_counts) < 3 and len(terms) < 3:
        raise ValueError("原文与邻近图表的主题证据不足")
    finding["category"] = "引文编号"
    finding["reason"] = (
        f"正文引用{tag}{cited[0]}，相邻页面中与本段内容对应的题名标为"
        f"{tag}{display[2]}。请核对所指图表及编号，确认是否沿用了其他报告的编号。"
    )


def _validate_values(refs, category="前后矛盾", reason=""):
    """An explicit numerical mismatch must name intact, unequal values printed in the citations."""
    from decimal import Decimal, InvalidOperation

    def clean(s):
        text = unicodedata.normalize("NFKC", s).replace("−", "-")
        return re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", text)

    values = []
    for ref in refs:
        if "value" not in ref or ref["value"] in ("", None):
            continue
        if not isinstance(ref["value"], str) or len(ref["value"]) > 60:
            raise ValueError("读图比较数值无效")
        candidate = clean(ref["value"].strip())
        if candidate.endswith("%"):
            candidate = candidate[:-1]
        observed = {m[0] for m in _NUMBER.finditer(clean(ref["quote"]))}
        if candidate not in observed:
            raise ValueError("比较数值未在该引文中找到")
        try:
            values.append(Decimal(candidate))
        except InvalidOperation:
            raise ValueError("读图比较数值无效") from None
    if values and (len(values) < 2 or len(set(values)) < 2):
        raise ValueError("数值对照不足以证明差异")
    if not values:
        # Some compatible services omit optional fields. Reject a claim that
        # equal numbers disagree, without suppressing a semantic polarity issue.
        numeric = re.search(
            r"人数|例数|数量|数值|数目|计数|读数|金额|差值|多了|少了|"
            r"counts?|numbers?|values?|totals?|enroll(?:ed|ment)?|patients?",
            reason,
            re.I,
        )

        def measurements(ref):
            text = clean(ref["quote"])
            text = re.sub(
                r"(?i)(?:week|day|month|year|fig(?:ure)?\.?|table|第|图|表)\s*\d+(?:[-.]\d+)*(?:[周年月天日])?",
                " ",
                text,
            )
            return tuple(Decimal(k) for k in _NUMBER.findall(text))

        groups = [measurements(ref) for ref in refs]
        nonempty = [vals for vals in groups if vals]
        if numeric or category == "前后矛盾" and all(len(v) == 1 for v in groups):
            if len(nonempty) < 2 or len(set(nonempty)) == 1:
                raise ValueError("相同或缺失的数字不足以证明冲突")
