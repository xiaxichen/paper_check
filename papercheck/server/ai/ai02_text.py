"""AI02　字词、标点与残句检查器（G-TEXT，R06）。

检查错漏字、词语误用、异常连用标点及疑似残句，含题注、表注、脚注
和附录文字。先检查跨页是否接续，避免把跨页断句误报：段尾逗号类
标点时，取「下一个内容单元」（跳过页眉页脚）——其为段落则视为
跨页/换行接续，排除；其为标题或文末则列疑似残句 Warning，保留
句尾和标题两个位置。

排除项（AI02 反例）：下一页接续成句、合法省略号（……/...）、
标题短语、文内已定义的专名。页眉页脚为模板文字，不计入字词检查。
表行单元格不做标点与残句判定。

输出候选 findings（无 id，BE07 统一分配）；severity/minTier 建议：
- 连用标点：文内直接可证 → Error / relaxed。
- 错字、疑似漏字、疑似残句：具体疑点 → Warning / standard。
最终分级由 AI07 复核裁定。模型复核为预留接口（ModelConsult）。
"""

from __future__ import annotations

import re
from typing import Iterable

from ..adapters import ModelGateway
from .findings import (
    DIRECTION_AI02,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    CheckResult,
    make_finding,
    make_source,
)
from .model_hook import (
    CONSULT_KIND_FRAGMENT_CONFIRM,
    CONSULT_KIND_TYPO_CONFIRM,
    ModelConsult,
    coerce_model,
)
from .rules import (
    DUP_FUNCTION_CHAR_RE,
    excerpt_of,
    find_punct_problems,
    first_defined_terms,
    iter_suspicious_words,
)
from .units import (
    KIND_FOOTER,
    KIND_HEADER,
    KIND_HEADING,
    KIND_PARAGRAPH,
    TEXTUAL_KINDS,
    DocumentText,
    TextUnit,
)

# 残句触发的段尾标点：逗号类（，、,）必查；冒号类同样按「下一内容
# 单元」判定（后接列举则属正常引出，不会命中标题/文末）。
_FRAGMENT_PAUSE_TAIL = frozenset("，、,")
_FRAGMENT_COLON_TAIL = frozenset("：:")
_LIST_BULLET = re.compile(r"^[•‣◦●▪]\s*")
_DOTTED_ABBREVIATION = re.compile(r"\b(?:[A-Za-z]\.){2,}$")


