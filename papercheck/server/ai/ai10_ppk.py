"""AI10 自动选技能与 PPK 核对（R09–R12、R23）。

按分析目的和章节证据识别报告类型（临床试验 / PPK / PBPK / 混合），
分派对应审查方向。在通用检查（AI02–AI06）之外叠加专业方向检查。

技能选择逻辑（R23 按章节选技能）：
- 扫描题名、目录、方法、表格列头、图注、指标定义及正文所述研究问题。
- 题名笼统时继续看各章内容。
- 参考文献中的孤立术语不触发专业标签。
- 同章可选多组技能，通用检查始终执行。

PPK 专项核对（C 组 + P 组）：
- C01 受试者去向：入组 → 排除 → 最终分析集的人数链是否自洽。
- C02 百分比分母：人数与观测数口径区分（P01 反例排除）。
- C03 指标/单位/时点：图题与面板标注的指标一致性。
- C04 结论与明细：全称结论在数据源中是否有反例。
- P01 人数与观测数：摘要与最终分析集的人数是否矛盾。
- P02 低于定量下限的数据：BLQ 处理说明是否与最终纳入表一致。
- P03 参数与协变量：正文协变量结论与最终方程是否矛盾。
- P04 诊断图：图题与面板标注的 PRED/IPRED 是否一致。
- P05 模型评价：自助法成功率等复算。

PBPK 专项核对（B 组）：
- B01 场景与人群：模拟场景声明与执行状态是否一致。
- B02 版本及参数：同一参数在不同位置换算后是否冲突。
- B03 拟合与独立验证：队列重叠情况。
- B04 比值与达标结论：比值方向与计算是否正确。
- B05 敏感性分析：承诺的参数分析是否有对应结果。

混合稿分派后跨章核对提示交 AI08 汇合。
输出候选 findings（契约结构，专业类别；疑点 Warning）。

模型调用统一走 ModelGateway 适配层；未接真实模型时以规则实现。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterator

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
    KIND_FIGURE_CAPTION,
    KIND_FOOTNOTE,
    KIND_HEADING,
    KIND_PARAGRAPH,
    KIND_TABLE_CAPTION,
    KIND_TABLE_ROW,
    DocumentText,
    TextUnit,
)

DIRECTION_AI10 = "AI10"

# ---------------------------------------------------------------------------
# 报告类型识别
# ---------------------------------------------------------------------------

# PPK 关键词（章节级证据，非参考文献孤立术语）。
_PPK_KEYWORDS = re.compile(
    r"(群体药代动力学|(?<![A-Za-z])(?:PopPK|PPK|NONMEM|FOCEI?|IIV|RV)(?![A-Za-z])|"
    r"population\s*PK|population\s*pharmacokinetic|"
    r"非线性混合效应|协变量筛选|个体间变异|残余变异|bootstrap|自助法)",
    re.IGNORECASE,
)

# PBPK 关键词。
_PBPK_KEYWORDS = re.compile(
    r"(生理药代动力学|(?<![A-Za-z])PBPK(?![A-Za-z])|physiologically\s*based\s*pharmacokinetic|"
    r"虚拟人群|器官.*模型|CYP\d|肝清除率|肾清除率|"
    r"情景.*模拟|场景.*模拟|外推.*儿童|儿科.*外推)",
    re.IGNORECASE,
)

# 临床试验关键词。
_CLINICAL_KEYWORDS = re.compile(
    r"(临床试验|clinical\s*trial|随机对照|受试者|安慰剂|盲法|"
    r"疗效|药物安全性|不良事件|(?<![A-Za-z])(?:RCT|ADR|AE|CONSORT)(?![A-Za-z]))",
    re.IGNORECASE,
)

# 不应触发技能选择的区域（参考文献、致谢）。
_REF_SECTION_RE = re.compile(
    r"(参考文献|references?|致谢|acknowledgments?|利益冲突|conflict)",
    re.IGNORECASE,
)


@dataclass
class SkillAssignment:
    """一个章节的技能分派结果。"""
    section: str
    page: int
    unit_id: str
    skills: list[str]  # "C", "P", "B", "I" 或多组
    reason: str
    evidence: list[str] = field(default_factory=list)


@dataclass
class ReportTypeResult:
    """报告类型识别结果。"""
    report_types: list[str]  # "clinical", "ppk", "pbpk", "mixed"
    skill_assignments: list[SkillAssignment]
    overall_reason: str


def _is_reference_section(unit: TextUnit) -> bool:
    """判断单元是否属于参考文献等非正文区域。"""
    section = unit.section or ""
    return bool(_REF_SECTION_RE.search(section))


def _scan_keywords_in_units(
    doc: DocumentText,
    pattern: re.Pattern[str],
    *,
    skip_references: bool = True,
) -> list[tuple[TextUnit, str]]:
    """扫描文档中与 pattern 匹配的单元（排除参考文献区域）。"""
    hits: list[tuple[TextUnit, str]] = []
    for u in doc.units:
        if skip_references and _is_reference_section(u):
            continue
        if u.kind in (KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION,
                      KIND_FIGURE_CAPTION, KIND_FOOTNOTE, KIND_TABLE_ROW):
            m = pattern.search(u.text)
            if m:
                hits.append((u, m.group(0)))
    return hits


def identify_report_type(doc: DocumentText) -> ReportTypeResult:
    """按题名、目录、方法、表格列头、图注及正文识别报告类型。

    R23 按章节选技能：题名笼统时继续看各章内容。
    参考文献中的孤立术语不触发专业标签。
    """
    # 排除参考文献后扫描。
    ppk_hits = _scan_keywords_in_units(doc, _PPK_KEYWORDS)
    pbpk_hits = _scan_keywords_in_units(doc, _PBPK_KEYWORDS)
    clinical_hits = _scan_keywords_in_units(doc, _CLINICAL_KEYWORDS)
    # A generic statistical method or a scenario simulation alone occurs
    # in a wide variety of non-clinical reports. Require domain context.
    if not clinical_hits and not _scan_keywords_in_units(
        doc, re.compile(r"血药|药代|药物|给药|清除率|药效|药理|浓度观测|Cmax|AUC|pharmacokinetic", re.I)
    ):
        ppk_hits = [(u,k) for u,k in ppk_hits if k.lower() not in ("bootstrap","自助法","rv","iiv","协变量筛选")]
        pbpk_hits = [(u,k) for u,k in pbpk_hits if not re.fullmatch(r"(?:情景|场景).*模拟",k)]

    has_ppk = len(ppk_hits) > 0
    has_pbpk = len(pbpk_hits) > 0
    has_clinical = len(clinical_hits) > 0

    # 判定报告类型。
    # "mixed" 专指 PPK + PBPK 混合稿；临床试验是独立类别。
    # 优先级：PPK+PBPK > PPK > PBPK > clinical > general。
    types: list[str] = []
    if has_ppk:
        types.append("ppk")
    if has_pbpk:
        types.append("pbpk")
    if has_clinical:
        types.append("clinical")

    if has_ppk and has_pbpk:
        report_type = "mixed"
    elif has_ppk:
        report_type = "ppk"
    elif has_pbpk:
        report_type = "pbpk"
    elif has_clinical:
        report_type = "clinical"
    else:
        report_type = "general"

    # 按章节分派技能。
    assignments: list[SkillAssignment] = []
    seen_sections: set[str] = set()

    for unit, kw in ppk_hits:
        sec = unit.section or ""
        key = f"P:{sec}"
        if key not in seen_sections:
            seen_sections.add(key)
            assignments.append(SkillAssignment(
                section=sec,
                page=unit.page,
                unit_id=unit.unit_id,
                skills=["C", "P"],
                reason=f"PPK 关键词命中：{kw}",
                evidence=[kw],
            ))

    for unit, kw in pbpk_hits:
        sec = unit.section or ""
        key = f"B:{sec}"
        if key not in seen_sections:
            seen_sections.add(key)
            assignments.append(SkillAssignment(
                section=sec,
                page=unit.page,
                unit_id=unit.unit_id,
                skills=["B"],
                reason=f"PBPK 关键词命中：{kw}",
                evidence=[kw],
            ))

    for unit, kw in clinical_hits:
        sec = unit.section or ""
        key = f"C:{sec}"
        if key not in seen_sections:
            seen_sections.add(key)
            assignments.append(SkillAssignment(
                section=sec,
                page=unit.page,
                unit_id=unit.unit_id,
                skills=["C"],
                reason=f"临床试验关键词命中：{kw}",
                evidence=[kw],
            ))

    overall_reason = (
        f"报告类型={report_type}，"
        f"PPK 命中 {len(ppk_hits)} 处，"
        f"PBPK 命中 {len(pbpk_hits)} 处，"
        f"临床试验命中 {len(clinical_hits)} 处"
    )

    return ReportTypeResult(
        report_types=[report_type],
        skill_assignments=assignments,
        overall_reason=overall_reason,
    )


# ---------------------------------------------------------------------------
# 数值提取工具（复用 AI04 模式）
# ---------------------------------------------------------------------------

_NUMBER_RE = re.compile(r"-?\d[\d,]*\.?\d*")
_PERCENT_RE = re.compile(r"(-?\d[\d,]*\.?\d*)\s*[%％]")


def _parse_number(s: str) -> float | None:
    s = s.strip().replace(",", "")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _extract_person_count(text: str) -> list[tuple[str, float, int]]:
    """提取「N 人/例/名/受试者」模式，返回 (上下文, 数值, 位置)。"""
    results: list[tuple[str, float, int]] = []
    for m in re.finditer(
        r"(\d[\d,]*)\s*(人|例|名|位|受试者)", text
    ):
        val = _parse_number(m.group(1))
        if val is not None:
            results.append((text[max(0, m.start()-20):m.end()+20], val, m.start()))
    return results


def _find_units_by_keyword(
    doc: DocumentText,
    keyword: str,
    *,
    kinds: frozenset[str] | None = None,
) -> list[TextUnit]:
    """按关键词搜索单元文本。"""
    hits: list[TextUnit] = []
    for u in doc.units:
        if kinds and u.kind not in kinds:
            continue
        if keyword in u.text:
            hits.append(u)
    return hits


def _find_section_units(
    doc: DocumentText,
    section_pattern: str,
) -> list[TextUnit]:
    """按章节标题模式搜索属于该章节的单元。"""
    pat = re.compile(section_pattern, re.IGNORECASE)
    hits: list[TextUnit] = []
    in_section = False
    for u in doc.units:
        if u.kind == KIND_HEADING and pat.search(u.text):
            in_section = True
        elif u.kind == KIND_HEADING and in_section:
            in_section = False
        if in_section and u.kind not in (KIND_HEADING,):
            hits.append(u)
    return hits


# ---------------------------------------------------------------------------
# C 组检查：临床试验与临床药理通用
# ---------------------------------------------------------------------------

def _table_rows(doc: DocumentText) -> Iterator[tuple[TextUnit, list[str], bool]]:
    """兼容索引提供的独立表行与纯文本中的 Markdown 表格，保留原行锚点。"""
    previous = None
    for u in doc.units:
        if u.unread or _is_reference_section(u):
            previous = None
            continue
        # 索引单元名的末两段为行、列。同一页的两张表也需分别处理。
        if u.kind == KIND_TABLE_ROW and "|" not in u.text:
            key = u.unit_id.rsplit("-", 2)[0] if "-cell-" in u.unit_id else u.page
            yield u, [x.strip() for x in re.split(r" {2}|\t", u.text)], key != previous
            previous = key
            continue
        for line in (u.sub_lines or (u.text,)):
            if "|" not in line:
                previous = None
                continue
            for row in re.split(r"\|\s+\|(?=\s*\S)", line):
                cells = [c.strip() for c in row.strip().strip("|").split("|")]
                yield u, cells, previous != "markdown"
                previous = "markdown"


_COUNT = r"(\d{1,3}(?:,\d{3})+|\d+)"
_FINAL_LABEL = r"最终\s*(?:(?:PopPK|PPK|PK)\s*)?分析集(?:受试者)?(?:人数|例数)?"
_FINAL_COUNT = re.compile(_FINAL_LABEL + r"\s*(?:为|共|含|纳入|[:：=])?\s*" + _COUNT + r"\s*[人例名]", re.I)
_FLOW_COUNT = re.compile(
    r"(入组|排除|剔除|退出|" + _FINAL_LABEL + r")\s*(?:为|共|含|纳入|[:：=])?\s*"
    + _COUNT + r"\s*[人例名]", re.I
)


def _final_counts(doc: DocumentText) -> list[tuple[int, TextUnit]]:
    """只认与最终分析集标签直接对应的人数。入组、排除、采样、浓度观测另计。"""
    claims = []
    for u in doc.units:
        if u.unread or _is_reference_section(u) or u.kind == KIND_TABLE_ROW:
            continue
        for match in _FINAL_COUNT.finditer(u.text):
            claims.append((int(match[1].replace(",", "")), u))
    person_col = None
    for u, cells, first in _table_rows(doc):
        if first:
            person_col = None
        if len(cells) < 2:
            continue
        if not re.fullmatch(_FINAL_LABEL, cells[0], re.I):
            columns = [i for i, cell in enumerate(cells)
                       if re.fullmatch(r"(?:受试者)?(?:例数|人数|数[（(]人[)）])", cell)]
            if columns:
                person_col = columns[0] if len(columns) == 1 else None
            continue
        if person_col is not None and person_col < len(cells):
            match = re.fullmatch(_COUNT + r"\s*[人例名]?", cells[person_col])
        else:
            # 无人数表头时，数值必须自带人数单位。
            match = re.fullmatch(_COUNT + r"\s*[人例名]", cells[1])
        if match:
            claims.append((int(match[1].replace(",", "")), u))
    return claims


def _count_conflicts(doc: DocumentText, counter: list[int], *, abstract_only: bool) -> list[dict]:
    from .ai04_numeric import count_scope
    groups = {}
    for value, unit in _final_counts(doc):
        match = next((m for m in _FINAL_COUNT.finditer(unit.text)
                      if int(m[1].replace(",",""))==value),None)
        start, end = match.span() if match else (0,len(unit.text))
        if not match and "|" in unit.text:
            # The plain-text loader can represent a whole Markdown table as
            # one unit. Other rows (e.g. screening totals) are not qualifiers.
            row = next((m for m in re.finditer(r"[^|\n]*最终[^|\n]*\|[^|\n]+",unit.text)
                        if str(value) in m[0].replace(",","")),None)
            if row:
                start,end=row.span()
        groups.setdefault(count_scope(unit,start,end),[]).append((value,unit))
    findings=[]
    for scope,group in groups.items():
        for item in _same_cohort_conflicts(group,counter,abstract_only):
            if scope:
                for ref in (item["source"],*item["related"]):
                    ref["countScope"]=list(scope)
            findings.append(item)
    return findings


def _same_cohort_conflicts(claims,counter,abstract_only):
    if len({n for n, _ in claims}) < 2:
        return []
    if abstract_only:
        if not any(u.is_abstract for _, u in claims) or all(u.is_abstract for _, u in claims):
            return []
        claims.sort(key=lambda pair: not pair[1].is_abstract)
    first, primary = claims[0]
    label = "最终分析集" if abstract_only else "最终分析集人数"
    code = "C01" if abstract_only else "P01"
    # 按不同的值对合并复述，保留全部可复核位置供 AI07 去重。
    findings = []
    for other in dict.fromkeys(n for n, _ in claims if n != first):
        details = [u.to_source(note=f"{label}={n}") for n, u in claims[1:] if n in {first, other}]
        counter[0] += 1
        findings.append(make_finding(
            direction=DIRECTION_AI10, local_id=f"AI10-{code}-{counter[0]:03d}",
            rule_id="AI10-C01-PERSON-CONFLICT" if abstract_only else "AI10-P01-PERSON-MISMATCH",
            severity=SEVERITY_ERROR, category="前后矛盾", min_tier="relaxed",
            source=primary.to_source(note=f"{label}={first}"), related=details,
            reason=f"最终分析集人数分别写为 {first} 人和 {other} 人，请核对同一分析集的人数。",
        ))
    return findings


def _check_c01_subject_flow(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """以每次入组声明为起点，核对同一叙述中的排除人数和最终人数。"""
    findings = _count_conflicts(doc, local_id_counter, abstract_only=True)
    enrolled = None
    excluded = []
    reported = set()
    for u in doc.units:
        if u.unread or _is_reference_section(u) or u.kind == KIND_HEADING:
            enrolled = None
            continue
        for match in _FLOW_COUNT.finditer(u.text):
            label = match[1]
            value = int(match[2].replace(",", ""))
            if label == "入组":
                enrolled = value, u
                excluded = []
            elif enrolled is not None and label in {"排除", "剔除", "退出"}:
                excluded.append((value, u))
            elif enrolled is not None and label.startswith("最终"):
                total, start = enrolled
                enrolled = None
                if not excluded:
                    continue
                removed = sum(n for n, _ in excluded)
                key = (total, removed, value)
                if total - removed == value or key in reported:
                    continue
                reported.add(key)
                local_id_counter[0] += 1
                findings.append(make_finding(
                    direction=DIRECTION_AI10,
                    local_id=f"AI10-C01-CHAIN-{local_id_counter[0]:03d}",
                    rule_id="AI10-C01-CHAIN-INCONSISTENT",
                    severity=SEVERITY_ERROR, category="前后矛盾", min_tier="relaxed",
                    source=start.to_source(note=f"入组={total}"),
                    related=[unit.to_source(note=f"排除={n}") for n, unit in excluded if unit != start]
                            + [u.to_source(note=f"最终分析集={value}")],
                    reason=f"入组 {total} 人，排除合计 {removed} 人，应为 {total - removed} 人，"
                           f"但最终分析集为 {value} 人。",
                ))
    return findings


# P 组检查

def _check_p01_person_vs_observation(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """P01 只在同一分析口径下比较最终人数，保留两端证据。"""
    return _count_conflicts(doc, local_id_counter, abstract_only=False)


def _check_p02_blq_handling(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """P02 低于定量下限的数据：BLQ 处理说明是否与最终纳入表一致。

    检查：
    1. 方法声称排除 BLQ，但最终表仍列出 BLQ 记录参与拟合 → Error。
    2. 附录/表注已解释 BLQ 处理方式 → 略过。
    """
    findings: list[dict[str, Any]] = []

    topic = re.compile(r"(?:BLQ|BLOQ|低于定量下限|below.{0,32}quantitation)",re.I)
    excludes = re.compile(r"排除|剔除|不纳入|不参与|exclude[ds]?",re.I)
    uncertain = re.compile(r"是否|并未|不排除|不剔除|未排除|尚未|部分|除外|可能|仅在|如有|视情况")
    method = next((u for u in doc.units if not u.unread and not _is_reference_section(u)
                   and re.search(r"方法|method",u.section or "",re.I) and u.kind != KIND_TABLE_ROW
                   and any(topic.search(c) and excludes.search(c) and not uncertain.search(c)
                           for c in re.split(r"[。；;\n]",u.text))),None)
    if not method:
        return findings
    caption_by_id={}
    current=""
    for u in doc.units:
        if u.kind==KIND_TABLE_CAPTION:
            current=u.text
        elif u.kind==KIND_TABLE_ROW:
            caption_by_id[u.unit_id]=current
        else:
            current=""
    for u, row, first in _table_rows(doc):
        if first:
            count_col=None
            included_col=False
        columns = [i for i,t in enumerate(row) if re.fullmatch(
            r"(?:最终|实际)?(?:参与拟合|纳入拟合|纳入分析|参与建模|纳入建模|纳入)?(?:记录数|观测数|条数|数据量|数量|例数)(?:[（(]条[）)])?",t)]
        if columns:
            count_col=columns[0] if len(columns)==1 else None
            included_col=bool(count_col is not None and re.search(r"参与|纳入",row[count_col]))
            continue
        if not topic.search(u.text) or count_col is None or count_col>=len(row):
            continue
        count = re.fullmatch(r"\s*"+_COUNT+r"\s*条?\s*",row[count_col])
        if not count or int(count[1].replace(",",""))==0:
            continue
        context=caption_by_id.get(u.unit_id,"")+" "+u.text
        if re.search(r"原始|筛选前|纳入前|剔除|排除|未(?:曾|实际)?(?:参与|纳入|用于|计入)|"
                     r"不(?:参与|纳入|用于|计入)|仅列示|待确认|是否|汇总前|未拟合",context):
            continue
        if not (included_col or re.search(
                r"(?:纳入|进入|参与|用于|计入)(?:最终|实际)?(?:拟合|分析|建模|模型)|"
                r"最终(?:模型)?(?:建模集|拟合数据集|分析集|纳入记录)",context)):
            continue
        local_id_counter[0] += 1
        findings.append(make_finding(
            direction=DIRECTION_AI10,
            local_id=f"AI10-P02-{local_id_counter[0]:03d}",
            rule_id="AI10-P02-BLQ-CONFLICT", severity=SEVERITY_ERROR,
            category="前后矛盾",min_tier="relaxed",
            source=method.to_source(note="方法声称排除 BLQ"),
            related=[u.to_source(note="最终纳入的 BLQ 记录数="+count[1])],
            reason=(f"方法写明排除低于定量下限的记录，表中却将 {count[1]} 条此类记录"
                    "列为参与最终拟合或分析。请核对实际纳入范围。"),
        ))
    return findings


_COVARIATE_TERMS = {
    "体重": r"体重|(?<![A-Za-z])(?:weight|WT|BW)(?![A-Za-z])",
    "年龄": r"年龄|(?<![A-Za-z])age(?![A-Za-z])",
    "性别": r"性别|(?<![A-Za-z])(?:sex|gender)(?![A-Za-z])",
    "肌酐清除率": r"肌酐清除率|(?<![A-Za-z])(?:CrCL|CLcr)(?![A-Za-z])",
    "肝功能": r"肝功能",
    "肾功能": r"肾功能",
    "种族": r"种族|(?<![A-Za-z])race(?![A-Za-z])",
    "BMI": r"(?<![A-Za-z])BMI(?![A-Za-z])",
}
_PARAMETER = r"(?<![A-Za-z0-9])(?:CL|V)(?:\s*/\s*F)?(?![A-Za-z0-9/])"
_MODEL_VERSION = re.compile(
    r"(?:(?:模型|版本|model)\s*(?:版本)?(?:号|为)?\s*[:：-]?\s*[vV]?\s*|"
    r"(?<![A-Za-z0-9])[vV])(\d+(?:\.\d+)*)",re.I
)
_FORMULA = re.compile(
    rf"(?P<parameter>{_PARAMETER})\s*(?:[（(][^()（）=＝]{{1,20}}[)）])?\s*[=＝]\s*", re.I
)
_FINAL_EQUATION = re.compile(r"最终(?:的)?\s*(?:PPK\s*)?(?:模型|方程|公式)|final\s+(?:model|equation)", re.I)
_NONFINAL = re.compile(r"备选|候选|基础模型|初始模型|中间模型|敏感性分析|拟议|拟保留")
_RETAINED = re.compile(
    r"(?P<only>(?<!不)(?<!非)(?:仅仅|仅|只)\s*(?:保留|纳入|包括|包含|有)|"
    r"唯一(?:保留)?的?协变量(?:为|是))|(?<!未)(?<!不)(?:保留|纳入)"
)
_EVALUATED = re.compile(r"(?:另(?:外)?|还|同时)\s*(?:评价|评估|考察|筛选)(?:了|过)?")


def _covariates(text: str) -> set[str]:
    return {label for label, pattern in _COVARIATE_TERMS.items() if re.search(pattern, text, re.I)}


def _final_equations(doc: DocumentText) -> Iterator[tuple[str, TextUnit, str, set[str]]]:
    """仅收录最终方程的赋值式。标题可指向其后连续的多个参数方程。"""
    in_final = False
    for unit in doc.units:
        if unit.unread or _is_reference_section(unit):
            in_final = False
            continue
        for part in re.split(r"[。；;\n]", unit.text):
            if not part.strip():
                continue
            if _NONFINAL.search(part):
                in_final = False
                continue
            marker = _FINAL_EQUATION.search(part)
            matches = list(_FORMULA.finditer(part))
            if marker:
                in_final = True
            elif not matches:
                in_final = False
            if not in_final:
                continue
            for i, match in enumerate(matches):
                stop = matches[i+1].start() if i+1 < len(matches) else len(part)
                expression = re.split(r"[，。]|其中|另评价|备注", part[match.end():stop])[0].strip()
                if not expression:
                    continue
                parameter = re.sub(r"\s+", "", match["parameter"]).upper()
                equation = part[match.start():match.end()] + expression
                yield parameter, unit, equation, _covariates(expression)


def _check_p03_covariate_model(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """区分保留与仅作筛选的变量。明确排他声明和同一参数的最终方程才能判为错误。"""
    equations = list(_final_equations(doc))
    findings = []
    if not equations:
        return findings

    for unit in doc.units:
        if unit.unread or _is_reference_section(unit):
            continue
        for sentence in re.split(r"[。！？\n]", unit.text):
            retention = _RETAINED.search(sentence)
            if not retention or _NONFINAL.search(sentence) or _FORMULA.search(sentence[:retention.start()]):
                continue
            evaluation = _EVALUATED.search(sentence, retention.end())
            exclusive = bool(retention["only"])
            if not exclusive and not evaluation:
                continue
            # 只在保留声明内部抽取，后续候选列表中的性别等不混入已保留项。
            statement = sentence[:evaluation.start()] if evaluation else sentence
            retained = re.split(r"[；;]|但|另行|另有|最终方程|最终模型方程", statement[retention.end():])[0]
            retained = re.split(r"对|作为", retained)[0]
            claimed = _covariates(retained)
            if not claimed:
                continue
            assessed = _covariates(sentence[evaluation.end():]) if evaluation else set()
            # 优先读取保留子句的参数，忽略此前双室模型介绍中一起出现的 CL 与 V/F。
            clause = re.split(r"[，,；;]", statement[:retention.start()])[-1] + statement[retention.start():]
            targets = {re.sub(r"\s+", "", name).upper()
                       for name in re.findall(_PARAMETER, clause, re.I)}
            if not targets and re.search(r"(?<!肌酐)清除率", clause):
                targets = {"CL/F" if "表观清除率" in clause else "CL"}
            if len(targets) > 1:
                continue
            version = set(_MODEL_VERSION.findall(sentence))
            relevant = [eq for eq in equations if (not targets or eq[0] in targets)
                        and set(_MODEL_VERSION.findall(eq[1].text))==version]
            for parameter, anchor, equation, actual in relevant:
                if not (targets or claimed & actual) or any(
                    other[0] == parameter and other[3] != actual for other in relevant
                ):
                    # 不同版本的同名公式，或无法确定对应参数，保留给专业复核。
                    continue
                extra = actual - claimed
                if not exclusive:
                    extra &= assessed
                if not extra:
                    continue
                kept = "、".join(sorted(claimed))
                additional = "、".join(sorted(extra))
                if exclusive:
                    reason = (f"文中称仅保留{kept}协变量，但 {parameter} 最终方程还含"
                              f"{additional}项，请核对协变量结论和方程。")
                else:
                    reason = (f"文中说明保留{kept}协变量，将{additional}列为另行评价的变量。"
                              f"{parameter} 最终方程包含{additional}项，请核对其是否最终纳入。")
                local_id_counter[0] += 1
                findings.append(make_finding(
                    direction=DIRECTION_AI10, local_id=f"AI10-P03-{local_id_counter[0]:03d}",
                    rule_id="AI10-P03-COVARIATE-CONFLICT",
                    severity=SEVERITY_ERROR if exclusive else SEVERITY_WARNING,
                    category="前后矛盾" if exclusive else "疑似遗漏",
                    min_tier="relaxed" if exclusive else "standard",
                    source=unit.to_source(excerpt=sentence.strip(), note=f"声明保留协变量：{kept}"),
                    related=[anchor.to_source(excerpt=equation, note=f"{parameter} 方程含{additional}项")],
                    reason=reason,
                ))
                break
    return findings


def _check_p04_diagnostic_figure(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """P04 诊断图：图题与面板标注的 PRED/IPRED 是否一致。

    检查：
    1. 图题注明 PRED，面板横轴标为 IPRED → Error。
    2. 多面板分别标注时按面板检查。
    """
    findings: list[dict[str, Any]] = []

    label = re.compile(r"(?<![a-z])I?PRED(?![a-z])", re.I)
    axis = re.compile(r"(?:横轴|横坐标|x\s*轴)\s*(?:标签|标注)?\s*(?:为|是|[:：=])?\s*(?:群体|个体)?(?:预测值)?[\s（(]*(I?PRED)(?![a-z])", re.I)
    for i, caption in enumerate(doc.units):
        if caption.kind != KIND_FIGURE_CAPTION or _is_reference_section(caption):
            continue
        # 多面板或方法说明中列出的缩写不构成单图冲突。
        if i + 1 >= len(doc.units):
            continue
        panel = doc.units[i + 1]
        if panel.kind not in (KIND_PARAGRAPH, KIND_FOOTNOTE, KIND_HEADING) or panel.page != caption.page:
            continue
        if re.search(r"多面板|[两双左右上下各]面板|面板\s*[A-Z0-9]|分图|分别|图\s*\d", panel.text, re.I):
            continue
        if re.search(r"多面板|[两双左右上下各]面板|分图|分别", caption.text):
            continue
        title_labels = {x.upper() for x in label.findall(caption.text)}
        axes = axis.findall(panel.text)
        if len(title_labels) != 1 or len(axes) != 1 or axes[0].upper() in title_labels:
            continue
        local_id_counter[0] += 1
        findings.append(make_finding(
            direction=DIRECTION_AI10, local_id=f"AI10-P04-{local_id_counter[0]:03d}",
            rule_id="AI10-P04-AXIS-CONFLICT", severity=SEVERITY_ERROR,
            category="图题冲突", min_tier="relaxed", source=caption.to_source(),
            related=[panel.to_source()],
            reason=f"诊断图题标注 {next(iter(title_labels))}，相邻面板说明的横轴为 {axes[0].upper()}，请核对。",
        ))
    return findings


def _check_p05_bootstrap_success(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """P05 模型评价：自助法成功率等复算。

    检查：
    1. 「N 次重采样成功 M 次，成功率 X%」→ 复算 M/N 是否等于 X%。
    2. 按文中明示的定义（成功/总次数）复算。
    """
    findings: list[dict[str, Any]] = []
    definition = None
    definition_text = ""
    for unit in doc.units:
        if unit.unread or _is_reference_section(unit):
            continue
        match = re.search(
            r"成功率\s*(?:定义为|为|[=＝])\s*成功次数\s*(?:除以|[/／÷])\s*"
            r"(?:重采样)?总次数[^。！？\n]*", unit.text
        )
        if match:
            definition, definition_text = unit, match[0]
            break

    for u in doc.units:
        if _is_reference_section(u):
            continue
        text = u.text

        # 匹配「N 次重采样成功 M 次」或「成功 M/N」。
        m_total = re.search(r"(\d[\d,]*)\s*次\s*重采样", text)
        m_success = re.search(r"成功\s*(\d[\d,]*)\s*次", text)
        m_rate = re.search(r"成功率\s*(?:为|[=＝])?\s*(\d[\d,]*\.?\d*)\s*[%％]", text)

        if m_total and m_success and m_rate:
            if not (m_total.start() < m_success.start() < m_rate.start()):
                continue
            between = text[m_success.end():m_rate.start()]
            if re.search(r"另批|筛选|分母|预处理|过滤|二次|再次|新一批|另一|其他|其它|验证|剔除|排除",between):
                continue
            if not re.fullmatch(r"[\s，,。；;：:、]*(?:其|总|此次|该|本次)?(?:自助法|重采样|bootstrap)?\s*",between,re.I):
                continue
            total = _parse_number(m_total.group(1))
            success = _parse_number(m_success.group(1))
            rate_str = m_rate.group(1)
            stated_rate = _parse_number(rate_str)

            if total and success is not None and stated_rate is not None:
                computed_rate = (success / total) * 100
                # 优先按方法明确的位数，缺少约定时按原百分比的显示精度。
                digits = "零一二三四五六七八九"
                precision_match = re.search(
                    rf"(?:按|保留)\s*([0-9两{digits}])\s*位小数", definition_text or text
                )
                precision = len(rate_str.partition(".")[2])
                if precision_match:
                    n = precision_match[1].replace("两", "二")
                    precision = digits.index(n) if n in digits else int(n)

                tolerance = 0.5 * (10 ** (-precision))
                if abs(computed_rate - stated_rate) > tolerance + 1e-9:
                    local_id_counter[0] += 1
                    findings.append(make_finding(
                        direction=DIRECTION_AI10,
                        local_id=f"AI10-P05-{local_id_counter[0]:03d}",
                        rule_id="AI10-P05-BOOTSTRAP-RATE",
                        severity=SEVERITY_ERROR,
                        category="计算错误",
                        min_tier="relaxed",
                        source=u.to_source(
                            note=f"成功率={stated_rate}%"
                        ),
                        related=([definition.to_source(excerpt=definition_text, note="成功率计算方法")]
                                 if definition and definition is not u else []),
                        reason=(
                            f"自助法 {total:.0f} 次重采样成功 {success:.0f} 次，"
                            f"按成功次数/总次数计算应为 {computed_rate:.{precision}f}%，"
                            f"文中写 {rate_str}%。"
                        ),
                    ))

    return findings


# ---------------------------------------------------------------------------
# B 组检查：PBPK 生理药代动力学
# ---------------------------------------------------------------------------

_PRED = r"(?:预测值?|predicted|pred)"
_OBS = r"(?:实测值?|观测值?|observed|obs)"
_DIRECTION_RE = re.compile(
    rf"(?:(?P<forward>{_PRED})\s*(?:除以|[/／÷])\s*{_OBS}|"
    rf"{_OBS}\s*(?:除以|[/／÷])\s*{_PRED})", re.I,
)
_RATIO_NUM = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_QUANTITY_RE = re.compile(
    rf"(?P<label>预测值|实测值|观测值|比值)\s*(?:为|是|[:：=])?\s*"
    rf"(?P<value>{_RATIO_NUM})(?![\d.]|[eE][+-]?\d|\s*[%％])"
    r"\s*(?P<unit>[a-zA-Zμµ][a-zA-Zμµ\d./²·-]*)?"
)


def _ratio_direction(text: str) -> str | None:
    directions = {"pred/obs" if m["forward"] else "obs/pred" for m in _DIRECTION_RE.finditer(text)}
    return next(iter(directions)) if len(directions) == 1 else None


def _ratio_definition(doc: DocumentText) -> tuple[str | None, TextUnit | None]:
    """全稿仅有一种明示方向时才向其他章节传递。表内定义只在本表适用。"""
    definitions = {}
    for unit in doc.units:
        if unit.unread or _is_reference_section(unit) or unit.kind == KIND_TABLE_ROW or "|" in unit.text:
            continue
        for m in _DIRECTION_RE.finditer(unit.text):
            direction = "pred/obs" if m["forward"] else "obs/pred"
            definitions.setdefault(direction, unit)
    if len(definitions) == 1:
        return next(iter(definitions.items()))
    return None, None


@dataclass(frozen=True)
class _Ratio:
    numerator: Decimal
    denominator: Decimal
    stated: Decimal

    @property
    def computed(self) -> Decimal:
        return self.numerator / self.denominator

    @property
    def disagrees(self) -> bool:
        # 比值按实际显示精度核对，恰处于半个末位单位时兼容不同舍入规则。
        half_step = Decimal("0.5").scaleb(self.stated.as_tuple().exponent)
        return abs(self.computed - self.stated) > half_step

    def reason(self, direction: str) -> str:
        digits = max(2, -self.stated.as_tuple().exponent)
        number = f"{self.computed:.{digits}f}"
        relation = "=" if Decimal(number) == self.computed else "≈"
        return (f"按文中定义（{direction}），{self.numerator:f} / {self.denominator:f} "
                f"{relation} {number}，与所列比值 {self.stated:f} 不符。")


def _calculate_ratio(pred: str, obs: str, stated: str, direction: str | None) -> _Ratio | None:
    values = (pred, obs, stated)
    if not direction or any(len(x) > 32 or not re.fullmatch(_RATIO_NUM, x) for x in values):
        return None
    predicted, observed, given = (Decimal(x.replace(",", "")) for x in values)
    a, b = (predicted, observed) if direction == "pred/obs" else (observed, predicted)
    return _Ratio(a, b, given) if b else None


def _check_b04_ratio_direction(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """B04 正文比值。取同一句、同口径的预测值、实测值及所列比值。"""
    findings: list[dict[str, Any]] = []
    default, definition = _ratio_definition(doc)
    for unit in doc.units:
        if _is_reference_section(unit) or unit.unread or unit.kind == KIND_TABLE_ROW:
            continue
        for sentence in re.split(r"[。！？；;]", unit.text):
            matches = list(_QUANTITY_RE.finditer(sentence))
            fields = {m["label"].replace("观测", "实测"): m for m in matches}
            if len(matches) != 3 or set(fields) != {"预测值", "实测值", "比值"}:
                continue
            pred, obs, stated = (fields[name] for name in ("预测值", "实测值", "比值"))
            if pred["unit"] != obs["unit"] or ("几何均值" in sentence and "算术均值" in sentence):
                continue
            local = _ratio_direction(sentence)
            direction = local or default
            ratio = _calculate_ratio(pred["value"], obs["value"], stated["value"], direction)
            if not ratio or not ratio.disagrees:
                continue
            local_id_counter[0] += 1
            findings.append(make_finding(
                direction=DIRECTION_AI10, local_id=f"AI10-B04-{local_id_counter[0]:03d}",
                rule_id="AI10-B04-RATIO-ERROR", severity=SEVERITY_ERROR, category="计算错误",
                min_tier="relaxed", source=unit.to_source(excerpt=sentence.strip(), note=f"比值={ratio.stated:f}"),
                related=[definition.to_source(note="比值定义")]
                        if not local and definition and definition is not unit else [],
                reason=ratio.reason(direction),
            ))
    return findings


def _check_b01_scenario_status(
    doc: DocumentText,
    local_id_counter: list[int],
) -> list[dict[str, Any]]:
    """B01 场景与人群：模拟场景声明与执行状态是否一致。

    检查：
    1. 摘要称已完成场景 S3，表中明确标为未执行 → Error。
    """
    findings: list[dict[str, Any]] = []

    # 查找场景执行状态声明。
    # 简化：检查「S1/S2/S3...通过/未执行/完成」模式。
    scenario_claims: dict[str, list[tuple[str, TextUnit]]] = {}
    for u in doc.units:
        if _is_reference_section(u):
            continue
        text = u.text
        for m in re.finditer(r"(S\d+)\s*(通过|未执行|完成|未通过|failed|passed)", text, re.IGNORECASE):
            scenario = m.group(1)
            status = m.group(2)
            if scenario not in scenario_claims:
                scenario_claims[scenario] = []
            scenario_claims[scenario].append((status, u))

    # 检查同一场景是否有矛盾状态。
    for scenario, claims in scenario_claims.items():
        statuses = set(s for s, _ in claims)
        if "通过" in statuses and "未执行" in statuses:
            # 矛盾。
            units = [next(u for s,u in claims if s=="通过"),
                     next(u for s,u in claims if s=="未执行")]
            local_id_counter[0] += 1
            findings.append(make_finding(
                direction=DIRECTION_AI10,
                local_id=f"AI10-B01-{local_id_counter[0]:03d}",
                rule_id="AI10-B01-SCENARIO-CONFLICT",
                severity=SEVERITY_ERROR,
                category="前后矛盾",
                min_tier="relaxed",
                source=units[0].to_source(note=f"场景{scenario}状态声明1"),
                related=[u.to_source(note=f"场景{scenario}状态声明2") for u in units[1:2]],
                reason=f"场景 {scenario} 同时被标为通过和未执行。",
            ))

    return findings


# ---------------------------------------------------------------------------
# 混合稿跨章核对提示
# ---------------------------------------------------------------------------

def _generate_cross_chapter_hints(
    doc: DocumentText,
    report_type: str,
) -> list[str]:
    """为混合稿生成交 AI08 汇合的跨章核对提示。"""
    hints: list[str] = []

    if report_type == "mixed":
        hints.append("混合稿（PPK+PBPK）：建议 AI08 核对 PPK 与 PBPK 章节间的数据一致性。")
        hints.append("混合稿：建议核对摘要中 PPK 与 PBPK 结论的相互引用是否准确。")

    # 检查是否有跨章引用。
    for u in doc.units:
        if _is_reference_section(u):
            continue
        if u.kind == KIND_PARAGRAPH:
            # 「如前所述」「见第 X 章」等跨章引用。
            if re.search(r"(如前所述|见第|参见|详见|同上)", u.text):
                hints.append(f"跨章引用（P{u.page}）：「{excerpt_of(u.text, max_len=50)}」")

    return hints


# ---------------------------------------------------------------------------
# 主检查器
# ---------------------------------------------------------------------------

class PPKChecker:
    """AI10 PPK/PBPK 专业审查检查器。

    在通用检查（AI02–AI06）之外叠加专业方向检查。
    自动识别报告类型，分派对应审查方向。
    """

    def __init__(
        self,
        *,
        model: ModelConsult | None = None,
        skip_references: bool = True,
        tables=None,
    ) -> None:
        self.model = coerce_model(model)
        self.skip_references = skip_references
        self.tables = tables or ()

    def check(self, doc: DocumentText) -> CheckResult:
        """执行 AI10 检查，返回 CheckResult。"""
        findings: list[dict[str, Any]] = []
        notes: list[str] = []
        local_id_counter = [0]

        # 1. 识别报告类型。
        report_result = identify_report_type(doc)
        notes.append(f"报告类型识别：{report_result.overall_reason}")

        # 记录技能分派。
        for assign in report_result.skill_assignments:
            notes.append(
                f"技能分派：章节「{assign.section}」→ {','.join(assign.skills)}"
                f"（{assign.reason}）"
            )

        # 2. 根据报告类型执行对应检查。
        report_type = report_result.report_types[0] if report_result.report_types else "general"

        # C 组始终执行（通用临床药理检查）。
        if report_type in ("clinical", "ppk", "pbpk", "mixed"):
            findings.extend(_check_c01_subject_flow(doc, local_id_counter))
        if self.tables:
            from .clinical_tables import clinical_table_findings
            findings.extend(clinical_table_findings(doc,self.tables))

        # P 组：PPK 或混合稿。
        if report_type in ("ppk", "mixed"):
            if not any(f["ruleId"] == "AI10-C01-PERSON-CONFLICT" for f in findings):
                findings.extend(_check_p01_person_vs_observation(doc, local_id_counter))
            findings.extend(_check_p02_blq_handling(doc, local_id_counter))
            findings.extend(_check_p03_covariate_model(doc, local_id_counter))
            findings.extend(_check_p04_diagnostic_figure(doc, local_id_counter))
            findings.extend(_check_p05_bootstrap_success(doc, local_id_counter))

        # B 组：PBPK 或混合稿。
        if report_type in ("pbpk", "mixed"):
            findings.extend(_check_b01_scenario_status(doc, local_id_counter))
            findings.extend(_check_b04_ratio_direction(doc, local_id_counter))

        # 3. 混合稿跨章核对提示。
        cross_hints = _generate_cross_chapter_hints(doc, report_type)
        notes.extend(cross_hints)

        # 4. 如果判断依据不足，保留通用检查和覆盖说明。
        if report_type == "general":
            notes.append("未识别到专业领域关键词，仅执行通用检查。")

        return CheckResult(
            direction=DIRECTION_AI10,
            findings=findings,
            notes=notes,
        )
