"""AI02/AI03 共享规则表与文本工具。

规则表为「规则 + 模板」实现：高置信错词表、连用标点模式、列举标记、
数字词换算、归一化与相似度。模型接入后（BE01 核实、AI14 核验），
低置信候选可经 ModelConsult 交模型复核；本表只收高置信、文内可证的
形态，避免误报。词表可由调用方扩展（extra_suspicious）。
"""

from __future__ import annotations

import re
from typing import Iterable

# ---------------------------------------------------------------------------
# AI02 错字 / 词语误用：高置信同音、形近错词表（词, 应为, 说明）。
# 只收在正式报告中几乎不可能合法出现的形态。
# ---------------------------------------------------------------------------
DEFAULT_SUSPICIOUS_WORDS: tuple[tuple[str, str, str], ...] = (
    ("频律", "频率", "「频律」非规范词，应为「频率」"),
    ("既使", "即使", "「既使」为「即使」的常见误写"),
    ("按装", "安装", "「按装」为「安装」的常见误写"),
    ("浓渡", "浓度", "「浓渡」非规范词，应为「浓度」"),
    ("血夜", "血液", "「血夜」非规范词，应为「血液」"),
    ("化验检査", "化验检查", "「査」为「查」的异体误写"),
    ("药带动力学", "药代动力学", "核对药代动力学专业术语"),
    ("药代动立学", "药代动力学", "核对药代动力学专业术语"),
    ("药物代谢动立学", "药物代谢动力学", "核对药物代谢动力学的写法"),
    ("药效动立学", "药效动力学", "核对药效动力学的写法"),
    ("血桨浓度", "血浆浓度", "核对样本基质的表述"),
    ("血药农度", "血药浓度", "核对血药浓度的写法"),
    ("血浆蛋白结和率", "血浆蛋白结合率", "核对血浆蛋白结合率的写法"),
    ("消除半衰其", "消除半衰期", "核对半衰期术语"),
    ("生物等效姓", "生物等效性", "核对生物等效性术语"),
    ("非房室分折", "非房室分析", "核对非房室分析术语"),
    ("定量下线", "定量下限", "核对定量下限术语"),
)

# 虚词叠字：几乎不可能合法重叠（合法叠词如「慢慢」「渐渐」不在表内）。
DUP_FUNCTION_CHAR_RE = re.compile(r"(的|了|是|在|和|与|就|也|而|被|把|之|而)\1")

# 文中已定义专名：「（以下简称“X”）」「简称X」。
DEFINED_TERM_RES = (
    re.compile(r"[（(]\s*以下简称\s*[“\"']([^”\"'）)]{1,20})[”\"']?\s*[)）]"),
    re.compile(r"简称\s*[“\"']?([^”\"'，。；、\s]{1,20})"),
)

# 合法连用形态：省略号、破折号不在标点模式字符类内，天然排除；
# 半角省略号串（≥3 个句点）单独排除，避免 "..." 被当作两个句点连用。
ELLIPSIS_DOT_RE = re.compile(r"\.{3,}")

# 连用标点模式（忽略标点间空白）。字符类含全角与半角两种形态：
# 终止符 。？！/.?! 与停顿符 ，、,；; 以及同类重复。
_PUNCT_CHARS = r"[。？！.?!，、,；;]"
PUNCT_PATTERNS: tuple[re.Pattern[str], ...] = (
    # 同类标点连用：。。 ；； ，， ？？ ！！ （…与——不在类内）
    re.compile(rf"(?<!\.)([{_PUNCT_CHARS[1:-1]}])\s*\1(?!\.)"),
    # 终止符 + 停顿符：。， ；。 ？， ！、 等（含半角）
    re.compile(rf"[。？！.?!]\s*[，、,；;]"),
    # 停顿符 + 终止符：，。 ；， ，！ 等
    re.compile(rf"[，、,；;]\s*[。？！.?!]"),
)


def find_punct_problems(text: str) -> list[tuple[int, int, str]]:
    """返回 (start, end, 匹配文本) 列表。排除合法省略号串内的句点。"""
    hits: list[tuple[int, int, str]] = []
    # 先记录合法省略号区间，避免其中句点误报。
    ellipsis_spans = [m.span() for m in ELLIPSIS_DOT_RE.finditer(text)]

    def in_ellipsis(pos: int) -> bool:
        return any(s <= pos < e for s, e in ellipsis_spans)

    seen_spans: set[tuple[int, int]] = set()
    for pat in PUNCT_PATTERNS:
        for m in pat.finditer(text):
            if in_ellipsis(m.start()) or in_ellipsis(m.end() - 1):
                continue
            # 同类重复模式可能跨省略号边界误配，逐字符复核。
            span = (m.start(), m.end())
            if span in seen_spans:
                continue
            matched = m.group(0)
            if not re.fullmatch(rf"\s*{_PUNCT_CHARS}\s*{_PUNCT_CHARS}\s*", matched):
                continue
            seen_spans.add(span)
            hits.append(span)
    return hits


