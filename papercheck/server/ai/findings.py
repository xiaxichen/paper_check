"""AI02/AI03 候选 findings 结构（契约 0.2 第 3 节数据字典）。

只输出候选：`id` 由 BE07 合并排序后统一分配，分支内部以 `localId`
追踪本轮记录。字段口径：

- severity：直接可证的错误或矛盾为 Error，待判断的具体疑点为 Warning。
- minTier：每条意见的最低显示档位。所有 Error 的最低档为 relaxed；
  Warning 按证据与类别给档（残句、重复、列举遗漏从 standard 起，
  有具体依据的措辞冗余从 strict 起）。最终分级由 AI07 复核裁定。
- source / related：位置与摘录。页码与行号从 1 起算；行号不可靠时
  用章节、段落、图表编号与区域定位。related 与 source 同结构。
- checkedScope：缺项类意见实际核对过的范围。
- references：指南依据，一般文内笔误为空列表。
- reason：具体差异、判断依据；原句、算式与图形估读分开表述。

模块另提供 validate_candidate()：测试与 BE07 校验前自查结构。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..models import TIER_ORDER

SEVERITY_ERROR = "Error"
SEVERITY_WARNING = "Warning"
VALID_SEVERITIES = frozenset({SEVERITY_ERROR, SEVERITY_WARNING})

# 分支方向标识（非契约字段，仅供本轮追踪与分派回执）。
DIRECTION_AI02 = "AI02"
DIRECTION_AI03 = "AI03"
DIRECTION_AI06 = "AI06"
DIRECTION_AI07 = "AI07"

# 候选记录字段（契约第 3 节 + 分支追踪字段）。
CONTRACT_FIELDS = (
    "severity",
    "category",
    "minTier",
    "source",
    "related",
    "checkedScope",
    "references",
    "reason",
)
BRANCH_FIELDS = ("direction", "localId", "ruleId", "modelConsult")

# 类别词表（写明问题性质；S 页样表口径 + AI03/AI04/AI05 扩展）。
CATEGORIES = frozenset(
    {
        "错字",
        "词语误用",
        "疑似漏字",
        "标点",
        "疑似残句",
        "编号缺项",
        "编号重复",
        "引用缺项",
        "疑似遗漏",
        "疑似重复",
        "计算错误",
        "前后矛盾",
        "图题冲突",
        # AI12 专业缺项（标注登记表 S07/S13/S14 期望类别）。
        "专业缺项",
        # AI11 B 组类别（结论与明细、疑似遗漏）。
        "结论与明细",
        "统计报告", "统计核对", "数据完整性", "图像重复", "论证跳跃", "终点一致性",
        "语句衔接", "指代不清", "日期核对", "时间顺序", "人数去向", "报告遗漏",
        "引文编号", "引用失效", "草稿残留", "表格异常", "时间间隔", "措辞含混",
    }
)


def make_source(
    *,
    page: int,
    excerpt: str,
    unit_id: str = "",
    line: int | None = None,
    section: str | None = None,
    locator: str = "paragraph",
    note: str = "",
) -> dict[str, Any]:
    """构造 source / related 元素。页码与行号从 1 起算。"""
    src: dict[str, Any] = {
        "page": page,
        "excerpt": excerpt,
        "unitId": unit_id,
        "locator": locator,
    }
    if line is not None:
        src["line"] = line
    if section:
        src["section"] = section
    if note:
        src["note"] = note
    return src


def make_finding(
    *,
    direction: str,
    local_id: str,
    rule_id: str,
    severity: str,
    category: str,
    min_tier: str,
    source: dict[str, Any],
    related: list[dict[str, Any]] | None = None,
    checked_scope: list[str] | None = None,
    references: list[dict[str, Any]] | None = None,
    reason: str = "",
    model_consult: str = "rule-only",
) -> dict[str, Any]:
    """构造一条候选 finding。Error 的最低档强制为 relaxed（契约约定）。"""
    if severity == SEVERITY_ERROR:
        min_tier = "relaxed"
    return {
        "direction": direction,
        "localId": local_id,
        "ruleId": rule_id,
        "severity": severity,
        "category": category,
        "minTier": min_tier,
        "source": source,
        "related": related or [],
        "checkedScope": checked_scope or [],
        "references": references or [],
        "reason": reason,
        "modelConsult": model_consult,
    }


def validate_candidate(f: dict[str, Any]) -> list[str]:
    """返回违规列表；空列表表示结构符合契约。"""
    problems: list[str] = []
    for key in CONTRACT_FIELDS:
        if key not in f:
            problems.append(f"missing field: {key}")
    if problems:
        return problems
    if f["severity"] not in VALID_SEVERITIES:
        problems.append(f"invalid severity: {f['severity']}")
    if f["minTier"] not in TIER_ORDER:
        problems.append(f"invalid minTier: {f['minTier']}")
    if f["severity"] == SEVERITY_ERROR and f["minTier"] != "relaxed":
        problems.append("Error finding must have minTier=relaxed")
    for key in ("source",):
        loc = f[key]
        if not isinstance(loc, dict):
            problems.append(f"{key} must be dict")
            continue
        for sub in ("page", "excerpt"):
            if sub not in loc:
                problems.append(f"source.{sub} missing")
        if "page" in loc and not isinstance(loc["page"], int):
            problems.append("source.page must be int")
        if "line" in loc and not isinstance(loc["line"], int):
            problems.append("source.line must be int")
    if not isinstance(f["related"], list):
        problems.append("related must be list")
    for i, rel in enumerate(f["related"]):
        if not isinstance(rel, dict) or "page" not in rel or "excerpt" not in rel:
            problems.append(f"related[{i}] malformed")
    if not isinstance(f["checkedScope"], list) or not all(
        isinstance(x, str) for x in f["checkedScope"]
    ):
        problems.append("checkedScope must be list[str]")
    if not isinstance(f["references"], list):
        problems.append("references must be list")
    for i, ref in enumerate(f["references"]):
        for sub in ("kind", "title", "version", "section", "relevance"):
            if sub not in ref:
                problems.append(f"references[{i}].{sub} missing")
        if ref.get("kind") not in ("domestic", "international"):
            problems.append(f"references[{i}].kind invalid")
    if not f["reason"]:
        problems.append("reason must be non-empty")
    return problems


@dataclass
class CheckResult:
    """单个检查器一轮执行的输出。

    findings 为候选清单（无 id）；notes 记录排除说明、覆盖缺口与
    受限提示，供 AI07/AI08 与 coverage 汇总使用。
    restricted_gaps 为结构化受限登记（AI12：关键证据页不可读而
    未作强制判断的缺项），供 coverage 汇总使用。
    """

    direction: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    restricted_gaps: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "direction": self.direction,
            "findings": self.findings,
            "notes": self.notes,
            "counts": {
                "total": len(self.findings),
                "error": sum(1 for f in self.findings if f["severity"] == SEVERITY_ERROR),
                "warning": sum(
                    1 for f in self.findings if f["severity"] == SEVERITY_WARNING
                ),
            },
        }
        if self.restricted_gaps:
            out["restrictedGaps"] = self.restricted_gaps
        return out
