"""Recheck a previous clinical gap against readable units of the new manuscript."""
from __future__ import annotations

import re
import unicodedata

from .ai11_pbpk import _SENS_ENDPOINT, _reported_endpoint, _sensitivity_covers, _sensitivity_inventory
from .ai12_guideline import (
    _blq_observed, _declared_version, _is_searchable, _labelled_row, _parameter_trigger,
)
from .material_gaps import BLQ, PARAM, PROMISE
from .scope_match import (
    attachment_policy, blq_handling, clauses, extract_scopes, parameter_evidence,
    scope_compatible,
)
from .units import DocumentText, KIND_HEADING, KIND_TABLE_CAPTION, KIND_TABLE_ROW, TextUnit


_UNCERTAIN = re.compile(
    r"可能|或|考虑|是否|尚待|待(?:定|确认|补|核实)|未知|不详|不明|不确定|未确定|(?<!模)拟(?!合)"
    r"|尚未|计划|将(?:对|会|采用|报告|取消|另卷)|若|假设|建议|仅供参考|部分|其余|分别|撤回"
    r"|否决|尚在讨论|待讨论|(?:应|需)(?:该|当|要)?(?:予以|予)?(?:剔除|排除|替代|采用|取消|另卷)"
    r"|未(?:另卷|取消|核实|说明|提供|报告|明确|给出|剔除|采用|执行|开展|实施)|[?？]"
)
_CROSS_REFERENCE = re.compile(
    r"(?:(?:参?见|参照|详列于|列于)\s*)?(?:图|表|附录|附件|文献|第)\s*[A-Za-z\d.一二三四五六七八九十-]+"
    r"|[\[［【]\s*\d+\s*[\]］】]"
)


