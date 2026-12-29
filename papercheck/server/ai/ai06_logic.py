"""AI06　跨章逻辑与结论核对（R09、R12）。

对照全文，将摘要、方法、数据、结论和附录按同一对象及条件关联，
查找互斥表述及"均""唯一"等断言的反例，回查脚注中的例外。
复用 AI04 的 CROSS-VALUE findings（跨位置数值矛盾）与 AI05 的 notes
（口径归属不明）作为输入，做跨章逻辑汇总。

检查规则：

1. 全称结论反例查找（AI06-UNIVERSAL-COUNTEREXAMPLE）：
   主动查找"均""所有""全部""都"等全称限定词的结论，在表 2 等
   数据源中逐系列验证是否存在反例。明确包含某系列且该系列数据
   与结论冲突时列 Error / relaxed。
   例：「三栋楼均下降」与丙楼从 3,000 升至 3,200 冲突。
   若范围含混（丙楼是否纳入有疑问），列 Warning / standard。

2. 互斥方法声明（AI06-MUTUALLY-EXCLUSIVE）：
   同一批记录存在两种互斥的方法声明（如"全部人工抄录"与
   "全程自动采集"）时列 Error / relaxed。
   例：第 3 页"所有用电读数均由人工抄表取得"与第 2 页
   "所有用电读数均由系统全程自动采集"。

3. 因果断言证据不足（AI06-CAUSAL-INSUFFICIENT）：
   "唯一原因""唯一因素"等排他性因果断言，在缺少同期对照、
   或同期存在其他变化时列 Warning / standard（区分证据不足
   与矛盾，R12）。不直接列 Error，因为缺少同期对照属于设计
   层面的证据缺口，不是文内直接矛盾。
   例：「本次照明改造是园区合计用电量下降的唯一原因」，但
   同期日均使用时长从 12 小时缩短到 10 小时。

4. 跨章口径矛盾汇总（AI06-CROSS-CHAPTER-SUMMARY）：
   复用 AI04 的 CROSS-VALUE findings，在摘要、正文和附录间
   汇总同一指标的不同口径声明。摘要与正文/附录数值矛盾时
   列 Error / relaxed。
   例：摘要 118 台 vs 正文 108 台。

5. AI05 口径归属不明汇总（记入 notes）：
   将 AI05 notes 中的"口径归属不明"条目转入 AI06 notes，
   供 AI07 合并时参考。

输出候选 findings（无 id，BE07 统一分配）；直接可证的矛盾为
Error / relaxed，疑点为 Warning。最终分级由 AI07 裁定。
"""

from __future__ import annotations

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
from .ai04_numeric import ParsedTable, parse_tables_from_text
from .rules import excerpt_of
from .units import (
    KIND_FOOTNOTE,
    KIND_HEADING,
    KIND_PARAGRAPH,
    KIND_TABLE_CAPTION,
    KIND_TABLE_ROW,
    DocumentText,
    TextUnit,
)

DIRECTION_AI06 = "AI06"

# ---------------------------------------------------------------------------
# 全称限定词模式
# ---------------------------------------------------------------------------

# 仅在同一子句内连接全称限定词和方向，防止误配后一句的趋势。
_UNIVERSAL_CLAIM_RE = re.compile(
    r"(?P<qual>均|都|全部|所有|皆|一律|每个|各个|各组|各楼|每栋)"
    r"(?P<middle>[^。；，,;！？\n]{0,28}?)"
    r"(?P<trend>下降|上升|减少|增加|升高|降低|增长|缩减|扩大|改善|恶化)"
)
_SUMMARY_RE = re.compile(r"合计|总计|总体|整体|汇总|总和|合并|平均")

# 排他因果断言
_EXCLUSIVE_CAUSAL_RE = re.compile(
    r"(唯一|仅有|sole)\s*(原因|因素|理由|cause|factor)"
)

