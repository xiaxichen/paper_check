"""AI07　证据回查、分级与去重（主审汇总，R06–R08、R10、R12、R14、R23–R26）。

汇集 AI02–AI06 及适用的 AI10–AI13 全部候选，完成四件事后把
已分级去重的 findings 交 BE07 `finalize_results`：

1. 合并同一问题：同位置 / 同指标 / 同冲突对的候选合并为一条，
   保留全部 source/related、原始编号（localId）、首显档位与依据。
2. 分级裁定：直接可证的错误或矛盾为 Error（最低档 relaxed）；
   有具体文内疑点、仍需判断的为 Warning。I01/I02 与仅有国际补充
   依据的 Warning 最低档 standard。切档不升级，原编号稳定由 BE07 保障。
3. 证据回查：锚点经 BE05 ``LocatorQuery`` 校验；不可回查的降级或
   剔除并留痕（写入 coverage 与 finding 的 unverifiedEvidence）。
4. 去重：同源同义合并；跨检查器同指一冲突合并为一条多证据。

合并提示（AI06 回报，见 AI06 验证文档 §6.1）：
- ``AI06-UNIVERSAL-COUNTEREXAMPLE`` 与 ``AI05-TREND-CONFLICT`` 可能
  同指一个冲突（AI05 查图内趋势，AI06 查全称结论），按「同一主张
  （对象 + 方向）」合并。
- ``AI06-CROSS-CHAPTER-SUMMARY`` 是 ``AI04-CROSS-VALUE`` 的汇总，
  按「同指标 + 同冲突值对」合并，保留 AI04 原始证据。

输出结构对齐契约 0.2 第 3 节，可直接作为 ``finalize_results`` 的
findings 入参；``to_finalize_payload`` 提供检查器候选到入参的转换。
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from ..models import TIER_ORDER
from .findings import (
    SEVERITY_ERROR,
    SEVERITY_WARNING,
    CheckResult,
    make_source,
)

# 档位顺序索引：relaxed=0, standard=1, strict=2（与 BE07 results.py 一致）。
_TIER_INDEX: dict[str, int] = {t: i for i, t in enumerate(TIER_ORDER)}

# 主审方向标识（非契约字段，仅供本轮追踪）。
DIRECTION_AI07 = "AI07"

# AI01/I02 类别（最低档 standard，契约 §3、BE07 _validate_min_tier）。
_INTEGRITY_CATEGORIES = frozenset({"I01", "I02", "数据完整性", "图像重复"})

# 合并时 source/related 的优先级：带 locationId 者最可靠，其次 page+line。
_SOURCE_PRIORITY = ("locationId", "page", "line", "excerpt")


# ---------------------------------------------------------------------------
# 冲突签名（同一问题判定）
# ---------------------------------------------------------------------------

# 全称限定词 + 趋势词（AI06 全称结论）。
_UNIVERSAL_QUALIFIER_RE = re.compile(r"(均|都|全部|所有|皆|一律)")
_TREND_WORD_RE = re.compile(r"(下降|上升|减少|增加|升高|降低|增长|缩减|扩大)")
# 主语线索（对象）：合计 / 楼 / 园区 / 总量 等。
_SUBJECT_RE = re.compile(
    r"([甲乙丙丁戊己庚辛壬癸\w]{1,4}(?:楼|园区|合计|总量|总体|总计))"
    r"|(园区合计|合计用电量|合计月用电量|总用电量)"
)
# 数值冲突：reason 中「第 X 页记为 N unit，第 Y 页记为 M unit」。
_VALUE_IN_REASON_RE = re.compile(r"记为\s*(\d[\d,]*\.?\d*)")
# source.note 中的「指标=数值」。
_NOTE_METRIC_RE = re.compile(r"^(.+?)\s*=\s*(-?\d[\d,]*\.?\d*)$")


def _extract_subject(text: str) -> str:
    """从文本提取冲突主语（对象）。优先「园区合计/合计」类，其次「X楼」。"""
    for m in _SUBJECT_RE.finditer(text):
        grp = m.group(1) or m.group(2)
        if grp:
            # 归一化：去掉数量前缀，保留核心对象。
            return grp
    return ""


def _extract_direction(text: str) -> str:
    """提取趋势方向词（下降/上升等）。"""
    m = _TREND_WORD_RE.search(text)
    return m.group(1) if m else ""


def _note_metric_value(source: dict[str, Any]) -> tuple[str, str] | None:
    """从 source.note 提取「指标=数值」。返回 (metric, value) 或 None。"""
    note = (source or {}).get("note", "")
    if not note:
        return None
    m = _NOTE_METRIC_RE.match(note.strip())
    if m:
        return m.group(1), m.group(2)
    return None


def compute_conflict_signature(candidate: dict[str, Any]) -> str:
    """计算候选的「同一问题」签名。

    签名类别：
    - ``value:<metric>:<v1>:<v2>``：同指标同冲突值对（AI04-CROSS-VALUE /
      AI06-CROSS-CHAPTER-SUMMARY），值对排序后归一，双向同签名。
    - ``trend:<subject>:<direction>``：同对象同方向冲突（AI05-TREND-CONFLICT /
      AI06-UNIVERSAL-COUNTEREXAMPLE）。
    - ``method:manual|auto``：互斥方法声明（AI06-MUTUALLY-EXCLUSIVE）。
    - ``causal:<page>:<excerpt-key>``：因果断言证据不足（AI06-CAUSAL）。
    - ``exact:<direction>:<page>:<line>:<norm-excerpt>``：同源同义兜底。
    """
    rule_id = candidate.get("ruleId", "")
    direction = candidate.get("direction", "")
    source = candidate.get("source", {}) or {}
    reason = candidate.get("reason", "")
    if candidate.get("gapObject"):
        return f"gap:{rule_id}:{sorted(candidate['gapObject'].items())!r}"
    if rule_id == "MATERIAL-VALUE":
        # A single claim can disagree with two different tables or two cells
        # in one table. Keep each evidence pair independently addressable.
        return "material:" + ":".join(str(item.get("locationId") or item.get("unitId"))
                                     for item in (source, *candidate.get("related", [])))

    # A reported ratio may be restated in prose and in a scenario table.
    if rule_id in {"AI10-B01-SCENARIO-CONFLICT","AI11-B01-SCENARIO-STATUS-CONFLICT"}:
        scenario = re.search(r"S\d+",reason,re.I)
        ids = [s.get("locationId") or s.get("unitId") for s in
               (source,*(candidate.get("related") or []))]
        if scenario and len(ids)>=2 and all(ids):
            return f"status:{scenario[0].upper()}:{'|'.join(sorted(set(ids)))}"
    # Do not merge by the value alone: separate cohorts/metrics can share it.
    if rule_id in {"AI10-B04-RATIO-ERROR", "AI11-B04-TABLE-RATIO-ERROR"}:
        snippet = source.get("excerpt", "")
        scenario = re.findall(r"(?<![A-Za-z0-9])S[-_]?\d+(?![A-Za-z0-9])", snippet, re.I)
        metrics = re.findall(r"肝清除率|肾清除率|AUC(?:0[-–]\w+)?|Cmax|Cmin", snippet, re.I)
        if len(set(scenario)) == len(set(metrics)) == 1 and reason:
            return f"ratio:{scenario[0].upper()}:{metrics[0].lower()}:{reason.strip()}"
    # 1. 数值冲突（AI04-CROSS-VALUE 及其 AI06 汇总）。
    if rule_id in ("AI04-CROSS-VALUE", "AI06-CROSS-CHAPTER-SUMMARY",
                   "AI10-C01-PERSON-CONFLICT", "AI10-P01-PERSON-MISMATCH"):
        note_mv = _note_metric_value(source)
        if note_mv is not None:
            metric, value = note_mv
            if metric == "最终分析集人数":
                metric = "最终分析集"
            if scope := source.get("countScope"):
                metric = metric + "[" + "/".join(sorted(scope)) + "]"
            # 收集冲突两端的值（source + related 的 note）。
            values = {value}
            for rel in candidate.get("related", []) or []:
                rv = _note_metric_value(rel)
                if rv is not None:
                    values.add(rv[1])
            # 若 related 无 note，从 reason 提取数值。
            if len(values) < 2:
                for vm in _VALUE_IN_REASON_RE.finditer(reason):
                    values.add(vm.group(1).replace(",", ""))
            sorted_vals = sorted(values, key=lambda v: _num_key(v))
            if len(sorted_vals) >= 2:
                return f"value:{metric}:{sorted_vals[0]}:{sorted_vals[1]}"
            return f"value:{metric}:{value}"

    # 2. 趋势冲突（AI05-TREND-CONFLICT / AI06-UNIVERSAL-COUNTEREXAMPLE）。
    if rule_id in ("AI05-TREND-CONFLICT", "AI06-UNIVERSAL-COUNTEREXAMPLE"):
        subject = _extract_subject(reason) or _extract_subject(
            source.get("excerpt", "")
        )
        direction_word = _extract_direction(reason)
        if subject and direction_word:
            return f"trend:{subject}:{direction_word}"
        # 主语无法提取时退而用全称限定词 + 方向。
        if direction_word and _UNIVERSAL_QUALIFIER_RE.search(reason):
            return f"trend:universal:{direction_word}"

    # 3. 互斥方法声明。
    if rule_id == "AI06-MUTUALLY-EXCLUSIVE":
        note = source.get("note", "")
        if "manual" in note:
            return "method:manual-auto"
        if "auto" in note:
            return "method:manual-auto"
        return "method:manual-auto"

    # 4. 因果断言证据不足（同一断言合并）。
    if rule_id == "AI06-CAUSAL-INSUFFICIENT":
        page = source.get("page", 0)
        key = _norm_excerpt(source.get("excerpt", ""))[:30]
        return f"causal:{page}:{key}"

    # 5. 同一行的错字与重复标点应分别保留。
    page = source.get("page", 0)
    line = source.get("line", source.get("lineNo", 0))
    key = _norm_excerpt(source.get("excerpt", ""))[:40]
    category = candidate.get("category", "")
    anchor = source.get("locationId") or source.get("unitId", "")
    offset = source.get("offset", "")
    return f"exact:{direction}:{rule_id}:{category}:{anchor}:{page}:{line}:{offset}:{key}"


def _num_key(v: str) -> float:
    try:
        return float(str(v).replace(",", ""))
    except (TypeError, ValueError):
        return 0.0


def _norm_excerpt(text: str) -> str:
    """去空白与标点，仅保留文字与数字（同源同义比对用）。"""
    from .rules import normalize_for_dup

    return normalize_for_dup(text or "")


def _proof_text(text: str) -> str:
    """Evidence identity keeps signs, decimal points, ranges, units and comparison operators."""
    return re.sub(r"\s+", " ", text or "").strip().rstrip("。；;").strip()


# ---------------------------------------------------------------------------
# 分级裁定
# ---------------------------------------------------------------------------

def adjudicate_min_tier(
    severity: str,
    category: str,
    references: list[dict[str, Any]] | None,
    candidate_min_tier: str = "relaxed",
) -> str:
    """裁定最低显示档位。

    规则（契约 §3、BE07 _validate_min_tier、AI 工作包 AI07 档位）：
    - Error 一律 relaxed（三档可见）。
    - I01/I02（疑似图形复用 / 表内数据重复）：Warning，最低 standard。
    - 仅有国际补充依据（references 全为 international）：Warning，最低 standard。
    - 其余 Warning：保留候选自身 minTier，但不得低于其本档（切档不升级）。

    「切档不升级」：合并组内取最宽松（索引最小）的 minTier，保证合并
    不会把意见推到更严的档位；本函数只在不违反契约的前提下收紧到
    契约允许的最低档。
    """
    if severity == SEVERITY_ERROR:
        return "relaxed"

    # Warning：I01/I02 强制 standard 起。
    if category in _INTEGRITY_CATEGORIES:
        return "standard"

    # Warning：仅有国际补充依据强制 standard 起。
    refs = references or []
    has_domestic = any(r.get("kind") == "domestic" for r in refs)
    has_intl = any(r.get("kind") == "international" for r in refs)
    if has_intl and not has_domestic:
        return "standard"

    # 其余 Warning：保留候选 minTier（默认 relaxed），不升级。
    if candidate_min_tier in _TIER_INDEX:
        return candidate_min_tier
    return "relaxed"


def _merge_min_tier(tiers: Iterable[str]) -> str:
    """合并组内取最宽松档位（索引最小），实现「切档不升级」。"""
    valid = [t for t in tiers if t in _TIER_INDEX]
    if not valid:
        return "relaxed"
    return min(valid, key=lambda t: _TIER_INDEX[t])


# ---------------------------------------------------------------------------
# 合并（同一问题 → 一条多证据）
# ---------------------------------------------------------------------------

def _pick_primary(group: list[dict[str, Any]]) -> dict[str, Any]:
    """从合并组选主候选：Error 优先，AI04 数值冲突优先，证据多者优先。"""
    def sort_key(f: dict[str, Any]) -> tuple:
        sev = 0 if f.get("severity") == SEVERITY_ERROR else 1
        rule = f.get("ruleId", "")
        rule_rank = 0 if rule == "AI04-CROSS-VALUE" else 1
        n_evidence = 1 + len(f.get("related", []) or [])
        return (sev, rule_rank, f.get("direction") == "semantic", -n_evidence)

    return sorted(group, key=sort_key)[0]


def _dedup_sources(
    sources: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """按真实锚点与摘录去重，旧记录回退到页、行与摘录。"""
    seen: dict[tuple, dict[str, Any]] = {}
    for s in sources:
        # One count can be extracted twice as a short quote and a full
        # paragraph. Preserve other numbers and distinct passages on that row.
        count = _note_metric_value(s)
        key = (s["locationId"], count or _proof_text(s.get("excerpt", ""))) if s.get("locationId") else (
            s.get("unitId",""),
            s.get("page", s.get("pageNo", 0)),
            s.get("line", s.get("lineNo", 0)),
            _proof_text(s.get("excerpt", "")),
        )
        cur = seen.get(key)
        if cur is None or len(str(s)) > len(str(cur)):
            seen[key] = s
    # 有真实锚点时保留审稿方向给出的主位置（例如结果值在前，定义在后）。
    return sorted(seen.values(), key=lambda s: 0 if s.get("locationId") else 1)


def merge_candidates(group: list[dict[str, Any]]) -> dict[str, Any]:
    """把同一问题的多个候选合并为一条多证据 finding。

    保留：全部 source/related（去重后）、原始编号（localId）、首显档位
    （最宽松）、依据（reason 拼接 + references 合并）。severity 取组内
    最高（有 Error 即 Error）。category 取主候选。
    """
    primary = _pick_primary(group)

    # severity：组内有 Error 即 Error。
    severity = SEVERITY_ERROR if any(
        f.get("severity") == SEVERITY_ERROR for f in group
    ) else SEVERITY_WARNING

    # category：主候选。
    category = primary.get("category", "")
    if category in _INTEGRITY_CATEGORIES:
        severity = SEVERITY_WARNING

    # source / related：汇集去重，主位置取最可靠者。
    all_sources: list[dict[str, Any]] = []
    for f in [primary, *(item for item in group if item is not primary)]:
        if (f is not primary and f.get("direction") == "semantic"
                and primary.get("direction") != "semantic" and not f.get("corroborates")
                and primary.get("ruleId") not in ("AI18-INVALID-DATE","AI29-CENTER-RESPONSE")):
            # Ordinary matches are shorter quotes of the same locations.
            # A verified series may add further time points and experimental context.
            continue
        if (f.get("source") and not (f is not primary and primary.get("ruleId") in ("AI18-INVALID-DATE","AI29-CENTER-RESPONSE")
                and f["source"].get("locationId")==primary["source"].get("locationId"))):
            all_sources.append(dict(f["source"]))
        for rel in f.get("related", []) or []:
            all_sources.append(dict(rel))
    deduped = _dedup_sources(all_sources)
    if deduped:
        source = deduped[0]
        related = deduped[1:]
    else:
        source = primary.get("source", {})
        related = []

    # 给每条 source/related 标注贡献方向（跨检查器同指一冲突时保留来源）。
    directions = sorted({f.get("direction", "") for f in group if f.get("direction")})
    if len(directions) > 1:
        source = _annotate_direction(source, directions)

    # reason：主候选 reason + 各方向补充（标注方向）。
    reason_parts = [primary.get("reason", "")]
    for f in group:
        if f is primary:
            continue
        if primary.get("ruleId") in ("AI04-CROSS-VALUE","AI17-WORD","AI29-CENTER-RESPONSE","AI10-B01-SCENARIO-CONFLICT",
                                     "AI11-B01-SCENARIO-STATUS-CONFLICT"):
            # 人数冲突的其他检查器只增加证据位置，沿用较详尽的数值说明。
            continue
        extra = f.get("reason", "")
        if (extra and extra not in reason_parts
                and not any(part and part in extra for part in reason_parts)
                and f.get("ruleId") != primary.get("ruleId")):
            reason_parts.append(extra)
    reason = "\n".join(p for p in reason_parts if p)

    # references：合并去重（按 title+version+section），国内依据优先。
    references = _merge_references(group)

    # checkedScope：并集。
    checked_scope = _merge_checked_scope(group)

    # 原始编号与规则留痕（BE07 统一编号前的分支追踪）。
    original_ids = [f.get("localId", "") for f in group if f.get("localId")]
    rule_ids = sorted({f.get("ruleId", "") for f in group if f.get("ruleId")})

    # 首显档位：组内最宽松（切档不升级），再经契约裁定。
    merged_min_tier = _merge_min_tier(
        f.get("minTier", "relaxed") for f in group
    )
    min_tier = adjudicate_min_tier(severity, category, references, merged_min_tier)

    merged: dict[str, Any] = {
        "direction": DIRECTION_AI07,
        "localId": primary.get("localId", ""),
        "ruleId": primary.get("ruleId", ""),
        "severity": severity,
        "category": category,
        "minTier": min_tier,
        "source": source,
        "related": related,
        "checkedScope": checked_scope,
        "references": references,
        "reason": reason,
        "modelConsult": primary.get("modelConsult", "rule-only"),
        # 主审追踪字段（BE07 校验忽略，供覆盖说明与回查留痕）。
        "directions": directions,
        "originalIds": original_ids,
        "ruleIds": rule_ids,
        "mergedCount": len(group),
    }
    for field in ("gapObject", "materialGap", "valueScope"):
        if field in primary:
            merged[field] = primary[field]
    return merged


def _annotate_direction(
    source: dict[str, Any], directions: list[str]
) -> dict[str, Any]:
    """在 source.note 追加贡献方向（跨检查器合并时保留来源）。"""
    note = source.get("note", "")
    tag = "证据来源:" + "+".join(d for d in directions if d)
    if tag in note:
        return source
    new_note = f"{note}；{tag}" if note else tag
    out = dict(source)
    out["note"] = new_note
    return out


def _merge_references(
    group: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """合并 references，按 (title, version, section) 去重，国内依据优先。"""
    seen: dict[tuple, dict[str, Any]] = {}
    for f in group:
        for ref in f.get("references", []) or []:
            key = (
                ref.get("title", ""),
                ref.get("version", ""),
                ref.get("section", ""),
            )
            if key not in seen:
                seen[key] = dict(ref)
    # 国内依据优先，其后国际补充。
    return sorted(
        seen.values(),
        key=lambda r: 0 if r.get("kind") == "domestic" else 1,
    )


def _merge_checked_scope(group: list[dict[str, Any]]) -> list[str]:
    """checkedScope 并集（保序去重）。"""
    out: list[str] = []
    seen: set[str] = set()
    for f in group:
        for item in f.get("checkedScope", []) or []:
            if item and item not in seen:
                seen.add(item)
                out.append(item)
    return out


# ---------------------------------------------------------------------------
# 证据回查（BE05 LocatorQuery 锚点校验）
# ---------------------------------------------------------------------------

def recheck_evidence(
    finding: dict[str, Any],
    locator_query: Any,
) -> tuple[dict[str, Any] | None, list[str]]:
    """用 BE05 LocatorQuery 回查 finding 的 source/related 锚点。

    返回 (处理后的 finding 或 None, 留痕列表)：
    - source 可回查、related 部分失配：剔除失配 related，留痕。
    - source 不可回查：Error 降级为 Warning（standard）并标记
      unverifiedEvidence；Warning 且无其他可核证据则剔除（返回 None）。
    - locator_query 为 None 时原样返回（不校验）。

    留痕写入 finding["unverifiedEvidence"] 与外部返回的 trace 列表，
    供 coverage 与 AI08 补查使用。
    """
    trace: list[str] = []
    if locator_query is None:
        return finding, trace

    source = finding.get("source", {}) or {}
    source_ok = _anchor_valid(source, locator_query)
    if not source_ok:
        desc = _anchor_desc(source)
        trace.append(f"source 不可回查：{desc}")
        if finding.get("severity") == SEVERITY_ERROR:
            # 降级：Error → Warning（standard），标记未核实。
            finding = dict(finding)
            finding["severity"] = SEVERITY_WARNING
            finding["minTier"] = "standard"
            finding["unverifiedEvidence"] = [desc]
            finding["reason"] = (
                f"{finding.get('reason', '')}\n"
                f"[AI07 回查] 主位置锚点不可回查（{desc}），"
                "由 Error 降级为 Warning，待 AI08 补查。"
            )
            trace.append(f"Error 降级为 Warning（standard）：{desc}")
            return finding, trace
        # Warning 且主位置不可核：剔除。
        trace.append("Warning 主位置不可回查，剔除该条")
        return None, trace

    # source 可核：校验 related，剔除失配项。
    related = finding.get("related", []) or []
    kept_related: list[dict[str, Any]] = []
    dropped: list[str] = []
    for rel in related:
        if _anchor_valid(rel, locator_query):
            kept_related.append(rel)
        else:
            dropped.append(_anchor_desc(rel))
    if dropped:
        from .review_skills import EXTRA_CHECKS
        if any(d in (*EXTRA_CHECKS,"semantic")
               for d in finding.get("directions",[])):
            # A comparison with a missing premise is no longer a supported judgment.
            trace.append("本轮对照缺少可回查的证据，暂时剔除该条。")
            return None,trace
        finding = dict(finding)
        finding["related"] = kept_related
        finding["unverifiedEvidence"] = dropped
        trace.append(
            "剔除不可回查的对照位置：" + "；".join(dropped)
        )
    return finding, trace


def _anchor_valid(source: dict[str, Any], locator_query: Any) -> bool:
    """单个 source/related 锚点是否可回查。"""
    try:
        ref = locator_query.locate_source(source)
        return bool(ref.found)
    except Exception:
        return False


def _anchor_desc(source: dict[str, Any]) -> str:
    """锚点的可读描述（留痕用）。"""
    loc = source.get("locationId", "")
    if loc:
        return f"locationId={loc}"
    page = source.get("page", source.get("pageNo", "?"))
    line = source.get("line", source.get("lineNo", "?"))
    excerpt = (source.get("excerpt", "") or "")[:30]
    return f"page={page},line={line},excerpt={excerpt!r}"


# ---------------------------------------------------------------------------
# 主审汇总入口
# ---------------------------------------------------------------------------

def _normalize_check_results(
    check_results: Any,
) -> list[CheckResult]:
    """把多种入参形态归一为 CheckResult 列表。

    接受：CheckResult 列表 / dict（direction → CheckResult 或 to_dict()）/
    to_dict() 形态的 dict 列表。
    """
    results: list[CheckResult] = []
    if check_results is None:
        return results

    if isinstance(check_results, CheckResult):
        return [check_results]

    if isinstance(check_results, dict):
        items = check_results.values()
    elif isinstance(check_results, (list, tuple)):
        items = check_results
    else:
        return results

    for item in items:
        if isinstance(item, CheckResult):
            results.append(item)
        elif isinstance(item, dict):
            direction = item.get("direction", "")
            findings = item.get("findings", []) or []
            notes = item.get("notes", []) or []
            restricted = item.get("restrictedGaps", []) or []
            results.append(
                CheckResult(
                    direction=direction,
                    findings=findings,
                    notes=notes,
                    restricted_gaps=restricted,
                )
            )
    return results


def _evidence_set(finding: dict) -> frozenset[tuple[str, str]]:
    """Keep the two ends of a semantic comparison, including distinct excerpts."""
    refs = [finding.get("source", {}), *finding.get("related", [])]
    items = [(r.get("locationId") or r.get("unitId"), _proof_text(r.get("excerpt", "")))
             for r in refs]
    return frozenset(items) if all(loc and quote for loc, quote in items) else frozenset()


def _semantic_groups(candidates: list[dict]) -> dict[str, list[dict]]:
    """Reconcile rule and model calls only when their quoted evidence agrees."""
    groups: dict[str, list[dict]] = {}
    by_pair: dict[tuple, list[tuple[str, frozenset, str | None]]] = {}
    profiles = {}
    invalid_dates = {}
    center_totals = {}
    repeated_words = {}
    # Favor complete, checked rule evidence over a shorter quotation.
    for f in sorted(candidates, key=lambda item: item.get("direction") == "semantic"):
        sig = compute_conflict_signature(f)
        proof = _evidence_set(f)
        if not proof:
            groups.setdefault(sig, []).append(f)
            continue
        key = (f.get("category"), frozenset(x[0] for x in proof))
        if f.get("ruleId") in {"AI15-R01-PROFILE-REUSE","AI25-DIARY-REUSE","AI26-INDEPENDENT-DRAWS",
                                "AI27-COMPOSITE-REUSE","AI28-ARCHIVE-NAME","AI30-MEASURED-RUN"}:
            profiles[f["localId"]] = (sig, proof, f["ruleId"])
        if f.get("ruleId")=="AI18-INVALID-DATE":
            match = re.search(r"「([^」]+)」超出公历",f.get("reason",""))
            if match and len(proof)==1:
                location,phrase = next(iter(proof))
                day = re.sub(r"\s+","",match[1])
                if day in re.sub(r"\s+","",phrase):
                    invalid_dates.setdefault(location,[]).append((day,sig))
        if f.get("ruleId")=="AI29-CENTER-RESPONSE":
            src = f["source"]
            origin = src.get("locationId") or src["unitId"]
            cells = frozenset((loc,q) for loc,q in proof if loc!=origin)
            if len(cells)>=4:
                center_totals.setdefault(origin,[]).append((sig,_proof_text(src["excerpt"]),cells))
        if f.get("ruleId")=="AI17-WORD" and len(proof)==1:
            word = re.search(r"「([^」]{1,16})」在同一句中紧邻重复",f.get("reason",""))
            if word:
                loc,q = next(iter(proof))
                if word[1]*2 in re.sub(r"\s+","",q):
                    repeated_words.setdefault(loc,[]).append((word[1],sig))
        if f.get("direction") == "semantic":
            # A single source can have several distinct, independently quoted
            # comparisons. A shared prefix alone is insufficient for de-duplication.
            sig = f"semantic:{len(groups)}"
            matches = set()
            if len(proof)==1 and f.get("category") in {"错字","词语误用","疑似重复","语句衔接"}:
                loc,q = next(iter(proof))
                why = f.get("reason","")
                for word,local in repeated_words.get(loc,()):
                    if (word*2 in re.sub(r"\s+","",q) and word in why
                            and re.search(r"重复|叠写|多写|连续出现|连用|多余|写了两次",why)):
                        matches.add(local)
            if f.get("category") in {"前后矛盾","结论与明细"}:
                explanation = re.sub(r"\s+","",f.get("reason",""))
                # A second claim about another arm in the very same paragraph
                # must not be folded into this one. Match all underlying cells.
                for loc,q in proof:
                    for local,wording,cells in center_totals.get(loc,()):
                        if wording in q and cells.issubset(proof):
                            matches.add(local)
                if re.search(r"无效日期|没有.{0,4}日|不存在|仅有.{0,4}天|只有.{0,4}天|日期无效|并无.{0,4}日|"
                             r"超出.{0,4}日期|超出.{0,4}天数|日历|公历|闰年",explanation):
                    for loc,q in proof:
                        for day,local in invalid_dates.get(loc,()):
                            if day in explanation and day in re.sub(r"\s+","",q):
                                matches.add(local)
            profile = profiles.get(f.get("corroborates"))
            if profile and f.get("category")=="数据完整性":
                if (profile[1].issubset(proof) or (profile[2] in ("AI26-INDEPENDENT-DRAWS","AI25-DIARY-REUSE","AI30-MEASURED-RUN")
                        and len(proof.intersection(profile[1]))>=4)):
                    matches.add(profile[0])
            for candidate_sig, other, model_reason in by_pair.get(key, []):
                if model_reason is not None:
                    # Different metrics in the same paragraphs can use nested
                    # quotes, or identical quotes with distinct explanations.
                    if proof == other and _proof_text(f.get("reason","")) == model_reason:
                        matches.add(candidate_sig)
                    continue
                if proof == other or (len(key[1]) >= 2 and len(proof) == len(other)
                        and all(any(loc == b and len(q) >= 5 and q in full
                                    for b, full in other) for loc, q in proof)):
                    matches.add(candidate_sig)
            if len(matches) == 1:
                sig = matches.pop()
        groups.setdefault(sig, []).append(f)
        reason = _proof_text(f.get("reason","")) if f.get("direction")=="semantic" else None
        by_pair.setdefault(key, []).append((sig, proof, reason))
    return groups


def aggregate_review(
    check_results: Any,
    *,
    locator_query: Any | None = None,
    coverage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """主审汇总：汇集候选 → 合并 → 分级 → 回查 → 去重。

    参数：
    - check_results：AI02–AI06（及 AI10–AI13）的 CheckResult 列表，或
      ``review_plain_text`` 返回的 dict（direction → to_dict()），或
      to_dict() 形态的 dict 列表。
    - locator_query：BE05 ``LocatorQuery``（可选）。提供时执行证据回查，
      不可回查的降级或剔除并留痕；None 时跳过回查（固定样例自测用）。
    - coverage：可选的覆盖说明 dict，合并各方向 notes 与回查留痕后返回。

    返回：
    {
      "findings": [...],          # 已分级去重，可直接交 finalize_results
      "coverage": {...},          # 覆盖说明（含各方向 notes、回查留痕）
      "mergeLog": [...],          # 合并/降级/剔除留痕
      "counts": {...},            # 候选数、合并后数、Error/Warning 数
    }
    """
    results = _normalize_check_results(check_results)

    # 汇集全部候选（保序）。
    candidates: list[dict[str, Any]] = []
    for res in results:
        for f in res.findings:
            candidates.append(dict(f))

    merge_log: list[str] = []
    if not candidates:
        # 零发现路径：仍返回覆盖说明。
        cov = _build_coverage(results, [], merge_log, coverage)
        return {
            "findings": [],
            "coverage": cov,
            "mergeLog": merge_log,
            "counts": {
                "candidates": 0,
                "merged": 0,
                "error": 0,
                "warning": 0,
                "dropped": 0,
                "downgraded": 0,
            },
        }

    # 1. 按签名分组（同一问题）。
    groups = _semantic_groups(candidates)

    # 2. 合并各组。
    merged: list[dict[str, Any]] = []
    for sig, group in groups.items():
        if len(group) > 1:
            merge_log.append(
                f"合并 {len(group)} 条为一条（签名 {sig}）："
                + "、".join(f.get("localId", "?") for f in group)
            )
        merged.append(merge_candidates(group))

    # 3. 证据回查（locator_query 提供时）。
    final: list[dict[str, Any]] = []
    dropped = 0
    downgraded = 0
    recheck_trace: list[str] = []
    for f in merged:
        handled, trace = recheck_evidence(f, locator_query)
        recheck_trace.extend(trace)
        if handled is None:
            dropped += 1
            continue
        if handled.get("unverifiedEvidence") and handled.get("severity") == SEVERITY_WARNING:
            # 主位置降级（Error→Warning）计一次降级。
            if "由 Error 降级" in handled.get("reason", ""):
                downgraded += 1
        final.append(handled)
    merge_log.extend(recheck_trace)

    # 4. 覆盖说明。
    cov = _build_coverage(results, final, merge_log, coverage)

    return {
        "findings": final,
        "coverage": cov,
        "mergeLog": merge_log,
        "counts": {
            "candidates": len(candidates),
            "merged": len(final),
            "error": sum(1 for f in final if f["severity"] == SEVERITY_ERROR),
            "warning": sum(1 for f in final if f["severity"] == SEVERITY_WARNING),
            "dropped": dropped,
            "downgraded": downgraded,
        },
    }


def _build_coverage(
    results: list[CheckResult],
    findings: list[dict[str, Any]],
    merge_log: list[str],
    base_coverage: dict[str, Any] | None,
) -> dict[str, Any]:
    """构建覆盖说明：各方向 notes、回查留痕、未核实范围。"""
    cov: dict[str, Any] = dict(base_coverage) if base_coverage else {}
    cov.setdefault("directions", {})
    for res in results:
        entry: dict[str, Any] = {
            "candidateCount": len(res.findings),
            "notes": list(res.notes),
        }
        if res.restricted_gaps:
            entry["restrictedGaps"] = list(res.restricted_gaps)
        cov["directions"][res.direction] = entry
    # 未核实证据（回查留痕）。
    unverified = [
        {"localId": f.get("localId", ""), "evidence": f.get("unverifiedEvidence", [])}
        for f in findings
        if f.get("unverifiedEvidence")
    ]
    if unverified:
        cov["unverifiedEvidence"] = unverified
    if merge_log:
        cov["mergeLog"] = list(merge_log)
    return cov


# ---------------------------------------------------------------------------
# 到 BE07 finalize_results 的转换
# ---------------------------------------------------------------------------

def candidates_to_finalize_findings(
    check_results: Any,
    *,
    locator_query: Any | None = None,
) -> list[dict[str, Any]]:
    """把检查器候选转成 ``finalize_results`` 的 findings 入参。

    执行完整的合并 → 分级 → 回查 → 去重流水线，返回已分级去重的
    findings 列表（契约 0.2 第 3 节结构，无 id；id 由 BE07 分配）。
    """
    return aggregate_review(check_results, locator_query=locator_query)["findings"]


def to_finalize_payload(
    check_results: Any,
    *,
    locator_query: Any | None = None,
    coverage: dict[str, Any] | None = None,
    restricted_note: str = "",
) -> dict[str, Any]:
    """构造 ``finalize_results`` 的完整入参（findings + coverage + note）。

    返回 dict 含 ``findings``、``coverage``、``restricted_note``，可直接
    解包传给 ``BE07 finalize_results`` / ``ResultService.finalize``。
    """
    agg = aggregate_review(
        check_results, locator_query=locator_query, coverage=coverage
    )
    return {
        "findings": agg["findings"],
        "coverage": agg["coverage"],
        "restricted_note": restricted_note,
        "aggregate": agg,
    }
