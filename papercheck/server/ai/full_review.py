"""Receipt-driven review. AI decisions and technical coverage are independent."""
from __future__ import annotations

import json
import os
import time
from collections import defaultdict, deque
from copy import deepcopy
from contextlib import contextmanager

from .. import diagnostic_log as diag, progress
from ..adapters import LocalModelGateway, ModelRequestError, full_request
from ..review_diagnostics import ReviewFormatError, diagnostic, parse_review
from ..review_scope import inventory, require_permission
from ..store import atomic_write_json, read_json
from . import clinical_review, review_decisions, review_guide, review_tools, semantic, vision_checks
from .guidance import guide_prompt
from .chapters import ReviewPaused, fingerprint, pause_before_request
from .findings import CheckResult
from .review_plan import Plan, Target, size

from . import receipt_contract as contract

_PROTOCOL = contract.PROTOCOL
_VERDICTS = {"clear": "本次未见差异", "issue": "发现差异", "uncertain": "待人工判断"}
_STOP = {"thinking_rejected", "http_401", "http_402", "http_403", "configuration", "materials", "snapshot", "sensitive", "access"}
_RESIZE = {"input_capacity", "http_413", "http_422", "truncated", "response_too_large", "incomplete"}


@contextmanager
def _batch_diagnostic():
    with diag.step("review.batch") as event:
        try:
            yield event
        except (ModelRequestError, ReviewFormatError, TimeoutError) as exc:
            event["code"] = "timeout" if isinstance(exc, TimeoutError) else exc.code
            raise


def _capacity(cap, *, thinking=None):
    # Compatible endpoints can publish context lengths through the gateway. Keep
    # conservative, configurable fallbacks for endpoints without a tokenizer.
    def setting(key, env, default):
        try:
            return int(os.environ.get(env) or cap.get(key) or default)
        except (TypeError, ValueError):
            return default
    if thinking is None:
        thinking = cap.get("thinkingSupported") is True and cap.get("thinkingMode") == "enabled"
    total = min(2**20, setting("contextTokens", "PAPERCHECK_CONTEXT_TOKENS", 131072 if thinking else 65536))
    output = min(total//2 if thinking else total//3,
                 setting("outputTokens", "PAPERCHECK_OUTPUT_TOKENS", 32768 if thinking else 8192))
    return max(total, 1), max(output, 1)


def _valid(receipt, target, fragments):
    return (isinstance(receipt,dict) and receipt.get("id")==target.key and
            not contract.inspect_receipt(receipt,target,fragments))


def validate(data, stamp, targets, fragments):
    """Compatibility interface for standalone callers. Per-target reasons are kept during review."""
    valid, issues = contract.validate_receipts(data,stamp,targets,fragments)
    return valid, contract.PROBLEMS[next(iter(issues.values()))] if issues else ""


def _origin(key):
    return key.partition("P")[0]


def outstanding_request(history, full, *, failed=False):
    """Choose a failure for an unresolved target, not for an earlier retry.

    The request journal still counts every attempt, including a response with
    an invalid JSON object or a missing page acknowledgement. A later valid
    acknowledgement retires that error for the current round's summary.
    """
    pending = {part["id"] for row in full.get("items", []) if row["status"] == "pending"
               for part in row.get("receipts", []) if part["status"] == "pending"}
    for attempt in reversed(history):
        if attempt.get("code") in (None, "ok"):
            continue
        affected = attempt.get("issues") or attempt.get("ids") or ()
        if failed or pending.intersection(affected):
            return attempt
    return None


def outstanding_note(full):
    pending = sum(row["status"] == "pending" for row in full["items"])
    manual = sum(row["status"] == "manual" for row in full["items"])
    gaps = len(full["gaps"])
    reasons = []
    if pending:
        reasons.append(f"待补查 {pending} 项")
    if gaps:
        reasons.append(f"读取缺口 {gaps} 处")
    if manual:
        reasons.append(f"转人工核实 {manual} 项")
    return ("，".join(reasons) or "有部分材料尚未核实") + "。请查看「覆盖明细」。"


def _pieces(plan, targets, output, visual_pages=(), *, thinking=False):
    """Bound calls by input bytes, expected receipt size and original image count."""
    group, known, pages = [], set(), set()
    used = reply = 0
    for target in targets:
        images = {plan.fragments[k][0].page for k in target.refs
                  if target.group in ("main", "recheck") and plan.fragments[k][0].page in visual_pages}
        capacity = int(plan.capacity * (.46 if target.group == "relation" else .78))
        if thinking:
            capacity = min(capacity, 18000)
        extra = target.prior_size + size(target.wire()) + sum(size(plan.row(k)) for k in target.refs if k not in known)
        allowance = 32 + 52 * len(target.refs)
        if group and (used + extra > capacity or reply + allowance > output * .72
                      or len(group) >= (18 if thinking else 64) or target.group != group[0].group
                      or bool(target.prior_id) != bool(group[0].prior_id)
                      or thinking and target.group == "synthesis" and not target.prior_id
                      or len(pages | images) > 3 or target.group == "recheck"):
            yield group
            group, known, pages = [], set(), set()
            used = reply = 0
            extra = target.prior_size + size(target.wire()) + sum(size(plan.row(k)) for k in target.refs)
        group.append(target)
        pages.update(images)
        known.update(target.refs)
        used += extra
        reply += allowance
    if group:
        yield group


def _anchors(plan):
    return {f"{key}:{col}": uid for key, source in plan.sources.items()
            for col, (uid, _) in {0: (source.unit.unit_id, ""), **source.cells}.items()}


def _restore(state, plan):
    """Rebind only identical frozen inputs to the new version's local locator IDs."""
    now = _anchors(plan)
    lookup = {uid: now[key] for key, uid in state["anchors"].items()}
    for reply in state["replies"]:
        for f in [*reply["findings"], *reply["candidateReview"].get("pending", [])]:
            with review_decisions.rebind_calculation_anchors(f, state["anchors"]):
                for ref in [f["source"], *f["related"]]:
                    ref["unitId"] = lookup[ref["unitId"]]
        for c in reply["candidates"]:
            c["anchors"] = [lookup[k] for k in c["anchors"]]
    state["anchors"] = now


