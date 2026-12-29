"""AI05　图形、题注及趋势核查（G-FIG，R11）。

核对图题声明的对象/单位与图内标注/坐标轴是否一致；核对正文趋势
描述与图内曲线/表格数据走势是否冲突；核对图号缺号；受限区域记入
覆盖说明。图内标注来自本机解析索引，并沿用定位服务的证据锚点。

检查规则（对齐 AI01 清单 G-FIG 及临床药理审查规则 C03、I01）：

1. 图题-正文对象冲突（AI05-CAPTION-OBJECT）：图题声明的对象（如
   "用水量"）与正文明确表述的对象（如"用电量"）矛盾时列 Error。
   例：图 1 标题写"月用水量变化"，但正文写"园区合计用电量逐月下降"。
2. 图题-图内标注单位冲突（AI05-CAPTION-UNIT）：独立读取原图坐标轴标注，
   与图题声明的对象或单位矛盾时列 Error。同一冲突保留图题、图内及正文证据。
   例：图题写"月用水量"，纵轴标注为"用电量(kWh)"。
3. 趋势-正文冲突（AI05-TREND-CONFLICT）：正文描述"逐月下降"等趋势，
   但图内或表格数据显示反向变化时列 Error。总体下降允许中途回升
   （区分单调性与首尾方向）；"逐月/持续/逐渐下降"类要求单调，中途
   回升即冲突，reason 中指明回升线段（如"3 月至 4 月从约 9,600 回升
   至约 10,200"）。同一趋势声明命中多个互斥关键词时只报一次。
4. 图号缺号（AI05-FIG-GAP）：图号序列不连续时列 Warning。与 AI03
   引用缺项互补——AI03 查"引用了不存在的图号"，AI05 查"图号序列
   本身缺号"。
5. 图形趋势受限（记入 notes，不生成 finding）：仅有图题可读、图形
   内容无法提取（无表格数据佐证、无视觉模型）时记入 notes，由 AI08
   补查。
6. I01 曲线疑似复用线索（记入 notes）：同一图相关表格中出现多个
   独立标注的系列时记录线索，供 AI13 做正式复用筛查。本检查器只做
   线索记录，不做复用判定，不生成 finding。

输出候选 findings（无 id，BE07 统一分配）；直接可证的对象矛盾和
趋势冲突为 Error / relaxed。最终分级由 AI07 裁定。

数据来源：
- 图题：DocumentText 的 KIND_FIGURE_CAPTION 单元
- 正文趋势：KIND_PARAGRAPH / KIND_FOOTNOTE 单元中引用图号的句子
- 表格数据：BE03 索引 JSON 的 tables[].data 或 DocumentText 的
  table_caption + table_row 解析
- 受限区域：BE03 索引 pages[].status（restricted/failed）或
  DocumentText 的 unread 单元
- 图内坐标与原字：PDF 和 DOCX 的 pages[].figures[].visual.axisLabels
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from .findings import (
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    CheckResult,
    make_finding,
    make_source,
)
from .model_hook import ModelConsult, coerce_model
from ..caption_role import FIGURE_CITATION, display_number
from .rules import excerpt_of
from .units import (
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

DIRECTION_AI05 = "AI05"

# ---------------------------------------------------------------------------
# 模型复核请求类型（预留，供 AI14/BE01 联调时登记）
# ---------------------------------------------------------------------------

CONSULT_KIND_FIGURE_CONFIRM = "figure_confirm"  # 图内标注/走势确认
CONSULT_KIND_AXIS_CONFIRM = "axis_confirm"  # 坐标轴标注确认
CONSULT_KIND_TREND_CONFIRM = "trend_confirm"  # 曲线走势确认

# ---------------------------------------------------------------------------
# 指标关键词与单位模式
# ---------------------------------------------------------------------------

# 指标名词对：互斥对象（不应在同一图/正文中混用）。无序对，每对列一次。
_CONFLICTING_METRIC_PAIRS: tuple[tuple[str, str], ...] = (
    ("用水量", "用电量"),
    ("药浓度", "血药浓度"),
    ("峰浓度", "谷浓度"),
    ("预测值", "实测值"),
)

# 单位关键词：从文本中提取已知单位。
_UNIT_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("kWh", re.compile(r"kWh|kwh|千瓦时|度电")),
    ("m³", re.compile(r"m³|m3|立方米|吨|t\b")),
    ("μg/mL", re.compile(r"μg/mL|ug/mL|微克/毫升")),
    ("ng/mL", re.compile(r"ng/mL|纳克/毫升")),
    ("mg/mL", re.compile(r"mg/mL|毫克/毫升")),
    ("AUC", re.compile(r"AUC|曲线下面积")),
    ("Cmax", re.compile(r"Cmax|峰浓度")),
    ("mg", re.compile(r"mg\b|毫克")),
    ("kg", re.compile(r"kg\b|千克|公斤")),
)

# 趋势描述模式。trend_type 取互斥族名：单调下降/单调上升/总体下降/
# 总体上升/先升后降/先降后升（判定逻辑见 FigureChecker._is_trend_conflict）。
_TREND_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("单调下降", re.compile(r"逐月下降|逐月递减|持续下降|持续递减|一直下降|逐渐下降|逐渐递减|缓慢下降|缓慢递减|steadily\s+decreas", re.IGNORECASE)),
    ("单调上升", re.compile(r"逐月上升|逐月递增|持续上升|持续递增|一直上升|逐渐上升|逐渐递增|缓慢上升|缓慢递增|steadily\s+increas", re.IGNORECASE)),
    ("总体下降", re.compile(r"总体下降|整体下降|总体趋势下降|总体呈下降")),
    ("总体上升", re.compile(r"总体上升|整体上升|总体趋势上升|总体呈上升")),
    ("先升后降", re.compile(r"先升后降|先增后减|先上升后下降")),
    ("先降后升", re.compile(r"先降后升|先减后增|先下降后上升")),
)

# 月份模式。
_MONTH_RE = re.compile(r"(\d{1,2})\s*月")

# Compare indicators within a family. Multiple named measures and convertible
# scales (e.g. MWh vs kWh) need additional information to establish a conflict.
_AXIS_FAMILIES = (
    (r"用水量|耗水量|立方米|(?<![a-z])m[³3](?![a-z])",
     r"用电量|耗电量|电能|千瓦时|(?<![a-z])[kmg]?wh(?![a-z])"),
    (r"(?<![a-z])AUC(?![a-z])|曲线下面积",
     r"(?<![a-z])Cmax(?![a-z])|峰浓度",
     r"(?<![a-z])Cmin(?![a-z])|谷浓度",
     r"(?<![a-z])Tmax(?![a-z])|达峰时间"),
)


def _vertical_conflict(caption: str, axis: str) -> str:
    if re.search(r"双轴|次坐标轴|左轴|右轴|比值|比率|之比", caption):
        return ""
    for family in _AXIS_FAMILIES:
        title = {i: m.group() for i, pat in enumerate(family) if (m := re.search(pat, caption, re.I))}
        labels = {i for i, pat in enumerate(family) if re.search(pat, axis, re.I)}
        if len(title) == len(labels) == 1 and labels.isdisjoint(title):
            return next(iter(title.values()))
    return ""


# ---------------------------------------------------------------------------
# 图题数据结构
# ---------------------------------------------------------------------------

@dataclass
class FigureCaption:
    """从 DocumentText 提取的图题信息。"""
    unit: TextUnit
    number: int | str  # 单一数字或带章节层级的印刷图号
    raw_text: str
    # 从图题文本推断的对象关键词
    claimed_objects: list[str] = field(default_factory=list)
    # 从图题文本推断的单位关键词
    claimed_units: list[str] = field(default_factory=list)

    @property
    def page(self) -> int:
        return self.unit.page

    @property
    def unit_id(self) -> str:
        return self.unit.unit_id


@dataclass
class TrendClaim:
    """从正文提取的趋势声明。"""
    unit: TextUnit
    trend_type: str  # "逐月下降" / "逐月上升" 等
    figure_ref: int | str  # 引用的图号
    raw_text: str
    match_text: str  # 匹配到的趋势描述


@dataclass
class FigureDataPoint:
    """从表格数据提取的图数据点（用于趋势推断）。"""
    month: int
    value: float
    series: str = ""  # 系列名（楼栋等）
    row_label: str = ""  # 行标签


@dataclass
class FigureEvidence:
    """一张图的全部可用证据。"""
    caption: FigureCaption
    # 正文中引用该图的段落
    referencing_units: list[TextUnit] = field(default_factory=list)
    # 图附近的表格数据（同页或相邻页的表格）
    nearby_tables: list[list[list[str]]] = field(default_factory=list)
    # 仅使用已解析的图片及独立可回查的坐标轴文字。
    axis_labels: list[dict[str, Any]] = field(default_factory=list)
    visual_gap: str = ""
    page_image_path: str = ""
    # 是否受限（图形内容不可读）
    restricted: bool = False
    restrict_reason: str = ""
    # 正文中的趋势声明
    trend_claims: list[TrendClaim] = field(default_factory=list)
    # 从表格推断的数据走势
    table_data_points: list[FigureDataPoint] = field(default_factory=list)


# ---------------------------------------------------------------------------
# 文本提取工具
# ---------------------------------------------------------------------------

def _extract_units_from_text(text: str) -> list[str]:
    """从文本中提取已知单位关键词。"""
    found: list[str] = []
    for name, pat in _UNIT_PATTERNS:
        if pat.search(text):
            found.append(name)
    return found


def _extract_objects_from_text(text: str) -> list[str]:
    """从文本中提取已知指标对象关键词。"""
    found: list[str] = []
    all_objects = set()
    for a, b in _CONFLICTING_METRIC_PAIRS:
        all_objects.add(a)
        all_objects.add(b)
    # 追加常见指标词
    extra_objects = [
        "用水量", "用电量", "药浓度", "血药浓度", "峰浓度", "谷浓度",
        "预测值", "实测值", "浓度", "剂量", "血药浓度", "尿药量",
        "AUC", "Cmax", "Tmax", "半衰期", "清除率",
    ]
    all_objects.update(extra_objects)
    for obj in all_objects:
        if obj in text:
            found.append(obj)
    return found


def _extract_trend_claims(unit: TextUnit) -> list[TrendClaim]:
    """从段落中提取趋势声明及其引用的图号。

    同一 (trend_type, figure_ref) 只保留首个匹配：一段可同时命中
    「逐月下降」与「总体下降」等多个互斥关键词，各报一次会产生
    指向同一冲突的重复候选（AI07 合并前先去重）。
    """
    claims: list[TrendClaim] = []
    text = unit.text
    # 找图号引用
    fig_refs = [display_number(m[1]) for m in FIGURE_CITATION.finditer(text)]
    if not fig_refs:
        return claims
    seen: set[tuple[str, int]] = set()
    # 找趋势描述
    for trend_type, pat in _TREND_PATTERNS:
        for m in pat.finditer(text):
            for fig_ref in fig_refs:
                key = (trend_type, fig_ref)
                if key in seen:
                    continue
                seen.add(key)
                claims.append(TrendClaim(
                    unit=unit,
                    trend_type=trend_type,
                    figure_ref=fig_ref,
                    raw_text=excerpt_of(text, around=m.group(0), max_len=100),
                    match_text=m.group(0),
                ))
    return claims


def _extract_table_series(
    table_data: list[list[str]],
) -> list[FigureDataPoint]:
    """从表格数据提取系列数据点（用于趋势推断）。

    假设首行为表头，首列为行标签。识别月份列和数值列。
    """
    points: list[FigureDataPoint] = []
    if len(table_data) < 2:
        return points

    # 行序数据（首列逐行为月份标签，如「月份 | 月用电量」）优先判定：
    # 数据行首列含「N 月」且次列可解析为数值。
    row_points: list[FigureDataPoint] = []
    for row in table_data[1:]:
        if not row:
            continue
        label_cell = row[0]
        m = _MONTH_RE.search(label_cell)
        if not m:
            continue
        value = _parse_number(row[1]) if len(row) > 1 else None
        if value is not None:
            row_points.append(FigureDataPoint(
                month=int(m.group(1)),
                value=value,
                series=label_cell.strip(),
                row_label=label_cell.strip(),
            ))
    if len(row_points) >= 2:
        return row_points

    # 列式数据（表头为月份列，如「楼栋 | 1 月(kWh) | 6 月(kWh)」）：
    # 每数据行为一个系列，按月份列取值。
    header = table_data[0]
    month_cols: list[tuple[int, int]] = []  # (col_idx, month_num)
    for col_idx, cell in enumerate(header):
        if "月" not in cell:
            continue
        m = _MONTH_RE.search(cell)
        if m:
            month_cols.append((col_idx, int(m.group(1))))

    if not month_cols:
        return points

    for row in table_data[1:]:
        row_label = row[0] if row else ""
        for col_idx, month in month_cols:
            if col_idx >= len(row):
                continue
            val = _parse_number(row[col_idx])
            if val is not None:
                points.append(FigureDataPoint(
                    month=month,
                    value=val,
                    series=row_label,
                    row_label=row_label,
                ))
    return points


def _parse_number(s: str) -> float | None:
    """解析数字字符串（含千分位逗号）。"""
    s = s.strip().replace(",", "").replace("，", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _analyze_trend_from_points(
    points: list[FigureDataPoint],
) -> dict[str, Any]:
    """从数据点分析走势。

    返回 {"first": float, "last": float, "direction": str,
          "reversals": list[dict], "is_monotonic": bool,
          "monotonic_dir": str|None, "upward_reversals": int,
          "downward_reversals": int}

    upward_reversals / downward_reversals 为回升/回落线段数，供
    「逐月/持续」类单调声明判定冲突（首尾方向一致但中途反向即冲突）。
    """
    if len(points) < 2:
        return {"error": "数据点不足"}

    # 按月排序
    sorted_pts = sorted(points, key=lambda p: p.month)
    values = [(p.month, p.value) for p in sorted_pts]

    first_val = values[0][1]
    last_val = values[-1][1]

    if last_val < first_val:
        direction = "下降"
    elif last_val > first_val:
        direction = "上升"
    else:
        direction = "持平"

    # 检测回升/回落
    reversals: list[dict[str, Any]] = []
    upward_count = 0
    downward_count = 0
    for i in range(1, len(values)):
        prev_m, prev_v = values[i - 1]
        cur_m, cur_v = values[i]
        if cur_v > prev_v:
            upward_count += 1
            reversals.append({
                "from_month": prev_m,
                "to_month": cur_m,
                "from_value": prev_v,
                "to_value": cur_v,
                "direction": "回升",
            })
        if cur_v < prev_v:
            downward_count += 1
            reversals.append({
                "from_month": prev_m,
                "to_month": cur_m,
                "from_value": prev_v,
                "to_value": cur_v,
                "direction": "回落",
            })

    mono_dir = None
    if upward_count == 0:
        mono_dir = "单调下降"
    elif downward_count == 0:
        mono_dir = "单调上升"

    return {
        "first": first_val,
        "last": last_val,
        "direction": direction,
        "reversals": reversals,
        "is_monotonic": mono_dir is not None,
        "monotonic_dir": mono_dir,
        "upward_reversals": upward_count,
        "downward_reversals": downward_count,
        "values": values,
    }


# ---------------------------------------------------------------------------
# BE03 索引适配
# ---------------------------------------------------------------------------

def _load_index_pages(index_json_path: str) -> list[dict[str, Any]]:
    """从 BE03 parse-index.json 读取页数据。"""
    from pathlib import Path
    path = Path(index_json_path)
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return []
    return data.get("pages", [])


def _get_table_data_from_index(
    pages: list[dict[str, Any]], page_no: int
) -> list[list[list[str]]]:
    """从索引页数据获取指定页的表格数据列表。"""
    tables: list[list[list[str]]] = []
    for page_data in pages:
        if page_data.get("pageNo") != page_no:
            continue
        for tab in page_data.get("tables", []):
            data = tab.get("data", [])
            if data:
                tables.append(data)
    return tables


def _get_page_image_path(
    pages: list[dict[str, Any]], page_no: int
) -> str:
    """从索引页数据获取指定页的页图路径。"""
    for page_data in pages:
        if page_data.get("pageNo") != page_no:
            continue
        return page_data.get("pageImagePath", "")
    return ""


def _get_restricted_pages(pages: list[dict[str, Any]]) -> set[int]:
    """从索引获取受限页码集合。"""
    restricted: set[int] = set()
    for page_data in pages:
        if page_data.get("status") in ("restricted", "failed"):
            restricted.add(page_data.get("pageNo", 0))
    return restricted


def _tables_from_doc(doc: DocumentText) -> list[tuple[int, list[list[str]]]]:
    """从 DocumentText 解析表格，返回 (页码, 表格数据) 列表。

    表头行可能被 units 分类为 paragraph（行尾带括号单位时不满足
    table_row 判定），故从 table_caption 之后的连续 table_row /
    paragraph 单元中收集数据行，首行为表头。
    """
    from .ai04_numeric import _split_table_row
    from .units import KIND_PARAGRAPH, KIND_TABLE_CAPTION, KIND_TABLE_ROW

    tables: list[tuple[int, list[list[str]]]] = []
    current: list[list[str]] | None = None
    current_page = 0
    in_table = False

    for unit in doc.units:
        if unit.kind == KIND_TABLE_CAPTION:
            if current:
                tables.append((current_page, current))
            current = []
            current_page = unit.page
            in_table = True
        elif in_table and unit.kind in (KIND_TABLE_ROW, KIND_PARAGRAPH):
            cells = _split_table_row(unit.text)
            if cells:
                current.append(cells)
            else:
                # 表内遇到非表格行文（含标点的段落）→ 表格结束
                if current:
                    tables.append((current_page, current))
                current = None
                in_table = False
        else:
            if current:
                tables.append((current_page, current))
            current = None
            in_table = False

    if current:
        tables.append((current_page, current))
    return tables


# ---------------------------------------------------------------------------
# 核心检查器
# ---------------------------------------------------------------------------

class FigureChecker:
    """AI05 检查器。输入 DocumentText + 可选 BE03 索引，输出候选 findings。

    参数：
    - index_json_path: BE03 parse-index.json 路径（可选）。提供时从索引
      读取表格数据、页图路径和受限信息。
    - model: ModelConsult 或 ModelGateway（可选）。视觉通道预留。
    """

    def __init__(
        self,
        *,
        index_json_path: str | None = None,
        model: "ModelConsult | Any | None" = None,
    ) -> None:
        self.index_pages: list[dict[str, Any]] = []
        if index_json_path:
            self.index_pages = _load_index_pages(index_json_path)
        self.model = coerce_model(model)
        self._seq = 0

    # -- 入口 ---------------------------------------------------------------

    def check(self, doc: DocumentText) -> CheckResult:
        result = CheckResult(direction=DIRECTION_AI05)
        self._seq = 0

        captions = self._collect_captions(doc)
        if not captions:
            result.notes.append("未发现图题单元，图形核查范围有限。")
            return result

        # 收集正文中的趋势声明
        trend_claims = self._collect_trend_claims(doc)

        # 收集表格数据
        all_tables = self._collect_tables(doc)

        # 为每张图构建证据
        evidences = self._build_evidences(
            doc, captions, trend_claims, all_tables
        )

        # 执行检查
        self._check_caption_object_conflict(evidences, result)
        self._check_caption_unit_conflict(evidences, result)
        self._check_trend_conflict(evidences, result)
        self._check_figure_gaps(captions, result)
        self._record_restricted(evidences, result)
        self._check_i01_hint(evidences, result)

        return result

    def _next_local_id(self, prefix: str) -> str:
        self._seq += 1
        return f"AI05-{prefix}{self._seq:04d}"

    # -- 收集图题 -----------------------------------------------------------

    def _collect_captions(self, doc: DocumentText) -> list[FigureCaption]:
        captions: list[FigureCaption] = []
        for unit in doc.units:
            if unit.kind != KIND_FIGURE_CAPTION:
                continue
            m = FIGURE_CITATION.search(unit.text)
            if not m:
                continue
            number = display_number(m[1])
            objects = _extract_objects_from_text(unit.text)
            units_found = _extract_units_from_text(unit.text)
            captions.append(FigureCaption(
                unit=unit,
                number=number,
                raw_text=unit.text,
                claimed_objects=objects,
                claimed_units=units_found,
            ))
        return captions

    # -- 收集趋势声明 -------------------------------------------------------

    def _collect_trend_claims(self, doc: DocumentText) -> list[TrendClaim]:
        claims: list[TrendClaim] = []
        for unit in doc.units:
            if unit.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE):
                continue
            claims.extend(_extract_trend_claims(unit))
        return claims

    # -- 收集表格数据 -------------------------------------------------------

    def _collect_tables(
        self, doc: DocumentText
    ) -> dict[int, list[list[list[str]]]]:
        """返回 {页码: [表格数据, ...]}。"""
        tables_by_page: dict[int, list[list[list[str]]]] = {}

        # 从索引读取
        for page_data in self.index_pages:
            page_no = page_data.get("pageNo", 0)
            page_tables = []
            for tab in page_data.get("tables", []):
                data = tab.get("data", [])
                if data:
                    page_tables.append(data)
            if page_tables:
                tables_by_page[page_no] = page_tables

        # 从 DocumentText 解析（如果索引未提供或需要补充）
        if not tables_by_page:
            for page_no, table_data in _tables_from_doc(doc):
                if page_no not in tables_by_page:
                    tables_by_page[page_no] = []
                tables_by_page[page_no].append(table_data)

        return tables_by_page

    # -- 构建证据 -----------------------------------------------------------

    def _build_evidences(
        self,
        doc: DocumentText,
        captions: list[FigureCaption],
        trend_claims: list[TrendClaim],
        tables_by_page: dict[int, list[list[list[str]]]],
    ) -> list[FigureEvidence]:
        restricted_pages = _get_restricted_pages(self.index_pages)
        evidences: list[FigureEvidence] = []

        for cap in captions:
            ev = FigureEvidence(caption=cap)

            # 找引用该图的正文单元
            for unit in doc.units:
                if unit.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE, KIND_HEADING):
                    for m in FIGURE_CITATION.finditer(unit.text):
                        if display_number(m[1]) == cap.number:
                            ev.referencing_units.append(unit)
                            break

            # 找附近表格（同页或相邻页），按页序去重
            for delta in (0, -1, 1):
                page_no = cap.page + delta
                if page_no in tables_by_page:
                    for tdata in tables_by_page[page_no]:
                        if tdata not in ev.nearby_tables:
                            ev.nearby_tables.append(tdata)

            visual = self._visual_for_caption(cap)
            if visual.get("status") == "restricted":
                ev.visual_gap = visual.get("detail") or "图内标签无法核实"
            else:
                ev.axis_labels = [
                    label for label in visual.get("axisLabels", [])
                    if label.get("text") and label.get("locationId") and label.get("bbox")
                ]

            # 页图路径
            ev.page_image_path = _get_page_image_path(
                self.index_pages, cap.page
            )

            if ev.visual_gap:
                ev.restricted = True
                ev.restrict_reason = ev.visual_gap
            elif cap.page in restricted_pages:
                ev.restricted = True
                ev.restrict_reason = "页面状态为 restricted"
            elif cap.unit.unread:
                ev.restricted = True
                ev.restrict_reason = cap.unit.unread_note or "单元标记为不可读"
            elif not ev.axis_labels and not ev.nearby_tables:
                ev.restricted = True
                ev.restrict_reason = "仅有图题可读，未取得可核实的图形或表格证据"

            # 关联趋势声明
            for tc in trend_claims:
                if tc.figure_ref == cap.number:
                    ev.trend_claims.append(tc)

            # 从表格推断数据走势
            for tdata in ev.nearby_tables:
                points = _extract_table_series(tdata)
                ev.table_data_points.extend(points)

            evidences.append(ev)

        return evidences

    def _visual_for_caption(self, cap: FigureCaption) -> dict:
        """Require the same page, exact caption and physical line or paragraph."""
        matches = [
            fig.get("visual") or {}
            for page in self.index_pages if page.get("pageNo") == cap.page
            for fig in page.get("figures", [])
            if fig.get("caption", "").strip() == cap.raw_text
            and fig.get("captionLineNo", fig.get("paragraphNo")) == cap.unit.line_start
        ]
        return matches[0] if len(matches) == 1 else {}

    # -- 1. 图题-正文对象冲突 ------------------------------------------------

    def _check_caption_object_conflict(
        self, evidences: list[FigureEvidence], result: CheckResult
    ) -> None:
        """图题声明的对象与正文明确表述的对象矛盾 → Error。

        例：图题写"月用水量变化"，正文写"园区合计用电量逐月下降"。
        """
        for ev in evidences:
            cap = ev.caption
            if not cap.claimed_objects:
                continue

            # 收集正文中引用该图的段落里的对象关键词
            text_objects: list[str] = []
            for ref_unit in ev.referencing_units:
                text_objects.extend(_extract_objects_from_text(ref_unit.text))

            if not text_objects:
                continue

            # 检查互斥对（无序对，每对只判一次；两分支只是 A/B 方向互换）
            seen_pairs: set[frozenset[str]] = set()
            for obj_a, obj_b in _CONFLICTING_METRIC_PAIRS:
                pair_key = frozenset((obj_a, obj_b))
                if pair_key in seen_pairs:
                    continue
                seen_pairs.add(pair_key)
                cap_has_a = obj_a in cap.claimed_objects
                cap_has_b = obj_b in cap.claimed_objects
                text_has_a = obj_a in text_objects
                text_has_b = obj_b in text_objects

                # 图题有 A 但正文有 B（且正文无 A）→ 冲突
                if cap_has_a and not cap_has_b and text_has_b and not text_has_a:
                    # 找正文中的具体引用
                    related = []
                    for ref_unit in ev.referencing_units:
                        if obj_b in ref_unit.text:
                            related.append(ref_unit.to_source(
                                excerpt=excerpt_of(
                                    ref_unit.text, around=obj_b, max_len=100
                                )
                            ))
                    reason = (
                        f"图 {cap.number} 题注声明对象为「{obj_a}」"
                        f"（{excerpt_of(cap.raw_text, max_len=60)}），"
                        f"但正文引用处明确表述为「{obj_b}」。"
                        f"同一图的对象声明与正文矛盾，文内直接可证。"
                    )
                    result.findings.append(
                        make_finding(
                            direction=DIRECTION_AI05,
                            local_id=self._next_local_id("C"),
                            rule_id="AI05-CAPTION-OBJECT",
                            severity=SEVERITY_ERROR,
                            category="图题冲突",
                            min_tier="relaxed",
                            source=cap.unit.to_source(
                                note=f"图题声明对象={obj_a}"
                            ),
                            related=related,
                            reason=reason,
                            model_consult=self.model.status_for(
                                CONSULT_KIND_FIGURE_CONFIRM
                            ),
                        )
                    )
                # 图题有 B 但正文有 A（且正文无 B）→ 冲突
                elif cap_has_b and not cap_has_a and text_has_a and not text_has_b:
                    related = []
                    for ref_unit in ev.referencing_units:
                        if obj_a in ref_unit.text:
                            related.append(ref_unit.to_source(
                                excerpt=excerpt_of(
                                    ref_unit.text, around=obj_a, max_len=100
                                )
                            ))
                    reason = (
                        f"图 {cap.number} 题注声明对象为「{obj_b}」"
                        f"（{excerpt_of(cap.raw_text, max_len=60)}），"
                        f"但正文引用处明确表述为「{obj_a}」。"
                        f"同一图的对象声明与正文矛盾，文内直接可证。"
                    )
                    result.findings.append(
                        make_finding(
                            direction=DIRECTION_AI05,
                            local_id=self._next_local_id("C"),
                            rule_id="AI05-CAPTION-OBJECT",
                            severity=SEVERITY_ERROR,
                            category="图题冲突",
                            min_tier="relaxed",
                            source=cap.unit.to_source(
                                note=f"图题声明对象={obj_b}"
                            ),
                            related=related,
                            reason=reason,
                            model_consult=self.model.status_for(
                                CONSULT_KIND_FIGURE_CONFIRM
                            ),
                        )
                    )

    # -- 2. 图题与真实图轴 -------------------------------------------------------

    def _check_caption_unit_conflict(
        self, evidences: list[FigureEvidence], result: CheckResult
    ) -> None:
        """Use isolated axis labels. Keep the image as the first related anchor."""
        diagnostic = re.compile(r"(?<![A-Za-z])I?PRED(?![A-Za-z])", re.I)
        for ev in evidences:
            cap = ev.caption
            for marker in ev.axis_labels:
                axis, text = marker["axis"], marker["text"]
                direction = DIRECTION_AI05
                if axis == "x":
                    # P04 also checks an explicit adjacent panel description.
                    # Its shared rule ID lets the aggregator retain both proofs.
                    title = set(diagnostic.findall(cap.raw_text.upper()))
                    actual = set(diagnostic.findall(text.upper()))
                    if len(title) != 1 or len(actual) != 1 or title == actual:
                        continue
                    if re.search(r"参考文献|致谢|references", cap.unit.section or "", re.I):
                        continue
                    claimed = next(iter(title))
                    axis_name, direction = "横轴", "AI10"
                    rule = "AI10-P04-AXIS-CONFLICT"
                elif axis == "y":
                    claimed = _vertical_conflict(cap.raw_text, text)
                    if not claimed:
                        continue
                    axis_name = "纵轴"
                    rule = "AI05-CAPTION-UNIT"
                else:
                    continue
                proof = make_source(
                    page=cap.page, unit_id=marker["locationId"], excerpt=text,
                    locator="figure", note=f"图 {cap.number} 原图{axis_name}",
                )
                reason = (f"图 {cap.number} 的题注写「{claimed}」，"
                          f"原图{axis_name}标为「{text}」，两处指标不一致。")
                same = next((f for f in result.findings
                             if axis == "y" and f["ruleId"] == "AI05-CAPTION-OBJECT"
                             and f["source"]["unitId"] == cap.unit_id
                             and claimed in f["source"].get("note", "")), None)
                if same is not None:
                    same["related"].insert(0, proof)
                    same["reason"] = reason + "正文引用处也可对照。"
                    continue
                result.findings.append(make_finding(
                    direction=direction, local_id=self._next_local_id("A"), rule_id=rule,
                    severity=SEVERITY_ERROR, category="图题冲突", min_tier="relaxed",
                    source=cap.unit.to_source(), related=[proof], reason=reason,
                    model_consult=self.model.status_for(CONSULT_KIND_AXIS_CONFIRM),
                ))

    # -- 3. 趋势-正文冲突 -----------------------------------------------------

    def _check_trend_conflict(
        self, evidences: list[FigureEvidence], result: CheckResult
    ) -> None:
        """正文趋势描述与图内/表格数据走势冲突 → Error。

        总体下降允许中途回升（区分单调性与首尾方向）。
        """
        for ev in evidences:
            if not ev.trend_claims:
                continue
            if ev.restricted and not ev.table_data_points:
                # 受限且无表格数据 → 不报趋势冲突，记入 notes
                continue

            # 从表格数据推断走势
            if not ev.table_data_points:
                continue

            # 按系列分组分析
            series_map: dict[str, list[FigureDataPoint]] = {}
            for pt in ev.table_data_points:
                key = pt.series or "合计"
                series_map.setdefault(key, []).append(pt)

            # 单系列表格（首列即月份标签，如「月份 | 月用电量」）：
            # 行标签是时间维度而非独立系列，合并为一条走势分析。
            month_label_keys = {
                key for key in series_map
                if _MONTH_RE.fullmatch(key.strip()) or _MONTH_RE.search(key)
            }
            if month_label_keys and len(month_label_keys) == len(series_map):
                merged = [pt for pts in series_map.values() for pt in pts]
                series_map = {"合计": merged}

            # 楼栋类多系列表（甲楼/乙楼/丙楼/合计）：正文趋势声明的对象
            # 通常是合计口径，逐系列比对会产生与声明对象不符的候选
            # （丙楼回升被误计入"合计逐月下降"的冲突证据）。含合计行
            # 则只比合计；无合计行且系列 ≥2 时，无法确认声明指向哪个
            # 系列，记入 notes 交 AI06/AI07 按口径复核，不产出趋势冲突。
            has_total = "合计" in series_map
            named_series = {k for k in series_map if k != "合计"}
            if has_total:
                series_map = {"合计": series_map["合计"]}
            elif len(named_series) >= 2:
                result.notes.append(
                    f"图 {ev.caption.number} 相关表格含多个系列"
                    f"（{', '.join(sorted(named_series))}）且无合计行，"
                    f"正文趋势声明的口径归属不明，趋势核对交 AI06/AI07 复核。"
                )
                continue

            for series_name, points in series_map.items():
                trend_analysis = _analyze_trend_from_points(points)
                if "error" in trend_analysis:
                    continue

                for tc in ev.trend_claims:
                    # 判断趋势声明是否与数据冲突
                    conflict = self._is_trend_conflict(
                        tc.trend_type, trend_analysis
                    )
                    if not conflict:
                        continue

                    direction = trend_analysis.get("direction", "?")
                    reversals = trend_analysis.get("reversals", [])
                    # 按趋势方向取对应线段：下降类声明取回升线段，
                    # 上升类声明取回落线段（工作包完成条件：指出
                    # 3 月至 4 月回升的线段）。
                    want = (
                        "回落" if tc.trend_type in ("单调上升", "总体上升", "先升后降")
                        else "回升"
                    )
                    segment = next(
                        (r for r in reversals if r["direction"] == want), None
                    )
                    segment_desc = ""
                    if segment:
                        segment_desc = (
                            f"其中 {segment['from_month']} 月至 "
                            f"{segment['to_month']} 月从约 "
                            f"{segment['from_value']:g} "
                            f"{segment['direction']}至约 "
                            f"{segment['to_value']:g}"
                        )

                    reason_parts = [
                        f"正文描述「{tc.match_text}」（{excerpt_of(tc.raw_text, max_len=80)}），",
                        f"但图 {ev.caption.number} 相关表格数据显示",
                        f"{'总体' + direction if direction != '持平' else '持平'}",
                    ]
                    if segment_desc:
                        reason_parts.append(f"；{segment_desc}")
                    reason_parts.append("。走势与文字描述冲突。")

                    related = [ev.caption.unit.to_source(
                        excerpt=excerpt_of(ev.caption.raw_text, max_len=80),
                        note=f"图 {ev.caption.number}"
                    )]

                    result.findings.append(
                        make_finding(
                            direction=DIRECTION_AI05,
                            local_id=self._next_local_id("T"),
                            rule_id="AI05-TREND-CONFLICT",
                            severity=SEVERITY_ERROR,
                            category="图题冲突",
                            min_tier="relaxed",
                            source=tc.unit.to_source(
                                excerpt=excerpt_of(
                                    tc.raw_text, around=tc.match_text
                                ),
                                note=f"趋势描述={tc.trend_type}，系列={series_name}",
                            ),
                            reason="".join(reason_parts),
                            related=related,
                            model_consult=self.model.status_for(
                                CONSULT_KIND_TREND_CONFIRM
                            ),
                        )
                    )

    def _is_trend_conflict(
        self, trend_type: str, analysis: dict[str, Any]
    ) -> bool:
        """判断趋势描述是否与数据分析冲突。trend_type 为互斥族名。

        规则：
        - 单调下降（逐月/持续/逐渐/缓慢下降）：要求单调下降；
          中途回升或首尾方向不符均冲突。
        - 单调上升（逐月/持续/逐渐/缓慢上升）：要求单调上升；
          中途回落或首尾方向不符均冲突。
        - 总体下降/总体上升：仅看首尾方向；反方向或持平则冲突。
          总体下降允许中途回升（临床药理审查规则反例）。
        - 先升后降/先降后升：本构建不判定（需逐段拐点分析），返回 False。
        """
        direction = analysis.get("direction", "?")
        mono_dir = analysis.get("monotonic_dir")
        upward = analysis.get("upward_reversals", 0)
        downward = analysis.get("downward_reversals", 0)
        first = analysis.get("first", 0)
        last = analysis.get("last", 0)

        if trend_type == "单调下降":
            if mono_dir == "单调下降":
                return False  # 一致
            # 首尾下降但中途有回升 → 冲突；首尾方向不符 → 冲突。
            return direction != "下降" or upward > 0

        if trend_type == "单调上升":
            if mono_dir == "单调上升":
                return False
            return direction != "上升" or downward > 0

        if trend_type == "总体下降":
            return not (first > last)  # 首 ≤ 尾则不满足总体下降

        if trend_type == "总体上升":
            return not (first < last)

        # 先升后降 / 先降后升：暂不判定。
        return False

    # -- 4. 图号缺号 -----------------------------------------------------------

    def _check_figure_gaps(
        self, captions: list[FigureCaption], result: CheckResult
    ) -> None:
        """图号序列不连续 → Warning。

        与 AI03 引用缺项互补：AI03 查"引用了不存在的图号"，
        AI05 查"图号序列本身缺号"。
        """
        if len(captions) < 2:
            return

        # 按图号排序
        sorted_caps = sorted(captions, key=lambda c: c.number)
        numbers = [c.number for c in sorted_caps]

        for i in range(len(sorted_caps) - 1):
            a = sorted_caps[i]
            b = sorted_caps[i + 1]
            if b.number > a.number + 1:
                missing = list(range(a.number + 1, b.number))
                reason = (
                    f"图号由 {a.number} 跳至 {b.number}，缺 "
                    + "、".join(str(x) for x in missing)
                    + "。图号序列不连续，需核实是否有图号遗漏。"
                )
                result.findings.append(
                    make_finding(
                        direction=DIRECTION_AI05,
                        local_id=self._next_local_id("G"),
                        rule_id="AI05-FIG-GAP",
                        severity=SEVERITY_WARNING,
                        category="编号缺项",
                        min_tier="standard",
                        source=a.unit.to_source(
                            excerpt=excerpt_of(a.raw_text, max_len=80)
                        ),
                        related=[b.unit.to_source(
                            excerpt=excerpt_of(b.raw_text, max_len=80)
                        )],
                        reason=reason,
                    )
                )

    # -- 5. 受限记录 -----------------------------------------------------------

    def _record_restricted(
        self, evidences: list[FigureEvidence], result: CheckResult
    ) -> None:
        """受限图形记入 notes（不生成 finding），供 AI08 补查。"""
        for ev in evidences:
            if ev.visual_gap:
                cap = ev.caption
                unit = "章" if cap.unit_id.startswith("loc-docx-") else "页"
                result.restricted_gaps.append({
                    "reason": f"第 {cap.page} {unit}图 {cap.number} 核查受限，{ev.visual_gap}。",
                    "locationId": cap.unit_id,
                })
            if ev.restricted:
                result.notes.append(
                    f"图形核查受限：图 {ev.caption.number}"
                    f"（{ev.caption.unit_id}，P{ev.caption.page}）。"
                    f"原因：{ev.restrict_reason}。"
                    f"图形趋势核查交 AI08 补查。"
                )

    # -- 6. I01 线索记录 --------------------------------------------------------

    def _check_i01_hint(
        self, evidences: list[FigureEvidence], result: CheckResult
    ) -> None:
        """同一图中多个独立系列的线索记录（供 AI13 复用筛查）。

        本检查器只记录线索，不做复用判定。AI13 做正式 I01 筛查。
        首列为月份标签的行序表格（系列名即「N 月」）是同一系列的
        时间维度，不构成多系列线索。
        """
        for ev in evidences:
            # 从表格数据推断多系列
            series_names = {
                pt.series for pt in ev.table_data_points if pt.series
            }
            real_series = {
                s for s in series_names
                if not (_MONTH_RE.fullmatch(s.strip()) or _MONTH_RE.search(s))
            }
            if len(real_series) >= 2:
                result.notes.append(
                    f"图 {ev.caption.number} 疑似含多个独立系列"
                    f"（{', '.join(sorted(real_series))}），"
                    f"复用线索交 AI13 做 I01 筛查。"
                )