# ---------------------------------------------------------------------------
# AI03 编号与引用。
# ---------------------------------------------------------------------------
# 图表题注编号：图 1 / 图1 / 表 2 / 表2（续表另判）。
FIGURE_REF_RE = re.compile(r"图\s*(\d+)")
TABLE_REF_RE = re.compile(r"表\s*(\d+)")
# 附录式编号：图A1 / 表B-2 等，独立编号体系，不与正文数字编号互查。
APPENDIX_FIGURE_REF_RE = re.compile(r"[附图]?\s*[A-Z]\s*[-\.]?\s*\d+")

# 列举项标记（行首或段内）。点号类要求点后非数字，避免 "3.5" 误判。
ENUM_MARKERS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^\s*(\d{1,2})\s*[\.、．]\s*(?!\d)\S"),  # 1. / 2、
    re.compile(r"^\s*[（(]\s*(\d{1,2})\s*[)）]\s*\S"),  # （1） / (2)
    re.compile(r"^\s*(\d{1,2})\s*[)）]\s*\S"),  # 1）
    re.compile(r"^\s*([①②③④⑤⑥⑦⑧⑨⑩])\s*\S"),  # ①②③
)
CIRCLED_NUMS = {c: i + 1 for i, c in enumerate("①②③④⑤⑥⑦⑧⑨⑩")}

# 承诺语句：分N方面/项/类/种/步/条；包括N项。单位限定为列举量词，
# 避免「分 12 个月」这类时间表述误判。
PROMISE_RE = re.compile(
    r"(?:分|包括|含)\s*([一二三四五六七八九十两]|\d+)\s*(方面|项目|项|类|种|步|条)"
)
# 承诺后的列举标记：一是/二是…；第一/第二…；(1)(2)…；1. 2.…。
YISHI_RE = re.compile(r"([一二三四五六七八九十])\s*是")
DIYI_RE = re.compile(r"第\s*([一二三四五六七八九十\d]+)\s*[，、,：:]")
PAREN_NUM_RE = re.compile(r"[（(]\s*(\d{1,2})\s*[)）]")
DOT_NUM_RE = re.compile(r"(?:^|[\s。；;：:])\s*(\d{1,2})\s*[\.、．]\s*(?!\d)\S")

CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def cn_to_int(word: str) -> int | None:
    """中文数字（1–10 及简单组合）转整数；无法识别返回 None。"""
    word = word.strip()
    if word.isdigit():
        return int(word)
    if word in CN_NUM:
        return CN_NUM[word]
    if "十" in word:
        parts = word.split("十")
        tens = CN_NUM.get(parts[0], 1) if parts[0] else 1
        ones = CN_NUM.get(parts[1], 0) if len(parts) > 1 and parts[1] else 0
        return tens * 10 + ones
    return None


# 数字 token（重复检测「新信息」判定用）：数字及其紧跟的单位。
NUMBER_TOKEN_RE = re.compile(
    r"\d[\d,\.]*\s*(?:%|％|kWh|kwh|mg|μg|ug|小时|分钟|天|日|月|年|台|人|份|次|个|栋|份)?",
)


def number_tokens(text: str) -> set[str]:
    """提取数字 token 集合（去单位内空白，用于新旧信息对比）。"""
    out: set[str] = set()
    for m in NUMBER_TOKEN_RE.finditer(text):
        tok = re.sub(r"\s+", "", m.group(0))
        if tok:
            out.add(tok)
    return out


# ---------------------------------------------------------------------------
# 归一化与相似度（重复检测用）。
# ---------------------------------------------------------------------------
_PUNCT_RE = re.compile(r"[\s，。、；：？！…—－·「」『』“”\"'()（）\[\]【】,.;:?!<>~`@#$%^&*_+=|\\/{}-]+")


def normalize_for_dup(text: str) -> str:
    """去全部空白与标点，仅保留文字与数字，用于重复比对。"""
    return _PUNCT_RE.sub("", text)


def char_bigrams(text: str) -> set[str]:
    return {text[i : i + 2] for i in range(len(text) - 1)} if len(text) >= 2 else {text}


def similarity(a: str, b: str) -> float:
    """字符二元组 Jaccard 相似度。"""
    if not a or not b:
        return 0.0
    ba, bb = char_bigrams(a), char_bigrams(b)
    inter = len(ba & bb)
    union = len(ba | bb)
    return inter / union if union else 0.0


def excerpt_of(text: str, *, max_len: int = 120, around: str = "") -> str:
    """摘录：超长时截取，保留定位用片段。around 为异常附近子串。"""
    if len(text) <= max_len:
        return text
    if around:
        idx = text.find(around[:20])
        if idx >= 0:
            start = max(0, idx - max_len // 3)
            return "…" + text[start : start + max_len] + "…"
    return text[:max_len] + "…"


def first_defined_terms(text: str) -> set[str]:
    terms: set[str] = set()
    for pat in DEFINED_TERM_RES:
        for m in pat.finditer(text):
            if m.group(1):
                terms.add(m.group(1).strip())
    return terms


def iter_suspicious_words(
    extra: Iterable[tuple[str, str, str]] = (),
) -> list[tuple[str, str, str]]:
    return [w for w in (*DEFAULT_SUSPICIOUS_WORDS, *extra) if w[2]]
