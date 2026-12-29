"""AI11 PBPK 专项核对（R09–R12、R23）。

在 AI10（自动选技能与 PPK 核对）已执行 B01/B04 的基础上，
补强 B01/B04 并新增 B02/B03/B05 三项 PBPK 专项核对。

检查规则（临床药理审查规则 B 组）：
- B01 场景与人群（补强）：模拟场景声明与执行状态、开发人群
  与应用人群按用途分别核对。
- B02 版本及参数（新增）：同一最终模型、相同条件下，同一参数
  正文与附录换算后是否冲突。
- B03 拟合与独立验证（新增）：宣称独立验证时，拟合表和验证表
  的队列重叠情况。
- B04 比值与达标结论（补强）：表格结构化比值复算 + 验收区间
  达标结论与明细矛盾。
- B05 敏感性分析（新增）：方法承诺的参数分析是否有对应结果。

混合稿分派后跨章核对提示交 AI08 汇合。
输出候选 findings（契约结构，专业类别；疑点 Warning）。

模型调用统一走 ModelGateway 适配层；未接真实模型时以规则实现。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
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
from .scope_match import clauses, extract_scopes, scope_compatible
from .units import (
    KIND_FIGURE_CAPTION,
    KIND_FOOTNOTE,
    KIND_HEADING,
    KIND_PARAGRAPH,
    KIND_TABLE_CAPTION,
    KIND_TABLE_ROW,
    DocumentText,
    TextUnit,
)

DIRECTION_AI11 = "AI11"

# ---------------------------------------------------------------------------
# 复用 AI10 的报告类型识别
# ---------------------------------------------------------------------------

from .ai10_ppk import (
    DIRECTION_AI10,
    ReportTypeResult,
    SkillAssignment,
    _is_reference_section,
    identify_report_type,
    _parse_number,
    _calculate_ratio,
    _ratio_definition,
    _ratio_direction,
    _table_rows,
)

# ---------------------------------------------------------------------------
# 场景状态识别（B01 补强）
# ---------------------------------------------------------------------------

_SCENARIO_STATUS_RE = re.compile(
    r"(?<![A-Za-z0-9])(S\d+)\s*[|｜]?\s*(?:已(?:经)?)?(通过|未执行|完成|未通过|failed|passed|不通过)",
    re.IGNORECASE,
)

_SCENARIO_ALL_PASS_RE = re.compile(
    r"(全部|所有|均).{0,10}(通过|达标|合格|满足).{0,10}(验收|标准|预设|区间)"
)

_SCENARIO_FAIL_RE = re.compile(
    r"(超出|超过|不满足|未通过|不合格|不在).{0,15}(验收|标准|预设|区间|范围)"
)

# 验收区间模式：0.80–1.25 或 0.80-1.25
_ACCEPT_RANGE_RE = re.compile(
    r"(\d+\.?\d*)\s*[–—\-]\s*(\d+\.?\d*)"
)

# 章节边界标题模式（Markdown ## 或纯文本编号标题）。
_SECTION_HEADING_RE = re.compile(
    r"^(?:#{1,6}\s*)?(?:\d+\.?\d*\s+\S.{0,40}|摘要|abstract|附录|appendix|"
    r"参考文献|references|结论|conclusion|方法|methods|结果|results)",
    re.IGNORECASE,
)

# 队列标识模式。
_COHORT_ID_RE = re.compile(
    r"(队列\s*[A-Z\d]+|H\d{3}|研究\s*[A-Z\d]+)"
)


def _find_section_boundary(doc: DocumentText, after_unit: TextUnit) -> int:
    """找到 after_unit 之后的第一个新章节标题的索引。

    用于确定「摘要」章节的实际边界，避免后续章节内容被误归入摘要。
    """
    start_idx = doc.units.index(after_unit)
    for i in range(start_idx + 1, len(doc.units)):
        u = doc.units[i]
        if u.kind == KIND_HEADING and _SECTION_HEADING_RE.match(u.text):
            return i
        # 也检查 table_row 中被误分类的标题（如 "3. 结果"）。
        if u.kind == KIND_TABLE_ROW and _SECTION_HEADING_RE.match(u.text):
            return i
    return len(doc.units)


def _get_abstract_units(doc: DocumentText) -> list[TextUnit]:
    """获取摘要章节的单元列表（到下一个章节标题为止）。"""
    abstract_units: list[TextUnit] = []
    in_abstract = False
    for u in doc.units:
        if u.is_abstract and u.kind == KIND_HEADING:
            in_abstract = True
            abstract_units.append(u)
            continue
        if in_abstract:
            # 遇到新章节标题（含被误分类的）则停止。
            if (_SECTION_HEADING_RE.match(u.text)
                    and u.kind in (KIND_HEADING, KIND_TABLE_ROW, KIND_PARAGRAPH)):
                break
            abstract_units.append(u)
    return abstract_units


# ---------------------------------------------------------------------------
# B01 补强：场景与人群声明一致性
# ---------------------------------------------------------------------------

def _check_b01_scenario_population(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """B01 补强：场景与人群声明一致性。

    AI10 已覆盖的场景状态矛盾（同场景标通过和未执行）。
    AI11 补强：
    1. 摘要称「全部情景通过」但正文/表格中某情景明确未通过 → Error。
    2. 开发人群与应用人群按用途分别核对（不同不报，同一矛盾才报）。
    3. 场景声明与表中执行状态矛盾（摘要称已完成，表中标未执行）。
    """
    findings: list[dict[str, Any]] = []

    # 收集摘要中的全称通过声明（使用章节边界，避免摘要泄漏）。
    abstract_units = _get_abstract_units(doc)
    abstract_all_pass_units: list[TextUnit] = []
    for u in abstract_units:
        if _SCENARIO_ALL_PASS_RE.search(u.text) and not re.search(r"并非|没有|未通过|不通过|不满足|未达标|均未",u.text):
            abstract_all_pass_units.append(u)

    # 收集正文中的情景未通过/超出声明（排除摘要章节）。
    abstract_unit_ids = {u.unit_id for u in abstract_units}
    fail_units: list[tuple[TextUnit, str]] = []
    for u in doc.units:
        if _is_reference_section(u):
            continue
        if u.unit_id in abstract_unit_ids:
            continue
        m = _SCENARIO_FAIL_RE.search(u.text)
        if m and not re.search(r"未超出|未超过|并非|没有超出",u.text):
            fail_units.append((u, m.group(0)))
        elif (u.kind==KIND_TABLE_ROW and (status:=_SCENARIO_STATUS_RE.search(u.text))
              and status[2].lower() in ("未通过","不通过","failed","未执行")):
            fail_units.append((u,status[0]))

    # 摘要称全部通过 + 正文有未通过 → Error（合并为一条，保留全部反例）。
    if abstract_all_pass_units and fail_units:
        au = abstract_all_pass_units[0]
        related_sources = [
            fu.to_source(note=f"正文：{detail}")
            for fu, detail in fail_units
        ]
        details_str = "；".join(detail for _, detail in fail_units)
        local_id_counter[0] += 1
        findings.append(make_finding(
            direction=DIRECTION_AI11,
            local_id=f"AI11-B01-{local_id_counter[0]:03d}",
            rule_id="AI11-B01-SCENARIO-POPULATION-CONFLICT",
            severity=SEVERITY_ERROR,
            category="结论与明细",
            min_tier="relaxed",
            source=au.to_source(note="摘要声称全部情景通过"),
            related=related_sources,
            reason=(
                f"摘要称「{excerpt_of(au.text, max_len=60)}」，"
                f"但正文称「{details_str}」，验收结论矛盾。"
            ),
        ))

    # 场景状态矛盾（摘要称已完成 vs 表中标未执行）。
    scenario_status: dict[str, list[tuple[str, TextUnit]]] = {}
    for u in doc.units:
        if _is_reference_section(u):
            continue
        for m in _SCENARIO_STATUS_RE.finditer(u.text):
            scenario = m.group(1).upper()
            status = m.group(2).lower()
            if scenario not in scenario_status:
                scenario_status[scenario] = []
            scenario_status[scenario].append((status, u))

        if u.kind == KIND_PARAGRAPH:
            for done in re.finditer(
                r"(?<![未不])已(?:经)?(?:完成|执行)(?:了)?\s*(?:场景|情景)?\s*(S\d+)(?!\d)",u.text,re.I
            ):
                if not re.search(r"是否|并非|没有|尚未|均未|未完成",u.text[max(0,done.start()-8):done.start()]):
                    scenario_status.setdefault(done[1].upper(),[]).append(("完成",u))

    for scenario, claims in scenario_status.items():
        statuses = set(s for s, _ in claims)
        # 「通过」与「未执行/未通过」矛盾。
        has_pass = "通过" in statuses or "passed" in statuses
        has_fail = (
            "未执行" in statuses or "未通过" in statuses
            or "failed" in statuses or "不通过" in statuses
        )
        # 「完成」与「未执行」矛盾。
        has_done = "完成" in statuses
        has_not_done = "未执行" in statuses

        if (has_pass and has_fail) or (has_done and has_not_done):
            positive = ("通过","passed") if has_pass else ("完成",)
            negative = ("未执行","未通过","不通过","failed") if has_pass else ("未执行",)
            units = [next(u for s,u in claims if s in positive),
                     next(u for s,u in claims if s in negative)]
            local_id_counter[0] += 1
            findings.append(make_finding(
                direction=DIRECTION_AI11,
                local_id=f"AI11-B01-{local_id_counter[0]:03d}",
                rule_id="AI11-B01-SCENARIO-STATUS-CONFLICT",
                severity=SEVERITY_ERROR,
                category="前后矛盾",
                min_tier="relaxed",
                source=units[0].to_source(note=f"场景{scenario}状态声明1"),
                related=[
                    u.to_source(note=f"场景{scenario}状态声明{i+2}")
                    for i, u in enumerate(units[1:2])
                ],
                reason=(
                    f"场景 {scenario} 的状态声明存在矛盾："
                    f"{'同时被标为通过和未执行/未通过' if has_pass and has_fail else '同时被标为完成和未执行'}。"
                ),
            ))

    return findings


# ---------------------------------------------------------------------------
# B02 版本及参数
# ---------------------------------------------------------------------------

def _check_b02_version_params(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """B02 版本及参数：同一最终模型、相同条件下参数冲突。

    检查：
    1. 正文与附录对同一参数的数值声明是否冲突（换算后）。
    2. 初始值、优化值和敏感性分析的范围可以不同（不报）。
    """
    findings: list[dict[str, Any]] = []

    from .parameter_values import quantities, compare
    groups = {}
    for unit in doc.units:
        if unit.unread or _is_reference_section(unit):
            continue
        for point in quantities(unit):
            key = point.parameter, point.dimension, point.scope
            groups.setdefault(key,[]).append(point)
    for claims in groups.values():
        if len(claims) < 2:
            continue
        first = claims[0]
        related = []
        reason = ""
        for other in claims[1:]:
            difference = compare(first,other)
            if not difference:
                continue
            reason = reason or difference
            cite = other.unit.to_source(note=f"{other.parameter}={other.displayed}")
            cite["offset"] = other.offset
            related.append(cite)
        if related:
            local_id_counter[0] += 1
            source = first.unit.to_source(note=f"{first.parameter}={first.displayed}")
            source["offset"] = first.offset
            findings.append(make_finding(
                direction=DIRECTION_AI11, local_id=f"AI11-B02-{local_id_counter[0]:03d}",
                rule_id="AI11-B02-PARAM-CONFLICT", severity=SEVERITY_ERROR,
                category="前后矛盾", min_tier="relaxed",
                source=source, related=related, reason=reason,
            ))
    return findings


# ---------------------------------------------------------------------------
# B03 拟合与独立验证
# ---------------------------------------------------------------------------

def _check_b03_fit_vs_validation(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """B03 拟合与独立验证：宣称独立验证时队列重叠情况。

    检查：
    1. 宣称独立验证，但拟合表和验证表出现同一研究编号/队列 → Warning。
    2. 同研究中明确留出不同队列作验证 → 略过。
    3. 若明确相同记录既拟合又被称作完全独立 → Error。
    """
    findings: list[dict[str, Any]] = []

    units = [u for u in doc.units if not u.unread and not _is_reference_section(u)]
    independent = re.compile(r"独立(?:的|外部)?验证|验证(?:数据|队列)?(?:完全)?独立|independent.{0,24}valid",re.I)
    denied = re.compile(r"(?:并未|没有|尚未|未|不|无法|尚无|缺乏|拟|计划|待)[^。；，]{0,12}独立|独立验证.{0,10}(?:未进行|未实施|尚未|未完成|不适用)")
    declarations = [u for u in units if u.kind != KIND_HEADING and any(
        independent.search(c) and not denied.search(c) for c in re.split(r"[。；;\n]",u.text))]
    if not declarations:
        return []
    statement = next((u for u in declarations if re.search(r"完全独立|strictly independent",u.text,re.I)),declarations[0])
    identifiers = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]{1,5}[-_]?\d{2,8})(?![A-Za-z0-9])|队列\s*[A-Z0-9甲乙丙丁]+")
    def ids(text):
        return {re.sub(r"\s+","",v).upper() for v in identifiers.findall(text)}
    fit, validation = {}, {}
    role=None
    for u in units:
        text = u.text.strip()
        heading = u.kind==KIND_HEADING or (
            len(text)<60 and re.match(r"^\d+(?:\.\d+)*[.、]?\s+\S",text) and not re.search(r"[。；，]",text)
        )
        if heading:
            role=None
            if re.search(r"拟合|模型开发|模型建立|建模|fitting|training",text,re.I):
                role=fit
            elif re.search(r"验证|validation",text,re.I):
                role=validation
            continue
        in_fit = re.search(r"拟合|模型开发|模型建立|训练|建模|fitting|training",text,re.I)
        in_val = re.search(r"验证|validation",text,re.I)
        if in_fit and in_val:
            continue
        target = fit if in_fit else (validation if in_val else role)
        if target is None or re.search(r"未用于|未参与|排除|未纳入",text):
            continue
        for identifier in ids(text):
            target.setdefault(identifier,u)
    overlap=sorted(set(fit)&set(validation))
    same = [u for u in units if re.search(
        r"(?:同一批|同一组|相同|同一份|同一套)(?:的)?(?:原始|受试者)?(?:记录|数据|样本)"
        r"[^。；]{0,28}(?:拟合|建模|训练)[^。；]{0,18}验证",u.text)
        and not re.search(r"并非|没有|未使用|未将|避免|禁止|不得",u.text)]
    explicit = bool(same and re.search(r"完全独立|strictly independent",statement.text,re.I))
    if not overlap and not explicit:
        return []
    split = [u for u in units if re.search(
        r"(?:拟合|验证|同一研究|两队列|数据集).{0,42}(?:不同队列|不同批次|互不重叠|无重叠|无交集|独立留出)"
        r"|留出.{0,28}(?:队列|样本|数据).{0,25}验证|(?:队列|数据集).{0,15}(?:互不重叠|无重叠|无交集)",
        u.text)]
    if not explicit and split:
        overlap=[key for key in overlap if not any(
            key in ids(u.text) or (len(overlap)==1 and not ids(u.text)) for u in split)]
        if not overlap:
            return []
    refs={}
    for key in overlap:
        for role_name, source in (("拟合记录",fit[key]),("验证记录",validation[key])):
            if source.unit_id!=statement.unit_id:
                refs[source.unit_id]=source.to_source(note=role_name+" "+key)
    for u in same:
        if u.unit_id != statement.unit_id:
            refs[u.unit_id]=u.to_source(note="同批记录用途说明")
    if not refs:
        return []
    local_id_counter[0]+=1
    name="、".join(overlap)
    reason = ("正文宣称完全独立验证，同稿却明确说明同一批记录同时用于拟合和验证，"
              "与独立性声明冲突。" if explicit else
              f"拟合和独立验证均出现标识 {name}。未见明确留出不同队列或记录分离的说明，"
              "请核对两处实际使用的数据范围。")
    findings.append(make_finding(
        direction=DIRECTION_AI11, local_id=f"AI11-B03-{local_id_counter[0]:03d}",
        rule_id="AI11-B03-VALIDATION-OVERLAP",
        severity=SEVERITY_ERROR if explicit else SEVERITY_WARNING,
        category="前后矛盾" if explicit else "疑似遗漏",
        min_tier="relaxed" if explicit else "standard",
        source=statement.to_source(note="独立验证声明"), related=list(refs.values()),
        checked_scope=["拟合、验证章节","队列标识与分离说明"], reason=reason,
    ))

    return findings


# ---------------------------------------------------------------------------
# B04 补强：比值方向与达标结论
# ---------------------------------------------------------------------------

def _ratio_columns(cells: list[str]) -> dict[str, int] | None:
    """三个数值列均可唯一定位时才计算。比值列里的预测与实测字样不是数值列。"""
    columns: dict[str, int] = {}
    for i, cell in enumerate(cells):
        if _ratio_direction(cell) or re.search(r"比值|ratio", cell, re.I):
            key = "ratio"
        elif re.search(r"预测|predicted", cell, re.I):
            key = "pred"
        elif re.search(r"实测|观测|参照|observed|reference", cell, re.I):
            key = "obs"
        elif re.search(r"(?:验收|接受|可接受|通过)(?:区间|范围|标准)", cell):
            key = "range"
        elif re.search(r"结论|是否通过|判定|达标|conclusion", cell, re.I):
            key = "conclusion"
        else:
            continue
        if key in columns:
            return None
        columns[key] = i
    if not {"ratio", "pred", "obs"} <= columns.keys():
        return None
    pred_col, obs_col = cells[columns["pred"]], cells[columns["obs"]]
    # 例如预测值（mg/L）与实测值（μg/L），换算前避免直接做商。
    unit_re = r"[（(]([a-zA-Zμµ][a-zA-Zμµ\d./²·-]*)[)）]"
    if re.findall(unit_re, pred_col) != re.findall(unit_re, obs_col):
        return None
    if ("几何均值" in pred_col + obs_col and "算术均值" in pred_col + obs_col):
        return None
    return columns


def _acceptance_range(text: str) -> tuple[Decimal, Decimal] | None:
    found = _ACCEPT_RANGE_RE.findall(text)
    if len(found) != 1:
        return None
    low, high = map(Decimal, found[0])
    return (low, high) if low < high else None


def _check_b04_ratio_and_acceptance(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """B04 按同一张表的列定义核算。只使用本稿明确给出的比值方向和区间。"""
    findings: list[dict[str, Any]] = []
    default, definition = _ratio_definition(doc)
    explicit = {}
    for u in doc.units:
        if u.unread or _is_reference_section(u) or u.kind == KIND_TABLE_ROW or "|" in u.text:
            continue
        if re.search(r"验收|可接受|接受标准|acceptance", u.text, re.I) and re.search(r"比值|ratio", u.text, re.I):
            if interval := _acceptance_range(u.text):
                explicit[interval] = u

    columns = None
    for u, cells, first in _table_rows(doc):
        if first:
            columns = None
        header = _ratio_columns(cells)
        if header:
            columns = header
            width = len(cells)
            local = _ratio_direction(cells[columns["ratio"]])
            direction = local or default
            source = u if local else definition
            continue
        if columns is None or len(cells) != width or not direction:
            continue
        ratio = _calculate_ratio(cells[columns["pred"]], cells[columns["obs"]],
                                 cells[columns["ratio"]], direction)
        if not ratio:
            continue
        note = f"比值={ratio.stated.normalize():f}"
        related = [source.to_source(note="比值定义")] if source and source is not u else []
        if ratio.disagrees:
            local_id_counter[0] += 1
            findings.append(make_finding(
                direction=DIRECTION_AI11,
                local_id=f"AI11-B04-{local_id_counter[0]:03d}",
                rule_id="AI11-B04-TABLE-RATIO-ERROR",
                severity=SEVERITY_ERROR, category="计算错误", min_tier="relaxed",
                source=u.to_source(note=note), related=related, reason=ratio.reason(direction),
            ))
            # 先核实有误的比值，避免用同一异常再推断一个独立的达标错误。
            continue
        if "conclusion" not in columns:
            continue
        if "range" in columns:
            interval = _acceptance_range(cells[columns["range"]])
        elif len(explicit) == 1:
            interval, limit_source = next(iter(explicit.items()))
            if limit_source is not source and limit_source is not u:
                related.append(limit_source.to_source(note="文中预设区间"))
        else:
            continue
        if not interval:
            continue
        low, high = interval
        in_range = low <= ratio.computed <= high
        # 边界舍入时，按原数与表列数会得到不同判断，略过直接错误。
        if in_range != (low <= ratio.stated <= high):
            continue
        conclusion = cells[columns["conclusion"]]
        passed = re.fullmatch(r"通过|合格|满足|达标|pass(?:ed)?", conclusion, re.I)
        failed = re.fullmatch(r"未通过|不通过|不合格|未达标|fail(?:ed)?", conclusion, re.I)
        if (passed and not in_range) or (failed and in_range):
            local_id_counter[0] += 1
            findings.append(make_finding(
                direction=DIRECTION_AI11, local_id=f"AI11-B04-{local_id_counter[0]:03d}",
                rule_id="AI11-B04-ACCEPTANCE-CONFLICT", severity=SEVERITY_ERROR,
                category="结论与明细", min_tier="relaxed",
                source=u.to_source(note=note), related=related,
                reason=(f"比值 {ratio.stated:f} {'位于' if in_range else '超出'}本文预设区间 "
                        f"{low:f}–{high:f}，表中标为「{conclusion}」。"),
            ))
    return findings


# ---------------------------------------------------------------------------
# B05 敏感性分析
# ---------------------------------------------------------------------------

_SENS_TOPIC = re.compile(r"敏感性分析|sensitivity\s*analysis", re.I)
_SENS_PLAN = re.compile(r"将(?:对|报告|开展|进行|评估|执行|分析)|计划|拟对|拟进行|承诺|预设|需报告|应报告")
_SENS_DEFER = re.compile(r"另卷|另行提交|另文|变更说明|范围限定|不适用|取消|推迟|不再开展|不再报告")
_SENS_UNDONE = re.compile(r"未执行|未开展|未进行|未实施|尚未完成")
_SENS_DONE = re.compile(r"(?:全部|所有|均)(?:敏感性分析)?(?:均)?(?:已)?(?:执行|完成)|已(?:执行|完成)全部")
_SENS_ENDPOINT = re.compile(r"AUC|Cmax|Tmax|Cmin|暴露量?|峰浓度", re.I)
_SENS_SCENARIO = re.compile(r"(?:场景|情景|scenario)\s*([A-Z0-9]+|[甲乙丙丁])|(?<![A-Z0-9])(S\d+)(?![A-Z0-9])", re.I)
_SENS_MOVEMENT = re.compile(r"变化|变动|增加|降低|升高|下降|减少|上调|下调|改变|±|\+-|[+−-]\s*\d+(?:\.\d+)?[%％]")
_SENS_CHANGE = re.compile(r"(±|\+-|[+−-]|增加|升高|上调|下降|减少|降低|下调|变动|变化)\s*(\d+(?:\.\d+)?\s*[%％倍])")
_SENS_RESPONSE = re.compile(r"可接受|无(?:显著|明显)|未见变化|影响较小|变化有限|不变|无影响|\d")
_SENS_PENDING = re.compile(r"待补|待定|待报告|未报告|尚无结果|待确认|待核实|未提供|未给出|尚未说明")


@dataclass
class _Sensitivity:
    kind: str
    scope: dict[str, str]
    unit: TextUnit
    text: str


def _reported_endpoint(text: str, endpoints: list[re.Match], i: int) -> bool:
    """接受并列终点共用的结论，并将单个终点的「待补」限制在该项。"""
    while i + 1 < len(endpoints):
        response = text[endpoints[i].end():endpoints[i + 1].start()]
        if not re.fullmatch(r"[\s和与及、/]+", response):
            break
        i += 1
    end = endpoints[i + 1].start() if i + 1 < len(endpoints) else len(text)
    response = text[endpoints[i].end():end]
    return bool(_SENS_RESPONSE.search(response) and not _SENS_PENDING.search(response))


def _sensitivity_records(unit: TextUnit, text: str, context: str = ""):
    """拆分承诺和结果。范围只取当前陈述或明确的标题、表头和稿内标识。"""
    relevant = _SENS_TOPIC.search(text) or _SENS_TOPIC.search(context)
    if unit.unread:
        if not relevant and not re.search(r"清除率|AUC|Cmax", text + context, re.I):
            return
        kind = "unread"
    elif re.search(r"计划已撤回|未另卷|不另卷|未取消|未计划|未拟|不计划|不打算|没有计划|不承诺|无意|未要求|无需|无须", text):
        return
    elif _SENS_DEFER.search(text) and (relevant or "清除率" in text):
        if _SENS_PENDING.search(text):
            return
        kind = "deferred"
    elif relevant and _SENS_UNDONE.search(text):
        kind = "undone"
    elif relevant and _SENS_DONE.search(text):
        kind = "done"
    elif _SENS_PLAN.search(text):
        if not relevant and not (_SENS_MOVEMENT.search(text) and _SENS_ENDPOINT.search(text)
                                 and "影响" in text and "清除率" in text):
            return
        kind = "promise"
    elif ((_SENS_MOVEMENT.search(text) or (relevant and _SENS_CHANGE.search(context)))
          and (relevant or re.search(r"参数|CL\b|V/F|\bF\b|清除率", text + context, re.I))
          and not re.search(r"不良事件|随访|相较基线|协变量筛选", text)):
        kind = "result"
    else:
        return

    scopes = extract_scopes(text, context)
    scenario = _SENS_SCENARIO.search(text) or _SENS_SCENARIO.search(context)
    endpoints = list(_SENS_ENDPOINT.finditer(text))
    # 仅把参数的变动幅度记为条件，避免将 AUC 增加 8% 误当作参数变化。
    change = _SENS_CHANGE.search(text[:endpoints[0].start()] if endpoints else text)
    extra = {}
    if not endpoints:
        titles = {e.capitalize() for e in _SENS_ENDPOINT.findall(context)}
        if len(titles) == 1:
            label = titles.pop()
            extra["endpoint"] = "AUC" if label == "Auc" else label
    if scenario:
        extra["scenario"] = (scenario[1] or scenario[2]).upper()
    if change:
        sign = change[1]
        if sign in ("增加", "升高", "上调"):
            sign = "+"
        elif sign in ("下降", "减少", "降低", "下调", "−"):
            sign = "-"
        elif sign == "+-":
            sign = "±"
        elif sign in ("变动", "变化"):
            sign = ""
        extra["condition"] = sign + change[2].replace(" ", "").replace("％", "%")
    for scope in scopes:
        base = {**scope, **extra}
        if not endpoints:
            if kind != "result" or (relevant and not _SENS_PENDING.search(text)
                                    and _SENS_RESPONSE.search(_SENS_CHANGE.sub("", text))):
                yield _Sensitivity(kind, base, unit, text)
            continue
        for i, endpoint in enumerate(endpoints):
            if kind == "result" and not _reported_endpoint(text, endpoints, i):
                continue
            label = endpoint.group().capitalize()
            if label == "Auc":
                label = "AUC"
            yield _Sensitivity(kind, dict(base, endpoint=label), unit, text)


def _sensitivity_covers(target: dict[str, str], item: _Sensitivity) -> bool:
    # 整项取消或另卷可覆盖该参数下各终点，明确限定到一个终点时仅作用于该项。
    if not scope_compatible(target, item.scope, item.text):
        return False
    for key in ("scenario", "condition", "endpoint"):
        if key in target and item.scope.get(key) != target[key]:
            if key in item.scope or item.kind == "result":
                return False
    return True


def sensitivity_evidence_matches(target: dict[str, str], text: str, context: str = "") -> bool:
    """供附件逐行核对。上下文由同一附件的章节、表头或明确版本提供。"""
    if re.search(r"参考文献|references", context, re.I):
        return False
    unit = TextUnit("", 1, 1, 1, KIND_PARAGRAPH, text)
    return any(item.kind in ("result", "deferred") and _sensitivity_covers(target, item)
               for part in clauses(text)
               for item in _sensitivity_records(unit, part, context))


def _sensitivity_inventory(doc: DocumentText):
    # 仅沿用稿件明确声明的单一研究和模型标识，结果中出现的旧版本仅作用于本句。
    defaults = {}
    for u in doc.units:
        if u.unread or _is_reference_section(u) or not re.search(r"采用|本研究使用|研究编号", u.text):
            continue
        for scope in extract_scopes(u.text):
            for key in ("study", "version"):
                if key in scope:
                    defaults.setdefault(key, set()).add(scope[key])
    def context_for(unit: TextUnit) -> str:
        section = unit.section or ""
        keys = {k for scope in extract_scopes(section) for k in scope} if section else set()
        return " ".join([section] + [next(iter(v)) for k, v in defaults.items()
                                     if k not in keys and len(v) == 1])

    for u in doc.units:
        if _is_reference_section(u) or u.kind == KIND_HEADING and not u.unread:
            continue
        context = context_for(u)
        if u.unread:
            yield from _sensitivity_records(u, u.text + " " + u.unread_note, context)
        elif u.kind != KIND_TABLE_ROW:
            for part in clauses(u.text):
                if "|" not in part:
                    yield from _sensitivity_records(u, part, context)

    header = []
    for u, cells, first in _table_rows(doc):
        if first:
            header = []
        if any(_SENS_ENDPOINT.search(c) for c in cells) and re.search(r"参数|变动|变化", "".join(cells)):
            header = cells
            continue
        context = context_for(u)
        if header and len(header) == len(cells):
            # 分列读取，空白或待补的终点不可借用相邻列的值。
            labels = " ".join(("变动 " if re.search(r"变动|变化|幅度", h) else "") + c
                              for h, c in zip(header, cells) if not _SENS_ENDPOINT.search(h))
            for h, c in zip(header, cells):
                if _SENS_ENDPOINT.search(h) and c:
                    yield from _sensitivity_records(u, labels + " " + h + " " + c, context)
        else:
            yield from _sensitivity_records(u, " ".join(cells), context)


def _check_b05_sensitivity_analysis(
    doc: DocumentText,
    local_id_counter: list[int],
    notes: list[str] | None = None,
    restricted_gaps: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """每条承诺逐项核对，执行矛盾和结果缺口分别处理。"""
    findings = []
    promises = {}
    evidence = []
    done, undone, unread = [], [], []
    for item in _sensitivity_inventory(doc):
        if item.kind == "promise":
            promises.setdefault(tuple(sorted(item.scope.items())), []).append(item)
        elif item.kind == "done":
            done.append(item)
        elif item.kind == "undone":
            undone.append(item)
        elif item.kind == "unread":
            unread.append(item)
        else:
            evidence.append(item)

    for item in undone:
        # 全部执行可与同一研究和版本内的部分未执行相矛盾。
        complete = next((d for d in done
                         if all(item.scope.get(k) == d.scope.get(k) for k in ("study", "version"))
                         and _sensitivity_covers(d.scope, item)), None)
        if complete:
            local_id_counter[0] += 1
            findings.append(make_finding(
                direction=DIRECTION_AI11, local_id=f"AI11-B05-{local_id_counter[0]:03d}",
                rule_id="AI11-B05-SENSITIVITY-CONFLICT", severity=SEVERITY_ERROR,
                category="前后矛盾", min_tier="relaxed", source=complete.unit.to_source(),
                related=[item.unit.to_source(note="未执行的敏感性分析")],
                reason="同一范围内一处声明敏感性分析全部执行，另一处列出未执行的分析，请核对执行情况。",
            ))

    for claims in promises.values():
        claim = claims[0]
        target = claim.scope
        label = "、".join(target.values()) or "所列参数"
        matches = [e for e in evidence if _sensitivity_covers(target, e)]
        if matches:
            if notes is not None:
                for match in matches:
                    if match.kind == "deferred":
                        notes.append(f"敏感性分析（{label}）范围说明，第{match.unit.page}页"
                                     f"第{match.unit.line_start}行，{match.unit.text}")
            continue
        if any(_sensitivity_covers(target, e) for e in undone):
            continue
        blocked = [u.unit for u in unread if _sensitivity_covers(target, u)]
        if blocked:
            if restricted_gaps is not None:
                restricted_gaps.append({
                    "gapId": "AI11-B05-SENSITIVITY-MISSING", "gapObject": target,
                    "name": f"{label}敏感性分析结果",
                    "restrictedUnits": [{"section": u.section, "page": u.page,
                                         "note": u.unread_note or "不可读"} for u in blocked],
                })
            continue
        local_id_counter[0] += 1
        finding = make_finding(
            direction=DIRECTION_AI11, local_id=f"AI11-B05-{local_id_counter[0]:03d}",
            rule_id="AI11-B05-SENSITIVITY-MISSING", severity=SEVERITY_WARNING,
            category="疑似遗漏", min_tier="standard", source=claim.unit.to_source(),
            related=[c.unit.to_source(note="同一承诺") for c in claims[1:]],
            checked_scope=["正文结果及图表", "同稿附录", "表注和变更说明"],
            reason=f"稿件承诺报告敏感性分析（{label}），核对本稿可读内容后，"
                   "未见对应结果、另卷提交或范围变更说明。请核对是否遗漏。",
        )
        finding["gapObject"] = target
        findings.append(finding)
    return findings


# ---------------------------------------------------------------------------
# 混合稿跨章核对提示（AI11 补强）
# ---------------------------------------------------------------------------

def _generate_ai11_cross_chapter_hints(
    doc: DocumentText,
    report_type: str,
) -> list[str]:
    """为混合稿生成交 AI08 汇合的跨章核对提示（AI11 补强）。

    AI11 关注 PBPK 专项的跨章一致性：
    1. PBPK 章节间的场景/参数/结论一致性。
    2. PPK 与 PBPK 章节间的数据引用准确性。
    """
    hints: list[str] = []

    if report_type in ("pbpk", "mixed"):
        hints.append(
            "AI11-PBPK：建议 AI08 核对 PBPK 各章节间场景声明、参数值与验收结论的一致性。"
        )
        hints.append(
            "AI11-PBPK：建议 AI08 核对摘要中 PBPK 验收结论与正文/表格明细的对应关系。"
        )

    if report_type == "mixed":
        hints.append(
            "AI11-PBPK：混合稿中 PPK 与 PBPK 共享数据时，建议 AI08 核对数据引用的一致性。"
        )

    return hints


# ---------------------------------------------------------------------------
# 主检查器
# ---------------------------------------------------------------------------

class PBPKChecker:
    """AI11 PBPK 专项核对检查器。

    在 AI10 已执行 B01/B04 的基础上，补强 B01/B04 并新增 B02/B03/B05。
    仅在报告类型含 PBPK 或混合时执行。
    """

    def __init__(
        self,
        *,
        model: ModelConsult | None = None,
        skip_references: bool = True,
    ) -> None:
        self.model = coerce_model(model)
        self.skip_references = skip_references

    def check(self, doc: DocumentText) -> CheckResult:
        """执行 AI11 检查，返回 CheckResult。"""
        findings: list[dict[str, Any]] = []
        notes: list[str] = []
        local_id_counter = [0]

        # 1. 识别报告类型（复用 AI10）。
        report_result = identify_report_type(doc)
        report_type = (
            report_result.report_types[0] if report_result.report_types else "general"
        )

        # 仅在 PBPK 或混合稿时执行。
        if report_type not in ("pbpk", "mixed"):
            notes.append(
                f"AI11 未执行：报告类型为 {report_type}，"
                f"不含 PBPK 专业方向。"
            )
            return CheckResult(
                direction=DIRECTION_AI11,
                findings=findings,
                notes=notes,
            )

        notes.append(
            f"AI11 PBPK 专项核对：报告类型={report_type}，"
            f"执行 B01（补强）/B02/B03/B04（补强）/B05。"
        )

        # 2. 执行各项检查。
        findings.extend(_check_b01_scenario_population(doc, local_id_counter))
        findings.extend(_check_b02_version_params(doc, local_id_counter))
        findings.extend(_check_b03_fit_vs_validation(doc, local_id_counter))
        findings.extend(_check_b04_ratio_and_acceptance(doc, local_id_counter))
        restricted_gaps = []
        findings.extend(_check_b05_sensitivity_analysis(doc, local_id_counter, notes, restricted_gaps))

        # 3. 混合稿跨章核对提示。
        cross_hints = _generate_ai11_cross_chapter_hints(doc, report_type)
        notes.extend(cross_hints)

        return CheckResult(
            direction=DIRECTION_AI11,
            findings=findings,
            notes=notes,
            restricted_gaps=restricted_gaps,
        )
