"""Local review receipts. Only verified excerpts may accompany a referral."""
from __future__ import annotations

import re
from collections import Counter


PENDING = {
    "verification": "AI 补证后仍需核实。请对照下方已定位的原文和原疑点。",
    "uncertain": "AI 要求人工核实。请对照所列原文和判断依据。",
}

# Names of historical exclusions remain available to the read-only history view.
# The current review uses only technical error codes.
# Never persist str(exc). A library error or a malformed provider field can
# include arbitrary text even when the validator usually raises a fixed string.
EXCLUSIONS = {
    "uncertain": "模型要求人工核实该处",
    "conflict": "逐项回执与模型意见需重新确认",
    "grade": "缺少有效的模型级别或显示档位",
    "coordinate": "页码或行号与原文位置不符",
    "judgment": "缺少模型意见类别或理由",
    "target": "意见与本批目标编号不匹配",
    "merge": "模型合并或撤回的编号未能确认",
    "calculation": "计算请求或原始操作数尚未核实",
    "program": "程序语句或输出日志中的语言提示",
    "term": "该用词已在本轮审查词表中确认",
    "navigation": "目录和正文题注属于同一导航关系",
    "invalid": "字段或证据编号无效",
    "quote": "引文未匹配原文",
    "location": "同一段或单元格中引文重复或所指起点有误，请补充完整原句、具体第几次或起始字符位置",
    "column": "表格引文未唯一定位到单元格，请核对对应列",
    "header": "同一行有重复读数，所指列缺少对应表头引文",
    "number": "引文或理由中的数字未通过核对",
    "safety": "含外部地址、敏感信息或操作指令",
    "allegation": "涉及主观指控",
    "rewrite": "理由含改写方案",
    "reference": "缺少可核实的专业依据",
    "evidence": "缺少独立对照",
    "relation": "引文间缺少可核实的关联",
    "series": "数据来源或实测数列未通过核对",
    "scope": "缺少本批报告原文",
    "image": "页图证据未通过核对",
    "anchor": "原文位置未通过最终核验",
    "storage": "待核意见未能安全保存",
    "unreviewed": "该疑点所属目标缺少有效回执，已保留原疑点待复核",
}


def exclusion_code(exc: Exception) -> str:
    if not isinstance(exc, ValueError):
        return "invalid"
    reason = str(exc)
    for code, label in EXCLUSIONS.items():
        if label == reason:
            return code
    for code, term in (
        ("header", "表头"), ("number", "截断|数值|数字"), ("column", "列号|单元格"),
        ("location", "归属|位置|段内"), ("allegation", "主观定性"),
        ("safety", "操作指令|字符格式"), ("reference", "文内依据"),
        ("relation", "共同的对象"), ("series", "实测|数列|测量|记录来源"),
        ("evidence", "对照|两端证据|相同引文"), ("scope", "与本批报告原文"),
        ("image", "页图|读图|转录行|原图|图表|交叉引用"),
    ):
        if re.search(term, reason):
            return code
    return "invalid"


_REF_ID = re.compile(r"(?:U[1-9][0-9]*|M[1-9][0-9]*R[1-9][0-9]*)(?:P[1-9][0-9]*)?")
REF_IN_REASON = re.compile(r"(?<![A-Za-z0-9])" + _REF_ID.pattern + r"(?![A-Za-z0-9])")


def known_refs(row, evidence) -> list[str]:
    """Keep only opaque references actually supplied with this request."""
    if not isinstance(row, dict):
        return []
    related = row.get("related")
    refs = [row.get("source")]
    if isinstance(related, list):
        refs.extend(related)
    return list(dict.fromkeys(
        key for ref in refs if isinstance(ref, dict)
        and isinstance(key := ref.get("id"), str) and key in evidence and _REF_ID.fullmatch(key)
    ))


def exclusion_detail(batch, index, category, code, refs) -> dict:
    """Rebuild a closed, content-free record, including on receipt replay."""
    from .semantic import safe_category
    category = safe_category(category)
    if not isinstance(code, str) or code not in EXCLUSIONS:
        code = "invalid"
    return {
        "batch": batch if type(batch) is int and batch > 0 else 0,
        "index": index if type(index) is int and index > 0 else 0,
        "category": category, "code": code, "reason": EXCLUSIONS[code],
        "refs": list(dict.fromkeys(key for key in refs
                                  if isinstance(key, str) and _REF_ID.fullmatch(key)))
                if isinstance(refs, list) else [],
    }


def candidate_summary(admitted: int, pending: list, excluded: Counter, *,
                      details=None, pending_refs=None, rechecks=0) -> dict:
    rejected = sum(excluded.values())
    return {
        "returned": admitted + len(pending) + rejected + rechecks, "rechecks": rechecks,
        "admitted": admitted, "pending": pending, "rejected": rejected,
        "exclusions": [
            {"code": code, "reason": EXCLUSIONS[code], "count": count}
            for code, count in excluded.items() if count
        ],
        **({"details": details} if details is not None else {}),
        **({"pendingRefs": pending_refs} if pending_refs else {}),
    }


def summarize_candidates(replies, *, full=False) -> dict:
    """Combine final batch receipts once, excluding superseded attempts."""
    admitted = rechecks = 0
    pending = []
    excluded = Counter()
    details = [] if full else None
    pending_refs = {}
    for reply in replies:
        summary = reply.get("candidateReview") or {}
        if details is None and "details" in summary:
            details = []
        if reply.get("status") not in ("completed", "partial"):
            continue
        admitted += len(reply.get("findings", ()))
        rechecks += summary.get("rechecks", 0)
        pending.extend(summary.get("pending", ()))
        if details is not None:
            for item in summary.get("details", ()):
                if isinstance(item, dict):
                    details.append(exclusion_detail(item.get("batch"), item.get("index"),
                                                    item.get("category"), item.get("code"), item.get("refs")))
            for key, refs in summary.get("pendingRefs", {}).items():
                if (isinstance(key, str) and re.fullmatch(r"candidate-[1-9][0-9]*-[1-9][0-9]*", key)
                        and isinstance(refs, list)):
                    pending_refs[key] = [r for r in refs if isinstance(r, str) and _REF_ID.fullmatch(r)]
        for item in summary.get("exclusions", ()):
            code = item.get("code", "")
            excluded[code if code in EXCLUSIONS else "invalid"] += item["count"]
    return candidate_summary(admitted, pending, excluded, details=details, pending_refs=pending_refs, rechecks=rechecks)


def pending_item(finding: dict, number: int, index: int, code: str) -> dict:
    # Rebuild from the locally validated finding. In particular, never carry
    # untrusted links, filesystem paths, flags or branch metadata.
    return {
        "id": f"candidate-{number}-{index}",
        **{key: finding[key] for key in ("category", "reason", "source", "related")},
        **{key: finding[key] for key in ("severity", "minTier") if key in finding},
        "checkCode": code, "checkReason": PENDING[code],
    }
