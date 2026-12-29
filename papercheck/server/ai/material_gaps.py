"""Reconcile manuscript gaps against frozen, explicitly assigned evidence.

These are local checks over already read rows. Their evidence anchors live in
the same versioned index as the other material citations. Model excerpts and
the original per-checker receipts remain untouched.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from pathlib import PurePosixPath
import re

from .scope_match import attachment_matches, attachment_policy
from .ai11_pbpk import sensitivity_evidence_matches


BLQ = "AI12-GAP-GAP-BLQ-HANDLING"
PARAM = "AI12-GAP-GAP-PARAM-SOURCE"
PROMISE = "AI11-B05-SENSITIVITY-MISSING"
_TITLES = {BLQ: "BLQ 处理说明", PARAM: "参数的来源或方法", PROMISE: "敏感性分析结果或范围变更说明"}
_VERSION = re.compile(r"(?<![a-z])(?:v(?:ersion)?\.?|版本)\s*(\d+(?:\.\d+)*)", re.I)
_CITED = re.compile(r"[《「“]([^》」”\n]{1,150}\.(?:docx|pdf|xlsx))[》」”]", re.I)
_PAGE = re.compile(r"第\s*(\d+)\s*页")
# Cap a pathological cross product separately from the text reader's limits.
_MAX_TESTS = 100_000


def _versions(text):
    return {"V" + x for x in _VERSION.findall(text)}


def _context(mat):
    lines = [u.text for u in mat.pipe.doc.units if not u.unread]
    main_versions = set()
    citations = defaultdict(set)
    mentions = defaultdict(list)
    for line in lines:
        main_versions.update(_versions(line))
        for part in re.split(r"[。；\n]", line):
            for name in _CITED.findall(part):
                citations[name].update(_PAGE.findall(part))
                mentions[name].append(part)
    counts = Counter(PurePosixPath(f["path"]).name for f in mat.stats["files"])
    contexts, issues = {}, {}
    known = {f["path"] for f in mat.stats["files"]}
    for path in known:
        name = PurePosixPath(path).name
        if path in citations or (name in citations and counts[name] == 1):
            contexts[path] = citations.get(path, citations.get(name))
    for name in citations:
        if name not in known and counts[name] != 1:
            issues[name] = "主稿点名的材料未选入或同名文件不唯一"
    for limit in mat.stats["limited"]:
        path, reason = limit["path"], limit["reason"]
        if path in known:
            issues[path] = reason
    titles, versions = {}, defaultdict(set)
    pages, spans = defaultdict(set), {}
    for path, row in mat.row_map.values():
        if path not in titles:
            # Only an explicit title may supply object context to later rows.
            first = row["text"].strip()
            titles[path] = first if len(first) <= 100 and not re.search(r"[。；]|采用|结果显示|取自|剔除|替代", first) else ""
        versions[path].update(_versions(row["text"]))
        location = row["location"]
        page = _PAGE.match(location)
        if page:
            pages[path].add(page[1])
        spans.setdefault(path, [location, location])[1] = location
    for path, cited in contexts.items():
        if path in issues and cited and cited.issubset(pages[path]):
            # A different unreadable page should not override a complete,
            # explicitly scoped citation. It still appears in file coverage.
            if all(re.match(r"第 \d+ 页(?:缺少文本层|提取异常)", note)
                   for note in issues[path].split("；")):
                del issues[path]
        if path.lower().endswith(".pdf") and cited - pages[path] and path not in issues:
            issues[path] = "未提取到所引第 " + "、".join(sorted(cited - pages[path])) + " 页"
    for path in titles:
        if len(versions[path]) == 1:
            titles[path] += " " + next(iter(versions[path]))
        elif not versions[path] and path in contexts and len(main_versions) == 1:
            # A direct citation can bind an otherwise unversioned annex to a
            # single manuscript version. Never override a stated annex version.
            titles[path] += " " + next(iter(main_versions))
        elif len(versions[path]) > 1:
            titles[path] = _VERSION.sub("", titles[path])
    checked = []
    for path, (start, end) in sorted(spans.items()):
        label = mat.positions_on_disk.get(path, path)
        extent = start if start == end else f"{start} 至 {end}"
        checked.append(f"已查 {label} · {extent} 的可读内容")
    return titles, issues, checked, mentions


def _applies(path, mentions, target):
    """A named section about another object does not block this object's check."""
    from .scope_match import extract_scopes
    parts = mentions.get(path) or mentions.get(PurePosixPath(path).name)
    if not parts:
        return True
    for part in parts:
        # Exclude a file from the affected range only on a clear disjoint label.
        scopes = extract_scopes(_CITED.sub("", part))
        if any(all(not target.get(k) or target[k] == v for k,v in scope.items()) for scope in scopes):
            return True
    return False


