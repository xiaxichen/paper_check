"""AI03　编号、遗漏与重复检查器（G-STRUCT，R07、R08）。

按层级核对跳号、重号、引用目标、承诺缺项和疑似重复段落：

1. 图表编号与文内引用核对：正文引用文内“图 2”而全稿仅有图 1 时
   列 Error（引用缺项，文内直接可证）。附录独立编号按附录范围单独
   核对；续表沿用表号不计重号。图表题注存在但全文未见引用时列
   Warning（疑似遗漏，按证据分级）。
2. 列举项编号：行首列举标记（1. /（1）/ 1）/ ①）构成序列，跳号列
   Warning（编号缺项），重号列 Error（编号重复）。标题编号（01、02…）
   同样核对；两编号之间夹有无编号标题时不判跳号（可能即缺号本身）。
3. 承诺缺项：“分 N 方面/项/类…”后按可识别列举标记（一是/二是、
   第一/第二、（1）（2）、1. 2.）计数，跨页与脚注一并核对；仅见
   M（M<N）项时列 Warning（疑似遗漏），并在 checkedScope 列出已查
   范围。未见可识别标记时不报（避免误报）。
4. 疑似重复段落：归一化后全同或字符二元组相似度 ≥0.85 的段落对，
   且后段无新增数字信息时列 Warning（疑似重复），保留两端。排除：
   页眉页脚（kind 过滤）、续表表头（表行不参与）、摘要复述正文、
   跨页接续段（continues_prev）、有新信息的合理复述。

输出候选 findings（无 id，BE07 统一分配）；最终分级由 AI07 裁定。
"""

from __future__ import annotations

import re

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

from ..adapters import ModelGateway
from .findings import (
    DIRECTION_AI03,
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    CheckResult,
    make_finding,
    make_source,
)
from .model_hook import CONSULT_KIND_DUP_CONFIRM, ModelConsult, coerce_model
from ..caption_role import FIGURE_CITATION, TABLE_CITATION, display_number, prose_reference
from .rules import (
    CIRCLED_NUMS,
    DOT_NUM_RE,
    ENUM_MARKERS,
    PAREN_NUM_RE,
    PROMISE_RE,
    YISHI_RE,
    DIYI_RE,
    cn_to_int,
    excerpt_of,
    normalize_for_dup,
    number_tokens,
    char_bigrams,
)
from .units import (
    CONTINUATION_TABLE_RE,
    KIND_FIGURE_CAPTION,
    KIND_FOOTER,
    KIND_FOOTNOTE,
    KIND_HEADER,
    KIND_HEADING,
    KIND_PARAGRAPH,
    KIND_TABLE_CAPTION,
    KIND_TABLE_ROW,
    DocumentText,
    TextUnit,
)

# 参与引用扫描的单元类别（题注本身不算引用，避免自我引用）。
REFERENCE_KINDS = frozenset({KIND_HEADING, KIND_PARAGRAPH, KIND_FOOTNOTE})

# 方向词前后要求有引述句法，避开“条件下表观清除率”“以下表述”等词组。
_RELATIVE_REF = re.compile(
    r"(?:^|[，,。；;：:、（(！？!?]|如|(?<![未不])见|由|从|据|根据|参照|列于|示于|列在|示在)"
    r"([上下])([图表])(?:格)?(?:仅|只|均|集中|分别|专门)?"
    r"(?=$|[，,。；;：:、）)！？!?]|按|为|是|中|所|可|列|示|给出|显示|展示|呈现|汇总|总结|描述|说明|提供|提示|反映|摘录|节选|收录|取自|摘自|引自|整理自|采用)"
)
_NEARBY_REF = re.compile(
    r"(?:^|[，,。；;：:、（(！？!?])(?:本|该)?([图表])(?:中|内)"
    r"(?:给出|列出|显示|呈现|示出|汇总|列示|展示|收录|摘录|标注|记录|每(?:一)?行|每(?:一)?列)"
)
_NEXT_DISPLAY = re.compile(
    r"(?:^|[，,。；;：:、（(！？!?])(?:以下|下面|统计表|汇总表|数据表)"
    r"(?:按[^。，,；;]{1,18})?(?:逐[组行项]|分别)?(?:列示|列出|展示|呈现|汇总|给出|展示|列明)")
