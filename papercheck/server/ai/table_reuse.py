"""I02：核对单表内不同独立队列在连续实测时点上的数据重合。"""

from __future__ import annotations

from decimal import Decimal
from itertools import combinations
import re

from .ai04_numeric import ParsedTable
from .findings import CheckResult, SEVERITY_WARNING, make_finding, make_source
from .units import DocumentText, KIND_TABLE_CAPTION, KIND_TABLE_ROW


_MIN_POINTS = 3
_INDEPENDENT = re.compile(
    r"独立.{0,7}(队列|人群|组)|(?:队列|人群|组).{0,7}(?:相互独立|互不重叠)|"
    r"independent\s+(?:cohorts?|groups?)", re.I
)
_MEASURED = re.compile(r"实测|观测|测定浓度|实采|observed|measured", re.I)
_EXPLAINED = re.compile(
    r"共用|共享|同一(?:批|组)?(?:对照|数据|来源|队列)|重复引用|重复解析|合并单元格|"
    r"四舍五入|舍入|取整|显示精度|保留.{0,6}位|统一填充|填补|插补|替代值|BLO?Q|LLOQ|低于定量下限|"
    r"(?<!非)固定(?:的)?(?:采样|取样|时间|时点)|(?:相同|同一)给药方案|计划采样|名义时间|"
    r"shared control|rounded|imputed|nominal time", re.I
)
_OTHER_METRIC = re.compile(r"预测|模拟|剂量|给药量|频次|编号|人数|时间|时刻|时点|模板|predicted|dose|time|simulated", re.I)
_UNIT = re.compile(r"(?:[pnumμµ]?g|[nmuμµ]?mol)\s*/\s*(?:[mμµu]?l)", re.I)
_GROUP = re.compile(r"队列|组|人群|cohort|group|^(?:[甲乙丙丁戊己庚辛壬癸A-Z]|\d+)$", re.I)
_TIME = re.compile(r"(?:[tT]\s*=?\s*)?(\d+(?:\.\d+)?)\s*(h|hr|min|d|小时|分钟|天)?", re.I)
_DECIMAL = re.compile(r"\d+\.\d{2,}")


def _context(doc: DocumentText, table: ParsedTable) -> str:
    """优先使用本表的题注、引文及邻近说明，避免其他表的例外条件串入。"""
    caption = table.caption or ""
    title = re.search(r"(?:表|Table)\s*(\d+(?:[-.]\d+)?)", caption, re.I)
    table_no = title[1] if title else str(table.source_table_no or "")
    notes = [caption, *table.header]
    units = [u for u in doc.units if u.kind != KIND_TABLE_ROW and not u.unread]
    caption_index = next((i for i, unit in enumerate(units) if unit.unit_id == table.unit_id), None)
    for i, unit in enumerate(units):
        refs = re.findall(r"(?:表|Table)\s*(\d+(?:[-.]\d+)?)", unit.text, re.I)
        if refs and table_no in refs:
            notes.append(unit.text)
        if unit.page != table.page or unit.kind == KIND_TABLE_CAPTION:
            continue
        if refs and table_no not in refs:
            continue
        if caption_index is None or abs(i - caption_index) <= 2:
            notes.append(unit.text)
    return " ".join(notes)


def _time(cell: str) -> tuple[Decimal, str] | None:
    match = _TIME.fullmatch(cell.strip())
    return (Decimal(match[1]), (match[2] or "").lower()) if match else None


def _value(text: str) -> Decimal | None:
    # 整数、极低显示精度、BLQ 和替代记号均不足以判断重复。
    if not _DECIMAL.fullmatch(text):
        return None
    value = Decimal(text)
    return value if value > 0 else None


def _group(label: str) -> tuple[str, str] | None:
    unit = _UNIT.search(label)
    clean = re.sub(r"[（(].*?[)）]", "", label).strip()
    if not _GROUP.search(clean) or _OTHER_METRIC.search(label):
        return None
    normalized = re.sub(r"\s+", "", unit[0].replace("µ", "μ")).lower() if unit else ""
    return clean.casefold(), normalized


