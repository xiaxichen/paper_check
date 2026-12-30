"""The expert decision sidecar is inherited only within a verified repair lineage."""
from copy import deepcopy
from pathlib import Path
import sys

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "papercheck")]
from material_cases import word, workbook
from test_full_review import MAIN, REF, answer, command, model, prepare, start
from test_pdf_independent import review, _reference
from server import triage
from server.review_scope import disposition
from server.snapshot import SnapshotService
from server.store import Store, read_json


def _identity(task):
    return {k: task[k] for k in triage.IDS}


def _decide(store, task, decision):
    assert task["status"] == "partial"
    current = triage.handle(store, "list", _identity(task))
    row, = current["items"]
    result = triage.handle(store, "decide", {**_identity(task), "candidateId": row["id"],
                                            "revision": current["revision"], "decision": decision})
    assert result["items"][0]["decision"] == decision
    parent = store.results_dir(task["projectId"])
    cache = store.cache_dir(task["projectId"]) / task["documentVersion"]
    files = [parent / triage.filename(task["taskId"]), parent / (task["resultId"]+".json"),
             cache / "full-receipts.json", *cache.glob("pdf-vision/page-*.json")]
    return {p: p.read_bytes() for p in files}


def _repair(service, original, target):
    child = disposition(service, command(original, "repair", [target]))
    from server.orchestrator import Orchestrator
    repaired = Orchestrator(service.store).start_review(child["projectId"], child["taskId"])
    assert repaired["status"] == "partial"
    assert repaired["coverage"]["fullReview"]["calls"] == 1
    assert all(r["status"] != "pending" for r in repaired["coverage"]["fullReview"]["items"])
    return repaired


def _word_parent(tmp_path, model, *, material):
    text = "基线人数为 108。"
    entries = {MAIN: word("核对", [text, "需要补查的一处。"])}
    if material:
        entries[REF] = workbook([["甲列", "乙列"], ["108", "108"]], "明细")
    service, task, _ = prepare(tmp_path, entries)
    def reply(body):
        result = answer(body)
        target = "R1_2" if material else "U2"
        result["receipts"] = [r for r in result["receipts"] if r["id"] != "U3"]
        for row in result["receipts"]:
            if row["id"] == target:
                row.update(verdict="uncertain", reason="请进一步核实人数定义。")
                result["findings"].append({
                    "targetId": target, "severity": "Warning", "minTier": "standard",
                    "category": "人数定义", "source": {"id": "U2", "quote": text},
                    "related": [{"id": "M1R2", "column": 2, "quote": "108"}] if material else [],
                    "reason": "同一人数需要核实适用对象。",
                })
        return result
    model.respond = reply
    parent = start(service, task)
    model.respond = answer
    return service, parent


@pytest.mark.parametrize("material", [False, True])
@pytest.mark.parametrize("decision", ["accepted", "falsePositive", "ignored"])
def test_unchanged_question_retains_the_decision_and_parent_bytes(tmp_path, model, material, decision):
    service, parent = _word_parent(tmp_path, model, material=material)
    before = _decide(service.store, parent, decision)
    old_item, = triage.handle(service.store, "list", _identity(parent))["items"]
    child = _repair(service, parent, "U3")
    store = Store(service.store.root)
    current = triage.handle(store, "list", _identity(child))
    item, = current["items"]
    assert item["decision"] == decision and current["revision"] == 0
    assert child["coverage"]["modelReview"]["candidateReview"]["inheritedDecisions"] == 1
    if material:
        assert old_item["related"][0]["unitId"] != item["related"][0]["unitId"]
        assert old_item["related"][0]["materialPosition"] == item["related"][0]["materialPosition"] == "明细!B2"
    state = read_json(store.results_dir("pilot") / triage.filename(child["taskId"]))
    assert state["inheritedFrom"]["taskId"] == parent["taskId"]
    triage.handle(store, "decide", {**_identity(child), "candidateId": item["id"],
                                     "revision": 0, "decision": "pending"})
    assert triage.handle(store, "list", _identity(parent))["items"][0]["decision"] == decision
    assert all(p.read_bytes() == data for p, data in before.items())


def test_altered_message_cell_or_tier_never_inherits_a_decision(tmp_path, model):
    service, parent = _word_parent(tmp_path, model, material=True)
    before = _decide(service.store, parent, "accepted")
    child = _repair(service, parent, "U3")
    saved = read_json(service.store.results_dir("pilot") / triage.filename(child["taskId"]))
    original, = saved["items"]
    def inherited(row):
        return triage._inherited_decisions(service.store, child, [row])[0]
    assert inherited(original) == {original["id"]: "accepted"}
    for key, value in (("reason", "完全不同的疑点。"), ("category", "其他"), ("minTier", "strict"),
                       ("severity", "Error"), ("id", "candidate-999-1")):
        assert inherited(dict(original, **{key: value})) == {}
    for key, value in (("materialPosition", "明细!A2"), ("materialPath", "同名副本/" + REF),
                       ("excerpt", "10"), ("locationId", "mat-"+"a"*32)):
        changed = deepcopy(original)
        changed["related"][0][key] = value
        assert inherited(changed) == {}
    assert all(p.read_bytes() == data for p, data in before.items())


def test_damaged_sidecar_does_not_silently_copy_a_decision_or_discard_the_new_question(tmp_path, model):
    service, parent = _word_parent(tmp_path, model, material=False)
    _decide(service.store, parent, "ignored")
    original = service.store.results_dir("pilot") / triage.filename(parent["taskId"])
    original.write_text('{"revision":0}')
    child = _repair(service, parent, "U3")
    item, = triage.handle(service.store, "list", _identity(child))["items"]
    assert item["decision"] == "pending"
    assert "原轮人工决定" in child["coverage"]["modelReview"]["candidateReview"]["inheritanceNote"]
    assert original.read_text() == '{"revision":0}'


def test_pdf_repair_preserves_identical_visual_citation_and_prior_transcript(review):
    def response(phase, units, result):
        if phase != "audit":
            return
        result["receipts"] = [r for r in result["receipts"] if r["id"] != "U2"]
        if len(units) > 1:
            result["findings"] = [{
                "category": "图表口径", "severity": "Warning", "minTier": "strict",
                "verdict": "uncertain", "reason": "请核实图中的组别是否对应。",
                "source": _reference(units, "Control group ｜ 11", "Control group ｜ 11"),
                "related": [_reference(units, "enrolled", "Control group enrolled 11 patients")],
            }]
    store, parent, _ = review(respond=response)
    before = _decide(store, parent, "falsePositive")
    child = _repair(SnapshotService(store), parent, "U2")
    row, = triage.handle(store, "list", _identity(child))["items"]
    assert row["decision"] == "falsePositive" and row["source"]["extractedBy"] == "vision"
    assert child["coverage"]["pdfVision"]["calls"] == 0
    assert all(p.read_bytes() == data for p, data in before.items())