def _matching_text(row):
    # Structured readers emit "header=value". Retain the literal row separately
    # as evidence. Fill in only a label explicitly provided by that row.
    text = re.sub(r"(?:组别|组|分组)\s*=\s*([甲乙丙丁A-Za-z0-9]+)(?=\s*\||$)", r"\1组", row["text"])
    return re.sub(r"(来源|方法|出处|版本|研究编号)\s*=", r"\1：", text)


def _subject(rule, target):
    values = list(dict.fromkeys(str(target[k]) for k in
        ("study", "version", "stage", "group", "analyte", "scenario", "parameter", "endpoint", "condition")
        if target.get(k)))
    topic = _TITLES[rule]
    if rule == PARAM:
        topic = {"source": "参数来源", "method": "参数确定方法", "both": "参数来源及确定方法"}.get(
            target.get("missing"), topic)
    return " ".join([*values, topic])


def _declared_policies(mat):
    """Keep positive claims available even when the manuscript gap is closed."""
    from .scope_match import clauses, extract_scopes
    seen = set()
    versions = set()
    for unit in mat.pipe.doc.units:
        if not unit.unread and re.search(r"本研究|模型", unit.text):
            versions.update(_versions(unit.text))
    for unit in mat.pipe.doc.units:
        if unit.unread or not re.search(r"BLO?Q|低于定量下限|唯一(?:数据)?来源|仅取自|仅来自", unit.text, re.I):
            continue
        context = unit.section or ""
        if len(versions) == 1 and not _versions(context):
            context += " " + next(iter(versions))
        for part in clauses(unit.text):
            rule = BLQ if re.search(r"BLO?Q|低于定量下限", part, re.I) else PARAM
            policy = attachment_policy(rule, part, context=context)
            if not policy:
                continue
            for obj in extract_scopes(part, context):
                if not obj.get("group" if rule == BLQ else "parameter"):
                    continue
                if rule == BLQ:
                    obj.pop("parameter", None)
                obj["missing"] = "handling" if rule == BLQ else "source"
                key = (rule, tuple(sorted(obj.items())), policy)
                if key not in seen:
                    seen.add(key)
                    yield rule, obj, policy, unit