# 互斥方法声明模式
_METHOD_CONTRADICTION_PATTERNS = [
    # (模式 A, 模式 B, 说明)
    (re.compile(r"人工抄[表录]"), re.compile(r"自动采集|系统.*自动"), "人工抄表 vs 自动采集"),
    (re.compile(r"全程.*自动|自动.*全程"), re.compile(r"人工抄[表录]|全部.*人工"), "全程自动 vs 全部人工"),
]


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class SeriesData:
    """从表格提取的一个系列（如甲楼、乙楼）的数据。"""
    name: str
    values: dict[str, float] = field(default_factory=dict)  # {time_label: value}

    # 原始表格的时点和对应数值单元格，用于回查分组反例。
    table_page: int = 0
    source_cells: dict[str, tuple[str, str]] = field(default_factory=dict)
    group_column: str = ""

    def first_last_direction(self) -> str | None:
        """按 key 排序后首尾方向。"""
        if len(self.values) < 2:
            return None
        keys = sorted(self.values, key=_time_key)
        first = self.values[keys[0]]
        last = self.values[keys[-1]]
        if last < first:
            return "下降"
        elif last > first:
            return "上升"
        return "持平"

    def increase_detail(self) -> str:
        """若末值 > 首值，返回增加详情。"""
        if len(self.values) < 2:
            return ""
        keys = sorted(self.values, key=_time_key)
        first = self.values[keys[0]]
        last = self.values[keys[-1]]
        if last > first:
            return f"{keys[0]} {first:g} → {keys[-1]} {last:g}"
        return ""


@dataclass
class UniversalClaim:
    """从文本中提取的一条全称结论。"""
    unit: TextUnit
    qualifier: str  # 限定词（均/所有/全部等）
    scope_text: str  # 被限定的对象描述（如"三栋楼"）
    trend_word: str  # 趋势词（下降/上升等）
    claim_text: str  # 完整声明
    match_start: int  # 匹配起始位置
    match_end: int


# ---------------------------------------------------------------------------
# 表格数据提取（复用 AI04 的表格解析）
# ---------------------------------------------------------------------------

def _time_key(label: str) -> int:
    match = re.search(r"\d+", label)
    return int(match[0]) if match else 0


def _extract_table_claims(
    doc: DocumentText, tables: list[ParsedTable] | None = None,
) -> dict[str, list[SeriesData]]:
    """从文档表格提取系列数据。

    返回 {table_caption: [SeriesData, ...]}。
    """
    if tables is None:
        tables = parse_tables_from_text(doc)
    result: dict[str, list[SeriesData]] = {}

    for table in tables:
        caption = table.caption or f"表（P{table.page}）"
        series_list: list[SeriesData] = []

        if not table.header and not table.rows:
            continue

        # 判断表结构：列式（表头含时间列）vs 行式（首列含时间标签）
        header = table.header
        rows = table.rows

        # 尝试列式提取（表头含月份列）
        month_cols: list[tuple[int, str]] = []
        for col_idx, cell in enumerate(header):
            m = re.search(r"(\d+\s*月)", cell)
            if m:
                month_cols.append((col_idx, m.group(1)))

        if month_cols:
            # 列式：每行为一个系列
            for row_index, row in enumerate(rows, 1):
                if not row:
                    continue
                row_label = row[0].strip()
                if row_label in ("合计", "总计", "小计"):
                    continue
                sd = SeriesData(name=row_label, table_page=table.page,
                                group_column=header[0] if header else "")
                for col_idx, time_label in month_cols:
                    if col_idx < len(row):
                        val = _parse_number(row[col_idx])
                        if val is not None:
                            sd.values[time_label] = val
                            cell_id = table.cell_ids.get((row_index, col_idx))
                            if cell_id:
                                sd.source_cells[time_label] = (cell_id, row[col_idx])
                if sd.values:
                    series_list.append(sd)
        else:
            # 行式：首列为标签，尝试提取数值
            for row in rows:
                if not row:
                    continue
                row_label = row[0].strip()
                if row_label in ("合计", "总计", "小计"):
                    continue
                if len(row) >= 2:
                    val = _parse_number(row[1])
                    if val is not None:
                        sd = SeriesData(name=row_label)
                        sd.values["value"] = val
                        series_list.append(sd)

        if series_list:
            result[caption] = series_list

    return result