_TABLE_TRANSFORM = re.compile(
    r"(?:将|由|根据|依据|从)(?:本|该)?表(?:中|内)(?:的)?([^。，,；;]{2,20}?)(?:换算|折算|计算|转换|求得|推算)")

# 疑似重复的相似度阈值（AI07 可复核调整）。0.80 覆盖「长段近同、
# 个别词替换」情形；全同段落不受阈值限制。
DUP_SIMILARITY_THRESHOLD = 0.80
DUP_LENGTH_RATIO = 1.3


def _pdf_label_ids(doc: DocumentText) -> set[str]:
    """Identify labels for borderless PDF tables, glossaries and bullet lists."""
    # A borderless table or a glossary can survive as a run of individual
    # lines. Neither an isolated short paragraph nor a complete sentence is
    # evidence of such a run.
    labels, statistics = set(), set()
    stat = re.compile(r"[+-]?\d+(?:\.\d+)?\s*[(（]\s*\d+(?:\.\d+)?[%％]?\s*[)）]")
    bullets = frozenset("•‣◦●▪")
    for i, unit in enumerate(doc.units):
        text = unit.text.strip()
        if (unit.kind in (KIND_HEADING, KIND_PARAGRAPH) and not unit.unread
                and unit.unit_id.startswith("loc-pdf-line-")
                and unit.line_start == unit.line_end and text
                and text[-1] not in ".。?!？！；;" and re.search(r"[A-Za-z0-9]", text)):
            labels.add(i)
            if stat.fullmatch(text):
                statistics.add(i)
    result = set()
    for i in labels:
        unit = doc.units[i]
        if unit.kind != KIND_PARAGRAPH:
            continue
        # A short title immediately introducing a list has a distinct role.
        # Keep repeated list entries eligible when they have their own bullet.
        if (i + 2 < len(doc.units) and doc.units[i + 1].text.strip() in bullets
                and doc.units[i + 2].page == unit.page and doc.units[i + 2].kind == KIND_PARAGRAPH
                and (i == 0 or doc.units[i - 1].text.strip() not in bullets)
                and len(unit.text) <= 44 and len(unit.text.split()) <= 4
                and not re.search(r"[.,，、:：•‣◦●▪]", unit.text)):
            result.add(unit.unit_id)
            continue
        nearby = [j for j in range(i - 3, i + 4)
                  if j in labels and doc.units[j].page == unit.page and len(doc.units[j].text) <= 44]
        # A longer row label can also be bracketed by runs of n (%) cells.
        values = [j for j in nearby if j in statistics and j != i]
        if len(values) >= 3 and values[0] < i < values[-1]:
            result.add(unit.unit_id)
        elif (i in nearby and len(nearby) >= 5
              and any(doc.units[j].kind == KIND_HEADING or re.search(r"\d", doc.units[j].text)
                      for j in nearby if j != i)):
            result.add(unit.unit_id)
    return result


@dataclass
class _EnumEvent:
    unit: TextUnit
    family: int
    number: int
    line_no: int  # 单元内行序号（sub_lines 下标）
    raw: str


@dataclass
class _EnumSequence:
    family: int
    events: list[_EnumEvent] = field(default_factory=list)


@dataclass
class _Caption:
    scope: str  # "body" | "appendix"
    kind: str  # "figure" | "table"
    number: int | str
    unit: TextUnit
    continuation: bool = False