def reconcile(mat, results):
    if not mat.stats["total"]:
        return results
    # Decisions must survive file reordering and resumed aggregation.
    pending = [(i, j) for i, r in enumerate(results) for j, f in enumerate(r.get("findings", []))
               if f.get("ruleId") in _TITLES and isinstance(f.get("gapObject"), dict)]
    declarations = list(_declared_policies(mat))
    if not pending and not declarations:
        return results
    results = list(results)
    for i in {i for i, _ in pending}:
        results[i] = {**results[i], "findings": list(results[i]["findings"])}
    titles, issues, checked, mentions = _context(mat)
    rows = sorted(mat.row_map, key=lambda rid: (mat.row_map[rid][0], rid[1]))
    cache, states = {}, Counter()
    tested = 0
    for i, j in pending:
        finding = deepcopy(results[i]["findings"][j])
        results[i]["findings"][j] = finding
        rule, target = finding["ruleId"], finding["gapObject"]
        key = rule, tuple(sorted(target.items()))
        if key not in cache:
            hits, policies, incomplete = {}, set(), {
                p:reason for p,reason in issues.items() if _applies(p, mentions, target)}
            partial_fields = {}
            for rid in rows:
                path, row = mat.row_map[rid]
                if tested >= _MAX_TESTS:
                    note = "本轮附件专业说明核对达到上限，余项待核。"
                    incomplete[mat.meta["main"]] = note
                    mat._limited(mat.meta["main"], note)
                    break
                tested += 1
                text, heading = _matching_text(row), titles[path]
                if rule == PROMISE:
                    if not sensitivity_evidence_matches(target, text, heading):
                        continue
                    policy = ""
                else:
                    if not attachment_matches(rule, target, text, heading):
                        if rule == PARAM and target.get("missing") == "both":
                            for field in ("source", "method"):
                                if field not in partial_fields and attachment_matches(
                                        rule, {**target,"missing":field}, text, heading):
                                    partial_fields[field] = rid
                        continue
                    policy = attachment_policy(rule, text, target, heading)
                if policy:
                    policies.add(policy)
                # Preserve an independent citation for each distinct condition,
                # including opposed statements within the same file.
                hits.setdefault((path, policy), rid)
            if not hits and len(partial_fields) == 2:
                for field, rid in partial_fields.items():
                    hits[(mat.row_map[rid][0], field)] = rid
            cache[key] = hits, policies, incomplete
        hits, policies, incomplete = cache[key]
        subject = _subject(rule, target)
        if len(policies) > 1:
            state = "conflict"
            message = f"{subject}存在材料冲突。所选佐证对同一对象给出互斥说明，请专家核对双方原文和适用范围。"
            finding["category"] = "前后矛盾"
        elif hits:
            state = "attachmentExplained"
            message = f"主稿未见，佐证已说明。已定位{subject}，是否须在正文单列请专家核对。"
        elif incomplete:
            state = "limited"
            message = f"主稿未见{subject}。部分佐证受限，整套材料的说明待核实。"
        else:
            state = "notFound"
            message = f"主稿及所选材料未见{subject}，请核实是否另有说明。"
        if incomplete and hits:
            message += "其他受限范围仍待核实。"
        scopes = [*checked, *(f"{path} · {why}" for path, why in sorted(incomplete.items()))]
        finding.setdefault("checkedScope", []).extend(scopes)
        finding.update(materialGap=state, severity="Warning", reason=message)
        finding["source"]["reportPath"] = mat.report_label
        for rid in hits.values():
            path, row = mat.row_map[rid]
            finding.setdefault("related", []).append({
                "unitId": mat._anchor(rid), "locator": "material", "excerpt": row["text"]})
        states[state] += 1
    conflicts = []
    for rule, obj, policy, unit in declarations:
        opposed = {}
        for rid in rows:
            if tested >= _MAX_TESTS:
                mat._limited(mat.meta["main"], "本轮处理说明冲突核对达到上限，余项待核。")
                break
            tested += 1
            path, row = mat.row_map[rid]
            other = attachment_policy(rule, _matching_text(row), obj, titles[path])
            if other and other != policy:
                opposed.setdefault((path, other), rid)
        if opposed:
            from .findings import make_finding
            claim = unit.to_source()
            claim["reportPath"] = mat.report_label
            row = make_finding(direction="AI31", local_id=f"policy-{len(conflicts)+1}",
                rule_id="MATERIAL-POLICY", severity="Warning", category="前后矛盾",
                min_tier="standard", source=claim, checked_scope=checked,
                reason=f"{_subject(rule,obj)}存在材料冲突。主稿与佐证给出的说明互斥，请核实。",
                related=[{"unitId":mat._anchor(rid), "locator":"material",
                          "excerpt":mat.row_map[rid][1]["text"]} for rid in opposed.values()])
            row.update(gapObject=obj, materialGap="conflict")
            conflicts.append(row)
    if conflicts:
        from .findings import CheckResult
        results.append(CheckResult("AI31", findings=conflicts).to_dict())
        states["conflict"] += len(conflicts)
    mat.stats["gapChecks"] = dict(states)
    return results
