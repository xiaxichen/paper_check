"""文本单元模型与纯文本装载（AI02/AI03 的共同输入）。

BE05 就绪前，用本模块从固定样例文本或 PDF 提取文本构造检查输入：
按页切分、识别页眉页脚、合并软换行、区分标题/段落/图表题注/表行/脚注，
并维护章节归属与跨页接续标记。BE05 真实索引就绪后由 AI14 核对锚点，
本模块的 unit_id / page / line 口径与契约 source 字段一致（从 1 起算）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..caption_role import DISPLAY_CODE, prose_reference

# 单元类别（与 AI01 清单 G-TEXT / G-STRUCT 的检查范围对应）。
KIND_HEADING = "heading"
KIND_PARAGRAPH = "paragraph"
KIND_FIGURE_CAPTION = "figure_caption"
KIND_TABLE_CAPTION = "table_caption"
KIND_TABLE_ROW = "table_row"
KIND_FOOTNOTE = "footnote"
KIND_HEADER = "header"
KIND_FOOTER = "footer"

TEXTUAL_KINDS = frozenset(
    {KIND_HEADING, KIND_PARAGRAPH, KIND_FIGURE_CAPTION, KIND_TABLE_CAPTION, KIND_FOOTNOTE}
)

# 句末（终止）标点；段尾出现这些不计残句。
TERMINAL_PUNCT = "。！？!?；;"
PAUSE_PUNCT = "，、,"
COLON_PUNCT = "：:"

# 页脚常见形态：页码 x / y、"第 x 页"、含"模拟项目"类模板行。
DEFAULT_FOOTER_RE = re.compile(
    r"(模拟项目|^\s*\d+\s*/\s*\d+\s*$|第\s*\d+\s*页|Page\s*\d+)", re.IGNORECASE
)

# Word and PDF text extractors can collapse a title's spaces into one.
# Keep numbered sentences and measurement rows in the body.
NUMBERED_HEADING_RE = re.compile(
    r"^\s*(\d{1,2}(?:[.．]\d{1,3}){0,5})(?:\s{2,}\S|[、.．]?\s+"
    r"(?=[^\d，。；：？！,;!?]{1,32}$)(?:[\u3400-\u9fffA-Za-z ]{0,15})"
    r"(?:摘要|背景|前言|引言|研究目的|方法|结果|结论|讨论|小结|总结|附录|参考文献|"
    r"分析|验证|对象|概述|资料|设计|局限性|abstract|methods?|results?|discussion|conclusions?)\s*$)",
    re.I,
)
# Once a Word heading style or text classifier has established that this is
# a heading, keep its entire hierarchy, including numbers such as 2.10.3.
_OUTLINE_LABEL = re.compile(
    r"^\s*(?:#{1,6}\s*)?(\d{1,2}(?:[.．]\d{1,3}){0,5})(?:[、.．])?\s+(?=\S)"
)
_MEASUREMENT_PREFIX = re.compile(
    r"^(?:(?:[pnumµμk]?g|[µμum]?L|h|hrs?|min|s|[nmµμu]?mol|mmHg|IU|kg|cm|ms|kWh|"
    r"mM|nM|mL|%|％)(?![a-z])|(?:毫克|微克|毫升|升|小时|分钟|天|克|千克|倍|台|条|人|例|次|份)(?:$|[\s/／]))",
    re.I,
)


def _outline_number(text: str) -> str | None:
    match = _OUTLINE_LABEL.match(text)
    if not match or _MEASUREMENT_PREFIX.match(text[match.end():]):
        return None
    return match[1].replace("．",".")


def _nested_title(text: str) -> bool:
    label = _outline_number(text)
    if not label or "." not in label:
        return False
    words = text[_OUTLINE_LABEL.match(text).end():].strip()
    return bool(1 < len(words) <= 42 and re.search(r"[\u3400-\u9fff]|[A-Za-z]{4,}",words)
                and not re.search(r"[，。；：？！,;!?=%％]|[.、]$|(?:可以|显示为|高于|低于|大于|小于)\s*\d",words))

# 题注允许行首列表符号（Markdown `-`/`*`/`+` 或有序 `1.`/`1)`），
# 修复 AI14 §5.3-2：Markdown 列表形态题注（如「- 图 1　受试者去向…」）
# 此前因行首为列表符而未识别。剥离列表符后再匹配图/表题注。
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+]\s+|\d{1,2}[.)、]\s*)")
FIGURE_CAPTION_RE = re.compile(r"^\s*(?:附录|附)?图\s*"+DISPLAY_CODE)
TABLE_CAPTION_RE = re.compile(r"^\s*(?:(?:附录|附)?表\s*"+DISPLAY_CODE+
                              r"|(?:附录|附)\s*表\s*[甲乙丙丁戊己庚辛壬癸](?=\s|$|[:：、]))")
CONTINUATION_TABLE_RE = re.compile(r"[（(]\s*续\s*[)）]|^续表|（续表）")
FOOTNOTE_RE = re.compile(r"^\s*(注\s*[:：]|[\u2460-\u2469]\s*)")


def _is_list_caption(line: str) -> bool:
    """行首列表符号后是否为图/表题注（Markdown 列表形态题注判定）。"""
    probe = _LIST_PREFIX_RE.sub("", line)
    return bool(FIGURE_CAPTION_RE.match(probe) or TABLE_CAPTION_RE.match(probe)) and not prose_reference(probe)

ABSTRACT_SECTION_RE = re.compile(r"^\s*(?:#{1,6}\s*)?(?:\d{1,2}[.、]?\s*)?(摘要|abstract)", re.IGNORECASE)
APPENDIX_SECTION_RE = re.compile(r"(附录|附表|附图|appendix)", re.IGNORECASE)


@dataclass
class TextUnit:
    """一个检查单元：页内的一段连续文本（段落、标题、题注、表行等）。

    非 frozen：装载后由 _assign_sections 补写章节归属（一次写入）。
    """

    unit_id: str
    page: int  # 从 1 起算
    line_start: int  # 页内行号，从 1 起算（单元首行）
    line_end: int
    kind: str
    text: str
    sub_lines: tuple[str, ...] = ()  # 合并前的原始行（列举编号检测用）
    section: str | None = None  # 所属最近标题文本
    section_no: str | None = None  # 标题编号（如 "01"）
    continues_prev: bool = False  # 承接上一单元（跨页断句由解析方标注或推断）
    unread: bool = False  # 该单元不可读（解析缺口，AI08 补查）
    unread_note: str = ""
    # Local lookup only. A flattened table row is one model unit but its
    # individual cells retain their original, distinct evidence anchors.
    cells: tuple[tuple[str, str], ...] = ()
    # Local coordinates for joining cited labels, measurements and column
    # headings. A DOCX table number is global; a PDF table belongs to a page.
    table_key: tuple[int, int] | None = None
    cell_positions: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Local, end-exclusive offsets, prepared before any model call.
    fragment_ranges: dict[str, tuple[int, int]] = field(default_factory=dict)
    cell_ranges: dict[str, tuple[int, int]] = field(default_factory=dict)
    # Only set for one complete, non-labelled physical row. It is a local
    # address index, not a reason to report a discrepancy.
    row_cells: dict[int, tuple[str,str]] = field(default_factory=dict,repr=False)
    source_page: int = 0
    source_section: int = 0
    table_caption_id: str = ""
    material_header_id: str = ""
    # Character offsets are local metadata. The original text and evidence IDs stay unchanged.
    language_role: str = ""
    code_ranges: tuple[tuple[int,int], ...] = ()
    term_ranges: tuple[tuple[int,int], ...] = ()

    def to_source(self, excerpt: str | None = None, note: str = "") -> dict[str, Any]:
        from .findings import make_source

        return make_source(
            page=self.page,
            line=self.line_start,
            excerpt=excerpt if excerpt is not None else self.text,
            unit_id=self.unit_id,
            section=self.section,
            locator=self.kind,
            note=note,
        )

    @property
    def is_abstract(self) -> bool:
        return bool(self.section and ABSTRACT_SECTION_RE.match(self.section))

    @property
    def is_appendix(self) -> bool:
        if self.section and APPENDIX_SECTION_RE.search(self.section):
            return True
        return bool(self.section_no and self.section_no.upper().startswith("A"))


@dataclass
class DocumentText:
    """整稿文本：有序单元列表 + 页数。"""

    units: list[TextUnit] = field(default_factory=list)
    page_count: int = 0
    source_name: str = ""
    language_ready: bool = False
    term_index: Any = field(default=None,repr=False,compare=False)

    def units_of_kind(self, *kinds: str) -> list[TextUnit]:
        ks = set(kinds)
        return [u for u in self.units if u.kind in ks]

    def next_unit(self, unit: TextUnit) -> TextUnit | None:
        for i, u in enumerate(self.units):
            if u.unit_id == unit.unit_id:
                return self.units[i + 1] if i + 1 < len(self.units) else None
        return None

    def units_after(self, unit: TextUnit, limit: int | None = None) -> list[TextUnit]:
        """unit 之后（不含）的单元；limit 为上限，None 为到文末。"""
        for i, u in enumerate(self.units):
            if u.unit_id == unit.unit_id:
                rest = self.units[i + 1 :]
                return rest[:limit] if limit is not None else rest
        return []


def _looks_like_table_row(lines: list[str]) -> bool:
    """单行块、按空白切分 >=2 个单元格，且无句末标点的表格行。

    含句末标点（。！？等）的行是行文而非表行；无数字时仅当单元格
    >=3 且均较短（典型表头）才判表行，避免带数字的正文行误判。
    """
    if len(lines) != 1:
        return False
    cells = lines[0].split()
    if len(cells) < 2:
        return False
    has_terminal = any(c[-1] in TERMINAL_PUNCT for c in cells if c)
    if has_terminal:
        return False
    has_digit_cell = any(re.search(r"\d", c) for c in cells)
    if has_digit_cell:
        return True
    return len(cells) >= 3 and all(len(c) <= 12 for c in cells)


def _classify_block(
    lines: list[str],
    *,
    is_header: bool,
    is_footer: bool,
) -> str:
    if is_header:
        return KIND_HEADER
    if is_footer:
        return KIND_FOOTER
    text = " ".join(l.strip() for l in lines).strip()
    first = lines[0]
    # 题注识别：剥离行首列表符号（Markdown `-`/`*`/有序）后再匹配，
    # 修复 AI14 §5.3-2 列表形态题注未识别。
    caption_probe = _LIST_PREFIX_RE.sub("", first)
    if prose_reference(caption_probe):
        return KIND_PARAGRAPH
    if FIGURE_CAPTION_RE.match(caption_probe):
        return KIND_FIGURE_CAPTION
    if TABLE_CAPTION_RE.match(caption_probe):
        return KIND_TABLE_CAPTION
    if (NUMBERED_HEADING_RE.match(first) and _outline_number(first)) or _nested_title(first):
        return KIND_HEADING
    if FOOTNOTE_RE.match(first):
        return KIND_FOOTNOTE
    if _looks_like_table_row(lines):
        return KIND_TABLE_ROW
    if len(lines) == 1:
        stripped = first.strip()
        # 标题短语：无标点（含逗号/冒号结尾的行是行文）、短、单元格少。
        no_terminal = not any(ch in TERMINAL_PUNCT for ch in stripped)
        no_pause_tail = stripped[-1] not in PAUSE_PUNCT and stripped[-1] not in COLON_PUNCT
        short = len(stripped) <= 14
        cells = len(stripped.split())
        if no_terminal and no_pause_tail and short and cells <= 2:
            return KIND_HEADING
    return KIND_PARAGRAPH


def load_plain_text(
    text: str,
    *,
    source_name: str = "",
    footer_re: re.Pattern[str] | None = None,
) -> DocumentText:
    """从纯文本构造 DocumentText。

    分页：优先按换页符 \\f；无 \\f 时按 footer_re 命中的页脚行切页。
    页眉：每页首个非空行若与其他页首行（归一化后）重复，标为 header；
    页脚：每页末个非空行若命中 footer_re 或跨页重复，标为 footer。
    块分类见 _classify_block。跨页接续：上一单元以逗号类结尾且当前
    为段落时，当前单元标 continues_prev（供 AI02 排除跨页断句误报）。
    """
    footer_re = footer_re or DEFAULT_FOOTER_RE
    raw_pages = _split_pages(text, footer_re)
    doc = DocumentText(source_name=source_name)

    # 先归一化各页首行，用于跨页页眉识别。
    first_lines = []
    for lines in raw_pages:
        nonblank = [l for l in lines if l.strip()]
        first_lines.append(_norm_key(nonblank[0]) if nonblank else "")
    header_page_count: dict[str, int] = {}
    for k in first_lines:
        if k:
            header_page_count[k] = header_page_count.get(k, 0) + 1

    unit_seq = 0
    prev_unit: TextUnit | None = None
    for page_idx, page_lines in enumerate(raw_pages, start=1):
        nonblank_idx = [i for i, l in enumerate(page_lines) if l.strip()]
        if not nonblank_idx:
            continue
        # 0 基索引（用于 page_lines 取值）；比较页内行号时用 +1（行号从 1 起算）。
        header_i0 = nonblank_idx[0]
        footer_i0 = nonblank_idx[-1]
        key = first_lines[page_idx - 1]
        is_header_page = bool(key) and header_page_count.get(key, 0) >= 2

        # 页内切块（保留页内行号，从 1 起算；空行分隔）。
        # Markdown 列表形态题注（- 图 N / - 表 N）各自独立成块，
        # 避免连续列表项被合并为单一 paragraph（AI14 §5.3-2）。
        blocks: list[list[tuple[int, str]]] = []
        cur: list[tuple[int, str]] = []
        for i in range(len(page_lines)):
            line = page_lines[i]
            if line.strip():
                if _LIST_PREFIX_RE.match(line) and _is_list_caption(line):
                    # 列表题注行：先收拢前块，再单独成块。
                    if cur:
                        blocks.append(cur)
                        cur = []
                    cur.append((i + 1, line))
                    blocks.append(cur)
                    cur = []
                else:
                    cur.append((i + 1, line))
            else:
                if cur:
                    blocks.append(cur)
                    cur = []
        if cur:
            blocks.append(cur)

        for block in blocks:
            first_line_no, first_line = block[0]
            block_is_header = (
                is_header_page and first_line_no == header_i0 + 1 and len(block) == 1
            )
            # 页脚块判定：块内含该页末行（1 基行号），且末行命中页脚特征。
            block_is_footer = any(
                ln == footer_i0 + 1 for ln, _ in block
            ) and bool(footer_re.search(page_lines[footer_i0]))
            kind = _classify_block(
                [l for _, l in block],
                is_header=block_is_header,
                is_footer=block_is_footer,
            )
            if kind in (KIND_HEADER, KIND_FOOTER):
                unit_seq += 1
                unit = TextUnit(
                    unit_id=f"U{page_idx:03d}-{unit_seq:04d}",
                    page=page_idx,
                    line_start=first_line_no,
                    line_end=block[-1][0],
                    kind=kind,
                    text=" ".join(l.strip() for _, l in block).strip(),
                    sub_lines=tuple(l.strip() for _, l in block),
                )
                doc.units.append(unit)
                # prev_unit 仅跟踪内容单元：页眉页脚不打断跨页接续判定。
                continue

            text = " ".join(l.strip() for _, l in block).strip()
            continues_prev = False
            if (
                prev_unit is not None
                and kind == KIND_PARAGRAPH
                and prev_unit.kind == KIND_PARAGRAPH
                and prev_unit.text
                and prev_unit.text[-1] in PAUSE_PUNCT
                and prev_unit.page != page_idx
            ):
                continues_prev = True
            unit_seq += 1
            unit = TextUnit(
                unit_id=f"U{page_idx:03d}-{unit_seq:04d}",
                page=page_idx,
                line_start=first_line_no,
                line_end=block[-1][0],
                kind=kind,
                text=text,
                sub_lines=tuple(l.strip() for _, l in block),
                continues_prev=continues_prev,
            )
            doc.units.append(unit)
            prev_unit = unit

    # 章节归属：标题单元开启新章节，后续单元继承。
    doc.page_count = len(raw_pages)
    _assign_sections(doc)
    return doc


def _split_pages(text: str, footer_re: re.Pattern[str]) -> list[list[str]]:
    if "\f" in text:
        pages = [p.splitlines() for p in text.split("\f")]
        # 丢弃全空尾页。
        return [p for p in pages if any(l.strip() for l in p)]
    # 无换页符：按页脚行切页（页脚行归入其所在页）。
    pages: list[list[str]] = []
    cur: list[str] = []
    for line in text.splitlines():
        cur.append(line)
        if footer_re.search(line):
            pages.append(cur)
            cur = []
    if any(l.strip() for l in cur):
        pages.append(cur)
    return pages or [[]]


def _norm_key(line: str) -> str:
    return re.sub(r"\s+", "", line)


def _assign_sections(doc: DocumentText) -> None:
    current_title: str | None = None
    current_no: str | None = None
    for u in doc.units:
        if u.kind == KIND_HEADER or u.kind == KIND_FOOTER:
            u.section = None
            continue
        if u.kind == KIND_HEADING:
            current_no = _outline_number(u.text)
            current_title = u.text.strip()
            u.section = current_title
            u.section_no = current_no
            continue
        u.section = current_title
        u.section_no = current_no


def build_units(
    units: Iterable[dict[str, Any]],
) -> DocumentText:
    """从显式 dict 列表构造 DocumentText（测试与上游解析器直供用）。

    每个 dict 至少含 page、kind、text；可选 line、section、
    continues_prev、unread、sub_lines、unit_id。
    """
    doc = DocumentText()
    for i, spec in enumerate(units, start=1):
        page = int(spec.get("page", 1))
        unit_id = spec.get("unit_id") or f"U{page:03d}-{i:04d}"
        doc.units.append(
            TextUnit(
                unit_id=unit_id,
                page=page,
                line_start=int(spec.get("line", 1)),
                line_end=int(spec.get("line_end", spec.get("line", 1))),
                kind=spec.get("kind", KIND_PARAGRAPH),
                text=spec.get("text", ""),
                sub_lines=tuple(spec.get("sub_lines", ())),
                section=spec.get("section"),
                section_no=spec.get("section_no"),
                continues_prev=bool(spec.get("continues_prev", False)),
                unread=bool(spec.get("unread", False)),
                unread_note=spec.get("unread_note", ""),
            )
        )
    doc.page_count = max((u.page for u in doc.units), default=0)
    return doc