def _normalize(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold().rstrip("。.;")


def _retained(excerpt: str, unit: TextUnit) -> bool:
    """Allow moved paragraphs, an appended explanation and populated table cells."""
    text = _normalize(unit.text)
    if text == excerpt:
        return True
    before, found, after = text.partition(excerpt)
    if not found or (before and before[-1] not in "。;"):
        return False
    if excerpt[-1].isdigit() and re.match(r"[.,]\d", after):
        return False
    if not after or after[0] in "。;,.":
        return True
    return unit.kind == KIND_TABLE_ROW and not (excerpt[-1].isdigit() and after[0].isdigit())


def _guideline_parts(doc: DocumentText, blq: bool):
    # Keep the AI12 table coordinates, local title and unique model declaration.
    # The gap checker emits only *unresolved* objects, so obtain anchors here.
    version = "" if blq else _declared_version(doc)
    captions = {u.unit_id: u.text for u in doc.units if u.kind == KIND_TABLE_CAPTION and not u.unread}
    headers = {}
    for unit in doc.units:
        if (unit.unread or not _is_searchable(unit) or unit.kind == KIND_HEADING
                or re.match(r"\s*(?:#|参考文献|references)", unit.text, re.I)):
            continue
        context, text = unit.section or "", unit.text
        if unit.table_key is not None:
            header = headers.setdefault(unit.table_key, unit)
            if header is unit and unit.cells and re.search(r"参数名称|组别|记录数|估计方法|数据来源|引文", text):
                continue
            if header is not unit and re.search(r"参数|组别|队列|版本|来源|方法|记录数|BLO?Q", header.text, re.I):
                context += " " + header.text
                text = _labelled_row(unit, header)
            context += " " + captions.get(unit.table_caption_id, "")
        if blq and not re.search(r"BLO?Q|定量下限|LLOQ", text + context, re.I):
            continue
        if version and not any("version" in obj for obj in extract_scopes(context)):
            context += " " + version
        for part in clauses(text):
            yield unit, part, context


def _guideline_evidence(rule: str, target: dict, excerpt: str, doc: DocumentText):
    blq = rule == BLQ
    trigger = None
    hits, policies = {}, set()
    for unit, part, context in _guideline_parts(doc, blq):
        scopes = extract_scopes(part, context)
        if blq:
            for obj in scopes:
                obj.pop("parameter", None)
        if trigger is None and target in scopes and _retained(excerpt, unit):
            observed = (_blq_observed(unit, part) if blq else
                        _parameter_trigger(part, target, unit.kind == KIND_TABLE_ROW))
            if observed:
                trigger = unit.unit_id
        # Scope compatibility permits an explicit universal policy. A statement
        # about a narrower subset cannot establish a general disclosure.
        if not any(obj.keys() <= target.keys() and scope_compatible(target, obj, part)
                   for obj in scopes):
            continue
        if _UNCERTAIN.search(part) or re.search(r"[?？]", unit.text):
            continue
        if len(scopes) > 1 and not re.search(r"均|全部|一致", part):
            continue
        if blq:
            if not blq_handling(part, context):
                continue
            if (re.search(r"排除|剔除|未纳入|不纳入|删去", part)
                    and re.search(r"替代|替换|代入|插补|填补|以零计|LLOQ\s*/\s*2", part, re.I)):
                return None
            fields = {"handling"}
        else:
            if "parameter" not in target and not re.search(r"参数", part + context):
                continue
            fields = parameter_evidence(part)
            if not fields or re.search(r"(?:来源[为是于]|取自|来自|方法为)\s*(?:文献|数据集|无|[-—/]+)?\s*$", part):
                continue
        policy = attachment_policy(rule, part, target, context)
        if blq and not policy:
            policy = _normalize(part)
        if policy:
            policies.add(policy)
        for field in fields:
            hits.setdefault(field, unit.unit_id)
    # Field loss in the new manuscript is a gap even if the *previously*
    # missing field is now present. Return both grounds for later inspection.
    required = ("handling",) if blq else ("source", "method")
    if not trigger or len(policies) > 1 or not all(hits.get(k) for k in required):
        return None
    return list(dict.fromkeys([trigger, *(hits[k] for k in required)]))


def _promise_evidence(target: dict, excerpt: str, doc: DocumentText):
    trigger, hits, results = None, {}, {}
    for item in _sensitivity_inventory(doc):
        if item.kind == "promise":
            if item.scope == target and _retained(excerpt, item.unit):
                trigger = trigger or item.unit.unit_id
            continue
        if not _sensitivity_covers(target, item):
            continue
        if item.kind in ("undone", "unread"):
            return None
        if item.kind not in ("result", "deferred") or _UNCERTAIN.search(item.text):
            continue
        if (item.scope.keys() - target.keys() - {"condition", "endpoint"}
                or re.search(r"[?？]", item.unit.text)):
            continue
        if item.kind == "deferred" and not re.search(
                r"另卷|另行提交|另文|不适用|取消|推迟|不再开展|不再报告|范围限定为", item.text):
            continue
        if item.kind == "result":
            # A page, table or reference number alone gives no endpoint result.
            text = _CROSS_REFERENCE.sub("", item.text)
            endpoints = list(_SENS_ENDPOINT.finditer(text))
            endpoint = item.scope.get("endpoint", "").casefold()
            if endpoints and not any(
                    m.group().casefold() == endpoint and _reported_endpoint(text, endpoints, i)
                    for i, m in enumerate(endpoints)):
                continue
            if not endpoints and text != item.text:
                continue
            # Two distinct accounts for the same perturbation need review.
            key = item.scope.get("condition"), endpoint
            statement = _normalize(text)
            if results.setdefault(key, statement) != statement:
                return None
        hits.setdefault(item.kind, item.unit.unit_id)
    if not trigger or len(hits) != 1:
        return None
    return list(dict.fromkeys([trigger, *hits.values()]))


def positive_evidence(finding: dict, doc: DocumentText) -> list[str] | None:
    """Return current unit IDs, retained trigger first, only for explicit disclosures."""
    rule, obj, source = finding.get("ruleId"), finding.get("gapObject"), finding.get("source")
    if not isinstance(obj, dict) or not isinstance(source, dict):
        return None
    if source.get("materialPath") or source.get("locator") == "material":
        return None
    raw = source.get("excerpt")
    if not isinstance(raw, str) or not (excerpt := _normalize(raw)):
        return None
    if not all(isinstance(v, str) and v for v in obj.values()):
        return None
    if rule == PROMISE and obj:
        return _promise_evidence(obj, excerpt, doc)
    if ((rule == BLQ and obj.get("missing") == "handling")
            or (rule == PARAM and obj.get("missing") in ("source", "method", "both"))):
        target = {k: v for k, v in obj.items() if k != "missing"}
        return _guideline_evidence(rule, target, excerpt, doc)
    return None
