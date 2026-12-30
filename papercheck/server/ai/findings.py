"""AI 审查的结构化意见。保留模型给出的级别、档位和原始说明。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..models import TIER_ORDER

SEVERITY_ERROR = "Error"
SEVERITY_WARNING = "Warning"
VALID_SEVERITIES = frozenset({SEVERITY_ERROR, SEVERITY_WARNING})

CONTRACT_FIELDS = (
    "severity", "category", "minTier", "source", "related",
    "checkedScope", "references", "reason",
)


def make_source(*, page: int, excerpt: str, unit_id: str = "", line: int | None = None,
                section: str | None = None, locator: str = "paragraph", note: str = "") -> dict:
    source = {"page": page, "excerpt": excerpt, "unitId": unit_id, "locator": locator}
    if line is not None:
        source["line"] = line
    if section:
        source["section"] = section
    if note:
        source["note"] = note
    return source


def make_finding(*, direction: str, local_id: str, rule_id: str, severity: str,
                 category: str, min_tier: str, source: dict, related: list | None = None,
                 checked_scope: list | None = None, references: list | None = None,
                 reason: str = "", model_consult: str = "model-review") -> dict:
    return {
        "direction": direction, "localId": local_id, "ruleId": rule_id,
        "severity": severity, "category": category, "minTier": min_tier,
        "source": source, "related": related or [], "checkedScope": checked_scope or [],
        "references": references or [], "reason": reason, "modelConsult": model_consult,
    }


def validate_candidate(f: dict[str, Any]) -> list[str]:
    """Validate representation only. Each enum is independent of the other fields."""
    if not isinstance(f, dict):
        return ["invalid finding"]
    problems = [f"missing field: {key}" for key in CONTRACT_FIELDS if key not in f]
    if problems:
        return problems
    if not isinstance(f["severity"], str) or f["severity"] not in VALID_SEVERITIES:
        problems.append("invalid severity")
    if f["minTier"] not in TIER_ORDER:
        problems.append("invalid minTier")
    for field in ("category", "reason"):
        if not isinstance(f[field], str) or not f[field].strip():
            problems.append(f"invalid {field}")
    if not isinstance(f["related"], list):
        problems.append("invalid related")
    for loc in [f["source"], *(f["related"] if isinstance(f["related"], list) else [])]:
        if (not isinstance(loc, dict) or not isinstance(loc.get("excerpt"), str)
                or not loc["excerpt"].strip() or type(loc.get("page")) is not int
                or "line" in loc and type(loc["line"]) is not int):
            problems.append("invalid source")
    if not isinstance(f["checkedScope"], list) or not all(isinstance(x, str) for x in f["checkedScope"]):
        problems.append("invalid checkedScope")
    if not isinstance(f["references"], list) or not all(isinstance(x, dict) for x in f["references"]):
        problems.append("invalid references")
    return problems


@dataclass
class CheckResult:
    """One review receipt, before the result service assigns stable display IDs."""

    direction: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    restricted_gaps: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction, "findings": self.findings, "notes": self.notes,
            "counts": {
                "total": len(self.findings),
                "error": sum(f["severity"] == SEVERITY_ERROR for f in self.findings),
                "warning": sum(f["severity"] == SEVERITY_WARNING for f in self.findings),
            },
            **({"restrictedGaps": self.restricted_gaps} if self.restricted_gaps else {}),
        }