def _runs(left, right, times, explicit_irregular):
    """逐点比较显示值与精度。无效、缺失或错位的行会截断当前连续段。"""
    start = 0
    for i in range(len(times) + 1):
        if i < len(times) and times[i] is not None and left[i] is not None and (
            left[i] == right[i] and left[i].as_tuple().exponent == right[i].as_tuple().exponent
        ):
            continue
        if i - start >= _MIN_POINTS and len(set(left[start:i])) >= _MIN_POINTS:
            block = times[start:i]
            intervals = {b[0] - a[0] for a, b in zip(block, block[1:])}
            if (len({time[1] for time in block}) == 1 and min(intervals) > 0
                    and (len(intervals) > 1 or explicit_irregular)):
                yield start, i
        start = i + 1


def _cell(table: ParsedTable, row: int, col: int) -> dict:
    loc = table.cell_ids[row, col]
    return dict(make_source(page=table.page, unit_id=loc, locator="table_cell",
                            excerpt=table.rows[row - 1][col]),
                locationId=loc, tableNo=table.source_table_no, row=row, col=col)


def _explained(context: str) -> bool:
    for match in _EXPLAINED.finditer(context):
        before = re.split(r"[\n。；，;,]",context[:match.start()])[-1][-18:]
        if not re.search(r"未曾?|不(?:存在|是|曾)?|无须|没有|并非|非固定|\b(?:no|not|without)\b",
                         before,re.I):
            return True
    return False


def check_table_reuse(doc: DocumentText, tables: list[ParsedTable]) -> CheckResult:
    """双方均须有可回查的原始单元格，只作 Warning。"""
    result = CheckResult("AI13")
    seen = set()
    for table in tables:
        if not table.rows or not table.header or not table.cell_ids:
            continue
        matrix = [table.header, *table.rows]
        if any(len(row) != len(table.header) for row in table.rows):
            continue
        context = _context(doc, table)
        if _explained(context):
            continue
        # 统一为“每组一条序列”，保留对应原行、原列。时间轴自身永远不参与比较。
        for column_groups in (True, False):
            series = list(zip(*matrix)) if column_groups else matrix
            labels = series[0][1:]
            names = [row[0] for row in series[1:]]
            scope = context + " " + " ".join(names)
            if (len(labels) < _MIN_POINTS or not _INDEPENDENT.search(scope)
                    or not _MEASURED.search(scope) or _explained(scope)):
                continue
            times = [_time(t) for t in labels]
            if sum(t is not None for t in times) < _MIN_POINTS:
                continue
            groups = []
            for i, row in enumerate(series[1:], 1):
                label = _group(row[0])
                if label:
                    groups.append((i, label, [_value(val.strip()) for val in row[1:]]))
            for (a, name_a, left), (b, name_b, right) in combinations(groups, 2):
                if name_a[0] == name_b[0] or name_a[1] != name_b[1]:
                    continue
                for start, stop in _runs(left, right, times, "非固定" in context):
                    coords = [(k + 1, g) if column_groups else (g, k + 1)
                              for k in range(start, stop) for g in (a, b)]
                    anchors = [table.cell_ids.get(c) for c in coords]
                    if not all(anchors) or len(set(anchors)) != len(anchors):
                        continue
                    key = tuple(anchors)
                    if key in seen:
                        continue
                    seen.add(key)
                    group_axis, range_axis = ("列", "行") if column_groups else ("行", "列")
                    span = f"第 {start+2}–{stop+1} {range_axis}"
                    pairs = [f"{labels[k]} 时为 {series[a][k+1]}" for k in range(start, min(stop, start+6))]
                    examples = "、".join(pairs) + ("等" if stop-start > 6 else "")
                    result.findings.append(make_finding(
                        direction="AI13", rule_id="AI13-I02-TABLE-REUSE",
                        local_id=f"AI13-I02-{len(result.findings)+1:03d}",
                        severity=SEVERITY_WARNING, category="I02", min_tier="standard",
                        source=_cell(table, *coords[0]), related=[_cell(table, *coords[1])],
                        reason=(f"{table.caption} 中第 {a+1} {group_axis}「{series[a][0]}」和"
                                f"第 {b+1} {group_axis}「{series[b][0]}」在{span}连续 {stop-start} 个"
                                f"时点的实测值相同（{examples}）。请核对两组数据的来源及共用情况。"),
                    ))
    return result
