"""Record only explicit model actions. No text similarity or category-dependent grading."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
import json

from . import semantic


def assessment(value, evidence):
    """Store the model's safe, public description of its work, scoped to received IDs."""
    if not isinstance(value, dict):
        return {}
    description = {}
    for key in ("discipline", "kind", "reason"):
        if isinstance(value.get(key), str) and value[key].strip():
            try:
                description[key] = semantic.safe_text(value[key], limit=500)
            except semantic.EvidenceError:
                continue
    methods = value.get("methods")
    if isinstance(methods, list):
        description["methods"] = [name for m in methods if (name := semantic.safe_category(m))]
    focus = value.get("focus")
    if isinstance(focus, list):
        description["focus"] = list(dict.fromkeys(k for k in focus if isinstance(k, str) and k in evidence))
    files = {k.partition("R")[0] for k in evidence if k.startswith("M")}
    materials = value.get("materials")
    if isinstance(materials, list):
        for item in materials:
            if (not isinstance(item, dict) or not isinstance(item.get("file"), str)
                    or item["file"] not in files):
                continue
            try:
                note = {"file": item["file"], "role": semantic.safe_text(item.get("role"), limit=300),
                        "reason": semantic.safe_text(item.get("reason"), limit=1000)}
            except semantic.EvidenceError:
                continue
            description.setdefault("materials", []).append(note)
    return description


def publish_assessments(coverage, descriptions, plan, complete):
    if not descriptions:
        return
    assignments, methods, materials = [], {}, []
    domain = ""
    kind = "model"
    for row in descriptions:
        if row.get("discipline"):
            domain = row["discipline"]
            kind = row.get("kind") or "model"
        for method in row.get("methods", []):
            methods[method] = row.get("reason", "")
        for item in row.get("materials", []):
            materials.append({**item, "batch": row["batch"]})
        for key in row.get("focus", []):
            unit, _ = plan.fragments[key]
            assignments.append({"section": unit.section or "", "page": unit.page, "locationId": unit.unit_id,
                                "skills": row.get("methods", []), "evidence": row.get("reason", "")})
    if domain or assignments:
        coverage["discipline"] = {"kind": kind, "label": domain, "assignments": assignments}
    if materials:
        coverage["materialRoles"] = materials
    if methods:
        coverage["reviewSkills"] = {"revision": "3033", "skills": [
            {"id": f"method-{i}", "name": name, "scope": reason or name, "limit": "", "example": "",
             "directions": ["semantic"], "status": "screened" if complete else "limited"}
            for i, (name, reason) in enumerate(methods.items(), 1)]}


def withdrawals(rows, prior_ids):
    if not isinstance(rows, list):
        raise ValueError("decision")
    removed = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            raise ValueError("decision")
        key = row["id"]
        if key not in prior_ids or key in removed:
            raise ValueError("decision")
        removed[key] = semantic.safe_text(row.get("reason"))
    return removed


def actions(data, prior_ids):
    """Validate a model-authored decision set before applying any part of it."""
    removed = withdrawals(data.get("withdrawals", []), prior_ids)
    keep, groups = data.get("keepIds", []), data.get("merges", [])
    if not isinstance(keep, list) or not isinstance(groups, list):
        raise ValueError("decision")
    occupied = set(removed)
    combinations = []
    for group in groups:
        if not isinstance(group, dict) or not isinstance(group.get("mergeIds"), list):
            raise ValueError("decision")
        lead, others = group.get("keepId"), group["mergeIds"]
        if not others:
            raise ValueError("decision")
        # A prior ID can participate in only one action in this response.
        for key in (lead, *others):
            if not isinstance(key, str) or key not in prior_ids or key in occupied:
                raise ValueError("decision")
            occupied.add(key)
        valid = {"keepId": lead, "mergeIds": others}
        if group.get("reason"):
            valid["reason"] = semantic.safe_text(group["reason"])
        combinations.append(valid)
    for key in keep:
        if not isinstance(key, str) or key not in prior_ids or key in occupied:
            raise ValueError("decision")
        occupied.add(key)
    return {"withdrawals": removed, "keepIds": keep, "merges": combinations}, occupied


def merge_members(group):
    return {group["keepId"], *group["mergeIds"]}


def resolved_ids(reply):
    """Count only explicit actions that survived all receipt and evidence checks."""
    handled = {*reply.get("keepIds", ()), *reply.get("withdrawals", {})}
    for group in reply.get("merges", ()):
        handled.update(merge_members(group))
    for finding in reply.get("findings", ()):
        handled.update(finding.get("mergeIds", ()))
    return handled