def _parse_number(s: str) -> float | None:
    s = s.strip().replace(",", "").replace("，", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# 全称结论提取
# ---------------------------------------------------------------------------

def _extract_universal_claims(doc: DocumentText) -> list[UniversalClaim]:
    """从全文提取含全称限定词的结论。"""
    claims: list[UniversalClaim] = []

    for unit in doc.units:
        if unit.kind not in (KIND_PARAGRAPH, KIND_HEADING, KIND_FOOTNOTE):
            continue
        text = unit.text

        for m in _UNIVERSAL_CLAIM_RE.finditer(text):
            prefix = re.split(r"[。；，,;！？\n]", text[:m.start()])[-1][-32:]
            scope = prefix + m["qual"] + m["middle"]
            if _SUMMARY_RE.search(scope) or re.search(r"并非|未必|并未|不都|未见|不一定|未出现", scope):
                continue
            explicit = re.search(
                r"(?:\d+|[一二两三四五六七八九十]+)\s*(?:栋|个|组|类|项|种|批|楼)"
                r"|(?:全部|所有|各个|每个|每栋|各)(?:[一-龥]{0,8}?)(?:栋|楼|组|类|项|种|批|人群|受试者)",
                scope,
            )
            claims.append(UniversalClaim(
                unit=unit, qualifier=m["qual"], scope_text=explicit[0] if explicit else "",
                trend_word=m["trend"], claim_text=scope + m["trend"],
                match_start=m.start(), match_end=m.end(),
            ))

    return claims


# ---------------------------------------------------------------------------
# 互斥方法声明检测
# ---------------------------------------------------------------------------

@dataclass
class MethodClaim:
    """一条方法声明。"""
    unit: TextUnit
    method_type: str  # "manual" or "auto"
    text: str
    match_pos: int


def _extract_method_claims(doc: DocumentText) -> list[MethodClaim]:
    """提取关于采集方法的声明。"""
    claims: list[MethodClaim] = []

    for unit in doc.units:
        if unit.kind not in (KIND_PARAGRAPH, KIND_HEADING):
            continue
        text = unit.text

        # 人工方法
        for m in re.finditer(r"(?:所有|全部|均)?\s*(?:用电)?读数\s*(?:均|都|全部)?\s*(?:由)?\s*人工抄[表录]", text):
            claims.append(MethodClaim(
                unit=unit,
                method_type="manual",
                text=m.group(0),
                match_pos=m.start(),
            ))

        # 自动方法
        for m in re.finditer(r"(?:所有|全部|均)?\s*(?:用电)?读数\s*(?:均|都|全部)?\s*(?:由)?\s*(?:系统)?全程?自动采集", text):
            claims.append(MethodClaim(
                unit=unit,
                method_type="auto",
                text=m.group(0),
                match_pos=m.start(),
            ))

        # 更宽松的模式："由人工抄表取得" / "由系统全程自动采集"
        for m in re.finditer(r"由\s*人工抄[表录]\s*(?:取得|记录)?", text):
            if not any(c.unit == unit and c.match_pos == m.start() for c in claims):
                claims.append(MethodClaim(
                    unit=unit,
                    method_type="manual",
                    text=m.group(0),
                    match_pos=m.start(),
                ))

        for m in re.finditer(r"由\s*(?:系统)?全程?自动采集", text):
            if not any(c.unit == unit and c.match_pos == m.start() for c in claims):
                claims.append(MethodClaim(
                    unit=unit,
                    method_type="auto",
                    text=m.group(0),
                    match_pos=m.start(),
                ))

    return claims


# ---------------------------------------------------------------------------
# 核心检查器
# ---------------------------------------------------------------------------

class LogicChecker:
    """AI06 检查器。输入 DocumentText + 可选上游 findings/notes，
    输出候选 findings。

    参数：
    - upstream_ai04_findings: AI04 的 CheckResult（可选，用于跨章汇总）
    - upstream_ai05_notes: AI05 的 notes 列表（可选，用于口径归属）
    - model: ModelConsult 或 ModelGateway（可选）
    """

    def __init__(
        self,
        *,
        upstream_ai04_findings: "CheckResult | None" = None,
        tables: list[ParsedTable] | None = None,
        upstream_ai05_notes: "list[str] | None" = None,
        model: "ModelConsult | Any | None" = None,
    ) -> None:
        self.tables = tables
        self.upstream_ai04 = upstream_ai04_findings
        self.upstream_ai05_notes = upstream_ai05_notes or []
        self.model = coerce_model(model)
        self._seq = 0

    # -- 入口 ---------------------------------------------------------------

    def check(self, doc: DocumentText) -> CheckResult:
        result = CheckResult(direction=DIRECTION_AI06)
        self._seq = 0

        # 1. 全称结论反例查找
        table_data = _extract_table_claims(doc, self.tables)
        self._check_universal_claims(doc, table_data, result)
        self._cross_check_all_passed(doc, result)

        # 2. 互斥方法声明
        self._check_mutually_exclusive_methods(doc, result)

        # 3. 因果断言证据不足
        self._check_causal_claims(doc, result)

        # 4. 跨章口径矛盾汇总（复用 AI04）
        self._summarize_cross_chapter_conflicts(doc, result)

        # 5. AI05 口径归属不明汇总
        self._summarize_ai05_notes(result)

        return result

    def _next_local_id(self, prefix: str) -> str:
        self._seq += 1
        return f"AI06-{prefix}{self._seq:04d}"

    # -- 1. 全称结论反例查找 --------------------------------------------------

    def _check_universal_claims(
        self,
        doc: DocumentText,
        table_data: dict[str, list[SeriesData]],
        result: CheckResult,
    ) -> None:
        """查找全称结论的反例。

        「三栋楼均下降」→ 在表数据中逐系列验证方向。
        明确包含某系列且该系列数据与结论冲突时列 Error。
        范围含混时列 Warning。
        """
        claims = _extract_universal_claims(doc)
        if not claims:
            return

        for claim in claims:
            # 确定声明的方向
            claim_direction = self._trend_to_direction(claim.trend_word)
            if claim_direction is None:
                continue

            # 在所有表格数据中查找匹配的系列
            counterexamples: list[SeriesData] = []
            matching_series: list[SeriesData] = []
            ambiguous_scope = False

            for caption, series_list in table_data.items():
                for sd in series_list:
                    # 检查是否是声明范围内的系列
                    if self._is_in_scope(claim, sd, doc):
                        matching_series.append(sd)
                        direction = sd.first_last_direction()
                        if direction and direction != claim_direction and direction != "持平":
                            counterexamples.append(sd)

            # 判断范围是否含混
            if claim.scope_text:
                # 有明确范围描述（如"三栋楼"）
                scope_count = self._extract_scope_count(claim.scope_text)
                if scope_count and len(matching_series) < scope_count:
                    # 数据中系列数不足声明范围 → 含混
                    ambiguous_scope = True
            else:
                # 无明确范围描述
                ambiguous_scope = True

            if counterexamples:
                if ambiguous_scope and not claim.scope_text:
                    # 范围含混 → Warning
                    severity = SEVERITY_WARNING
                    min_tier = "standard"
                    category = "前后矛盾"
                else:
                    # 明确范围有反例 → Error
                    severity = SEVERITY_ERROR
                    min_tier = "relaxed"
                    category = "前后矛盾"

                cx_desc = "；".join(
                    f"{sd.name}从 {_fmt_series(sd)} 与结论方向不符"
                    f"（{sd.first_last_direction()}）"
                    for sd in counterexamples
                )

                reason = (
                    f"第 {claim.unit.page} 页声明「{excerpt_of(claim.claim_text, max_len=80)}」，"
                    f"但表数据显示反例：{cx_desc}。"
                    "全称结论与数据直接矛盾。"
                )

                # 收集 related：反例所在表格位置
                related = []
                for sd in counterexamples:
                    if len(sd.source_cells) >= 2:
                        times = sorted(sd.source_cells, key=_time_key)
                        for label in (times[-1], times[0]):
                            cell_id, value = sd.source_cells[label]
                            related.append(make_source(
                                page=sd.table_page, excerpt=value, unit_id=cell_id,
                                locator="table", note=f"{sd.name} {label}",
                            ))
                    else:
                        related.append(make_source(
                            page=sd.table_page or claim.unit.page,
                            excerpt=f"{sd.name}: {_fmt_series(sd)}",
                            note=f"反例系列={sd.name}",
                        ))

                result.findings.append(
                    make_finding(
                        direction=DIRECTION_AI06,
                        local_id=self._next_local_id("U"),
                        rule_id="AI06-UNIVERSAL-COUNTEREXAMPLE",
                        severity=severity,
                        category=category,
                        min_tier=min_tier,
                        source=claim.unit.to_source(
                            excerpt=excerpt_of(
                                claim.unit.text,
                                around=claim.claim_text[:30],
                                max_len=100,
                            ),
                            note=f"全称结论：{claim.qualifier}+{claim.trend_word}",
                        ),
                        related=related,
                        reason=reason,
                        model_consult=self.model.status_for("logic_confirm"),
                    )
                )
            elif not matching_series and table_data:
                # 有表格数据但未匹配到系列 → 记入 notes
                result.notes.append(
                    f"全称结论「{excerpt_of(claim.claim_text, max_len=60)}」"
                    f"（{claim.unit.unit_id}，P{claim.unit.page}）"
                    "未在表格数据中找到匹配的系列，无法自动核对。"
                )

    def _trend_to_direction(self, trend_word: str) -> str | None:
        """趋势词映射到方向。"""
        up_words = ("上升", "增加", "升高", "增长", "扩大", "改善")
        down_words = ("下降", "减少", "降低", "缩减", "恶化")
        if trend_word in up_words:
            return "上升"
        if trend_word in down_words:
            return "下降"
        return None

    def _is_in_scope(self, claim: UniversalClaim, series: SeriesData, doc: DocumentText) -> bool:
        """Match the group dimension and exclude explicit exceptions."""
        label = series.group_column + series.name
        if re.search(r"楼|栋", claim.scope_text) and not re.search(r"楼|栋", label):
            return False
        if "组" in claim.scope_text and "组" not in label:
            return False
        excluded = re.compile(re.escape(series.name) + r"[^。；\n]{0,36}?(?:不参与|不纳入|未纳入|排除在外)")
        return not any(excluded.search(u.text) for u in doc.units
                       if u.kind == KIND_FOOTNOTE or "注：" in u.text or "注:" in u.text)

    def _extract_scope_count(self, scope_text: str) -> int | None:
        """从范围描述提取数量。"""
        cn_nums = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
                    "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
                    "两": 2}
        for ch, num in cn_nums.items():
            if ch in scope_text:
                return num
        m = re.search(r"(\d+)", scope_text)
        if m:
            return int(m.group(1))
        return None

    # -- 2. 互斥方法声明 ------------------------------------------------------

    def _check_mutually_exclusive_methods(
        self, doc: DocumentText, result: CheckResult
    ) -> None:
        """同一批记录的互斥方法声明 → Error。"""
        claims = _extract_method_claims(doc)
        if len(claims) < 2:
            return

        # 按方法类型分组
        manual_claims = [c for c in claims if c.method_type == "manual"]
        auto_claims = [c for c in claims if c.method_type == "auto"]

        if not manual_claims or not auto_claims:
            return

        # 检查是否关于同一批记录
        for mc in manual_claims:
            for ac in auto_claims:
                # 同一页或相邻页 → 可能指同一批
                if abs(mc.unit.page - ac.unit.page) <= 1:
                    # 检查是否有"全部/所有/均"等限定词表明全覆盖
                    mc_full = bool(re.search(r"(?:所有|全部|均|都)", mc.text))
                    ac_full = bool(re.search(r"(?:所有|全部|均|都|全程)", ac.text))

                    if mc_full and ac_full:
                        reason = (
                            f"同一批记录存在互斥的方法声明："
                            f"第 {mc.unit.page} 页称「{excerpt_of(mc.text, max_len=60)}」，"
                            f"第 {ac.unit.page} 页称「{excerpt_of(ac.text, max_len=60)}」。"
                            "两种采集方式互斥，文内直接矛盾。"
                        )
                        result.findings.append(
                            make_finding(
                                direction=DIRECTION_AI06,
                                local_id=self._next_local_id("M"),
                                rule_id="AI06-MUTUALLY-EXCLUSIVE",
                                severity=SEVERITY_ERROR,
                                category="前后矛盾",
                                min_tier="relaxed",
                                source=mc.unit.to_source(
                                    excerpt=excerpt_of(
                                        mc.unit.text, around=mc.text, max_len=100
                                    ),
                                    note=f"方法声明={mc.method_type}",
                                ),
                                related=[ac.unit.to_source(
                                    excerpt=excerpt_of(
                                        ac.unit.text, around=ac.text, max_len=100
                                    ),
                                    note=f"方法声明={ac.method_type}",
                                )],
                                reason=reason,
                                model_consult=self.model.status_for("logic_confirm"),
                            )
                        )

    # -- 3. 因果断言证据不足 --------------------------------------------------

    def _cross_check_all_passed(self, doc: DocumentText, result: CheckResult) -> None:
        """Tie categorical 'all passed' claims to the table's cohort and reporting period."""
        assertions = [u for u in doc.units if u.kind == KIND_PARAGRAPH
                      and re.search(r"(?:全部|所有|均|全数|全都)[^。；]{0,24}?(?<!不)(?<!未)(?:合格|达标|通过)", u.text)
                      and not re.search(r"并非|没有全部|未能全部|未全部|未必|是否|不全|除.+外", u.text)]
        if not assertions:
            return
        positions = {u.unit_id:i for i,u in enumerate(doc.units)}
        period = re.compile(r"(?:19|20)\d{2}\s*年|本年(?:度)?|当年|今年|上年(?:度)?|去年|本季度|上季度")
        def periods(text):
            return {re.sub(r"\s", "", p).replace("年度","年").replace("今年","本年")
                    .replace("当年","本年").replace("去年","上年") for p in period.findall(text)}
        counts = re.compile(r"([1-9]\d*)\s*(?:台|人|名|例|份|个|件|批|项|辆)")
        def number(value):
            m = re.fullmatch(r"\s*(\d+)\s*(?:台|人|名|例|份|个|件|批|项|辆)?\s*", value)
            return int(m[1]) if m else None
        for t in self.tables or []:
            fail_cols = [n for n,h in enumerate(t.header)
                         if re.search(r"(?:不|未)(?:达标|合格|通过)|失败",h) and not re.search(r"率|比|%",h)]
            total_cols = [n for n,h in enumerate(t.header)
                          if re.fullmatch(r"总数|台数|数量|总计|人数|样本量|总台数|受试者数|例数|总人数|总例数|检测数",h.strip())]
            if len(fail_cols)!=1 or len(total_cols)!=1 or not t.cell_ids:
                continue
            bad_col, total_col = fail_cols[0], total_cols[0]
            offsets = [positions[k] for k in t.cell_ids.values() if k in positions]
            if not offsets:
                continue
            notes = []
            for u in doc.units[max(offsets)+1:max(offsets)+6]:
                if u.kind in (KIND_HEADING, KIND_TABLE_CAPTION, KIND_TABLE_ROW):
                    break
                if u.kind == KIND_FOOTNOTE or re.match(r"(?:表注|注|备注|本表)", u.text):
                    notes.append(u)
            for ridx,row in enumerate(t.rows,1):
                if len(row)<=max(bad_col,total_col) or not row[0]:
                    continue
                group = row[0].strip()
                failed, total = number(row[bad_col]), number(row[total_col])
                if group in {"合计","总计"} or not total or not failed or failed>total:
                    continue
                if (ridx,bad_col) not in t.cell_ids:
                    continue
                bound = [u for u in notes if group in u.text or "本表" in u.text]
                scope = " ".join([t.caption, *(u.text for u in bound)])
                scope_dates = periods(scope)
                if not scope_dates or len(scope_dates)!=1:
                    continue
                if re.search(r"仅限|范围另|另计|另行统计|复检前|调整前",scope):
                    continue
                for claim in assertions:
                    if group not in claim.text or periods(claim.text)!=scope_dates:
                        continue
                    if total not in {int(x) for x in counts.findall(claim.text)}:
                        continue
                    refs = [make_source(page=t.page,unit_id=t.cell_ids[ridx,bad_col],
                            locator="table_cell",excerpt="  ".join(row))]
                    refs.extend(u.to_source() for u in bound if periods(u.text))
                    if len(refs)==1 and t.unit_id:
                        refs.append(make_source(page=t.page,unit_id=t.unit_id,excerpt=t.caption))
                    result.findings.append(make_finding(
                        direction=DIRECTION_AI06,local_id=self._next_local_id("G"),
                        rule_id="AI06-ALL-PASSED-CONFLICT",severity=SEVERITY_ERROR,
                        category="前后矛盾",min_tier="relaxed",
                        source=claim.to_source(),related=refs,
                        reason=(f"按表格和表注的统计范围，{next(iter(scope_dates))}{group}共 {total}，"
                                f"其中“{t.header[bad_col]}”为 {failed}，与正文的全部通过表述冲突。"),
                    ))
                    break

    def _check_causal_claims(self, doc: DocumentText, result: CheckResult) -> None:
        """Report the evidence and the limit of inference, including competing changes."""
        paragraphs = [u for u in doc.units if u.kind == KIND_PARAGRAPH and not u.unread]
        no_control = next((u for u in paragraphs if re.search(
            r"(?:未(?:设置|设立|设|纳入)?|没有|无|缺少|缺乏)\s*(?:同期|平行)?对照(?:组)?",u.text)), None)
        has_control = any(re.search(r"(?<!未)(?:设置|设有|设立|纳入)(?:了)?\s*(?:同期|平行)?对照",u.text)
                          for u in paragraphs)
        changes = []
        for para in paragraphs:
            # An extracted PDF line can split a word. Use the *original* anchor as evidence.
            compact = re.sub(r"\s+", "", para.text)
            m = re.search(
                r"(?P<topic>使用时长|开放时段|开放时间|随访时间|暴露时间|运行时长|工作时长)"
                r"(?:从|由)(?:\d+(?:年|月|日)的)?(?P<before>\d+(?:\.\d+)?(?:小时|分钟|天|周|h|min))"
                r"(?:缩短|降|减少|延长|增加|增|调整|变)(?:到|至|为)(?:\d+(?:年|月|日)的)?"
                r"(?P<after>\d+(?:\.\d+)?(?:小时|分钟|天|周|h|min))", compact, re.I)
            if m and m["before"] != m["after"]:
                changes.append((para, f"{m['topic']}从 {m['before']} 变为 {m['after']}"))
        reported = set()
        for unit in paragraphs:
            for m in _EXCLUSIVE_CAUSAL_RE.finditer(unit.text):
                prefix = unit.text[max(0,m.start()-15):m.start()]
                if unit.unit_id in reported or re.search(r"并非|不是|未能证明|无法认定|难以断定|不宜称|不足以|无法断定",prefix):
                    continue
                if has_control and not no_control and not changes:
                    continue
                gaps, related = [], []
                if no_control:
                    gaps.append("未设置同期对照组")
                    related.append(no_control.to_source())
                elif not has_control:
                    gaps.append("全文未见同期对照的说明")
                if changes:
                    para, description = changes[0]
                    gaps.append("同期" + description)
                    if not no_control or no_control.unit_id != para.unit_id:
                        related.append(para.to_source())
                reported.add(unit.unit_id)
                result.findings.append(make_finding(
                    direction=DIRECTION_AI06,local_id=self._next_local_id("E"),
                    rule_id="AI06-CAUSAL-INSUFFICIENT",severity=SEVERITY_WARNING,
                    category="前后矛盾",min_tier="standard",
                    source=unit.to_source(excerpt=excerpt_of(unit.text,around=m.group(),max_len=100),
                                          note=f"因果断言={m.group()}"),
                    related=related,
                    reason=(f"第 {unit.page} 页使用“{m.group()}”这一排他表述。"
                            + "，".join(gaps) + "。现有证据仍需排除其他因素的影响。"),
                    model_consult=self.model.status_for("logic_confirm"),
                ))

    # -- 4. 跨章口径矛盾汇总 --------------------------------------------------

    def _summarize_cross_chapter_conflicts(
        self, doc: DocumentText, result: CheckResult
    ) -> None:
        """复用 AI04 的 CROSS-VALUE findings 做跨章汇总。

        摘要与正文/附录数值矛盾时列 Error。
        """
        if self.upstream_ai04 is None:
            result.notes.append(
                "未接收 AI04 上游结果，跨章口径矛盾汇总受限。"
            )
            return

        cross_value_findings = [
            f for f in self.upstream_ai04.findings
            if f.get("ruleId") == "AI04-CROSS-VALUE"
        ]

        if not cross_value_findings:
            return

        for f in cross_value_findings:
            # 检查是否涉及摘要 vs 正文/附录
            source_page = f["source"].get("page", 0)
            source_section = f["source"].get("section", "")
            related_sections = [
                r.get("section", "") for r in f.get("related", [])
            ]

            is_abstract_involved = self._is_abstract_section(source_section) or any(
                self._is_abstract_section(s) for s in related_sections
            )

            if not is_abstract_involved:
                continue  # 不涉及摘要的跨位置矛盾，由 AI04 处理

            # 汇总到 AI06：摘要与正文/附录矛盾
            metric = f["source"].get("note", "")
            reason = (
                f"摘要与正文/附录存在口径矛盾：{f['reason']}"
                f" AI06 跨章核对确认该矛盾涉及摘要，"
                "需核实是否同一分析集和同一口径。"
            )

            result.findings.append(
                make_finding(
                    direction=DIRECTION_AI06,
                    local_id=self._next_local_id("X"),
                    rule_id="AI06-CROSS-CHAPTER-SUMMARY",
                    severity=SEVERITY_ERROR,
                    category="前后矛盾",
                    min_tier="relaxed",
                    source=f["source"],
                    related=f.get("related", []),
                    reason=reason,
                    model_consult=self.model.status_for("logic_confirm"),
                )
            )

    def _is_abstract_section(self, section: str | None) -> bool:
        """判断章节是否为摘要。"""
        if not section:
            return False
        return bool(re.match(r"(?:01\s*)?摘要|abstract", section, re.IGNORECASE))

    # -- 5. AI05 口径归属不明汇总 ----------------------------------------------

    def _summarize_ai05_notes(self, result: CheckResult) -> None:
        """将 AI05 notes 中的口径归属不明条目转入 AI06 notes。"""
        for note in self.upstream_ai05_notes:
            if "口径归属不明" in note or "AI06" in note:
                result.notes.append(f"[AI05 转注] {note}")


# ---------------------------------------------------------------------------
# 辅助函数
# ---------------------------------------------------------------------------

def _fmt_series(sd: SeriesData) -> str:
    """格式化系列数据变化。"""
    detail = sd.increase_detail()
    if detail:
        return detail
    if len(sd.values) >= 2:
        keys = sorted(sd.values, key=_time_key)
        return f"{keys[0]} {sd.values[keys[0]]:g} → {keys[-1]} {sd.values[keys[-1]]:g}"
    return str(list(sd.values.values()))