class FullReview:
    def __init__(self, pipe, task):
        require_permission(task)
        self.pipe, self.task = pipe, task
        self.gateway = LocalModelGateway(task)
        self.vision = getattr(pipe, "vision", None)
        self.image_pages = set()
        if self.vision:
            self.image_pages.update(self.vision.coverage["verifiedTranscriptionPages"])
        self.limit = task["modelCallLimit"]
        if self.limit != "all" and (type(self.limit) is not int or self.limit < 1):
            raise ValueError("本轮请求上限无效。")
        cap = self.gateway.describe_capability(task["modelConfigId"], include_host=True)
        self.thinking = task.get("thinkingMode") == "enabled" and cap.get("thinkingSupported") is True
        self.total, self.output = _capacity(cap, thinking=self.thinking)
        scope = inventory(pipe.store, task, task["includeHidden"])
        overhead = size(semantic._FULL_SYSTEM + _PROTOCOL) + 1700
        capacity = max(1024, self.total-self.output-overhead)
        self.plan = plan = Plan(pipe, task, scope, min(30000, capacity) if self.thinking else capacity, self.output)
        self.navigation = review_guide.outline(plan)
        self.path = pipe.path.parent / "full-receipts.json"
        self.signature = fingerprint(["items/3033", task.get("termRevision"), task["sourceSha256"],
                                      task.get("materials"), task["modelBinding"], task.get("thinkingMode"),
                                      task["includeHidden"], bool(self.vision), plan.identity(),
                                      self.total, self.output, [t.wire() for t in plan.targets]])
        self.state = {"checked": {}, "history": [], "replies": [], "anchors": _anchors(plan),
                      "rechecks": [], "reused": 0, "manual": {}, "split": [], "needsExpert": {},
                      "assessments": [], "tools": {}, "unassigned": []}
        self.stop = ""
        self.trace = diag.trace_id()
        self.targets = {t.key: t for t in plan.targets}
        self.final_window = next((t.key for t in reversed(plan.targets) if t.group == "synthesis"), None)
        self.attempts = defaultdict(list)
        self._load()
        self.state.setdefault("receiptQuestions", {})
        self._add_rechecks()
        for key in self.state["split"]:
            self._subdivide(self.targets[key], save=False)
        self.state.setdefault("priorTargets", [])
        self._restore_prior_targets()
        if task.get("repairOf") and self.state.get("toolRound") != task["taskId"]:
            # A new, expressly requested repair may investigate its chosen
            # gaps again. Pause/resume within the same round retains its cap.
            # Keep the old delivery ledger separate from the new evidence.
            requested = set(task.get("repairIds", ()))
            tools = self.state["tools"]
            retrying = {k:tools.pop(k) for k in list(tools)
                        if _origin(k) in requested and k not in self.state["checked"]}
            if retrying:
                previous = review_guide.action_rows(
                    {"tools":retrying, "history":self.state["history"]},self.plan)
                self.state.setdefault("pastActions",[]).extend(previous)
            self.state["toolRound"]=task["taskId"]
        self.history_by_origin = defaultdict(list)
        for entry in self.state["history"]:
            for key in entry["ids"]:
                self.attempts[key].append(entry)
            for origin in {_origin(k) for k in entry["ids"]}:
                self.history_by_origin[origin].append(entry)
        if self.vision:
            self.vision.missing = {int(k) for h in self.state["history"] for k in h.get("unreadablePages", {})}
        self.active = {}
        for reply in self.state["replies"]:
            review_decisions.apply(self.active, reply)
        self.key_for_anchor = {}
        for composite, uid in self.state["anchors"].items():
            key, n = composite.split(":")
            self.key_for_anchor[uid] = (key, int(n))
        if pipe.materials:
            # The main report already has a persisted index. Flush the newly
            # registered attachment rows and cells before the first request as
            # well, even if every request subsequently fails.
            from ..locator import save_locator_index
            save_locator_index(pipe.store, task["projectId"], pipe.query.index)

    def _load(self):
        task = self.task
        path = self.path
        parent = None
        if not path.exists() and task.get("repairOf"):
            parent = self.pipe.store.verify_task_ownership(task["projectId"], task["repairOf"])
            if (not parent or parent.get("status") != "partial"
                    or parent.get("reviewMode") != "ai-only" or parent.get("projectId") != task["projectId"]):
                raise ValueError("补查来源丢失")
            path = self.pipe.store.cache_dir(task["projectId"]) / parent["documentVersion"] / path.name
        if not parent and not path.exists():
            return
        if path.resolve() != path or not path.is_relative_to(self.pipe.store.root):
            raise ValueError("回执位置已变更")
        record = read_json(path)
        owner = parent or task
        if (record["owner"] != owner["taskId"] or record["grant"] != owner["scopeGrant"]
                or record["input"] != self.signature
                or record["digest"] != fingerprint(record["state"])):
            raise ValueError("回执绑定校验失败")
        self.state = record["state"]
        if parent:
            _restore(self.state, self.plan)
            self.state["reused"] = len(self.state["history"])
            reviewed = {}
            for item in parent["coverage"]["fullReview"]["items"]:
                if item.get("manualAt"):
                    self.state["manual"][item["id"]] = item["manualAt"]
                if item.get("status")=="manual" and item.get("manualReview"):
                    reviewed[item["id"]] = item["manualReview"]
            # Preserve only the original local overlay. It never enters prompts or AI counts.
            self.state["localReviews"] = reviewed

    def _add_rechecks(self):
        for r in self.state["rechecks"]:
            t = Target(r["key"], "recheck", tuple(r["refs"]))
            self.targets[t.key] = t

    def _restore_prior_targets(self):
        for row in self.state["priorTargets"]:
            if row["key"] in self.targets or row["ref"] not in self.plan.fragments:
                raise ValueError("已有意见复核目标与本轮原文不匹配。")
            self.targets[row["key"]] = Target(row["key"], "synthesis", (row["ref"],),
                                               row["id"], row["size"])

    def _prepare_prior_targets(self):
        """Add a resumable group for opinions omitted from the final packet or its decisions.

        Each part owns one exact prior ID and one evidence receipt. An exhausted
        budget still creates the outstanding group so a repair can select it.
        """
        state = self.state
        if (state["priorTargets"] or "priorPool" not in state or self.final_window not in state["checked"]
                or self.final_window in state["needsExpert"]):
            return
        covered = set(state.get("priorFinalized", ()))
        outstanding = [k for k in state["priorPool"] if k not in covered and k in self.active]
        if not outstanding:
            return
        used = {_origin(k) for k in self.targets}
        number = 2
        while f"S{number}" in used:
            number += 1
        for index, key in enumerate(outstanding, 1):
            ref, cost = review_decisions.opinion_target(self.active[key], self.plan, self.key_for_anchor)
            if ref is None:
                continue
            state["priorTargets"].append({"key": f"S{number}P{index}", "id": key,
                                          "ref": ref, "size": cost})
        state["priorCreated"] = self.task["taskId"]
        self._restore_prior_targets()
        self._write()

    def _prior_coverage(self):
        """Count each frozen opinion once even if a retry or other window saw it again."""
        state = self.state
        pool = state.get("priorPool")
        if pool is None:
            # The budget may run out before the first final window starts.
            # Older sealed rounds have no prior journal. Do not reconstruct
            # their decisions from the text of the saved opinions.
            pool = list(self.active) if self.final_window not in state["checked"] else []
        submitted, returned, presented = set(), set(), set()
        for row in state["history"]:
            if row["sent"]:
                presented.update(row.get("priorIds", ()))
            if row.get("priorReview"):
                if row["sent"]:
                    submitted.update(row["priorIds"])
                if row.get("parsed"):
                    returned.update(row["priorIds"])
        checked = set(state.get("priorFinalized", ()))
        checked.update(t["id"] for t in state["priorTargets"] if t["key"] in state["checked"]
                       and t["key"] not in state["needsExpert"])
        required = set(pool)
        pending = [k for k in pool if k not in checked]
        return {"total": len(required), "presented": len(required & presented),
                "sent": len(required & submitted), "returned": len(required & returned),
                "confirmed": len(required & checked), "pending": len(pending), "pendingIds": pending}

    def _subdivide(self, target, save=True):
        children = self.plan.subdivide(target)
        if children:
            del self.targets[target.key]
            if target.key == self.final_window:
                self.final_window = children[-1].key
            for part in children:
                self.targets[part.key] = part
            if save:
                self.state["split"].append(target.key)
                self._write()
        return children

    def _write(self):
        atomic_write_json(self.path, {"owner": self.task["taskId"], "input": self.signature,
                                     "grant": self.task["scopeGrant"],
                                     "digest": fingerprint(self.state), "state": self.state})

    def _images_for(self, targets):
        if not self.vision or targets[0].group not in ("main", "recheck"):
            return []
        pages = {self.plan.fragments[k][0].page for t in targets for k in t.refs}
        if self.vision.reused:
            # A text-only repair uses its sealed transcription. Re-send a page
            # only when this repair is actually for a missing image receipt.
            pages -= set(self.vision.coverage.get("reviewedPages", ()))
        return sorted(pages & self.image_pages)

    def _tool_results(self, targets):
        return [answer for t in targets for round_ in self.state["tools"].get(t.key, [])
                for answer in round_.get("calculations", [])]

    def _payload(self, targets, stamp, compact, images):
        plan = self.plan
        group = targets[0].group
        supplemental = bool(targets[0].prior_id)
        final = supplemental or any(t.key == self.final_window for t in targets)
        ids = list(dict.fromkeys(k for t in targets for k in t.refs))
        batch = {k: plan.fragments[k] for k in ids}
        body = {"batch": stamp, "targets": [t.wire() for t in targets],
                "units": [plan.row(k) for k in ids], "context": []}
        # The original protocol remains the sizing basis of previously sealed
        # work. Expanded stage instructions consume only available space.
        system = semantic.full_instructions() + _PROTOCOL
        chosen_skills = review_guide.selection(self.state["assessments"])

        if images:
            body["imagePages"] = images
            system += vision_checks.IMAGE_PROTOCOL
        if group == "recheck":
            system += ("\n仅复核 candidateQuestions 中原疑点，先核实原文和位置。如原疑点需要其他原文，"
                       "可使用 lookups。确认撤回用 clear，保留用 issue 并提供完整意见，待人工用 uncertain。"
                       "原疑点的引文尚未核实，禁止直接作为原文依据。")
        if group == "synthesis":
            body["finalSynthesis"] = final
            system += (contract.PRIOR_WINDOW if supplemental else
                       contract.FINAL_SYNTHESIS if final else contract.WINDOW_SYNTHESIS)
            if self.active:
                system += contract.CONSOLIDATION
            if not supplemental:
                system += "\n请根据全文及前批证据综合判断，报告领域与实际方法写入 assessment。"
        if group == "relation":
            system += ("\n在主稿中主动检索各份材料的对应位置与适用范围，并依据材料内容说明归属。"
                       "当本批上下文不足时使用 lookups，判断仍有疑义可答 uncertain 并注明原因。")
        corrections = {}
        reads, requested = [], []
        rechecks = {r["key"]: r for r in self.state["rechecks"]}
        for target in targets:
            if target.key in rechecks:
                item = rechecks[target.key]
                body.setdefault("candidateQuestions", {})[target.key] = item["question"]
                corrections[target.key] = semantic.EXCLUSIONS[item["code"]]
            if previous := self.state["receiptQuestions"].get(target.key):
                body.setdefault("receiptQuestions", {})[target.key] = [r["question"] for r in previous]
                requested.extend(k for row in previous for k in row["refs"])
            prior = self.attempts[target.key][:-1]
            if prior and target.key not in corrections:
                code = prior[-1].get("issues", {}).get(target.key)
                corrections[target.key] = contract.PROBLEMS.get(code, "此前未确认，请按原编号逐项重新核对")
                if code=="target":
                    corrections[target.key] += "。每条工具或意见的 targetId 取本次 targets.id，原文 id 只用于引文或操作数。"
                elif code=="toolLimit":
                    corrections[target.key] = "上轮已达查证次数上限。请按本次原文重新核实，按需查证。"
            rounds = self.state["tools"].get(target.key, ())
            if rounds:
                body.setdefault("remainingToolRounds", {})[target.key] = max(0, review_tools.MAX_ROUNDS-len(rounds))
            for round_ in rounds:
                # Even a failed calculation can refer to another authorized
                # row in the previous model call. Include it on correction
                # rather than silently replacing that context by neighbours.
                requested.extend(r for r in round_.get("inputRefs", ()) if r in plan.fragments)
                for lookup in round_.get("lookups", []):
                    reads.append(dict(lookup))
                    requested.extend(lookup["ids"])
        if "remainingToolRounds" in body:
            system += ("\nremainingToolRounds 给出每个目标还可以请求几轮工具。先据本批原文与工具结果复核，"
                       "同一项请勿重复发起失败的请求。余量为 0 的目标本轮必须给出最终回执，"
                       "证据不足时保留实际疑点和缺口，判断用 uncertain。")
        if "receiptQuestions" in body:
            system += ("\nreceiptQuestions 是此前因本目标回执不完整而暂存的原疑点。请逐一复核。"
                       "保留时用 issue 并给出完整意见，明确撤回用 clear，尚需专家核实用 uncertain 并写明原因。")
        if corrections:
            body["validationFeedback"] = corrections
        if reads:
            body["lookupResults"] = reads
        calculations = self._tool_results(targets)
        if calculations:
            body["calculationResults"] = calculations
            requested.extend(r["id"] for answer in calculations for r in answer.get("operands", []))
        if compact or self.task.get("repairOf"):
            body["responseReminder"] = "只回当前目标，每项 quotes 的键须与 refs 一致。"
        if len(targets) == 1:
            body["expectedQuoteKeys"] = list(targets[0].refs)

        context = {}  # Every tool excerpt must enter this bound dictionary.
        def envelope():
            return {"messages": [{"role": "system", "content": system},
                                 {"role": "user", "content": json.dumps(body, ensure_ascii=False,
                                                                       separators=(",", ":"))}]}
        def space():
            return max(0,self.total - self.output - size(envelope()) - 300)
        # Prioritize the current target, tool evidence and previously issued
        # decisions over optional prompts. Never clip an operand or reference.
        available = space()
        reserve = min(14000, max(750,available//3))
        enhanced = _PROTOCOL.rsplit("需原文时可用根层",1)
        if len(enhanced)==2:
            expansion=review_tools.instructions()
            if size(expansion) < max(0, available-reserve):
                # Resolve the apparent conflict between "one receipt per
                # target" and a tool request which intentionally defers it.
                initial = enhanced[0].replace(
                    "每个 targets.id 恰好一个回执。",
                    "每个 targets.id 本轮必须选择以下一项。可直接判断的给一个回执；需调阅、取方法卡或复算的先给工具请求，暂缓该目标的回执和意见。")
                system=system.replace(_PROTOCOL, initial+expansion, 1)
        cards = review_guide.cards_for(targets,self.state["tools"],space()-reserve)
        if cards:
            body["skillResults"] = cards
            system += "\nskillResults 仅供核对方法和出处。请逐项核对适用性，列出实际查证的材料。"
        quality = review_guide.instructions(max(0,space()-reserve))
        if quality:
            system += quality
        if not supplemental:
            requested = list(dict.fromkeys(requested))
            stage_cost = 6500 if group=="synthesis" else 3200 if group=="recheck" else 1850
            clinical = clinical_review.prompt_for(group,budget=max(0,min(stage_cost,space()-reserve-100)),
                                                   selected=chosen_skills)
            if clinical:
                system += clinical
            if group in ("synthesis","recheck"):
                guide = guide_prompt(budget=max(0,min(5200,space()-reserve-150)))
                if guide and size(guide)<=space()-reserve:
                    system += guide
        budget = self.total - self.output - size(envelope()) - 200

        def add(k):
            nonlocal budget
            if k in batch or k in context:
                return True
            row = plan.row(k)
            cost = size(json.dumps(row, ensure_ascii=False, separators=(",", ":"))) + 1
            if cost > budget:
                return False
            context[k] = plan.fragments[k]
            body["context"].append(row)
            budget -= cost
            return True

        for key in dict.fromkeys(requested):
            add(key)
        for row in reads:
            if any(k not in context and k not in batch for k in row["ids"]):
                review_tools.limit_lookup(row, set(context)|set(batch))
        if not supplemental and not self.task.get("repairOf") and group in ("synthesis","relation"):
            # The outline is for navigation. An ID from the outline is never
            # sufficient for grounding until its original fragment is sent.
            short = review_guide.selected_rows(self.navigation, min(3000, max(0,budget//9)), len(self.state["history"]))
            if short:
                body["outline"] = short
                budget -= size(short)+40
            facts=list(review_guide.prior_facts(self.state["assessments"],plan))
            hints=review_guide.selected_rows(facts,min(6000,max(0,budget//8)),len(self.state["history"]))
            if hints:
                body["priorFacts"] = hints
                budget -= size(hints)+40
        if group == "synthesis" and self.active:
            chosen = self.active
            if supplemental:
                chosen = {t.prior_id: self.active[t.prior_id] for t in targets}
                allowance = max(0, budget - 200)
            else:
                # Rotate the limited intermediate previews, instead of
                # repeatedly exposing only the beginning of a long list.
                if not final:
                    last_seen = {key: h["batch"] for h in self.state["history"] if h.get("parsed")
                                 for key in h.get("priorIds", ())}
                    chosen = {k: self.active[k] for k in sorted(self.active, key=lambda k: last_seen.get(k, 0))}
                allowance = min(max(0, budget - 200) * .63, 40000 if final else 12500)
            prior, cost = review_decisions.prior_view(chosen, self.key_for_anchor, allowance, plan)
            if supplemental and (len(prior) != len(targets) or any(
                    item["evidence"][0]["id"] not in t.refs for item,t in zip(prior,targets))):
                # Never acknowledge a part whose opinion was not actually sent.
                raise ReviewFormatError("input_capacity")
            if prior:
                body["priorFindings"] = prior
                budget -= cost + 60
            if len(prior) < len(chosen):
                body["priorOmitted"] = len(chosen) - len(prior)
            if supplemental:
                for item in prior:
                    for loc in item["evidence"]:
                        key = loc["id"]
                        if key in plan.fragments:
                            add(key)
        if self.thinking:
            budget = min(budget, 3200 if compact else 10500 if group in ("relation", "synthesis") else 5200)
        if group in ("relation", "synthesis") and not supplemental:
            # Give the model the exact source of a saved fact. Excess hints
            # remain navigation only and can be fetched by a targeted read.
            for key in dict.fromkeys(h["id"] for h in body.get("priorFacts",())):
                if budget < 240:
                    break
                if size(plan.row(key)) <= budget//2:
                    add(key)
            focus = dict.fromkeys(k for note in self.state["assessments"] for k in note.get("focus", []))
            for key in focus:
                if budget < 90:
                    break
                add(key)
        for key in plan.background(ids, adjacent=not supplemental and not compact and not self.task.get("repairOf")):
            if budget < 90:
                break
            add(key)
        if group in ("relation", "synthesis") and not supplemental:
            # Project only already-confirmed literal excerpts when whole passages
            # do not fit. Every ID can also be read in full at the model's request.
            other = plan.main_parts if group == "relation" else (*plan.main_parts, *plan.material_parts)
            for k in other:
                if budget < 90:
                    break
                if k in batch or k in context:
                    continue
                if compact and group == "synthesis":
                    break
                if add(k):
                    continue
                checked = self.state["checked"].get(k)
                if not checked:
                    continue
                q = checked["evidence"][0]["quote"]
                row = {"id": k, "text": q, "excerpt": True, "position": plan.marker(k)}
                if k.startswith("M"):
                    row["file"] = k.partition("R")[0]
                cost = size(json.dumps(row, ensure_ascii=False, separators=(",", ":"))) + 1
                if cost <= budget:
                    context[k] = (plan.fragments[k][0], q)
                    body["context"].append(row)
                    budget -= cost
            if group == "relation" and not any(k.startswith("U") for k in context):
                raise ReviewFormatError("input_capacity" if plan.main else "no_text")
        # Optional pre-addressed inputs never displace source rows, prior
        # opinions, tool replies or requested context. They contain only
        # exact, validated numbers from this specific outbound fragment.
        if not supplemental and space() > 450:
            if group in ("main","material") and not self.task.get("repairOf") and space()>3000:
                navigation = review_guide.selected_rows(
                    self.navigation,min(space()//10,1600),len(self.state["history"]),max_rows=16)
                if navigation:
                    body["outline"]=navigation
            retry_math = any(r.get("status")!="completed" for r in calculations)
            allowance = min(space()//2, 6200 if retry_math else 3500 if group in ("main","material") else 1700)
            if allowance>160:
                review_guide.number_inputs(body, {**context,**batch}, allowance, retry_math)
        data = envelope()
        if size(data) + self.output > self.total:
            raise ReviewFormatError("input_capacity")
        return data, batch, context, {item["id"] for item in body.get("priorFindings", [])}

    def _queue_question(self, item, question, targets):
        refs = item["refs"]
        if not refs:
            refs = next((list(t.refs) for t in targets if t.key == item.get("reviewTarget")), [])
        key = f"C{item['batch']}_{item['index']}"
        record = {"key": key, "refs": refs, "code": item["code"], "question": question}
        if refs:
            self.state["rechecks"].append(record)
        else:
            self.state["unassigned"].append(record)

    def _refer_original(self, target, receipt, original=None):
        """Retain the model's initial doubt with checked positions only."""
        original = original or next(r for r in self.state["rechecks"] if r["key"] == target.key)
        question = original["question"]
        positions = semantic.grounded_positions(question, self.plan.fragments)
        if not positions:
            # The second-pass receipt may supply the only verifiable context.
            # The original unverified quote stays explicitly separate in coverage.
            evidence = receipt.get("evidence", [])
            if evidence:
                positions = semantic.grounded_positions(
                    {"source": evidence[0], "related": evidence[1:]}, self.plan.fragments)
        if self.vision:
            checked = []
            for key, anchor in positions:
                try:
                    self.vision.validate_sources([anchor])
                except semantic.EvidenceError:
                    continue
                checked.append((key, anchor))
            positions = checked
        batch, index = map(int, original["key"][1:].split("_"))
        row = semantic.referral(question, positions, batch, index)
        if row:
            # A pending item is the original question moving out of the
            # recheck queue, never a third candidate invented during repair.
            previous = next(r for r in self.state["replies"] if any(
                c["batch"] == batch and c["index"] == index for c in r["candidates"]))
            summary = previous["candidateReview"]
            summary["rechecks"] -= 1
            summary["pending"].append(row)
            summary.setdefault("pendingRefs", {})[row["id"]] = [k for k, _ in positions]

    def _record_candidates(self, parsed, batch, context, number, targets, valid, issues,
                           prior_ids, missing_pages):
        recheck = targets[0].group == "recheck"
        proved = {k for t in targets if t.key in valid for k in t.refs}
        results = review_tools.calculation_index(self._tool_results(targets))
        try:
            decisions, occupied = review_decisions.actions(parsed, prior_ids)
            if targets[0].prior_id:
                prior_ids = review_decisions.bind_supplement_actions(
                    targets, valid, issues, decisions, parsed["findings"])
        except ValueError:
            issues.update(dict.fromkeys(valid, "decision"))
            valid.clear()
            return set()
        reply = semantic.verify_candidates(
            parsed["findings"], batch, context, number=number, recheck=recheck,
            unreviewed=set(batch)-proved, vision=self.vision, unreadable_pages=missing_pages,
            targets=targets, receipts=valid, prior_ids=prior_ids-occupied, calculation_ids=set(results))
        reply.update(status="completed", batch=number, **decisions)
        by_target = defaultdict(list)
        for c in reply["candidates"]:
            by_target[c.get("reviewTarget")].append(c)
            if c["status"] == "awaitingReceipt" and c.get("reviewTarget"):
                # Replay the original doubt with the outstanding target only.
                # Repeated attempts already have their own immutable audit rows.
                outstanding = self.state["receiptQuestions"].setdefault(c["reviewTarget"], [])
                if not outstanding or outstanding[0]["batch"] == number:
                    outstanding.append({"key": f"C{number}_{c['index']}", "batch": number,
                                        "question": reply["questions"].get(str(c["index"]), {}),
                                        "refs": c["refs"]})
            if c["status"] == "recheck" or c["status"] == "manual" and not c.get("reviewTarget"):
                self._queue_question(c, reply["questions"].get(str(c["index"]), {}), targets)
            if c["status"] == "unsafe" and not c.get("reviewTarget"):
                self.state["unassigned"].append({"key": f"C{number}_{c['index']}", "code": "safety",
                                                  "refs": [], "question": {}})
        merged = {k for g in reply["merges"] for k in review_decisions.merge_members(g)}
        merged.update(k for f in reply["findings"] for k in f.get("mergeIds", ()))
        for target in targets:
            key = target.key
            row = valid.get(key)
            if row is None:
                continue
            related = by_target[key]
            reasons = [c["code"] for c in related if c["status"] in ("manual", "unsafe")]
            merge_applies = (target.prior_id in merged if target.prior_id else
                             target.key == self.final_window and bool(merged))
            if row["verdict"] == "issue" and not related and not merge_applies:
                issues[key] = "finding"
                valid.pop(key)
                continue
            if row["verdict"] == "uncertain" or reasons:
                self.state["needsExpert"][key] = reasons[0] if reasons else "uncertain"
                if recheck and not reply["candidateReview"]["pending"]:
                    self._refer_original(target, row)
                elif not related and row["verdict"] == "uncertain":
                    for original in self.state["receiptQuestions"].get(key, ()):
                        self._refer_original(target, row, original)
            if self.vision and any(
                    self.plan.fragments[k][0].page in self.vision.missing and
                    self.plan.fragments[k][0].unit_id.startswith("loc-pdf-visual-") for k in target.refs):
                self.state["needsExpert"][key] = "image"
            self.state["checked"][key] = {**row, "batch": number}
        if targets[0].prior_id:
            # An issue receipt can still fail after its citations are checked.
            # Never apply an action to a target that will be resubmitted.
            eligible = {t.prior_id for t in targets if t.key in valid and t.key not in self.state["needsExpert"]}
            reply["keepIds"] = [k for k in reply["keepIds"] if k in eligible]
            reply["withdrawals"] = {k: v for k, v in reply["withdrawals"].items() if k in eligible}
            reply["merges"] = [g for g in reply["merges"] if review_decisions.merge_members(g) <= eligible]
        elif (not valid or any(t.key == self.final_window for t in targets)
              and (self.final_window not in valid or self.final_window in self.state["needsExpert"])):
            # A malformed issue receipt cannot withdraw an earlier valid decision.
            reply.update(withdrawals={}, keepIds=[], merges=[])
        if valid:
            description = review_decisions.assessment(parsed.get("assessment"), {**context, **batch})
            description.update(review_guide.assessment_extra(parsed.get("assessment"), {**context, **batch}, proved))
            if description.get("focus"):
                description["focus"] = [k for k in description["focus"] if k in proved or k in context]
            if description:
                self.state["assessments"].append({**description, "batch": number, "stage": targets[0].group})
        for finding in reply["findings"]:
            review_decisions.attach_calculations(finding, results, self.plan.fragments)
        self.state["replies"].append(reply)
        review_decisions.apply(self.active, reply)
        return review_decisions.resolved_ids(reply)

    def _call(self, targets, retry):
        state = self.state
        number = len(state["history"]) + 1
        stamp = fingerprint([self.task["scopeGrant"], number, [t.key for t in targets]])[:16]
        images = self._images_for(targets)
        entry = {"batch": number, "ids": [t.key for t in targets], "sent": False, "returned": False,
                 "startedNs": time.time_ns(), "diagnostic": self.trace or stamp, "stage": targets[0].group,
                 "reason": "上次调用中断，发送状态待确认", "code": "unknown", "retry": bool(retry),
                 "imagePages": images, "attempt": retry + 1, "parsed": False}
        state["history"].append(entry)
        for origin in {_origin(k) for k in entry["ids"]}:
            self.history_by_origin[origin].append(entry)
        for key in entry["ids"]:
            self.attempts[key].append(entry)

        def submitted():
            entry["sent"] = True
            entry["reason"] = "已发送，尚未取得完整回执"
            self._write()

        try:
            data, batch, context, prior_ids = self._payload(targets, stamp, retry, images)
            # Record exactly which pre-indexed parts may be cited, before
            # inference. Anchors map every part's original unit and physical
            # column to the local snapshot; never accept a generated address.
            entry["sourceParts"] = list(batch)
            entry["contextParts"] = list(context)
            if any(t.key in state["tools"] for t in targets):
                entry["toolFeedback"] = review_guide.dispatch(data)
            for part in (*batch, *context):
                if "P" in part:
                    start = self.plan.offsets[part]
                    state.setdefault("partRanges", {})[part] = [start, start+len(self.plan.fragments[part][1])]
            primary_final = any(t.key == self.final_window for t in targets)
            if primary_final:
                state["priorPool"] = list(self.active)
            if targets[0].group == "synthesis":
                entry["priorIds"] = sorted(prior_ids)
                entry["priorReview"] = primary_final or bool(targets[0].prior_id)
            require_permission(self.task)
            self._write()
            photos = self.vision.images(images) if images else []
            with (full_request(self.task["modelBinding"], data, submitted, self.output),
                  progress.batch("semantic", task=self.task, retry=bool(retry)),
                  diag.context(role="semantic", batch=number, attempt=retry+1), _batch_diagnostic() as event):
                pause_before_request()
                config = self.task["modelConfigId"]
                reply = (self.gateway.complete_pdf(config, data, photos) if photos
                         else self.gateway.complete(config, data))
                entry.update(sent=True, returned=True, usage=review_tools.usage(reply))
                parsed = parse_review(reply.get("content"), full=True)
                contract.prepare(parsed)
                valid, issues = contract.validate_receipts(parsed, stamp, targets, self.plan.fragments)
                # An unbound reply can neither request tools nor change previous decisions.
                if parsed.get("batch") == stamp and "unexpected" not in issues.values():
                    if images:
                        absent = vision_checks.page_receipt(parsed, images)
                        entry.update(checkedPages=images, unreadablePages=absent)
                        self.vision.missing.update(int(k) for k in absent)
                    entry["parsed"] = isinstance(parsed.get("receipts"), list)
                    try:
                        requests = review_tools.resolve(parsed, targets, {**context, **batch}, self.plan)
                        review_guide.detail_requests(parsed, targets, requests)
                    except ValueError:
                        requests = {}
                        valid.clear()
                        issues = dict.fromkeys(entry["ids"], "target")
                    for key, result in requests.items():
                        valid.pop(key, None)
                        rounds = state["tools"].setdefault(key, [])
                        if len(rounds) >= review_tools.MAX_ROUNDS:
                            issues[key] = "toolLimit"
                        else:
                            if any(r.get("status")!="completed" for r in result.get("calculations",())):
                                sources = review_guide.requested_inputs(parsed,key,targets,{**context,**batch})
                                if sources:
                                    result["inputRefs"] = sources
                            rounds.append(dict(result, requestBatch=number))
                            issues[key] = "tool"
                    resolved = set()
                    if valid or parsed["findings"]:
                        resolved = self._record_candidates(
                            parsed, batch, context, number, targets, valid, issues, prior_ids,
                            {int(k) for k in entry.get("unreadablePages", {})})
                    if primary_final and self.final_window in valid and self.final_window not in state["needsExpert"]:
                        # Presence in priorFindings proves dispatch only.
                        # Unmentioned IDs get their own supplemental receipt.
                        state["priorFinalized"] = sorted(resolved)
                entry.update(code="receipt" if issues else "ok", issues=issues,
                             reason=contract.PROBLEMS[next(iter(issues.values()))] if issues else "")
                if issues:
                    event.update(outcome="partial", status="partial", code="receipt")
        except (ModelRequestError, ReviewFormatError, TimeoutError) as exc:
            code = "timeout" if isinstance(exc, TimeoutError) else exc.code
            if code.startswith("http_") or code == "thinking_rejected":
                entry["sent"] = True
            if usage := review_tools.usage({"usage": getattr(exc, "usage", {})}):
                entry.update(sent=True, usage=usage)
            entry.update(code=code, reason=getattr(exc, "detail", "") or diagnostic(code)["title"])
            if getattr(exc, "kind", ""):
                entry["jsonFailure"] = exc.kind
        entry["finishedNs"] = time.time_ns()
        return entry

    def _pending(self, tasks):
        selected = set(self.task.get("repairIds", ()))
        return [t for t in tasks if t.key not in self.state["checked"]
                and _origin(t.key) not in self.state["manual"]
                and (not selected or _origin(t.key) in selected or
                     (t.prior_id and self.state.get("priorCreated") == self.task["taskId"]) or
                     (t.group == "recheck" and int(t.key[1:].split("_")[0]) > self.state["reused"]))]

    def _at_limit(self):
        if self.limit == "all":
            return False
        recent = self.state["history"][self.state["reused"]:]
        reserved = len(self.vision.meter.rows) if self.vision else 0
        reserved += sum(h["sent"] or "finishedNs" not in h for h in recent)
        return reserved >= self.limit

    def _phase(self, targets):
        jobs = deque()
        pending = defaultdict(list)
        for target in self._pending(targets):
            # Resume an interrupted retry with the same remaining allowance.
            # A user-authorized repair starts a new round for just the chosen gaps.
            prior = [h for h in self.attempts[target.key] if h["batch"] > self.state["reused"]]
            retry = 0
            if prior:
                last = prior[-1]
                if last.get("issues", {}).get(target.key) == "toolLimit":
                    continue
                if last.get("issues", {}).get(target.key) != "tool":
                    retry = last["attempt"] if last["sent"] or last.get("finishedNs") else last["attempt"]-1
            if retry < 3:
                pending[retry].append(target)
        for retry, rows in pending.items():
            jobs.extend((job, retry) for job in _pieces(self.plan, rows, self.output, self.image_pages, thinking=self.thinking))
        while jobs and not self.stop:
            pause_before_request()
            if self._at_limit():
                self.stop = diagnostic("limit")["title"]
                break
            group, retry = jobs.popleft()
            if retry:
                time.sleep(.12 * 2**(retry-1))
                pause_before_request()
            entry = self._call(group, retry)
            code, missing = entry["code"], self._pending(group)
            entry["progress"] = len(group) - len(missing)
            recent = self.state["history"][self.state["reused"]:]
            if code in _STOP or (len(recent) >= 3 and (
                    all(h["code"] == "truncated" for h in recent[-3:]) or
                    not self.state["checked"] and all(h["sent"] and not h.get("parsed") for h in recent[-3:]))):
                self.stop = entry["reason"]
            elif missing:
                issues = entry.get("issues", {})
                for target in reversed(missing):
                    if issues.get(target.key) == "tool":
                        jobs.appendleft(([target], 0))
                missing = [t for t in missing if issues.get(t.key) not in ("tool", "toolLimit")]
                if not missing:
                    pass
                elif (code in _RESIZE or code in {"invalid_json", "missing_findings", "findings_type"}
                      or (code=="receipt" and all(issues.get(t.key)=="target" for t in missing))) \
                        and len(missing) > 1 and retry < 2:
                    half = len(missing)//2
                    if code == "truncated" and self.thinking:
                        # Apply the smaller size to subsequent unsent batches too.
                        jobs = deque((group[i:i+half], n) for group, n in jobs
                                     for i in range(0, len(group), half))
                    jobs.appendleft((missing[half:], retry+1))
                    jobs.appendleft((missing[:half], retry+1))
                elif (code in _RESIZE and len(missing) == 1 and retry
                      and missing[0].group != "recheck" and not missing[0].prior_id
                      and (children := self._subdivide(missing[0]))):
                    for child in reversed(children):
                        jobs.appendleft(([child], 0))
                elif retry < 2 and code != "no_text":
                    jobs.appendleft((missing, retry+1))
                elif code in {"timeout", "connection", "disconnected", "http_429"} or code.startswith("http_5"):
                    self.stop = entry["reason"]
            self._write()
            self._publish(len(jobs))
        pause_before_request()

    def _publish(self, queued):
        recent = self.state["history"][self.state["reused"]:]
        owner = {k: self.task[k] for k in ("projectId", "taskId", "documentVersion")}
        receipts = [dict(**owner, agentId=f"semantic-{h['batch']:05d}", stage=h.get("stage"),
                         status="completed" if h["code"] == "ok" else "partial" if h.get("parsed") else "failed",
                         reason=h["reason"], usage=h.get("usage", {}),
                         attempts=[dict(startedNs=h["startedNs"], finishedNs=h.get("finishedNs", h["startedNs"]),
                                        submitted=h["sent"], attempt=h["attempt"])]) for h in recent]
        done = sum(r["status"] == "completed" for r in receipts)
        stats = {"total": len(recent)+queued, "workers": 1, "attempts": len(recent), "receipts": receipts,
                 "completed": done, "restricted": len(recent)-done, "skipped": 0, "reused": 0}
        self.task["coverage"].setdefault("chapterReview", {})["semantic"] = stats
        reads = self.vision.meter.count() if self.vision else 0
        self.task["coverage"].setdefault("modelReview", {})["calls"] = reads + sum(h["sent"] for h in recent)
        self.pipe.dispatcher.save("coverage_progress", {"role": "semantic", "completed": done, "total": stats["total"]})

    @staticmethod
    def _prior_note(coverage):
        return (f"已有意见共 {coverage['total']} 条，已复核 {coverage['confirmed']} 条，"
                f"另有 {coverage['pending']} 条待复核。已保留原意见。")

    def _summary(self):
        plan, state = self.plan, self.state
        rechecks = {r["key"]:r for r in state["rechecks"]}
        known_gaps = {(row["location"], row["reason"]) for row in plan.scope["gaps"]}
        extra_gaps = [dict(item) for item in getattr(self.pipe, "visual_gaps", ())
                      if (item["location"], item["reason"]) not in known_gaps]
        prior_review = self._prior_coverage()
        # A missing final decision concerns the existing opinions, not document
        # extraction. Keep its count on the applicable synthesis items only.
        if self.vision:
            verified = set()
            absent = set()
            for t in self.targets.values():
                if t.group != "main":
                    continue
                page = plan.fragments[t.refs[0]][0].page
                if t.key in state["checked"]:
                    verified.add(page)
                elif plan.fragments[t.refs[0]][0].unit_id.startswith("loc-pdf-visual-"):
                    absent.add(page)
            self.vision.finish(state["history"], state["reused"], verified-absent)
            for page in self.vision.coverage["details"]:
                if page["status"] != "completed":
                    extra_gaps.append({"location": f"第 {page['page']} 页", "reason": page["reason"],
                                       "path": plan.scope["files"][0]["path"]})
        groups = {group: dict(total=0, read=0, sent=0, returned=0, confirmed=0)
                  for group in ("main", "material", "relation", "synthesis", "recheck")}
        items, by_origin = [], defaultdict(list)
        for t in self.targets.values():
            by_origin[_origin(t.key)].append(t)
        for key, parts in by_origin.items():
            sources = list(dict.fromkeys(_origin(k) for t in parts for k in t.refs))
            history = self.history_by_origin[key]
            active = [h for h in history if h["batch"]>state["reused"]]
            def why(part):
                attempts = self.attempts[part.key]
                if not attempts:
                    return "本项尚未发送" + ("，前序请求已停止" if self.stop else "")
                last = attempts[-1]
                reason = contract.PROBLEMS.get(last.get("issues",{}).get(part.key)) or last.get("reason","")
                if last["batch"]<=state["reused"]:
                    return "本轮未补发，上轮" + (reason or "未取得有效回执")
                return reason or "该位置缺少有效回执"
            failed = [h for t in parts if t.key not in state["checked"] for h in self.attempts[t.key]]
            last = max(failed or history, key=lambda h:h["batch"], default={})
            results = [state["checked"].get(t.key) for t in parts]
            finished = all(results)
            verdicts = {r["verdict"] for r in results if r}
            group = parts[0].group
            stats = groups[group]
            stats["total"] += 1
            stats["read"] += 1
            # "returned" in the public coverage table means a valid, bound
            # response envelope. The private journal separately records raw
            # transport arrivals, even when their contents cannot be parsed.
            for field, counter in (("sent", "sent"), ("parsed", "returned")):
                stats[counter] += int(all(any(h.get(field) for h in self.attempts[t.key]) for t in parts))
            manual = key in state["manual"] or (finished and any(t.key in state["needsExpert"] for t in parts))
            stats["confirmed"] += int(finished and not manual)
            location = " ↔ ".join(plan.sources[k].location for k in sources)
            if group == "relation" and plan.sources[sources[0]].cells:
                loc = plan.sources[sources[0]]
                location = location.replace(loc.location, loc.location + f" 第 {min(loc.cells)}–{max(loc.cells)} 列", 1)
            notes = [r["reason"] for r in results if r and r.get("reason")]
            reasons = [semantic.EXCLUSIONS[state["needsExpert"][t.key]] for t in parts
                       if t.key in state["needsExpert"]]
            if manual:
                reason = "。".join(dict.fromkeys(["待人工核实", *reasons, *notes]))
            elif not finished:
                reason = "。".join(dict.fromkeys(why(t) for t, r in zip(parts, results) if not r))
            else:
                reason = ""
            detail = {}
            if parts[0].prior_id:
                pending_count = sum(t.key not in state["checked"] or t.key in state["needsExpert"]
                                    for t in parts)
                location = f"已有意见综合复核 · {len(parts)} 条"
                detail.update(priorIds=[t.prior_id for t in parts], pendingOpinions=pending_count)
                if pending_count:
                    reason = f"本组尚有 {pending_count} 条意见待复核，已保留原判。" + reason
            questions = [r["question"] for t in parts for r in state["receiptQuestions"].get(t.key, ())]
            if questions:
                detail.update(originalQuestion=questions[0], originalQuestions=questions,
                              verificationReason=semantic.EXCLUSIONS["unreviewed"])
            if key in rechecks:
                original = rechecks[key]
                detail["originalQuestion"] = original["question"]
                detail["verificationReason"] = semantic.EXCLUSIONS[original["code"]]
                if manual and original["question"].get("reason"):
                    reason += "。原疑点为 " + original["question"]["reason"]
            calculations = self._tool_results(parts)
            if calculations:
                detail["calculations"] = calculations
            if notes:
                detail["modelReasons"] = notes
            items.append({**detail, "id": key, "group": group, "location": location,
                          "sourceIds": [plan.sources[k].origin for k in sources],
                          "sources": [{"location": plan.sources[k].location, "text": plan.sources[k].unit.text}
                                      for k in sources],
                          "status": "manual" if manual else "confirmed" if finished else "pending",
                          **({"manualAt":state["manual"][key]} if key in state["manual"] else {}),
                          "reason": reason, "batch": last.get("batch", 0), "attempts": len({h["batch"] for h in history}),
                          "diagnostic": last.get("diagnostic", ""), "parts": len(parts),
                          "retries": sum(bool(h.get("retry")) for h in active),
                          "priorAttempts":len(history)-len(active), "currentAttempts":len(active),
                          "currentSent":sum(h["sent"] for h in active),
                          "currentReceived":sum(h["returned"] for h in active),
                          "currentReturned":sum(bool(h.get("parsed")) for h in active),
                          "receipts": [{"id": t.key, **({"priorId":t.prior_id} if t.prior_id else {}),
                                        "status": ("manual" if key in state["manual"] or t.key in state["needsExpert"] else "confirmed" if r else "pending"),
                                        "reason":"" if r else why(t),
                                        "received":any(h["returned"] for h in self.attempts[t.key]),
                                        "parsed":any(h.get("parsed") for h in self.attempts[t.key]),
                                        "batch":r["batch"] if r else self.attempts[t.key][-1]["batch"] if self.attempts[t.key] else None,
                                        "evidence": [e["id"] for e in r["evidence"]] if r else []}
                                       for t, r in zip(parts, results)],
                          "confirmedParts": sum(bool(r) and t.key not in state["needsExpert"] and key not in state["manual"] for t,r in zip(parts, results)),
                          "verdict": " · ".join(_VERDICTS[v] for v in sorted(verdicts))})
        for question in state["unassigned"]:
            groups["recheck"]["total"] += 1
            items.append(dict(id=question["key"], group="recheck", status="manual", attempts=0,
                              batch=0, diagnostic="", location="原文位置待核实", sources=[],
                              reason=semantic.EXCLUSIONS[question["code"]], verdict="",
                              originalQuestion=question["question"]))
        for item in items:
            record = state.get("localReviews",{}).get(item["id"])
            if item["status"]=="manual" and record:
                item["manualReview"] = record
        observed = {source.origin for source in plan.sources.values()}
        for file in plan.scope["files"]:
            if file["path"].lower().endswith(".pdf"):
                continue
            for raw in file["items"]:
                if raw["id"] not in observed:
                    groups[file["role"]]["total"] += 1
        recent = state["history"][state["reused"]:]
        done = (plan.scope["known"] and not plan.scope["gaps"] and not extra_gaps and bool(plan.main)
                and not prior_review["pending"]
                and all(i["status"] == "confirmed" for i in items)
                and all(v["confirmed"] == v["total"] for v in groups.values()))
        candidates = []
        for reply in state["replies"]:
            for c in reply["candidates"]:
                locations = [plan.sources[_origin(k)].location for k in c["locations"]]
                candidates.append({**c, "locations": locations})
        return dict(status="complete" if done else "partial", items=items, groups=groups,
                    contextBudget=self.total, replyBudget=self.output,
                    calls=sum(h["sent"] for h in recent) + (self.vision.meter.count() if self.vision else 0), reused=state["reused"], candidates=candidates,
                    priorBatches=state["reused"],
                    reusedConfirmed=sum(r["batch"]<=state["reused"] and k not in state["needsExpert"] and _origin(k) not in state["manual"]
                                        for k,r in state["checked"].items()),
                    assessments=state["assessments"], priorReview=prior_review,
                    decisions=[{k: r[k] for k in ("batch", "withdrawals", "merges", "keepIds") if k in r}
                               for r in state["replies"] if r.get("withdrawals") or r.get("merges") or r.get("keepIds")],
                    **{**plan.scope, "gaps": [*plan.scope["gaps"], *extra_gaps]})


    def run(self):
        try:
            for phase in ("main", "material", "relation"):
                self._phase([t for t in self.targets.values() if t.group == phase])
            # The existing last synthesis call also reviews corrected opinions.
            # Preserve the grouping of endpoints that can fit multiple windows.
            windows = self._pending([t for t in self.targets.values()
                                     if t.group == "synthesis" and not t.prior_id])
            groups = list(_pieces(self.plan, windows, self.output, thinking=self.thinking))
            final = groups.pop() if groups and any(t.key == self.final_window for t in groups[-1]) else []
            self._phase([t for group in groups for t in group])
            self._add_rechecks()
            self._phase([t for t in self.targets.values() if t.group == "recheck"])
            previous = {t.key for t in self.targets.values() if t.group == "recheck"}
            if final:
                self._phase(final)
            self._prepare_prior_targets()
            self._phase([t for t in self.targets.values() if t.prior_id])
            self._add_rechecks()
            self._phase([t for t in self.targets.values() if t.group == "recheck" and t.key not in previous])
        except ReviewPaused:
            self._add_rechecks()
            self.task["coverage"]["fullReview"] = self._summary()
            raise
        full = self._summary()
        self._write()
        self.task["coverage"]["fullReview"] = full
        if self.pipe.materials:
            self.pipe.materials.stats["modelExcerpts"] = full["groups"]["material"]["sent"]
            self.pipe.materials.stats["pairs"] = full["groups"]["relation"]["confirmed"]
        result = CheckResult("semantic", findings=deepcopy(list(self.active.values())))
        main = full["groups"]["main"]
        status = "completed" if full["status"] == "complete" else "partial"
        if not self.state["checked"]:
            status = "failed"
        review_decisions.publish_assessments(self.task["coverage"], self.state["assessments"],
                                             self.plan, status == "completed")
        review_guide.publish(self.task["coverage"], self.state, self.plan, result.findings)
        recent = self.state["history"][self.state["reused"]:]
        usage = review_tools.total_usage([*recent, *(self.vision.meter.rows if self.vision else [])])
        meta = dict(calls=full["calls"], status=status, usage=usage,
                    reason="" if status == "completed" else self.stop or outstanding_note(full),
                    submittedUnits=main["sent"], reviewedUnits=main["confirmed"],
                    candidateReview=semantic.summarize_candidates(self.state["replies"], full=True))
        if status != "completed":
            if full["priorReview"]["pending"]:
                meta["reason"] = self._prior_note(full["priorReview"]) + meta["reason"]
            if getattr(self.pipe, "visual_gaps", None) and status == "partial":
                first = self.pipe.visual_gaps[0]
                meta["reason"] = f"{first['location']}，{first['reason'].rstrip('。')}。{meta['reason']}"
            issue = outstanding_request(recent, full, failed=status == "failed")
            if self._at_limit() and self.stop == diagnostic("limit")["title"]:
                meta["diagnostic"] = diagnostic("limit")
            elif issue:
                meta["diagnostic"] = diagnostic(issue["code"])
            elif self.vision and self.vision.coverage.get("unreviewedPages"):
                meta["diagnostic"] = self.vision.read_diagnostic or diagnostic("image")
            if status == "failed":
                meta["allRequestsFailed"] = True
                meta["reason"] = self.stop or (issue or {}).get("reason") or "未取得有效的逐项判断。"
        return result, meta
