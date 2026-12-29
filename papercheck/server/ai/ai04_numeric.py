"""AI04　统计口径归一与表内数值校验（G-NUM，R09、R10）。

口径归一：对齐对象、时间、单位和口径（如"人/例/受试者"统一、人数与
记录数区分、单位换算）。表内数值校验：按文内明细核对分项、合计、分母、
比例和单位；按显示精度排除舍入差。跨位置核对：摘要 vs 正文 vs 附录表，
同一分析集期望合并为一条 Error。

检查规则（对齐 AI01 清单 G-NUM 及临床药理审查规则 C/P/B 组）：

1. 分项合计校验（AI04-CALC-SUM）：可相加的完整明细列与合计行冲突时列 Error。
   例：32 + 26 + 23 = 81，合计误写 84。
2. 百分比分母校验（AI04-CALC-PCT）：文中明示分数（如 18/24）且给出
   百分比时，复算值与显示值冲突列 Error。按显示精度排除舍入差。
   例：18 ÷ 24 = 75%，文中写 80%。
3. 变化率校验（AI04-CALC-CHANGE）：从 A 降至/升至 B，文中标注降幅/升幅
   百分比时，按文中明示基数复算。例：100→80，降幅 20%，文中写 25%。
4. 跨位置数值矛盾（AI04-CROSS-VALUE）：同一指标在摘要与正文/附录中
   数值不同时列 Error。例：摘要 118 人 vs 附录表 A1 108 人。
   人数与记录数口径不同时排除（P01 反例）。
5. 单位换算一致性（AI04-UNIT-MISMATCH）：同一指标两处表述换算后仍
   不同时列 Error。1 μg/mL = 1,000 ng/mL 等价时排除。
6. 人数与观测数混淆（AI04-PERSON-OBS）：明确标注为人数的两处数值不同
   时列 Error；标注为观测数/记录数/样本数时不与人数的矛盾混报。

输出候选 findings（无 id，BE07 统一分配）；直接可证的数值错误为
Error / relaxed。最终分级由 AI07 裁定。模型复核为预留接口。

表格数据来源：优先从 BE03 索引 JSON 读取（ParseIndex → TableRegion）；
索引未就绪时从 DocumentText 的 table_row 单元解析简单表格。
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any

from .findings import (
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    CheckResult,
    make_finding,
    make_source,
)
from .model_hook import ModelConsult, coerce_model
from .rules import excerpt_of
from .units import (
    ABSTRACT_SECTION_RE,
    KIND_FOOTNOTE,
    KIND_HEADING,
    KIND_PARAGRAPH,
    KIND_TABLE_CAPTION,
    KIND_TABLE_ROW,
    DocumentText,
    TextUnit,
)

DIRECTION_AI04 = "AI04"

# ---------------------------------------------------------------------------
# 数值解析工具
# ---------------------------------------------------------------------------

# 匹配数字（含千分位逗号、小数点）
_NUMBER_RE = re.compile(r"-?\d[\d,]*\.?\d*")
# Leave clause separators outside a number, e.g. the comma in "(3/4, 75%)".
_PAIR_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
# 匹配百分比（数字 + %/％，支持 PDF 提取的转义 \%）
_PERCENT_RE = re.compile(rf"(?<!\d)(-?{_PAIR_NUMBER})\s*\\?[%％]")
# 匹配分数 a/b（整数或小数），支持全角斜杠和除号
_FRACTION_RE = re.compile(rf"(?<!\d)({_PAIR_NUMBER})\s*[/／÷]\s*({_PAIR_NUMBER})")


def _percentage_pairs(text: str) -> list[tuple[re.Match, re.Match]]:
    """Assign adjacent figures before comparing values, including correct pairs."""
    if "%" not in text and "％" not in text:
        return []
    tokens = sorted([*_FRACTION_RE.finditer(text), *_PERCENT_RE.finditer(text)],
                    key=lambda m: m.start())
    candidates = []
    for left, right in zip(tokens, tokens[1:]):
        if left.re is right.re or not 0 <= right.start() - left.end() <= 40:
            continue
        fm, pm = (left, right) if left.re is _FRACTION_RE else (right, left)
        gap = text[left.end():right.start()]
        # A closed bracket ends the previous observation. A comma or semicolon
        # can join two values inside a single parenthesis, as in (3/4; 75%).
        in_brackets = (gap.strip() in (",", "，", ";", "；")
                       and text[max(0, left.start() - 8):left.start()].rstrip().endswith(("(", "（", "["))
                       and text[right.end():right.end() + 8].lstrip().startswith((")", "）", "]")))
        if not in_brackets and re.search(r"[)）\]。；;.,，！？!?\n]|\b(?:and|or|vs|versus)\b", gap, re.I):
            continue
        if re.match(r"\s*(?:(?:\d|two|one)[- ]sided\s+)?(?:CI\b|confidence interval\b|置信区间)",
                    text[pm.end():pm.end() + 48], re.I):
            continue
        # A percentage change can be followed by a description of a subgroup,
        # e.g. “median change -15% (2/5 patients with prior treatment)”.
        if (pm is left and re.search(r"\b(?:change|decrease|increase|reduction)\b[^.;]{0,32}$",
                                     text[max(0, pm.start() - 48):pm.start()], re.I)
                and re.match(r"\s+(?:patients?|subjects?|participants?)\s+(?:with|who|on)\b",
                             text[fm.end():fm.end() + 48], re.I)):
            continue
        explicit = in_brackets or re.search(r"[(（\[=＝:：]", gap)
        candidates.append(((not explicit, len(gap)), fm, pm))

    used = set()
    pairs = []
    for _, fm, pm in sorted(candidates, key=lambda item: item[0]):
        if fm not in used and pm not in used:
            pairs.append((fm, pm))
            used.update((fm, pm))
    return sorted(pairs, key=lambda item: item[0].start())


def parse_number(s: str) -> float | None:
    """解析数字字符串（含千分位逗号），返回 float 或 None。"""
    s = s.strip().replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def format_number(n: float, precision: int | None = None) -> str:
    """格式化数字，保留显示精度。precision=None 时自动。"""
    if n == int(n):
        return str(int(n))
    if precision is not None:
        return f"{n:.{precision}f}"
    return str(n)


def decimals_of(s: str) -> int:
    """返回数字字符串的小数位数。"""
    s = s.strip().replace(",", "")
    if "." in s:
        return len(s.split(".", 1)[1])
    return 0


def within_rounding_tolerance(
    computed: float, displayed: float, display_str: str
) -> bool:
    """判断 computed 与 displayed 是否在显示精度舍入范围内一致。

    例：75.0% vs 75%（精度 0 位小数时 75.0 四舍五入为 75，一致）。
    容差 = 0.5 × 10^(-decimals)，其中 decimals 为显示值的小数位数。
    """
    d = decimals_of(display_str)
    tolerance = 0.5 * (10 ** (-d))
    return abs(computed - displayed) <= tolerance + 1e-9


# ---------------------------------------------------------------------------
# 单位换算
# ---------------------------------------------------------------------------

_UNIT_EQUIVALENCES: list[tuple[str, str, float]] = [
    ("μg/mL", "ng/mL", 1000.0),
    ("ug/mL", "ng/mL", 1000.0),
    ("mg/mL", "μg/mL", 1000.0),
    ("mg/L", "μg/mL", 1.0),
    ("g/L", "mg/L", 1000.0),
    ("kWh", "Wh", 1000.0),
    ("MWh", "kWh", 1000.0),
    ("MWh", "Wh", 1000000.0),
    ("kg", "g", 1000.0),
    ("mg", "μg", 1000.0),
    ("mg", "ug", 1000.0),
    ("mL", "L", 0.001),
    ("h", "min", 60.0),
    ("小时", "分钟", 60.0),
]


def convert_value(value: float, from_unit: str, to_unit: str) -> float | None:
    """将 value 从 from_unit 换算到 to_unit。无法换算时返回 None。"""
    if from_unit == to_unit:
        return value
    for u1, u2, factor in _UNIT_EQUIVALENCES:
        if from_unit == u1 and to_unit == u2:
            return value * factor
        if from_unit == u2 and to_unit == u1:
            return value / factor
    return None


# ---------------------------------------------------------------------------
# 表格解析（从 DocumentText 或 BE03 索引）
# ---------------------------------------------------------------------------

@dataclass
class ParsedTable:
    """从文本或索引解析出的表格。"""
    caption: str = ""
    page: int = 1
    unit_id: str = ""
    header: list[str] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    source_table_no: int | None = None
    cell_ids: dict[tuple[int, int], str] = field(default_factory=dict)
    merged_cells: set[tuple[int, int]] = field(default_factory=set)
    scope_title: str = ""
    # None denotes an explicitly supplied table without a parse index.
    printed_label: str | None = None


def parse_tables_from_text(doc: DocumentText) -> list[ParsedTable]:
    """从 DocumentText 的 table_caption + table_row 单元解析简单表格。

    逻辑：遇到 table_caption 开始新表，后续连续 table_row 归入该表，
    遇到非 table_row 单元结束。首行为表头，其余为数据行。
    """
    tables: list[ParsedTable] = []
    current: ParsedTable | None = None
    in_table = False

    for unit in doc.units:
        if unit.kind == KIND_TABLE_CAPTION:
            if current is not None and in_table:
                tables.append(current)
            current = ParsedTable(
                caption=unit.text,
                page=unit.page,
                unit_id=unit.unit_id,
            )
            in_table = True
        elif unit.kind == KIND_TABLE_ROW and in_table and current is not None:
            cells = _split_table_row(unit.text)
            if cells:
                if not current.header:
                    current.header = cells
                else:
                    current.rows.append(cells)
        else:
            if current is not None and in_table:
                tables.append(current)
                current = None
            in_table = False

    if current is not None and in_table:
        tables.append(current)

    return tables


def _split_table_row(text: str) -> list[str]:
    """拆分表格行为单元格列表。优先按连续多空格拆分，其次按单空格。"""
    parts = re.split(r"\s{2,}", text.strip())
    parts = [p.strip() for p in parts if p.strip()]
    if len(parts) >= 2:
        return parts
    parts = text.strip().split()
    if len(parts) >= 2:
        return parts
    return []


def parse_tables_from_index(index_json_path: str | Path) -> list[ParsedTable]:
    """从 BE03 parse-index.json 读取表格数据。

    索引格式：pages[].tables[].data（list[list[str]]），tableNo 从 1 起算。
    """
    path = Path(index_json_path)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []

    tables: list[ParsedTable] = []
    for page_data in data.get("pages", []):
        page_no = page_data.get("pageNo", 1)
        for tab in page_data.get("tables", []):
            tab_no = tab.get("tableNo")
            rows_data = tab.get("data", [])
            if not rows_data:
                continue
            rows = [[str(c) if c is not None else "" for c in row] for row in rows_data]
            tables.append(ParsedTable(
                page=page_no,
                source_table_no=tab_no,
                caption=str(tab.get("caption") or ""),
                printed_label=tab.get("tableLabel"),
                merged_cells={tuple(cell) for cell in tab.get("mergedCells", ())},
                header=rows[0],
                rows=rows[1:],
            ))
    return tables


# ---------------------------------------------------------------------------
# 合计口径。先限于本表，再按列区分实体、事件和测量值。
# ---------------------------------------------------------------------------

_SUM_REF = re.compile(r"(?:表|table)([a-z]?\d+(?:[-–—.]\d+)*)", re.I)
_SUM_NUMBER = re.compile(r"[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?")
_TOTAL_LABEL = re.compile(
    r"(?:合计|总计|小计|共计|总合|总和|subtotal|sum|total)(?:[（(].{1,25}[）)])?[：:*＊]?$", re.I
)
_NON_SUM_HEADER = re.compile(
    r"均数|均值|平均|人均|户均|单价|中位|标准差|标准误|方差|分位|最大值|最小值|"
    r"百分|[%％]|比例|占比|构成比|(?<!功)率|编号|序号|代码|编码|号码|"
    r"(?:受试者|患者|病例|中心|事件|记录|样本|样品|项目|站点|设备|行)号|"
    r"日期|年份|月份|季度|时间点|时点|^年$|"
    r"mean|median|average|percent|ratio|rate|(?<![a-z])(?:subject|patient|site)?(?:id|no\.?)$|"
    r"^(?:sd|se|cv|year|month|date|index)$", re.I
)
_PEOPLE_HEADER = re.compile(
    r"人数|例数|受试者|患者|参与者|病人|志愿者|病例|人群|人员|用户数|客户数|学生数|"
    r"^(?:[人名例]|n)$|[（(/][人名例][）)]?$|patients?|subjects?|participants?", re.I
)
_EVENT_HEADER = re.compile(r"人次|例次|次数|事件数|记录数|events?|records?", re.I)
_SET_HEADER = re.compile(r"去重|独立人数|唯一|不重复|distinct|unique", re.I)
_MULTIPLE_DIMENSION = re.compile(
    r"表现|症状|体征|反应|不良事件|事件(?:类型|分类|名称)|合并症|并发症|"
    r"首选术语|系统器官分类|多选|adverseevents?|symptoms?", re.I
)
_OVERLAP = re.compile(
    r"(?<!不)(?<!未)(?<!内)去重|重叠|(?:可|可能|存在|有)交叉|(?:不|非)互斥|多选|一人多|"
    r"(?:同一|每|一)(?:名|个|位)?(?:人|参与者|受试者|患者|病例).{0,18}"
    r"(?:(?:不同|多|两|[2-9])(?:个|种|类|组|项)|(?:仅|只)计[一1]次)|"
    r"(?:独立|唯一|不重复)(?:人数|受试者|患者|参与者)|(?:合计|总计)按人(?:头)?(?:计|统计)|"
    r"(?:不|勿|禁止).{0,5}(?:相加|累加|求和|加总)|overlap|distinct|unique", re.I
)
_PARTITION = re.compile(
    r"(?<!非)(?<!不)互斥|相互排斥|(?:相互|彼此)独立|(?:不|无|没有|不存在)(?:重叠|交叉)|"
    r"(?:每人|每例|每(?:名|位)?(?:参与者|受试者|患者|病例)).{0,4}(?:仅|只).{0,8}"
    r"(?:[一1]个?(?:组|类|项|表现|等级)|最高|最重)|"
    r"mutuallyexclusive|non-?overlapping", re.I
)
_EXPLICIT_SUM = re.compile(
    r"(?:直接|逐项|分项|可以?|允许)(?:相加|累加|加总|求和)|可加(?:$|性)|"
    r"(?:合计|总计|总人数)(?:为|等于|按|=).{0,16}(?:之和|相加|加总)|"
    r"之和(?:为|等于|=)(?:总人数|合计|总计)"
)


def _sum_contexts(doc: DocumentText, tables: list[ParsedTable]) -> list[list[str]]:
    """只关联唯一印刷表号、本表题注和紧邻的说明。表间的表注归前表。"""
    contexts = [[t.caption] for t in tables]
    positions = {u.unit_id: i for i, u in enumerate(doc.units) if u.unit_id}
    labels = []
    for t in tables:
        # 物理序号会按页重新计数，缺少印刷表号时不作引文匹配。
        label = t.printed_label
        if label is None:
            ref = _SUM_REF.search(re.sub(r"\s+", "", t.caption))
            label = ref[1] if ref else ""
        labels.append(re.sub(r"^(?:表|table)", "", str(label).casefold()))
    frequencies = Counter(labels)
    labelled = {label: i for i, label in enumerate(labels) if label and frequencies[label] == 1}
    local = defaultdict(list)
    for pos, unit in enumerate(doc.units):
        if unit.unread or unit.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE):
            continue
        # 同段后续句沿用最近明确表号，遇下一表号重新归属。
        refs = set()
        text = re.sub(r"\s+", "", unit.text).casefold()
        for sentence in re.split(r"[。！？；;]|[，,](?=(?:表|table)[a-z]?\d)", text):
            if not sentence:
                continue
            refs = set(_SUM_REF.findall(sentence)) or refs
            if len(refs) == 1 and (i := labelled.get(next(iter(refs)))) is not None:
                contexts[i].append(sentence)
            elif not refs:
                local[pos].append(sentence)

    adjacent = {}
    for i, table in enumerate(tables):
        anchors = [positions[uid] for uid in (table.unit_id, *table.cell_ids.values()) if uid in positions]
        if not anchors:
            # 外部手工表仅在全文只有一张表、且未提供结构位置时接收同页说明。
            if len(tables) == 1 and not table.cell_ids:
                for pos in local:
                    if doc.units[pos].page == table.page:
                        contexts[i].extend(local[pos])
            continue
        start, end = min(anchors), max(anchors)
        if not table.cell_ids:  # 纯文本回退路径仅有题注锚点。
            while end + 1 < len(doc.units) and doc.units[end + 1].kind == KIND_TABLE_ROW:
                end += 1
        for step, origin in ((-1, start), (1, end)):
            for pos in (origin + step, origin + 2 * step):
                if pos not in local or doc.units[pos].page != table.page:
                    break
                unit = doc.units[pos]
                if step < 0 and (unit.kind == KIND_FOOTNOTE or re.match(r"^(?:表注|注|备注)", unit.text)):
                    break
                if step > 0 and re.search(r"下表|见下", unit.text):
                    break
                # 两表间只出现一次的说明优先跟随前表，避免向后一张表传播。
                if step > 0 or pos not in adjacent:
                    adjacent[pos] = i
    for pos, i in adjacent.items():
        contexts[i].extend(local[pos])
    return contexts


def _additive_column(table: ParsedTable, col: int, context: list[str]) -> bool:
    title = re.sub(r"\s+", "", table.header[col]) if col < len(table.header) else ""
    if _NON_SUM_HEADER.search(title):
        return False
    if _EVENT_HEADER.search(title) or not _PEOPLE_HEADER.search(title):
        # 若同一表中还有人次或金额，事件编号的去重规则只作用于明确指名的列。
        if _EVENT_HEADER.search(title) and any(
            re.search(re.escape(title) + r"(?:按|依)(?:事件|记录)(?:号|编号|ID)去重", s, re.I)
            for s in context
        ):
            return False
        return not _SET_HEADER.search(title)

    # 各表现下的人数是集合大小。事件的互斥分类或逐件相加，仅描述事件列。
    dimension = re.sub(r"\s+", "", table.header[0]) if table.header else ""
    clauses = re.split(r"[，,。；;\n]|(?=事件次数|事件数|人次|例次|记录数)",
                       re.sub(r"[ \t]+", "", "\n".join([dimension, title, *context])))
    relevant = [c for c in clauses if not re.search(r"事件|次数|人次|例次|记录数", c)
                or re.search(r"人数|例数|患者|受试者|参与者|每人|同一人", c)]
    if any(_PARTITION.search(c) for c in relevant):
        return True
    if _SET_HEADER.search(title) or any(_OVERLAP.search(c) for c in relevant):
        return False
    return not _MULTIPLE_DIMENSION.search(dimension) or any(_EXPLICIT_SUM.search(c) for c in relevant)


# ---------------------------------------------------------------------------
# 口径归一
# ---------------------------------------------------------------------------

_PERSON_SYNONYMS = frozenset({"人", "例", "名", "位", "受试者", "受试人员", "台", "栋"})
_OBS_SYNONYMS = frozenset({"条", "次", "个", "份"})


def _is_person_unit(unit_str: str) -> bool:
    return unit_str in _PERSON_SYNONYMS


def _is_obs_unit(unit_str: str) -> bool:
    return unit_str in _OBS_SYNONYMS


# ---------------------------------------------------------------------------
# 跨位置数值提取
# ---------------------------------------------------------------------------

@dataclass
class NumericClaim:
    """从文本中提取的一条数值声明。"""
    value: float
    unit: str
    context: str
    page: int
    unit_id: str
    section: str | None = None
    locator: str = "paragraph"
    is_person: bool = False
    is_obs: bool = False
    metric_key: str = ""
    scope: tuple[str, ...] = ()


# 人数指标模式：匹配"有效样本共 118 台"、"最终分析集 108 人"等
_PERSON_PATTERNS = (
    re.compile(r"(?:有效样本|最终分析集|分析集|最终纳入|入组|登记|采样|受试者|受试人员)[^\s，。；,;\d]{0,6}?(?:共|计|为|是|达|约)?\s*(\d[\d,]*\.?\d*)\s*(人|例|名|位|台|栋)"),
    re.compile(r"(\d[\d,]*\.?\d*)\s*(人|例|名|位|台|栋)[^\s，。；,;\d]{0,8}?(?:有效样本|最终分析集|分析集|入组|登记|受试者)"),
)
# 省略“受试者”时，仅接收能直接关联事件的人数，例如“腹泻共发生 3 次，涉及 2 人”。
_EVENT_PEOPLE = re.compile(r"(?<![\d.])(\d+(?:,\d{3})*)\s*([人例名位])")
_PERSON_NOUN = r"(?:受试者|受试人员|参与者|患者)"
_EVENT_VERB = r"(?:出现|发生|报告|经历|主诉)(?:过|了)?"
_EVENT_NAME = r"(?:\d级)?[\u3400-\u9fffA-Za-z-]{1,24}?"
_EVENT_TIMES = r"(?:\d+|一)(?:[人例]?次|起|件|例)"
_EVENT_LINK = r"[，,]?(?:共计?|合计|累计|其中)?(?:涉及到?|累及|影响)(?:了|共计?|合计)?"
_LINK_END = re.compile(_EVENT_LINK + "$")
_EXPLICIT_AFFECTED_COUNT = re.compile(rf"{_EVENT_TIMES}{_EVENT_NAME}{_EVENT_LINK}\d+[人名例位]")
_TIMES_FIRST = re.compile(rf"{_EVENT_TIMES}(?:的)?({_EVENT_NAME})$")
_TIMES_LAST = re.compile(rf"(?:共计?|合计|累计)?(?:发生|报告|出现)?{_EVENT_TIMES}$")
_RECORDED_EVENT = re.compile(rf"(?:记录到?|观察到|发现|{_EVENT_VERB})({_EVENT_NAME})$")
_EVENT_BEFORE = re.compile(
    rf"{_EVENT_VERB}({_EVENT_NAME})(?:的?{_PERSON_NOUN}(?:人数|例数|数)?(?:共计?|合计|为|有|达|[:：=])?|的)$"
)
_EVENT_AFTER = re.compile(
    rf"^{_PERSON_NOUN}?(?:均|曾|仅|至少)?{_EVENT_VERB}(?:至少)?(?:{_EVENT_TIMES})?({_EVENT_NAME})"
    rf"(?=的{_PERSON_NOUN}|{_EVENT_TIMES}|[（(）)]|、\d|$)"
)


def _affected_people(text: str, match: re.Match) -> tuple[str, str] | None:
    """返回人数所指事件与关联分句。普通人数的事件名为空，事件次数返回 None。"""
    before = re.sub(r"\s+", "", text[max(0, match.start(1) - 90):match.start(1)])
    after = re.sub(r"\s+", "", text[match.end(2):match.end(2) + 60])
    after = re.split(r"[。；;！？|]", after, 1)[0]
    left = re.split(r"[，,。；;！？|]", before)[-1]
    right = re.split(r"[，,]", after, 1)[0]
    if match[2] in ("人", "例") and after.startswith("次"):
        return None
    if match[2] == "例" and not re.match(_PERSON_NOUN, right):
        # “报告 7 例头痛”中的例计事件。“7 例受试者报告头痛”中的例计人。
        if (re.match(rf"{_EVENT_NAME}{_EVENT_LINK}\d", after)
                or (re.search(rf"{_EVENT_VERB}$", left) and re.fullmatch(_EVENT_NAME, right))):
            return None
    event, clause = "", ""
    if link := _LINK_END.search(before):
        # 只跨过连接事件和人数的一个逗号。组别、时间等随所指事件一起保留。
        clause = re.split(r"[，,。；;！？|]", before[:link.start()])[-1]
        if times := _TIMES_FIRST.search(clause):
            event = times[1]
        else:
            # “记录耳鸣 9 次”“甲组耳鸣共发生 9 次”均指耳鸣。
            label = _TIMES_LAST.sub("", clause)
            if recorded := _RECORDED_EVENT.search(label):
                event = recorded[1]
            elif label != clause or re.fullmatch(r"(?:严重)?不良(?:事件|反应)|S?AE", label, re.I):
                event = _COHORT_SCOPE.sub("", label)
    if not event:
        # “32 名受试者报告 7 次头痛，涉及 5 名”中，明确的受影响人数优先。
        if affected := _EVENT_BEFORE.search(left):
            event = affected[1]
        elif (affected := _EVENT_AFTER.match(right)) and not _EXPLICIT_AFFECTED_COUNT.search(after):
            event = affected[1]
    return {"AE": "不良事件", "SAE": "严重不良事件"}.get(event.upper(), event), clause


# 观测/记录数模式
_OBS_PATTERN = re.compile(
    r"(\d[\d,]*\.?\d*)\s*(条|次|个|份)\S{0,8}(?:观测|记录|采样|数据|浓度)"
)


_COHORT_SCOPE = re.compile(
    r"(?:甲|乙|丙|丁|安慰剂|对照|试验|治疗|高剂量|中剂量|低剂量|暴露|参比|受试|[A-Za-z]|\d+|第[一二三四五六七八九十]+)组"
    r"|(?:队列|中心|研究编号)[A-Za-z0-9一二三四五六七八九十甲乙丙丁]+"
    r"|(?:研究|试验)(?:[A-Z]\d{0,3}(?![A-Za-z])|[甲乙丙丁]|\d{1,4})"
    r"|(?:(?:模型|版本)(?:号|为)?[:：-]?|(?:PPK|PBPK)-)[vV]\d+(?:\.\d+)*"
    r"|(?:第[一二三四五六七八九十\d]+(?:阶段|周期|周|次|期)|20\d\d年|\d+月)"
    r"|(?:健康(?:人|志愿者)|成人|儿童|老年|男性|女性|患者|空腹|餐后|基线|随访|给药前|给药后)"
    r"|(?:计划|预计|目标|拟入组|退出|脱落|剔除(?!后)|排除(?!后)|完成|筛查|筛选(?!后)|随机化|符合方案|安全性分析集|全分析集)"
)


def count_scope(unit, start_index, end_index):
    """Clinical and general counters must use the same cohort boundaries."""
    start = re.split(r"[。；，;,|\n]",unit.text[max(0,start_index-50):start_index])[-1]
    end = re.split(r"[。；，;,|\n]",unit.text[end_index:end_index+20])[0]
    clause = re.sub(r"\s+", "", start + unit.text[start_index:end_index] + end)
    context = set(_COHORT_SCOPE.findall(clause))
    heading = re.sub(r"\s+", "", unit.section or "")
    if not any("组" in v or v.startswith("队列") for v in context):
        context.update(v for v in _COHORT_SCOPE.findall(heading)
                       if v.endswith("组") or v.startswith(("队列","中心","研究","试验","模型","版本")))
    return tuple(sorted(context))


def _claim_scope(unit, match):
    context = set(count_scope(unit,match.start(),match.end()))
    # Screening, sampling, modelling and validation can use different denominators.
    # Keep the qualifier on a trailing subject total ("…条，涉及 103 例受试者").
    fragment = re.split(r"[。；;！\n]",unit.text[max(0,match.start()-68):match.end()])[-1]
    if re.search(r"受试者|参与者|受试人员",match[0]):
        if re.search(r"最终纳入建模|供建模|参与建模|进入建模|用于(?:建模|模型拟合)|建模集",fragment):
            context.add("建模阶段")
        elif re.search(r"原始|收集|共采集|采集自|实采",fragment):
            context.add("收集阶段")
        elif re.search(r"(?:外部|独立)验证|验证集",fragment):
            context.add("验证阶段")
    # An effective sample in a table explicitly tied to this study may
    # contradict the narrative in both its count and its stated unit.
    if "有效样本" not in match[0]:
        context.add("人数" if match[2] in ("人","名","例","位") else match[2])
    return tuple(sorted(context))


def extract_person_claims(doc: DocumentText) -> list[NumericClaim]:
    """从全文提取人数相关声明（用于跨位置核对）。"""
    claims: list[NumericClaim] = []
    for unit in doc.units:
        if unit.kind not in (KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_FOOTNOTE, KIND_TABLE_ROW):
            continue
        # 同一人数字段可能同时命中“入组 N 名”和“N 名受试者”。
        # 按数字在原文中的位置保留更具体的前置口径，避免把不同人群
        # 降为泛称“受试者”后相互比较，或重复报告同一个分析集冲突。
        matched_numbers: set[tuple[int, int]] = set()
        for pat in (*_PERSON_PATTERNS, _EVENT_PEOPLE):
            for m in pat.finditer(unit.text):
                if m.span(1) in matched_numbers:
                    continue
                val = parse_number(m.group(1))
                if val is None:
                    continue
                unit_str = m.group(2)
                if not _is_person_unit(unit_str):
                    continue
                # 提取指标关键词：在匹配位置前方查找
                metric = _extract_metric_key(m.group(0), 0)
                matched_numbers.add(m.span(1))
                event, clause = "", ""
                if unit_str in ("人", "名", "位", "例"):
                    affected = _affected_people(unit.text, m)
                    if affected is None:
                        continue
                    event, clause = affected
                    if event and metric in ("", "受试者"):
                        metric = f"{event}涉及的受试者"
                    elif pat is _EVENT_PEOPLE:
                        continue
                scope = _claim_scope(unit, m)
                if clause and event:
                    scope = tuple(sorted(set(scope).union(_COHORT_SCOPE.findall(clause))))
                claims.append(NumericClaim(
                    value=val,
                    unit=unit_str,
                    context=excerpt_of(unit.text, around=m.group(0), max_len=80),
                    page=unit.page,
                    unit_id=unit.unit_id,
                    section=unit.section,
                    locator=unit.kind,
                    is_person=True,
                    metric_key=metric,
                    scope=scope,
                ))
    return claims


def extract_obs_claims(doc: DocumentText) -> list[NumericClaim]:
    """从全文提取观测/记录数声明。"""
    claims: list[NumericClaim] = []
    for unit in doc.units:
        if unit.kind not in (KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_FOOTNOTE):
            continue
        for m in _OBS_PATTERN.finditer(unit.text):
            val = parse_number(m.group(1))
            if val is None:
                continue
            claims.append(NumericClaim(
                value=val,
                unit=m.group(2),
                context=excerpt_of(unit.text, around=m.group(0), max_len=80),
                page=unit.page,
                unit_id=unit.unit_id,
                section=unit.section,
                locator=unit.kind,
                is_obs=True,
            ))
    return claims


def _extract_metric_key(text: str, pos: int) -> str:
    """从数值声明位置提取指标关键词。

    在匹配文本本身（从 pos 开始）及前方 40 字符内查找关键词。
    match_text 限制为前 20 字符，避免捕获远处的无关关键词。
    """
    prefix = text[max(0, pos - 40):pos]
    # match_text 限制为 20 字符，避免跨句捕获
    match_text = text[pos:pos + 20]
    keywords = ["有效样本", "最终分析集", "分析集", "最终纳入", "入组", "登记", "采样", "受试者"]
    
    # 优先在 match_text 中查找（更近）
    for kw in keywords:
        if kw in match_text:
            return kw
    # 其次在 prefix 中查找最后出现的
    best_pos = -1
    best_key = ""
    for kw in keywords:
        idx = prefix.rfind(kw)
        if idx >= 0 and idx > best_pos:
            best_pos = idx
            best_key = kw
    
    return best_key


# ---------------------------------------------------------------------------
# 核心检查器
# ---------------------------------------------------------------------------

class NumericChecker:
    """AI04 检查器。可独立运行：输入 DocumentText + 可选表格数据，
    输出候选 findings。"""

    def __init__(
        self,
        *,
        tables: list[ParsedTable] | None = None,
        model: "ModelConsult | Any | None" = None,
    ) -> None:
        self.external_tables = tables
        self.model = coerce_model(model)
        self._seq = 0

    # -- 入口 ---------------------------------------------------------------

    def check(self, doc: DocumentText) -> CheckResult:
        result = CheckResult(direction=DIRECTION_AI04)
        self._seq = 0

        tables = self.external_tables if self.external_tables is not None else parse_tables_from_text(doc)
        if tables:
            result.notes.append(
                f"已解析 {len(tables)} 个表格区域，进入分项合计与比例校验。"
            )

        self._check_table_sum(doc, tables, result)
        self._check_observation_counts(doc, tables, result)
        self._check_table_measurements(doc, tables, result)
        self._check_group_counts(doc, tables, result)
        self._check_percentage_in_text(doc, result)
        self._check_change_rate_in_text(doc, result)
        self._check_cross_person_values(doc, result, tables)
        self._check_person_vs_obs(doc, result)

        return result

    def _check_observation_counts(self, doc, tables, result):
        """Only multiply count and timepoints when a nearby note explicitly defines the product."""
        labels = {
            "subjects": r"最终分析集(?:人数)?|(?:纳入)?受试者(?:人数|数)",
            "times": r"(?:每人)?(?:采样|采血)时点(?:数)?",
            "observations": r"(?:血药)?(?:浓度)?(?:观测|实测)(?:记录)?(?:总数|数)?",
        }
        formula = re.compile(
            r"(?:受试者(?:人数|数)?|人数)\s*[×xX*]\s*(?:采样|采血)?时点(?:数)?"
        )
        qualified = re.compile(
            r"(?:多|两|[2-9])个?周期|各周期|重复测定|复测|重复采样|多种分析物|"
            r"不同采样|额外采样|非计划采样|缺测|每人不同|并非|不按|不采用|时点(?:数)?\s*[×xX*]"
        )
        for table in tables:
            if len(table.header) != 2 or not table.cell_ids:
                continue
            counts = {}
            refs = {}
            for n, row in enumerate(table.rows, 1):
                if len(row) != 2:
                    continue
                label, raw = (str(value).strip() for value in row)
                key = next((k for k, pattern in labels.items() if re.fullmatch(pattern, label)), None)
                match = re.fullmatch(r"(\d{1,3}(?:,\d{3})+|\d{1,12})\s*(?:条|个|人|次)?\s*(?:[（(].+?[）)])?", raw)
                if not key or not match or (n, 1) not in table.cell_ids:
                    continue
                if key in counts:
                    counts.clear()  # Multiple strata require their own denominators.
                    break
                counts[key] = int(match[1].replace(",", ""))
                refs[key] = make_source(page=table.page, unit_id=table.cell_ids[n, 1],
                                        locator="table_cell", excerpt=label + " " + raw)
            if len(counts) != 3 or min(counts.values()) < 1:
                continue
            expected = counts["subjects"] * counts["times"]
            if expected == counts["observations"]:
                continue
            cells = set(table.cell_ids.values())
            rows = [i for i, u in enumerate(doc.units) if u.unit_id in cells]
            if not rows:
                continue
            notes = []
            for unit in doc.units[rows[-1]+1:rows[-1]+6]:
                if unit.page != table.page or unit.kind in (KIND_TABLE_ROW, KIND_TABLE_CAPTION, KIND_HEADING):
                    break
                if re.match(r"^(?:表注|注|备注|说明|本表)", unit.text):
                    notes.append(unit)
            note = next((u for u in notes if formula.search(u.text)), None)
            if not note or qualified.search(" ".join(u.text for u in notes)):
                continue
            result.findings.append(make_finding(
                direction=DIRECTION_AI04, local_id=self._next_local_id("OBS"),
                rule_id="AI04-OBSERVATION-COUNT", severity=SEVERITY_WARNING,
                category="表内数据", min_tier="standard", source=refs["observations"],
                related=[refs["subjects"], refs["times"], note.to_source()],
                reason=(f"按同表表注的受试者人数与采样时点相乘，{counts['subjects']} × "
                        f"{counts['times']} = {expected:,} 条，表中记录 {counts['observations']:,} 条。"
                        "请核对统计范围，确认是否另计周期、重复测定或其他记录。"),
            ))

    def _next_local_id(self, prefix: str) -> str:
        self._seq += 1
        return f"AI04-{prefix}{self._seq:04d}"

    def _check_table_measurements(self, doc, tables, result):
        """Compare explicit quantities only when subject, period and metric agree."""
        units = {name for a, b, _ in _UNIT_EQUIVALENCES for name in (a, b)}
        quantity = re.compile(
            r"(?P<num>-?\d[\d,]*(?:\.\d+)?)\s*(?P<unit>"
            + "|".join(map(re.escape, sorted(units, key=len, reverse=True)))
            + r")(?![A-Za-z/])"
        )
        clauses = []
        for u in doc.units:
            if u.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE):
                continue
            for clause in re.finditer(r"[^，；。;\n]+", u.text):
                values = list(quantity.finditer(clause.group()))
                if len(values) == 1:
                    clauses.append((u, clause.group(), values[0]))
        if not clauses:
            return
        for table in tables:
            periods = [i for i, label in enumerate(table.header)
                       if re.fullmatch(r"(?:日期|月份?|时间|期间|时点|年份?|季度|采样时间)", label)]
            if len(periods) != 1 or periods[0] == 0:
                continue
            for row_index, row in enumerate(table.rows, 1):
                if len(row) != len(table.header) or not row[0] or not row[periods[0]]:
                    continue
                for col, raw in enumerate(row):
                    if col in (0, periods[0]):
                        continue
                    cell = quantity.fullmatch(raw)
                    label = table.header[col].strip()
                    if not cell or not label:
                        continue
                    # Avoid treating 15 月 as 5 月, or matching values across groups.
                    dimensions = (row[0], row[periods[0]], label)
                    tokens = [re.sub(r"\s+", "", value) for value in dimensions]
                    for source, clause, match in clauses:
                        before = re.sub(r"\s+", "", clause[:match.start()])
                        if not all(re.search(r"(?<!\d)" + re.escape(t), before) for t in tokens):
                            continue
                        given = float(match["num"].replace(",", ""))
                        table_value = float(cell["num"].replace(",", ""))
                        converted = convert_value(table_value, cell["unit"], match["unit"])
                        if converted is None or within_rounding_tolerance(converted, given, match["num"]):
                            continue
                        inverse = convert_value(given, match["unit"], cell["unit"])
                        if inverse is not None and within_rounding_tolerance(inverse, table_value, cell["num"]):
                            continue
                        result.findings.append(make_finding(
                            direction=DIRECTION_AI04, local_id=self._next_local_id("U"),
                            rule_id="AI04-UNIT-MISMATCH", severity=SEVERITY_ERROR,
                            category="前后矛盾", min_tier="relaxed",
                            source=source.to_source(excerpt=clause),
                            related=[make_source(
                                page=table.page, excerpt=raw,
                                unit_id=table.cell_ids.get((row_index, col), table.unit_id),
                                locator="table", note=table.caption,
                            )],
                            reason=(f"{' '.join(dimensions)}在{table.caption}记为 {raw}，"
                                    f"换算为 {converted:g} {match['unit']}，"
                                    f"与正文 {match.group()} 不一致。"),
                        ))

    def _check_group_counts(self, doc, tables, result):
        """Join a stated group count to one named row and one count column.

        A number alone is never a join key. A competing table, a change of
        population or a missing unit leaves the comparison to the reader.
        """
        count = r"(?:数量|人数|例数|记录数|样本量|样本数|受试者数)"
        dimension = re.compile(
            r"(?:\d{4}年|\d+月|第[一二三四五六七八九十\d]+(?:次|周|期|天|周期)|"
            r"基线|末次|随访|筛选|入组|入选|随机化|剔除|排除|退出|有效|合格|"
            r"计划|预计|估计|预计值|既往|去年|上年|本年|今年|上期|本期|"
            r"给药前|给药后|空腹|餐后|实际给药|安全集|全分析集|符合方案集)"
        )
        header = re.compile(rf"(.{{0,20}}?{count})(?:[（(/]([台份人例个条名只件次])[）)]?)?$")
        integer = r"(?:\d{1,3}(?:,\d{3})+|\d{1,12})"
        unit = r"[台份人例个条名只件次]"
        rows = {}
        for t in tables:
            if not t.header or not re.fullmatch(r"(?:组别|组名|分组|组|队列|治疗组|试验组|人群)", t.header[0].strip()):
                continue
            caption = re.sub(r"\s+", "", t.caption)
            label = re.match(r"表([0-9]+(?:[-.][0-9]+)*)", caption)
            for col, title in enumerate(t.header[1:], 1):
                match = header.fullmatch(re.sub(r"\s+", "", title))
                if not match:
                    continue
                metric, suffix = match.groups()
                if metric == "数量":
                    specific = re.search(r"(?:各组|不同组|各队列|分组)([^，。；（）]{1,14}数量)", caption)
                    if specific:
                        metric = specific[1]
                for n, row in enumerate(t.rows, 1):
                    if (n, col) not in t.cell_ids or len(row) <= col:
                        continue
                    raw = row[col].strip()
                    value = re.fullmatch(rf"({integer})\s*({unit})?", raw)
                    if not value or (value[2] and suffix and value[2] != suffix):
                        continue
                    group = row[0].strip()
                    if not group or len(group)>24 or group in ("合计", "总计", "全部"):
                        continue
                    if not group.endswith(("组", "队列")):
                        group += "队列" if t.header[0] == "队列" else "组"
                    qualifier = set(dimension.findall(caption + title + " ".join(row[1:])))
                    key = (group, metric)
                    rows.setdefault(key, []).append((label[1] if label else "", qualifier,
                        value[2] or suffix, int(value[1].replace(",", "")), t, n, col, raw))
        for (group, metric), choices in rows.items():
            lookup = re.compile(rf"(?<![a-zA-Z0-9]){re.escape(group)}(?:的)?{re.escape(metric)}"
                                rf"(?:为|是|共计|共|计|有|达|[：:])?({integer})({unit})(?![/%％])")
            for source in doc.units:
                if source.unread or source.kind != KIND_PARAGRAPH or group[-1] not in source.text:
                    continue
                for sentence in re.split(r"(?<=[。！？；])", source.text):
                    compact = re.sub(r"\s+", "", sentence)
                    m = lookup.search(compact)
                    if not m or re.search(r"约|预期|最多|至少|不超过|上限|下限|不足|大于|小于|假设|拟纳入", compact):
                        continue
                    refs = re.findall(r"表(\d+(?:[-.]\d+)*)", compact)
                    dims = set(dimension.findall(compact))
                    matches = [c for c in choices if (not refs or c[0] in refs)
                               and dims == c[1] and (m[2] == c[2] or (not c[2] and bool(refs)))]
                    if len(matches) != 1:
                        continue
                    _, _, _, actual, t, n, col, raw = matches[0]
                    if actual == int(m[1].replace(",", "")):
                        continue
                    result.findings.append(make_finding(
                        direction=DIRECTION_AI04, local_id=self._next_local_id("GC"),
                        rule_id="AI04-GROUP-COUNT", severity=SEVERITY_ERROR,
                        category="前后矛盾", min_tier="relaxed",
                        source=source.to_source(excerpt=sentence.strip()),
                        related=[make_source(page=t.page, excerpt=raw, locator="table_cell",
                                             unit_id=t.cell_ids[n, col], note=t.caption)],
                        reason=(f"正文中{group}{metric}为 {m[1]} {m[2]}，"
                                f"《{t.caption}》的“{t.rows[n-1][0]}”行“{t.header[col]}”列为 "
                                f"{actual} {m[2]}。同一分组、指标及单位的数量不一致。"),
                    ))

    # -- 1. 表内分项合计校验 --------------------------------------------------

    def _check_table_sum(
        self, doc: DocumentText, tables: list[ParsedTable], result: CheckResult
    ) -> None:
        candidates = [(i, row) for i, t in enumerate(tables)
                      if (row := self._find_total_row(t)) is not None]
        if not candidates:
            return
        # 所有表都参与表号消歧，包括没有合计行的表。
        contexts = _sum_contexts(doc, tables)
        for i, total_row_idx in candidates:
            table = tables[i]
            total_row = table.rows[total_row_idx]
            contexts[i].append(total_row[0])
            data_rows = [r for j, r in enumerate(table.rows) if j != total_row_idx]
            merged = {col for _, col in table.merged_cells}
            for col_idx in range(1, len(total_row)):
                if col_idx in merged or not _additive_column(table, col_idx, contexts[i]):
                    continue
                self._check_column_sum(
                    table, col_idx, data_rows, total_row, total_row_idx, result
                )

    def _find_total_row(self, table: ParsedTable) -> int | None:
        # 单层明细和唯一总行才能直接求和。多级小计、其中项或不完整的网格可能重复计入。
        if len(table.rows) < 3 or any(not row or len(row) != len(table.rows[0]) for row in table.rows):
            return None
        labels = [re.sub(r"\s+", "", row[0]) for row in table.rows]
        if any(not label or label.startswith("其中") for label in labels):
            return None
        totals = [i for i, label in enumerate(labels) if _TOTAL_LABEL.search(label)]
        if len(totals) == 1 and totals[0] in (0, len(labels) - 1):
            return totals[0]
        return None

    def _check_column_sum(
        self,
        table: ParsedTable,
        col_idx: int,
        data_rows: list[list[str]],
        total_row: list[str],
        total_row_idx: int,
        result: CheckResult,
    ) -> None:
        if col_idx >= len(total_row):
            return
        total_str = total_row[col_idx].strip()
        total_val = parse_number(total_str)
        if not _SUM_NUMBER.fullmatch(total_str) or total_val is None or not isfinite(total_val):
            return

        sub_values: list[tuple[float, str]] = []
        for row in data_rows:
            cell = row[col_idx].strip()
            val = parse_number(cell)
            if not _SUM_NUMBER.fullmatch(cell) or val is None or not isfinite(val):
                return
            sub_values.append((val, cell))

        if len(sub_values) < 2:
            return

        computed_sum = sum(v for v, _ in sub_values)

        if not isfinite(computed_sum) or within_rounding_tolerance(computed_sum, total_val, total_str):
            return

        # 整数求和精确比较
        all_ints = all(v == int(v) for v, _ in sub_values) and total_val == int(total_val)
        if all_ints:
            int_sum = sum(int(v) for v, _ in sub_values)
            if int_sum == int(total_val):
                return
            computed_sum = float(int_sum)
            total_val = float(int(total_val))

        col_header = ""
        if table.header and col_idx < len(table.header):
            col_header = table.header[col_idx]

        items_desc = " + ".join(f"{v:g}" for v, _ in sub_values)
        caption = table.caption or f"表（P{table.page}）"
        # 完整表从 0 开始计数，第 0 行为标题，rows 从第 1 行开始。
        cell_id = table.cell_ids.get((total_row_idx + 1, col_idx))
        reason = (
            f"{caption}第 {col_idx + 1} 列"
            f"{'「' + col_header + '」' if col_header else ''}："
            f"分项 {items_desc} 之和为 {computed_sum:g}，"
            f"但合计行写 {total_str}。差 {abs(computed_sum - total_val):g}。"
            "文内可直接复算。"
        )
        result.findings.append(
            make_finding(
                direction=DIRECTION_AI04,
                local_id=self._next_local_id("S"),
                rule_id="AI04-CALC-SUM",
                severity=SEVERITY_ERROR,
                category="计算错误",
                min_tier="relaxed",
                source=make_source(
                    page=table.page,
                    excerpt=total_str if cell_id else excerpt_of(caption, max_len=100),
                    unit_id=cell_id or table.unit_id,
                    locator="table",
                ),
                reason=reason,
                model_consult=self.model.status_for("calc_confirm"),
            )
        )

    # -- 2. 文内百分比分母校验 --------------------------------------------------

    def _check_percentage_in_text(self, doc: DocumentText, result: CheckResult) -> None:
        """检查文中明示分数 + 百分比的冲突。

        模式：「合格率为 80%(18/24)」「18/24 = 80%」等。
        复算 18/24 = 75%，与 80% 冲突 → Error。
        
        邻近窗口限制为 40 字符，且百分比需在分数同一子句内。
        """
        for unit in doc.units:
            if unit.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE):
                continue
            text = unit.text
            for fm, pm in _percentage_pairs(text):
                num = parse_number(fm.group(1))
                den = parse_number(fm.group(2))
                displayed_pct = parse_number(pm.group(1))
                if num is None or den is None or den == 0 or displayed_pct is None:
                    continue
                computed_pct = num / den * 100.0
                if within_rounding_tolerance(computed_pct, displayed_pct, pm.group(1)):
                    continue
                # 检查是否脚注另行说明分母
                if self._footnote_alt_denominator(unit, text, fm, doc):
                    result.notes.append(
                        f"脚注另用分母排除：{unit.unit_id} 中 {fm.group(0)} "
                        f"附近百分比与复算不一致，但脚注已说明。"
                    )
                    continue
                reason = (
                    f"第 {unit.page} 页「{excerpt_of(text, around=fm.group(0), max_len=80)}」："
                    f"{fm.group(1)} ÷ {fm.group(2)} = {computed_pct:.1f}%，"
                    f"但文中标注为 {pm.group(1)}%。"
                    "按文内明示分数可直接复算，数值冲突。"
                )
                result.findings.append(
                    make_finding(
                        direction=DIRECTION_AI04,
                        local_id=self._next_local_id("P"),
                        rule_id="AI04-CALC-PCT",
                        severity=SEVERITY_ERROR,
                        category="计算错误",
                        min_tier="relaxed",
                        source=make_source(
                            page=unit.page,
                            line=unit.line_start,
                            excerpt=excerpt_of(text, around=fm.group(0), max_len=100),
                            unit_id=unit.unit_id,
                            section=unit.section,
                            locator=unit.kind,
                        ),
                        reason=reason,
                        model_consult=self.model.status_for("calc_confirm"),
                    )
                )
                result.findings[-1]["source"]["offset"] = fm.start()

    def _footnote_alt_denominator(
        self,
        unit: TextUnit,
        text: str,
        fm: re.Match,
        doc: DocumentText,
    ) -> bool:
        """检查同页脚注是否说明了另用分母。"""
        for u in doc.units:
            if u.page == unit.page and u.kind == KIND_FOOTNOTE:
                fn_text = u.text
                if re.search(r"(?:分母|基数|另计|不含|排除|以.*为)", fn_text):
                    nums_in_fn = [parse_number(m) for m in _NUMBER_RE.findall(fn_text)]
                    nums_in_fn = [n for n in nums_in_fn if n is not None]
                    if any(abs(n - parse_number(fm.group(2))) < 0.01 for n in nums_in_fn):
                        return True
        return False

    # -- 3. 变化率校验 ---------------------------------------------------------

    def _zero_base(self, unit, match, result):
        source = unit.to_source(excerpt=excerpt_of(unit.text, around=match.group(), max_len=110))
        source["offset"] = match.start()
        result.findings.append(make_finding(
            direction=DIRECTION_AI04, local_id=self._next_local_id("Z"),
            rule_id="AI04-ZERO-BASE", severity=SEVERITY_ERROR, category="计算错误",
            min_tier="relaxed", source=source,
            reason=(f"原句给出了 {match.group(5)}% 的变化率，但基数为 0。"
                    "常规变化率公式的分母为零，无法用该公式得到一个有限百分比。"),
        ))

    def _check_change_rate_in_text(self, doc: DocumentText, result: CheckResult) -> None:
        """检查文中"A 降至 B，降幅/升幅 C%"的复算冲突。

        支持模式：
        - "从 100 kWh 降至 80 kWh，降幅为 25%"
        - "从 1 月的 100 kWh 降至 6 月的 80 kWh，降幅为 25%"
        - "100 较 80 降低了 25%"
        """
        # 模式1：从/由 [限定] X [单位] 降至/升至 [限定] Y [单位]，降幅/升幅 C%
        # 允许 X 和 Y 前有"1 月的"等时间限定词
        change_pattern = re.compile(
            r"(?:从|由)\s*(?:第?\d+\s*(?:年|月|日|周|季度|天|期)\s*的?\s*)?(\d[\d,]*\.?\d*)\s*([^\d，,。；;\s]{0,8})\s*"
            r"(?:降至|减少至|降到|升至|增加到|升高至|增长至|减少到|上升到|减少至)\s*"
            r"(?:第?\d+\s*(?:年|月|日|周|季度|天|期)\s*的?\s*)?(\d[\d,]*\.?\d*)\s*([^\d，,。；;\s]{0,8})"
            r"[，,。；;\s]*"
            r"(?:降幅|升幅|变化率|下降率|减少率|增长率|涨幅)\s*(?:为|是|达|约)?\s*"
            r"(\d[\d,]*\.?\d*)\s*\\?[%％]"
        )
        # 模式2：A 较/比 B 降低了/上升了 C%
        decrease_pattern = re.compile(
            r"(\d[\d,]*\.?\d*)\s*([^\d，,。；;]{0,10})\s*(?:较|比)\s*(\d[\d,]*\.?\d*)\s*([^\d，,。；;]{0,10})\s*"
            r"(?:降低|减少|下降|上升|增加|增长)\s*(?:了)?\s*(\d[\d,]*\.?\d*)\s*\\?[%％]"
        )

        reported_spans: set[int] = set()  # 避免重复报告

        for unit in doc.units:
            if unit.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE):
                continue
            text = unit.text

            for m in change_pattern.finditer(text):
                span_key = hash((unit.unit_id, m.start()))
                if span_key in reported_spans:
                    continue
                from_val = parse_number(m.group(1))
                to_val = parse_number(m.group(3))
                displayed_pct = parse_number(m.group(5))
                display_str = m.group(5)
                if from_val is None or to_val is None or displayed_pct is None:
                    continue
                if from_val == 0:
                    self._zero_base(unit, m, result)
                    continue
                if to_val < from_val:
                    computed_pct = (from_val - to_val) / from_val * 100.0
                else:
                    computed_pct = (to_val - from_val) / from_val * 100.0

                if within_rounding_tolerance(computed_pct, displayed_pct, display_str):
                    continue

                reported_spans.add(span_key)
                reason = (
                    f"第 {unit.page} 页「{excerpt_of(text, around=m.group(0), max_len=80)}」："
                    f"从 {m.group(1)} 变至 {m.group(3)}，变化幅度为 "
                    f"{format_number(abs(from_val - to_val))} ÷ {format_number(from_val)} = "
                    f"{computed_pct:.1f}%，但文中标注为 {m.group(5)}%。"
                    "文内可直接复算，数值冲突。"
                )
                result.findings.append(
                    make_finding(
                        direction=DIRECTION_AI04,
                        local_id=self._next_local_id("C"),
                        rule_id="AI04-CALC-CHANGE",
                        severity=SEVERITY_ERROR,
                        category="计算错误",
                        min_tier="relaxed",
                        source=make_source(
                            page=unit.page,
                            line=unit.line_start,
                            excerpt=excerpt_of(text, around=m.group(0), max_len=100),
                            unit_id=unit.unit_id,
                            section=unit.section,
                            locator=unit.kind,
                        ),
                        reason=reason,
                        model_consult=self.model.status_for("calc_confirm"),
                    )
                )

            for m in decrease_pattern.finditer(text):
                span_key = hash((unit.unit_id, m.start()))
                if span_key in reported_spans:
                    continue
                a_val = parse_number(m.group(1))
                b_val = parse_number(m.group(3))
                displayed_pct = parse_number(m.group(5))
                display_str = m.group(5)
                if a_val is None or b_val is None or displayed_pct is None:
                    continue
                if b_val == 0:
                    self._zero_base(unit, m, result)
                    continue
                if a_val < b_val:
                    computed_pct = (b_val - a_val) / b_val * 100.0
                else:
                    computed_pct = (a_val - b_val) / b_val * 100.0

                if within_rounding_tolerance(computed_pct, displayed_pct, display_str):
                    continue

                reported_spans.add(span_key)
                reason = (
                    f"第 {unit.page} 页「{excerpt_of(text, around=m.group(0), max_len=80)}」："
                    f"{m.group(1)} 较 {m.group(3)} 变化，变化幅度为 "
                    f"{format_number(abs(a_val - b_val))} ÷ {format_number(b_val)} = "
                    f"{computed_pct:.1f}%，但文中标注为 {m.group(5)}%。"
                    "文内可直接复算，数值冲突。"
                )
                result.findings.append(
                    make_finding(
                        direction=DIRECTION_AI04,
                        local_id=self._next_local_id("C"),
                        rule_id="AI04-CALC-CHANGE",
                        severity=SEVERITY_ERROR,
                        category="计算错误",
                        min_tier="relaxed",
                        source=make_source(
                            page=unit.page,
                            line=unit.line_start,
                            excerpt=excerpt_of(text, around=m.group(0), max_len=100),
                            unit_id=unit.unit_id,
                            section=unit.section,
                            locator=unit.kind,
                        ),
                        reason=reason,
                        model_consult=self.model.status_for("calc_confirm"),
                    )
                )

    # -- 4. 跨位置人数矛盾 ------------------------------------------------------

    def _check_cross_person_values(self, doc: DocumentText, result: CheckResult, tables=()) -> None:
        """核对同一指标在摘要与正文/附录中的人数是否一致。

        收敛规则（AI14 §5.3-1 缺陷修复）：同一指标出现多个不同数值时，
        不再两两配对爆炸（C(n,2) 条），而是收敛为一条：
        - 恰有两个不同数值：报一条两端冲突（保留原行为）。
        - 三个及以上不同数值：报一条「极端两端 + 中间值清单」的收敛
          Error，并在 notes 登记口径链（筛选/入组/采样/分析集可能不同），
          交 AI07 合并与专家复核。避免把不同口径（筛选人数/入组人数/
          分析集人数）的合理并存误报为多条矛盾。
        """
        claims = extract_person_claims(doc)
        # A labeled total is independent evidence, even if it agrees with
        # one of two contradictory narrative numbers. Never use an unrelated
        # numerical column or add a subgroup subtotal to the whole population.
        for table in tables:
            totals = [(n,r) for n,r in enumerate(table.rows,1)
                      if r and re.fullmatch(r"(?:合计|总计|总合|total)",r[0].strip(),re.I)]
            if len(totals)!=1 or re.search(r"第[一二三四五六七八九十\d]+期|队列|亚组|年度|基线|随访",table.caption):
                continue
            n, row = totals[0]
            for col,title in enumerate(table.header):
                m = re.fullmatch(r"有效样本(?:数|量)?\s*[（(]\s*([台人例名位栋])\s*[）)]",title.strip())
                if not m or col>=len(row) or (n,col) not in table.cell_ids:
                    continue
                matching = [c for c in claims if c.metric_key=="有效样本" and c.unit==m[1] and not c.scope]
                if not matching or not re.fullmatch(r"\d{1,12}|\d{1,3}(?:,\d{3})+",row[col]):
                    continue
                claims.append(NumericClaim(
                    value=float(row[col].replace(",","")),unit=m[1],context=row[col],
                    page=table.page,unit_id=table.cell_ids[n,col],locator="table_cell",
                    is_person=True,metric_key="有效样本",
                ))
        if len(claims) < 2:
            return

        by_metric: dict[tuple[str, tuple[str, ...]], list[NumericClaim]] = {}
        for c in claims:
            if not c.metric_key:
                continue
            by_metric.setdefault((c.metric_key, c.scope), []).append(c)

        for (metric, _scope), group in by_metric.items():
            if len(group) < 2:
                continue
            # 按数值去重，保留每个数值的首次出现（用于定位）。
            value_to_claims: dict[float, list[NumericClaim]] = {}
            for c in group:
                value_to_claims.setdefault(c.value, []).append(c)
            distinct_values = sorted(value_to_claims.keys())
            if len(distinct_values) <= 1:
                continue

            if len(distinct_values) == 2:
                # 两端冲突：保留原两条配对行为（一条 Error）。
                self._emit_pairwise_conflict(
                    metric, value_to_claims[distinct_values[0]],
                    value_to_claims[distinct_values[1]], result,
                )
            else:
                # 多值收敛：一条 Error（极端两端 + 中间值清单）。
                self._emit_converged_conflict(
                    metric, value_to_claims, distinct_values, result,
                )
            scope=[k for k in _scope if k not in ("人数","台","栋")]
            if scope:
                for ref in (result.findings[-1]["source"],*result.findings[-1]["related"]):
                    ref["countScope"]=scope

    def _emit_pairwise_conflict(
        self,
        metric: str,
        claims_a: list[NumericClaim],
        claims_b: list[NumericClaim],
        result: CheckResult,
    ) -> None:
        """两个数值冲突：报一条 Error（取各自首个定位）。"""
        a = claims_a[0]
        b = claims_b[0]
        all_claims = claims_a + claims_b
        a = min(all_claims, key=lambda c: (
            not bool(ABSTRACT_SECTION_RE.match(c.section or "")), c.locator=="table_cell", c.page
        ))
        others = sorted((c for c in all_claims if c is not a),
                        key=lambda c:(c.locator=="table_cell",c.page))
        b = next(c for c in others if c.value!=a.value)
        reason = (
            f"「{metric}」在文中出现不同数值："
            f"第 {a.page} 页记为 {a.value:g} {a.unit}，"
            f"第 {b.page} 页记为 {b.value:g} {b.unit}。"
            f"同一指标、同一口径下数值矛盾，文内可直接核对。"
        )
        if a.unit != b.unit and (a.unit in ("台","栋") or b.unit in ("台","栋")):
            reason = (f"「{metric}」第 {a.page} 页记为 {a.value:g} {a.unit}，"
                      f"第 {b.page} 页记为 {b.value:g} {b.unit}，"
                      "同一指标的计数单位与所列数量均不一致，请核对统计对象。")
        result.findings.append(
            make_finding(
                direction=DIRECTION_AI04,
                local_id=self._next_local_id("X"),
                rule_id="AI04-CROSS-VALUE",
                severity=SEVERITY_ERROR,
                category="前后矛盾",
                min_tier="relaxed",
                source=make_source(
                    page=a.page,
                    excerpt=a.context,
                    unit_id=a.unit_id,
                    section=a.section,
                    locator=a.locator,
                    note=f"{metric}={a.value:g}",
                ),
                related=[make_source(
                    page=ref.page,excerpt=ref.context,unit_id=ref.unit_id,
                    section=ref.section,locator=ref.locator,note=f"{metric}={ref.value:g}",
                ) for ref in others],
                reason=reason,
                model_consult=self.model.status_for("cross_confirm"),
            )
        )

    def _emit_converged_conflict(
        self,
        metric: str,
        value_to_claims: dict[float, list[NumericClaim]],
        distinct_values: list[float],
        result: CheckResult,
    ) -> None:
        """同指标多值收敛：一条 Error（极端两端 + 中间值清单）。

        主位置取最小值，related 取最大值，中间值写入 reason 与 notes。
        避免 C(n,2) 两两爆炸，也避免把不同口径的合理并存拆成多条。
        """
        min_val = distinct_values[0]
        max_val = distinct_values[-1]
        a = value_to_claims[min_val][0]
        b = value_to_claims[max_val][0]
        intermediate = distinct_values[1:-1]

        reason = (
            f"「{metric}」在文中出现多个不同数值，收敛为一条核对："
            f"最小第 {a.page} 页记为 {min_val:g} {a.unit}，"
            f"最大第 {b.page} 页记为 {max_val:g} {b.unit}。"
        )
        if intermediate:
            inter_desc = "、".join(f"{v:g}" for v in intermediate)
            reason += f"中间值 {inter_desc} 亦出现。"
        reason += (
            "同一指标多值可能源于口径链（筛选/入组/采样/分析集）不同，"
            "需核实是否同一口径；若口径一致则文内直接矛盾。"
        )

        # 中间值各位置作为附加对照证据保留。
        related = [make_source(
            page=b.page,
            excerpt=b.context,
            unit_id=b.unit_id,
            section=b.section,
            locator=b.locator,
            note=f"{metric}={max_val:g}",
        )]
        for v in intermediate:
            c = value_to_claims[v][0]
            related.append(make_source(
                page=c.page,
                excerpt=c.context,
                unit_id=c.unit_id,
                section=c.section,
                locator=c.locator,
                note=f"{metric}={v:g}",
            ))

        result.findings.append(
            make_finding(
                direction=DIRECTION_AI04,
                local_id=self._next_local_id("X"),
                rule_id="AI04-CROSS-VALUE",
                severity=SEVERITY_ERROR,
                category="前后矛盾",
                min_tier="relaxed",
                source=make_source(
                    page=a.page,
                    excerpt=a.context,
                    unit_id=a.unit_id,
                    section=a.section,
                    locator=a.locator,
                    note=f"{metric}={min_val:g}",
                ),
                related=related,
                reason=reason,
                model_consult=self.model.status_for("cross_confirm"),
            )
        )
        # 登记口径链提示，交 AI07 合并与专家复核。
        result.notes.append(
            f"「{metric}」多值收敛：共 {len(distinct_values)} 个不同数值"
            f"（{('、'.join(f'{v:g}' for v in distinct_values))}），"
            "已收敛为一条，口径链（筛选/入组/采样/分析集）待核实。"
        )

    # -- 5. 人数与观测数区分 ----------------------------------------------------

    def _check_person_vs_obs(self, doc: DocumentText, result: CheckResult) -> None:
        """人数与观测数口径区分：明确标注为不同口径时不混报。"""
        obs_claims = extract_obs_claims(doc)
        if not obs_claims:
            return
        for oc in obs_claims:
            result.notes.append(
                f"观测/记录数口径排除：{oc.unit_id}（P{oc.page}）"
                f"「{oc.context[:40]}」为观测数 {oc.value:g} {oc.unit}，"
                "不与人数混为一条冲突。"
            )
