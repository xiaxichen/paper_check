"""Validate physical page receipts and the provenance of AI transcriptions."""
from __future__ import annotations

from ..review_diagnostics import ReviewFormatError
from .semantic import EvidenceError, safe_text
from .vision_records import PREFIX

IMAGE_PROTOCOL = """
imagePages 按顺序列出本批所附 PDF 原页图像。结合真实页图、原生文字及标为 vision 的转录逐项审查。
请根据原页区分目录、题注、实图、表头和正文。转录可能有误，意见须有原稿证据。仅能估读时说明依据和精度。
根层 checkedPages 按顺序回传收到的全部页码，另用 unreadablePages 数组逐页列出看不清的页码，并在 missing 中按页码说明缺失内容，例如 {"3":"图例的单位无法辨认"}。"""


def page_receipt(reply, pages):
    checked = reply.get("checkedPages")
    missed = reply.get("unreadablePages", [])
    if (not isinstance(checked, list) or not isinstance(missed, list)
            or any(type(n) is not int for n in checked + missed)
            or checked != pages or len(set(missed)) != len(missed) or set(missed) - set(pages)):
        raise ReviewFormatError("page_receipt")
    reasons = reply.get("missing")
    result = {}
    for page in missed:
        reason = reasons.get(str(page)) if isinstance(reasons, dict) else None
        try:
            result[str(page)] = safe_text(reason, limit=512)
        except EvidenceError:
            result[str(page)] = "模型未能读清本页图表，请核对原页。"
    return result


def validate_sources(anchors, index, records):
    for source in anchors:
        uid = source["unitId"]
        if not uid.startswith(PREFIX):
            continue
        page = source["page"]
        loc = index.get_unit(uid)
        if (not loc or loc.source != "vision" or loc.pageNo != page
                or records.get(page, {}).get("status") != "ok"
                or source["excerpt"] not in loc.excerpt):
            raise EvidenceError("image")