def bind_supplement_actions(targets, valid, issues, decisions, findings):
    """Restrict changes to independently acknowledged prior opinions.

    A withdrawal requires a clear receipt. A group whose member lacks proof
    is retried together. Other valid groups stay independent.
    """
    by_prior = {t.prior_id: t.key for t in targets}
    eligible = {k for k, target in by_prior.items()
                if target in valid and valid[target]["verdict"] != "uncertain"}

    def reject(keys):
        for key in keys & eligible:
            target = by_prior[key]
            valid.pop(target)
            issues[target] = "decision"
            eligible.remove(key)

    claims = set()
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        target = finding.get("targetId")
        if target is None and len(targets) == 1:
            target = targets[0].key
        if isinstance(target, str):
            claims.add(target)
    unchanged = set(decisions["keepIds"]) | set(decisions["withdrawals"])
    for key in list(eligible):
        target = by_prior[key]
        verdict = valid[target]["verdict"]
        # A new claim contradicts an explicit clear, just as an issue receipt
        # contradicts an instruction to withdraw or keep that opinion as-is.
        if (verdict == "clear" and target in claims) or (verdict == "issue" and key in unchanged):
            reject({key})
    for group in decisions["merges"]:
        members = merge_members(group)
        if members - eligible:
            reject(members)
    decisions["merges"] = [g for g in decisions["merges"] if merge_members(g) <= eligible]
    decisions["withdrawals"] = {k: v for k, v in decisions["withdrawals"].items() if k in eligible}
    decisions["keepIds"] = [k for k in decisions["keepIds"] if k in eligible]
    return eligible


def _append_evidence(finding, anchors):
    # Coalesce repeated references to exactly the same physical quote only
    # within one model-requested combination or calculation.
    existing = {(ref["unitId"], ref["excerpt"], ref.get("offset")) for ref in [finding["source"], *finding["related"]]}
    for ref in anchors:
        key = ref["unitId"], ref["excerpt"], ref.get("offset")
        if key not in existing:
            finding["related"].append(deepcopy(ref))
            existing.add(key)


def _combine(primary, others, active):
    for key in others:
        old = active.pop(key)
        _append_evidence(primary, [old["source"], *old["related"]])
        primary["originalIds"].extend(old["originalIds"])
        primary["mergedCount"] += old["mergedCount"]
        if old.get("reviewBasis"):
            # Keep the lead judgement first and preserve distinct grounds
            # from all findings the model explicitly chose to combine.
            basis = primary.setdefault("reviewBasis", {})
            for name, text in old["reviewBasis"].items():
                existing = basis.get(name, "")
                if text not in existing.split("\n"):
                    basis[name] = existing + ("\n" if existing else "") + text
        for field in ("references", "checkedScope", "calculations", "skillIds"):
            for entry in old.get(field, []):
                if entry not in primary.setdefault(field, []):
                    primary[field].append(deepcopy(entry))


def apply(active, reply):
    """Replaying the stored sequence has the same result as the original run."""
    for key in reply.get("withdrawals", {}):
        active.pop(key)
    for group in reply.get("merges", []):
        _combine(active[group["keepId"]], group["mergeIds"], active)
    for finding in reply["findings"]:
        current = deepcopy(finding)
        _combine(current, finding.get("mergeIds", []), active)
        active[current["localId"]] = current


def _pin_operand(operand, anchor):
    """Local read metadata. Never add to the model's transport or tool history."""
    operand["locationId"] = anchor["unitId"]
    if type(anchor.get("offset")) is int:
        operand["quoteOffset"] = anchor["offset"]
    else:
        operand.pop("quoteOffset",None)


@contextmanager
def rebind_calculation_anchors(finding, anchors=None):
    """Carry only verified links through version rebinding and PDF line mapping.

    Bind to the actual referenced object before the caller mutates its id and
    offset. Older tool journals recorded only the pre-issued source key and
    optional column, so they may use the original sealed key map. An ambiguous
    or unmatched historical input keeps its value without a misleading link.
    """
    pins=[]
    for calc in finding.get("calculations",()):
        for operand in calc.get("operands",()):
            uid=operand.pop("locationId",None)
            offset=operand.pop("quoteOffset",None)
            allowed={uid} if uid else set()
            if anchors is not None:
                key=operand["id"].partition("P")[0]
                if "column" in operand:
                    options={anchors.get(f"{key}:{operand['column']}")}
                elif uid:
                    options={anchors.get(f"{key}:0")}
                else:
                    options={v for k,v in anchors.items() if k.startswith(key+":")}
                allowed=allowed & options if uid else options
            candidates={(ref["unitId"],ref.get("offset")):ref
                        for ref in [finding["source"],*finding.get("related",())]
                        if ref["unitId"] in allowed and ref["excerpt"]==operand["quote"]
                        and (offset is None or ref.get("offset")==offset)}
            if len(candidates)==1:
                pins.append((operand,next(iter(candidates.values()))))
    yield
    for operand,anchor in pins:
        _pin_operand(operand,anchor)