class TextChecker:
    """AI02 检查器。可独立运行：输入 DocumentText，输出候选 findings。"""

    def __init__(
        self,
        *,
        extra_suspicious: Iterable[tuple[str, str, str]] = (),
        model: "ModelConsult | ModelGateway | None" = None,
    ) -> None:
        self.suspicious_words = iter_suspicious_words(extra_suspicious)
        self.model = coerce_model(model)
        self._seq = 0

    # -- 入口 ---------------------------------------------------------------

    def check(self, doc: DocumentText) -> CheckResult:
        result = CheckResult(direction=DIRECTION_AI02)
        self._seq = 0
        defined_terms = first_defined_terms("\n".join(u.text for u in doc.units))
        if defined_terms:
            result.notes.append(
                "文内已定义专名已排除字词误报：" + "、".join(sorted(defined_terms))
            )
        for unit in doc.units:
            if unit.kind not in TEXTUAL_KINDS:
                continue
            self._check_unit(unit, defined_terms, result)
        self._check_fragment(doc, result)
        result.notes.append(
            "表行单元格、页眉页脚未计入字词与残句判定；跨页接续段已按下一内容单元排除。"
        )
        return result

    def _next_local_id(self, prefix: str) -> str:
        self._seq += 1
        return f"AI02-{prefix}{self._seq:04d}"

    # -- 单元内检查 ----------------------------------------------------------

    def _check_unit(
        self,
        unit: TextUnit,
        defined_terms: set[str],
        result: CheckResult,
    ) -> None:
        self._check_punct(unit, result)
        self._check_suspicious_words(unit, defined_terms, result)
        self._check_dup_function_char(unit, result)
        self._check_missing_complement(unit, result)

    def _check_missing_complement(self, unit: TextUnit, result: CheckResult) -> None:
        """A stranded negative after a quality attribute often lost its complement."""
        if unit.kind not in (KIND_PARAGRAPH, "footnote"):
            return
        pattern = r"(?:完整|准确|清晰|正确|真实|齐全|连续|完好)\s*(?:且\s*)?无(?=\s*[，,。；;！!])"
        for match in re.finditer(pattern, unit.text):
            # An explicit checklist answer, e.g. “资料完整：无”, is a value.
            if re.search(r"(?:是否|有无).{0,6}$", unit.text[max(0,match.start()-8):match.start()]):
                continue
            source = unit.to_source(excerpt=excerpt_of(unit.text, around=match.group()))
            source["offset"] = match.start()
            result.findings.append(make_finding(
                direction=DIRECTION_AI02, local_id=self._next_local_id("L"),
                rule_id="AI02-MISSING-COMPLEMENT", severity=SEVERITY_WARNING,
                category="疑似漏字", min_tier="standard", source=source,
                reason=f"“{match.group()}”的“无”后直接出现标点，否定内容可能缺失，请核对该处原句。",
            ))

    def _check_punct(self, unit: TextUnit, result: CheckResult) -> None:
        for start, end in find_punct_problems(unit.text):
            matched = unit.text[start:end].strip()
            # In “e.g.,” or “i.e.,” the dot belongs to the abbreviation.
            if (matched[0] == "." and matched[-1] in ",，;；"
                    and _DOTTED_ABBREVIATION.search(unit.text, 0, start + 1)):
                continue
            around = unit.text[max(0, start - 10) : end + 10]
            reason = (
                f"第 {unit.page} 页该段第 {start + 1} 字出现连用标点「{matched}」"
                f"（上下文：…{around.strip()}…）。原页可直接核实，"
                "同一句内标点不应连续出现。"
            )
            model_status = self.model.consult(
                CONSULT_KIND_TYPO_CONFIRM,
                {"kind": "punct", "page": unit.page, "matched": matched},
            )["status"]
            result.findings.append(
                make_finding(
                    direction=DIRECTION_AI02,
                    local_id=self._next_local_id("P"),
                    rule_id="AI02-PUNCT-DUP",
                    severity=SEVERITY_ERROR,
                    category="标点",
                    min_tier="relaxed",
                    source=make_source(
                        page=unit.page,
                        line=unit.line_start,
                        excerpt=excerpt_of(unit.text, around=around),
                        unit_id=unit.unit_id,
                        section=unit.section,
                        locator=unit.kind,
                    ),
                    reason=reason,
                    model_consult=model_status,
                )
            )
            result.findings[-1]["source"]["offset"] = start

    def _check_suspicious_words(
        self,
        unit: TextUnit,
        defined_terms: set[str],
        result: CheckResult,
    ) -> None:
        for word, correct, note in self.suspicious_words:
            for m in re.finditer(re.escape(word), unit.text):
                if re.search(r"误写|常见错字|术语示例|错误写法|原文引述|常见笔误|误作|错写|勘误",unit.text[max(0,m.start()-24):m.end()+24]):
                    continue
                if word in defined_terms or self._in_defined_term(
                    m.start(), unit.text, defined_terms
                ):
                    continue
                around = unit.text[max(0, m.start() - 10) : m.end() + 10]
                reason = (
                    f"第 {unit.page} 页「{around.strip()}」中的「{word}」"
                    f"疑似错字。该处与常用词「{correct}」字形或读音相近，"
                    "请结合原页和本稿术语核实。"
                )
                model_status = self.model.consult(
                    CONSULT_KIND_TYPO_CONFIRM,
                    {
                        "kind": "typo",
                        "page": unit.page,
                        "word": word,
                        "correct": correct,
                    },
                )["status"]
                result.findings.append(
                    make_finding(
                        direction=DIRECTION_AI02,
                        local_id=self._next_local_id("W"),
                        rule_id="AI02-SUSPICIOUS-WORD",
                        severity=SEVERITY_WARNING,
                        category="错字",
                        min_tier="standard",
                        source=make_source(
                            page=unit.page,
                            line=unit.line_start,
                            excerpt=excerpt_of(unit.text, around=word),
                            unit_id=unit.unit_id,
                            section=unit.section,
                            locator=unit.kind,
                        ),
                        reason=reason,
                        model_consult=model_status,
                    )
                )

    def _check_dup_function_char(self, unit: TextUnit, result: CheckResult) -> None:
        for m in DUP_FUNCTION_CHAR_RE.finditer(unit.text):
            if m[0]=="在在" and (unit.text[max(0,m.start()-1):m.start()] in ("现","存","正","留","处")
                               or re.match(r"院|校|研|职|场|途|用|册|岗|读|线|制|售|库|组|押|建|试",unit.text[m.end():])):
                continue
            around = unit.text[max(0, m.start() - 10) : m.end() + 10]
            reason = (
                f"第 {unit.page} 页出现叠字「{m.group(0)}」"
                f"（上下文：…{around.strip()}…）。虚词连用几乎必为衍字或"
                "识别错误，疑似漏字/衍字，建议回读原页。"
            )
            result.findings.append(
                make_finding(
                    direction=DIRECTION_AI02,
                    local_id=self._next_local_id("D"),
                    rule_id="AI02-DUP-FUNCTION-CHAR",
                    severity=SEVERITY_WARNING,
                    category="错字",
                    min_tier="standard",
                    source=make_source(
                        page=unit.page,
                        line=unit.line_start,
                        excerpt=excerpt_of(unit.text, around=m.group(0)),
                        unit_id=unit.unit_id,
                        section=unit.section,
                        locator=unit.kind,
                    ),
                    reason=reason,
                    model_consult=self.model.consult(
                        CONSULT_KIND_TYPO_CONFIRM,
                        {"kind": "dupchar", "page": unit.page},
                    )["status"],
                )
            )

    def _in_defined_term(self, pos: int, text: str, defined_terms: set[str]) -> bool:
        for term in defined_terms:
            idx = text.find(term)
            while idx >= 0:
                if idx <= pos < idx + len(term):
                    return True
                idx = text.find(term, idx + 1)
        return False

    # -- 残句检查（跨页接续优先） ----------------------------------------------

    def _check_fragment(self, doc: DocumentText, result: CheckResult) -> None:
        for unit in doc.units:
            if unit.kind != KIND_PARAGRAPH or unit.unread:
                continue
            text = unit.text.rstrip()
            if not text:
                continue
            tail = text[-1]
            if tail not in _FRAGMENT_PAUSE_TAIL and tail not in _FRAGMENT_COLON_TAIL:
                continue
            nxt = self._next_content_unit(doc, unit)
            if nxt is None:
                self._add_fragment(result, unit, None, "全文已无后续内容")
                continue
            if nxt.kind == KIND_HEADING:
                # PDF extraction may classify a single bullet or the short
                # final line of a wrapped sentence as a heading.
                if self._continues_text(doc, tail, nxt):
                    continue
                self._add_fragment(result, unit, nxt, "后接新标题，上下文无承接")
                continue
            if nxt.continues_prev or nxt.kind == KIND_PARAGRAPH:
                # 跨页/换行接续成句：排除，避免误报。
                result.notes.append(
                    f"跨页接续排除：{unit.unit_id} 段尾逗号由 {nxt.unit_id} 接续成句。"
                )
                continue
            # 题注、表行、脚注等：视为版式承接，保守排除。
            result.notes.append(
                f"版式承接排除：{unit.unit_id} 段尾逗号后接 {nxt.kind}（{nxt.unit_id}）。"
            )

    def _continues_text(self, doc: DocumentText, tail: str, nxt: TextUnit) -> bool:
        if nxt.unread:
            return False
        text = nxt.text.strip()
        if bullet := _LIST_BULLET.match(text):
            if text[bullet.end():]:
                return True
            item = self._next_content_unit(doc, nxt)
            if not item or item.unread or not item.text.strip() or _LIST_BULLET.match(item.text):
                return False
            if item.kind == KIND_PARAGRAPH:
                return True
            # Successive one-word entries can all have been classified as headings.
            after = self._next_content_unit(doc, item)
            return bool(item.kind == KIND_HEADING and after and _LIST_BULLET.match(after.text))
        if not nxt.unit_id.startswith("loc-pdf-line-"):
            return False
        if tail in _FRAGMENT_COLON_TAIL:
            return bool(re.fullmatch(r"(?:none|nil|n/?a|not applicable|无|不适用)[.。]?", text, re.I))
        return bool(re.fullmatch(r"(?:[a-z][a-z'-]*|\d+(?:\.\d+)?\s*[%％])[)）\]]*[.。]", text))

    def _next_content_unit(self, doc: DocumentText, unit: TextUnit) -> TextUnit | None:
        for candidate in doc.units_after(unit):
            if candidate.kind in (KIND_HEADER, KIND_FOOTER):
                continue
            return candidate
        return None

    def _add_fragment(
        self,
        result: CheckResult,
        unit: TextUnit,
        nxt: TextUnit | None,
        why: str,
    ) -> None:
        tail_excerpt = unit.text.rstrip()[-30:]
        punctuation = "冒号" if tail_excerpt[-1] in _FRAGMENT_COLON_TAIL else "逗号"
        related = []
        if nxt is not None:
            related.append(
                make_source(
                    page=nxt.page,
                    line=nxt.line_start,
                    excerpt=excerpt_of(nxt.text),
                    unit_id=nxt.unit_id,
                    section=nxt.section,
                    locator=nxt.kind,
                    note="新标题位置",
                )
            )
        reason = (
            f"第 {unit.page} 页「…{tail_excerpt}」分句止于{punctuation}且{why}。"
            "保留句尾和标题两个位置；疑似残句，需专家判断是否漏接内容。"
        )
        model_status = self.model.consult(
            CONSULT_KIND_FRAGMENT_CONFIRM,
            {"kind": "fragment", "page": unit.page},
        )["status"]
        result.findings.append(
            make_finding(
                direction=DIRECTION_AI02,
                local_id=self._next_local_id("F"),
                rule_id="AI02-FRAGMENT",
                severity=SEVERITY_WARNING,
                category="疑似残句",
                min_tier="standard",
                source=make_source(
                    page=unit.page,
                    line=unit.line_start,
                    excerpt=excerpt_of(unit.text),
                    unit_id=unit.unit_id,
                    section=unit.section,
                    locator=unit.kind,
                ),
                related=related,
                reason=reason,
                model_consult=model_status,
            )
        )