class StructureChecker:
    """AI03 检查器。可独立运行：输入 DocumentText，输出候选 findings。"""

    def __init__(self, *, model: "ModelConsult | ModelGateway | None" = None) -> None:
        self.model = coerce_model(model)
        self._seq = 0

    # -- 入口 ---------------------------------------------------------------

    def check(self, doc: DocumentText) -> CheckResult:
        result = CheckResult(direction=DIRECTION_AI03)
        self._seq = 0
        captions, ref_events = self._collect_captions_and_refs(doc)
        self._check_caption_duplicates(captions, result)
        self._check_missing_refs(captions, ref_events, result)
        self._check_uncited_captions(captions, ref_events, self._relative_caption_ids(doc), result)
        self._check_enum_sequences(doc, result)
        self._check_heading_numbers(doc, result)
        self._check_promises(doc, result)
        self._check_duplicate_paragraphs(doc, result)
        return result

    def _next_local_id(self, prefix: str) -> str:
        self._seq += 1
        return f"AI03-{prefix}{self._seq:04d}"

    # -- 图表题注与引用 --------------------------------------------------------

    def _scope_of(self, unit: TextUnit) -> str:
        return "appendix" if unit.is_appendix else "body"

    def _collect_captions_and_refs(
        self, doc: DocumentText
    ) -> tuple[list[_Caption], list[tuple[str, str, int | str, TextUnit]]]:
        captions: list[_Caption] = []
        refs: list[tuple[str, str, int | str, TextUnit]] = []  # (scope, kind, number, unit)
        for unit in doc.units:
            scope = self._scope_of(unit)
            appendix = (unit.kind==KIND_HEADING and not prose_reference(unit.text)
                        and re.match(r"^\s*(?:附录|附)\s*([图表])",unit.text))
            if appendix or re.match(r"^\s*(?:附录|附)\s*[图表]",unit.text):
                scope="appendix"
            if unit.kind == KIND_FIGURE_CAPTION or (appendix and appendix[1]=="图"):
                m = FIGURE_CITATION.search(unit.text)
                if m:
                    captions.append(
                        _Caption(
                            scope=scope,
                            kind="figure",
                            number=display_number(m[1]),
                            unit=unit,
                            continuation=bool(CONTINUATION_TABLE_RE.search(unit.text)),
                        )
                    )
            elif unit.kind == KIND_TABLE_CAPTION or (appendix and appendix[1]=="表"):
                m = TABLE_CITATION.search(unit.text)
                if m:
                    captions.append(
                        _Caption(
                            scope=scope,
                            kind="table",
                            number=display_number(m[1]),
                            unit=unit,
                            continuation=bool(CONTINUATION_TABLE_RE.search(unit.text)),
                        )
                    )
            elif unit.kind in REFERENCE_KINDS:
                for pattern,kind in ((FIGURE_CITATION,"figure"),(TABLE_CITATION,"table")):
                    for m in pattern.finditer(unit.text):
                        # An explicit reference to someone else's figure is not a local link.
                        before=unit.text[max(0,m.start()-76):m.start()]
                        if kind=="table" and re.search(r"(?:量|登记|记录|时间|随访|病例报告|调查|课程|评估|对照一览)表?$",before):
                            continue
                        if re.search(
                            r"(?:(?:参考文献|文献|引文|文献资料|资料)\s*"
                            r"(?:[\[［【]\s*\d+(?:[,，、\-–]\d+)*\s*[\]］】]|\d+)"
                            r"|(?:另附|另册|单独提供的|外部)(?:的)?(?:补充材料|附录|附件|报告))"
                            r"\s*(?:中的?|中所示的?|的|所列|所附)?\s*$",before):
                            continue
                        refs.append((scope,kind,display_number(m[1]),unit))
        return captions, refs

    def _check_caption_duplicates(self, captions: list[_Caption], result: CheckResult) -> None:
        seen: dict[tuple[str, str, int | str], _Caption] = {}
        for cap in captions:
            if cap.continuation:
                # 续表沿用表号：不计重号，也不重复登记。
                result.notes.append(
                    f"续表沿用表号已排除：{cap.unit.unit_id}（{cap.kind}{cap.number}）。"
                )
                continue
            key = (cap.scope, cap.kind, cap.number)
            if key in seen:
                first = seen[key]
                result.findings.append(
                    make_finding(
                        direction=DIRECTION_AI03,
                        local_id=self._next_local_id("N"),
                        rule_id="AI03-CAPTION-DUP",
                        severity=SEVERITY_ERROR,
                        category="编号重复",
                        min_tier="relaxed",
                        source=cap.unit.to_source(),
                        related=[first.unit.to_source()],
                        reason=(
                            f"第 {cap.unit.page} 页出现第二个{self._kind_label(cap.kind)}"
                            f" {cap.number} 题注，与第 {first.unit.page} 页题注重号。"
                            "两处均可直接定位；若非续表（未标「续」），编号重复。"
                        ),
                    )
                )
            else:
                seen[key] = cap

    def _check_missing_refs(
        self,
        captions: list[_Caption],
        refs: list[tuple[str, str, int | str, TextUnit]],
        result: CheckResult,
    ) -> None:
        by_scope: dict[tuple[str, str], set[int | str]] = defaultdict(set)
        any_scope: dict[tuple[str, int | str], set[str]] = defaultdict(set)
        for cap in captions:
            if cap.continuation:
                continue
            by_scope[(cap.scope, cap.kind)].add(cap.number)
            any_scope[(cap.kind, cap.number)].add(cap.scope)
        caption_summary = "、".join(
            f"{self._kind_label(c.kind)} {c.number}（P{c.unit.page}）"
            for c in captions
            if not c.continuation
        ) or "无"
        # 按图/表分别汇总已登记题注，供引用缺项的 reason 使用。
        kind_summaries: dict[str, str] = {}
        for k in ("figure", "table"):
            kind_summaries[k] = "、".join(
                f"{self._kind_label(c.kind)} {c.number}（P{c.unit.page}）"
                for c in captions
                if not c.continuation and c.kind == k
            ) or "无"
        reported: set[tuple[str, str, int | str]] = set()
        for scope, kind, number, unit in refs:
            if number in by_scope[(scope, kind)]:
                continue  # 同范围已登记
            if any_scope[(kind, number)]:
                # 其他范围存在同号：跨范围引用，可能为有意为之，仅记录。
                result.notes.append(
                    f"跨编号范围引用：{unit.unit_id} 引用{self._kind_label(kind)} {number}，"
                    f"该号登记于其他范围。"
                )
                continue
            dedup_key = (scope, kind, number)
            if dedup_key in reported:
                continue
            reported.add(dedup_key)
            result.findings.append(
                make_finding(
                    direction=DIRECTION_AI03,
                    local_id=self._next_local_id("N"),
                    rule_id="AI03-REF-MISSING",
                    severity=SEVERITY_ERROR,
                    category="引用缺项",
                    min_tier="relaxed",
                    source=unit.to_source(excerpt=excerpt_of(unit.text, around=f"{kind_zh(kind)} {number}")),
                    checked_scope=[f"全稿题注扫描：{caption_summary}"],
                    reason=(
                        f"第 {unit.page} 页文内引用「{kind_zh(kind)} {number}」，"
                        f"但全稿{self._kind_label(kind)}题注仅有：{kind_summaries[kind]}。"
                        "引用目标不存在，文内直接可证。"
                    ),
                )
            )

    @staticmethod
    def _relative_caption_ids(doc: DocumentText) -> set[str]:
        """按相邻单元连接上下图表。只确认该题注，保留其他位置的同号题注。"""
        labels = {"表": KIND_TABLE_CAPTION, "图": KIND_FIGURE_CAPTION}
        cited = set()

        def adjacent(index,unit,step,kind):
            pos = index + step
            tables = set()
            skipped_note = False
            while 0 <= pos < len(doc.units):
                other = doc.units[pos]
                if (other.unread or other.page != unit.page or other.section != unit.section
                        or other.section_no != unit.section_no):
                    break
                if (step<0 and kind=="表" and not skipped_note and not tables and
                        (other.kind==KIND_FOOTNOTE or re.match(r"^(?:表注|注)[：:\s]",other.text))):
                    skipped_note=True
                    pos-=1
                    continue
                if step<0 and kind=="表" and other.kind==KIND_TABLE_ROW:
                    if other.table_key is not None:
                        tables.add(other.table_key)
                    elif "-cell-" in other.unit_id:
                        tables.add(other.unit_id.rsplit("-",2)[0])
                    if len(tables)>1:
                        break
                    pos -= 1
                    continue
                if other.kind == labels[kind]:
                    return other.unit_id
                break
            return None

        for index, unit in enumerate(doc.units):
            if unit.kind != KIND_PARAGRAPH or unit.unread or not re.search(r"[图表]|以下|下面", unit.text):
                continue
            text = re.sub(r"\s+", "", unit.text)
            if _NEXT_DISPLAY.search(text):
                if target := adjacent(index,unit,1,"表"):
                    cited.add(target)
            # An adjacent table may be introduced through an operation on
            # one of its named metrics. The cited term must exist in the row.
            for metric in _TABLE_TRANSFORM.findall(text):
                choices = {adjacent(index,unit,step,"表") for step in (-1,1)} - {None}
                if len(choices)==1:
                    anchor = next(iter(choices))
                    if any(v.table_caption_id==anchor and not v.unread and metric in v.text
                           for v in doc.units if v.kind==KIND_TABLE_ROW):
                        cited.add(anchor)
            for direction, kind in set(_RELATIVE_REF.findall(text)):
                if target := adjacent(index,unit,1 if direction=="下" else -1,kind):
                    cited.add(target)
            for kind in set(_NEARBY_REF.findall(text)):
                choices = {adjacent(index,unit,step,kind) for step in (-1,1)} - {None}
                if len(choices)==1:
                    cited.update(choices)
        return cited

    def _check_uncited_captions(
        self,
        captions: list[_Caption],
        refs: list[tuple[str, str, int | str, TextUnit]],
        relative_caption_ids: set[str],
        result: CheckResult,
    ) -> None:
        cited: set[tuple[str, str, int]] = {(s, k, n) for s, k, n, _ in refs}
        cited_any: set[tuple[str, int]] = {(k, n) for _, k, n, _ in refs}
        for cap in captions:
            if (cap.continuation or cap.unit.unit_id in relative_caption_ids or
                    cap.unit.kind==KIND_HEADING or re.match(r"^\s*(?:附录|附)\s*[图表]",cap.unit.text)):
                continue
            if (cap.scope, cap.kind, cap.number) in cited:
                continue
            if (cap.kind, cap.number) in cited_any:
                continue  # 其他范围有引用，视为已引
            result.findings.append(
                make_finding(
                    direction=DIRECTION_AI03,
                    local_id=self._next_local_id("N"),
                    rule_id="AI03-CAPTION-UNCITED",
                    severity=SEVERITY_WARNING,
                    category="疑似遗漏",
                    min_tier="standard",
                    source=cap.unit.to_source(),
                    checked_scope=[
                        f"已查正文与附录文本中「{self._kind_label(cap.kind)} {cap.number}」的引用"
                    ],
                    reason=(
                        f"第 {cap.unit.page} 页{self._kind_label(cap.kind)} {cap.number}"
                        "题注存在，但正文与附录未见对应引用。疑似遗漏引用，"
                        "需核实是否应在文内引出。"
                    ),
                )
            )

    @staticmethod
    def _kind_label(kind: str) -> str:
        return "图" if kind == "figure" else "表"

    # -- 列举项编号 -----------------------------------------------------------

    def _collect_enum_sequences(self, doc: DocumentText) -> list[_EnumSequence]:
        sequences: list[_EnumSequence] = []
        current: _EnumSequence | None = None
        prev_unit: TextUnit | None = None

        def close() -> None:
            nonlocal current
            if current is not None and len(current.events) >= 2:
                sequences.append(current)
            current = None

        for unit in doc.units:
            if unit.kind in (KIND_HEADER, KIND_FOOTER):
                # 页眉页脚不打断列举序列，也不参与跨单元接续。
                continue
            if unit.kind != KIND_PARAGRAPH:
                # 非段落单元（标题、题注、表行等）中断序列。
                close()
                prev_unit = unit
                continue
            lines = unit.sub_lines or (unit.text,)
            for i, line in enumerate(lines):
                ev = self._match_enum_marker(line)
                if ev is None:
                    if line.strip():
                        close()
                    continue
                ev.unit = unit
                ev.line_no = i
                last = current.events[-1] if current is not None and current.events else None
                cont = (
                    current is not None
                    and last is not None
                    and current.family == ev.family
                    and (
                        (last.unit is unit and last.line_no == i - 1)
                        or (
                            last.unit is prev_unit
                            and prev_unit is not None
                            and prev_unit.section == unit.section
                            and unit.section is not None
                            and i == 0
                        )
                    )
                )
                if cont:
                    current.events.append(ev)  # type: ignore[union-attr]
                else:
                    close()
                    current = _EnumSequence(family=ev.family, events=[ev])
            prev_unit = unit
        close()
        return sequences

    def _match_enum_marker(self, line: str) -> _EnumEvent | None:
        for fam_idx, pat in enumerate(ENUM_MARKERS):
            m = pat.match(line)
            if not m:
                continue
            token = m.group(1)
            number = CIRCLED_NUMS.get(token) if not token.isdigit() else int(token)
            if number is None:
                continue
            return _EnumEvent(unit=None, family=fam_idx, number=number, line_no=0, raw=line.strip())
        return None

    def _check_enum_sequences(self, doc: DocumentText, result: CheckResult) -> None:
        for seq in self._collect_enum_sequences(doc):
            numbers = [e.number for e in seq.events]
            # 重号：同一编号出现两次。
            seen: dict[int, _EnumEvent] = {}
            for ev in seq.events:
                if ev.number in seen:
                    first = seen[ev.number]
                    result.findings.append(
                        make_finding(
                            direction=DIRECTION_AI03,
                            local_id=self._next_local_id("N"),
                            rule_id="AI03-ENUM-DUP",
                            severity=SEVERITY_ERROR,
                            category="编号重复",
                            min_tier="relaxed",
                            source=ev.unit.to_source(excerpt=excerpt_of(ev.raw)),
                            related=[first.unit.to_source(excerpt=excerpt_of(first.raw))],
                            reason=(
                                f"列举编号 {ev.number} 重复出现（第 {ev.unit.page} 页与"
                                f"第 {first.unit.page} 页），两项共用同一编号。文内直接可证。"
                            ),
                        )
                    )
                else:
                    seen[ev.number] = ev
            # 跳号：相邻两项编号不连续。
            for a, b in zip(seq.events, seq.events[1:]):
                if b.number > a.number + 1:
                    missing = list(range(a.number + 1, b.number))
                    result.findings.append(
                        make_finding(
                            direction=DIRECTION_AI03,
                            local_id=self._next_local_id("N"),
                            rule_id="AI03-ENUM-GAP",
                            severity=SEVERITY_WARNING,
                            category="编号缺项",
                            min_tier="standard",
                            source=a.unit.to_source(excerpt=excerpt_of(a.raw)),
                            related=[b.unit.to_source(excerpt=excerpt_of(b.raw))],
                            reason=(
                                f"列举编号由 {a.number} 跳至 {b.number}，缺 "
                                + "、".join(str(x) for x in missing)
                                + "。缺项可能并入其他段落，需核实列举是否完整。"
                            ),
                        )
                    )

    # -- 标题编号 -------------------------------------------------------------

    def _check_heading_numbers(self, doc: DocumentText, result: CheckResult) -> None:
        # Each sibling sequence has its own counter. A child never consumes
        # a number at its parent's level. A section without a number is a
        # conservative break: the unnumbered title may itself fill the gap.
        last = {}
        seen = {}
        for heading in doc.units:
            if heading.kind != KIND_HEADING:
                continue
            label = str(heading.section_no or "").replace("．",".")
            if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){0,5}",label):
                last.clear()
                seen.clear()
                continue
            raw = label.split(".")
            parts = tuple(map(int,raw))
            parent,number=parts[:-1],parts[-1]
            prior = last.get(parent)
            if parts in seen:
                previous = seen[parts]
                result.findings.append(make_finding(
                    direction=DIRECTION_AI03,local_id=self._next_local_id("N"),
                    rule_id="AI03-HEADING-DUP",severity=SEVERITY_ERROR,
                    category="编号重复",min_tier="relaxed",
                    source=heading.to_source(),related=[previous.to_source()],
                    reason=(f"同级章节编号 {label} 重复出现（第 {previous.page} 页与第 {heading.page} 页）。"
                            "两处标题使用了相同的完整编号。"),
                ))
            elif prior and number>prior[0]+1:
                prev_num,previous=prior
                prefix=".".join(raw[:-1])+("." if parent else "")
                width=len(raw[-1]) if raw[-1].startswith("0") else 1
                def render(n):
                    return prefix+str(n).zfill(width)
                missing=range(prev_num+1,number)
                missing_text=("、".join(render(i) for i in missing) if len(missing)<=10
                              else render(missing.start)+" 至 "+render(number-1))
                result.findings.append(make_finding(
                    direction=DIRECTION_AI03,local_id=self._next_local_id("N"),
                    rule_id="AI03-HEADING-GAP",severity=SEVERITY_WARNING,
                    category="编号缺项",min_tier="standard",
                    source=previous.to_source(),related=[heading.to_source()],
                    reason=(f"同级章节编号由 {previous.section_no} 跳至 {label}，缺 {missing_text}。"
                            "请核对本节标题序号。"),
                ))
            seen[parts]=heading
            last[parent]=(number,heading)

    # -- 承诺缺项 -------------------------------------------------------------

    def _check_promises(self, doc: DocumentText, result: CheckResult) -> None:
        for unit in doc.units:
            if unit.kind != KIND_PARAGRAPH:
                continue
            m = PROMISE_RE.search(unit.text)
            if not m:
                continue
            promised = cn_to_int(m.group(1))
            if promised is None or promised < 1:
                continue
            # 核对范围：承诺句本身 + 其后单元至下一标题（含脚注、跨页单元）。
            # 承诺句自身的列举（如「分两方面说明：第一是…」）一并计入。
            checked: list[TextUnit] = [unit]
            for nxt in doc.units_after(unit):
                if nxt.kind == KIND_HEADING:
                    break
                if nxt.kind in (KIND_HEADER, KIND_FOOTER):
                    continue
                checked.append(nxt)
            text = "\n".join(u.text for u in checked)
            counts = {
                "一是式": len(YISHI_RE.findall(text)),
                "第一式": len(DIYI_RE.findall(text)),
                "括号数字式": len(set(PAREN_NUM_RE.findall(text))),
                "点号数字式": len(set(DOT_NUM_RE.findall(text))),
            }
            found = max(counts.values()) if counts else 0
            unread = [u for u in checked if u.unread]
            if found >= promised:
                continue
            if found == 0:
                # 未见可识别列举标记：不报（正文可能以连续行文展开）。
                result.notes.append(
                    f"承诺「{m.group(0)}」未见可识别列举标记，暂不报缺项"
                    f"（{unit.unit_id}）；如相关区域不可读，交 AI08 补查。"
                )
                continue
            related = []
            for nxt in checked:
                if (
                    YISHI_RE.search(nxt.text)
                    or DIYI_RE.search(nxt.text)
                    or PAREN_NUM_RE.search(nxt.text)
                    or DOT_NUM_RE.search(nxt.text)
                ):
                    related.append(nxt.to_source())
            checked_scope = [
                f"{u.unit_id}（P{u.page}，{u.kind}）" for u in checked
            ] or [f"{unit.unit_id}（P{unit.page}）之后无后续单元"]
            if unread:
                checked_scope.append(
                    "存在未读单元：" + "、".join(u.unit_id for u in unread) + "，交 AI08 补查"
                )
            family = max(counts, key=lambda k: counts[k]) if found else "无"
            reason = (
                f"第 {unit.page} 页「{excerpt_of(unit.text, around=m.group(0), max_len=60)}」"
                f"承诺分 {promised} {m.group(2)}；跨页及脚注核对后仅见 {found} 项"
                f"（按{family}识别）。第三项可能并入其他段落，需核实列举是否完整。"
            )
            result.findings.append(
                make_finding(
                    direction=DIRECTION_AI03,
                    local_id=self._next_local_id("N"),
                    rule_id="AI03-PROMISE-MISSING",
                    severity=SEVERITY_WARNING,
                    category="疑似遗漏",
                    min_tier="standard",
                    source=make_source(
                        page=unit.page,
                        line=unit.line_start,
                        excerpt=excerpt_of(unit.text, around=m.group(0)),
                        unit_id=unit.unit_id,
                        section=unit.section,
                        locator=unit.kind,
                    ),
                    related=related,
                    checked_scope=checked_scope,
                    reason=reason,
                )
            )

    # -- 疑似重复段落 ----------------------------------------------------------

    def _check_duplicate_paragraphs(self, doc: DocumentText, result: CheckResult) -> None:
        pdf_labels = _pdf_label_ids(doc)
        quantity = re.compile(
            r"^\s*[<>≤≥±+-]?\s*\d[\d,]*(?:\.\d+)?\s*(?:[pnumμµk]?g|[μµum]?L|h|min|"
            r"mM|[pnmμµuk]?mol|mmHg|%|％|毫克|微克|毫升|小时|分钟|台|人|例|条|份|次)"
            r"(?:\s*[/／·]\s*(?:[mμµu]?L|kg|h|min|s|天|日)){0,3}\s*$",re.I)
        paras = [
            u
            for u in doc.units
            if u.kind == KIND_PARAGRAPH and not u.unread and u.text.strip()
            and u.unit_id not in pdf_labels and not quantity.fullmatch(u.text)
        ]
        norm = {u.unit_id: normalize_for_dup(u.text) for u in paras}
        # Only waive a specifically declared original/transcription pair.
        # The same words in two independently collected records still count.
        copies = set()
        for context,original,copy in zip(doc.units,doc.units[1:],doc.units[2:]):
            if any(u.unread or u.kind!=KIND_PARAGRAPH for u in (context,original,copy)):
                continue
            lead = context.text[-320:]
            if (re.search(r"逐字(?:转写|誊录|转录|抄录)|原(?:件|文|稿).{0,12}(?:转写|转录|誊录|抄录)",lead)
                    and re.search(r"下列两段|以下两段|第一段|并列展示|对照展示|同一(?:事件|记录|份)",lead)
                    and not re.search(r"不同(?:来源|对象|受试者|患者|参与者)|独立(?:输入|填写|录入|记录)|"
                                      r"(?:没有|并非|未|不是).{0,4}(?:逐字|转写|转录)",lead)
                    and re.search(r"原文|原件|纸本|原始|原稿",original.text[:48])
                    and re.search(r"转写|转录|誊录|副本|抄录|复印件",copy.text[:48])):
                copies.add((original.unit_id,copy.unit_id))
        # Find candidate pairs by rare-prefix overlap rather than materializing
        # every pair. For Jaccard >= t, the overlap covers at least t of each
        # set, so the two prefixes in a shared frequency ordering must intersect.
        from math import ceil
        eligible = [u for u in paras if norm[u.unit_id] and not u.is_abstract and not u.continues_prev]
        grams = [char_bigrams(norm[u.unit_id]) for u in eligible]
        frequencies = Counter(key for group in grams for key in group)
        numbers = [frozenset(number_tokens(u.text)) for u in eligible]
        index = defaultdict(list)
        representatives = {}
        recap = re.compile(r"(?:^|[\s、.])(?:结论|总结|小结|小結|conclusions?|summary)\s*$",re.I)
        for j, b in enumerate(eligible):
            nb = norm[b.unit_id]
            probe = grams[j]
            limit = 1 + len(probe) - ceil(len(probe)*DUP_SIMILARITY_THRESHOLD)
            tokens = sorted(probe,key=lambda k:(frequencies[k],k))[:limit]
            # For long reports bucket different numerical information before
            # comparison, avoiding a quadratic set of boilerplate audit notes.
            bucket = numbers[j] if len(eligible)>512 else None
            repeat_class = b.section if recap.search(b.section or "") and len(nb)<=140 else ""
            exact = (nb,numbers[j],repeat_class)
            if exact in representatives:
                candidates = [representatives[exact]]
            else:
                candidates = sorted({i for t in tokens for i in index[bucket,t]})
                for token in tokens:
                    index[bucket,token].append(j)
                representatives[exact] = j
            for i in candidates:
                a = eligible[i]
                if (a.unit_id,b.unit_id) in copies:
                    continue
                na = norm[a.unit_id]
                if a.unit_id == b.unit_id or max(len(na),len(nb))>min(len(na),len(nb))*DUP_LENGTH_RATIO:
                    continue
                if (a.section!=b.section and max(len(na),len(nb))<=140
                        and (recap.search(a.section or "") or recap.search(b.section or ""))):
                    continue
                shared = len(grams[i] & probe)
                sim = shared / (len(grams[i]) + len(probe) - shared)
                if sim < DUP_SIMILARITY_THRESHOLD:
                    continue
                if numbers[j] != numbers[i]:
                    extra = numbers[j] ^ numbers[i]
                    if len(result.notes)<200:
                        result.notes.append(f"合理复述排除：{b.unit_id} 与 {a.unit_id} 的数字信息不同，"
                                            f"涉及{'、'.join(sorted(extra)[:6])}。")
                    continue
                result.findings.append(
                    make_finding(
                        direction=DIRECTION_AI03,
                        local_id=self._next_local_id("N"),
                        rule_id="AI03-DUP-PARA",
                        severity=SEVERITY_WARNING,
                        category="疑似重复",
                        min_tier="standard",
                        source=a.to_source(),
                        related=[b.to_source(note="疑似重复后段")],
                        reason=(
                            f"第 {a.page} 页与第 {b.page} 页两段描述相同"
                            f"（相似度 {sim:.2f}），后段未见新增条件。"
                            "同一内容疑似重复出现，保留两端供核对。"
                        ),
                        model_consult=self.model.consult(
                            CONSULT_KIND_DUP_CONFIRM,
                            {"kind": "dup", "pages": [a.page, b.page]},
                        )["status"],
                    )
                )
                # One later passage needs only one earlier matching anchor.
                break

    # -- 工具 -----------------------------------------------------------------


def kind_zh(kind: str) -> str:
    return "图" if kind == "figure" else "表"