def attach_calculations(finding, results, fragments):
    for key in finding.get("calculationIds", []):
        scoped = finding.get("targetId"), key
        result = results[scoped] if scoped in results else results[key]
        anchors = [semantic._evidence(r, fragments) for r in result["operands"]]
        saved = deepcopy(result)
        for operand,anchor in zip(saved["operands"],anchors):
            _pin_operand(operand,anchor)
        finding.setdefault("calculations", []).append(saved)
        _append_evidence(finding, anchors)
        if result.get("formula"):
            # All operands and locations came from the approved packet. Do not
            # copy the model's arithmetic or rewrite its stated conclusion.
            calculation=f"AI 要求复算 {result['formula']} = {result['value']}{result['unit']}"
            if "digits" in result:
                calculation += f"（{result['rounding'].rstrip('。')}）"
            finding["checkedScope"].append(calculation)
            for idx,r in enumerate(result["operands"],1):
                if r.get("position"):
                    finding["checkedScope"].append(f"复算输入 {idx} · {r['position']} · {r['value']}")
            continue
        # Preserve existing journals created before formulas were persisted.
        operands = [r["value"] for r in result["operands"]]
        op = result["operation"]
        symbols = {"sum": " + ", "subtract": " − ", "multiply": " × ", "divide": " ÷ ", "percent": " ÷ "}
        equation = (symbols[op].join(operands) if op != "mean"
                    else "(" + " + ".join(operands) + ") ÷ " + str(len(operands)))
        if op == "percent":
            equation += " × 100"
        finding["checkedScope"].append(f"AI 要求复算 {equation} = {result['value']}{result['unit']}")


def _part_reference(ref, plan, key_for_anchor):
    """Recover one verified interval, never the first copy of a repeated quote.

    A text anchor stores a unit-relative offset, a cell anchor stores a
    cell-relative one. The review protocol expects the former relative to
    the transmitted part, the latter relative to the entire physical cell.
    """
    address = key_for_anchor.get(ref["unitId"])
    if not address or not ref.get("excerpt"):
        return None
    origin, column = address
    source = plan.sources[origin]
    quote = ref["excerpt"]
    unit = source.unit
    text = source.cells[column][1] if column else unit.text
    offset = ref.get("offset")
    if offset is None:
        offset = text.find(quote)
        if offset < 0 or text.find(quote, offset+1) >= 0:
            return None
    if type(offset) is not int or offset < 0 or not text.startswith(quote, offset):
        return None
    parts = plan.parts[origin]
    start = offset
    if column:
        if len(parts)>1:
            cell = unit.cell_ranges.get(ref["unitId"])
            if not cell or unit.text[slice(*cell)] != text:
                return None
            start += cell[0]
        else:
            # No row-relative arithmetic is needed for an unsplit cell.
            start = 0
    for part in parts:
        fragment = plan.fragments[part][1]
        relative = start - plan.offsets[part]
        if relative < 0 or relative + len(quote) > len(fragment):
            continue
        if not (column and len(parts)==1) and not fragment.startswith(quote,relative):
            continue
        address = {"id":part}
        if column:
            address["column"] = column
        if len(parts) > 1 or quote != text:
            address["offset"] = offset if column else relative
            # Preserve the exact words in short excerpts. For lengthy ranges
            # only the index is projected; the target window holds the text.
            if len(quote) <= 120:
                address["quote"] = quote
            else:
                address["length"] = len(quote)
        return address
    return None


def prior(finding, key_for_anchor, plan):
    """Only emit grounded references to re-readable, authorized parts."""
    refs = [_part_reference(ref, plan, key_for_anchor)
            for ref in [finding["source"], *finding["related"]]]
    if any(item is None for item in refs):
        return None
    return {"id": finding["localId"], "category": finding["category"], "severity": finding["severity"],
            "minTier": finding["minTier"], "reason": finding["reason"], "evidence": refs}


def wire_cost(value):
    """Exact UTF-8 byte count after insertion into the JSON chat envelope."""
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return len(json.dumps(raw, ensure_ascii=False).encode())


def _summary(row, length):
    if length is None or len(row["reason"]) <= length:
        return row
    item = dict(row)
    item["reasonExcerpt"] = item.pop("reason")[:length]
    return item


def prior_view(active, key_for_anchor, budget, plan):
    """Prefer the full set. Return a bounded part only when the caller can track the rest."""
    rows = [r for f in active.values() if (r := prior(f, key_for_anchor, plan))]
    for length in (None, 120, 72, 36):
        result = [_summary(row, length) for row in rows]
        used = wire_cost(result)
        if used <= budget:
            return result, used
    packed, used = [], 4
    for row in result:
        needed = wire_cost(row) + 1
        if used + needed > budget:
            break
        packed.append(row)
        used += needed
    return packed, used


def opinion_target(finding, plan, key_for_anchor):
    """Use an original, authorized source as the target proof for an existing opinion."""
    packet = prior(finding, key_for_anchor, plan)
    if packet is None:
        # Keep it in the prior pool as pending. Guessing would overstate the
        # review, and dropping the finding would erase the user's evidence.
        return None, 0
    return packet["evidence"][0]["id"], wire_cost(_summary(packet, 120))
