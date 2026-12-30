"""Only synthetic packets. Prove that a bounded final window cannot hide later opinions."""
from pathlib import Path
from collections import Counter
import sys

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "papercheck")]
from test_full_review import answer, command, model, start
from material_cases import word
from server import adapters
from server.ai import review_decisions
from server.orchestrator import Orchestrator
from server.review_scope import disposition, scope
from server.results import query_results
from server.snapshot import SnapshotService
from server.store import Store, read_json
from server.exporter import _build_xlsx, _build_docx


def _prepare(tmp_path, monkeypatch, count=180, limit="all"):
    profile = adapters._Profile("https://api.deepseek.com/v1/chat/completions", "deepseek-flash",
                                "", remote=True, verified=True)
    key = "session-" + "6" * 32
    monkeypatch.setattr(adapters, "_profiles", {key: profile})
    service = SnapshotService(Store(tmp_path/"synthetic"))
    service.create_project("pilot")
    source = tmp_path/"test.docx"
    source.write_bytes(word("报告", [f"第 {i} 组共有 {i+5} 例。" for i in range(1, count+1)]))
    task, _ = service.create_review("pilot", "one", str(source), key, model_call_limit=limit)
    if limit == "all":
        grant = {"projectId": "pilot", "taskId": task["taskId"], "includeHidden": False}
        view = scope(service, grant)
        scope(service, {**grant, "fingerprint": view["fingerprint"]}, authorize=True)
    return service, task


def _answer(packet):
    result = answer(packet)
    if packet["targets"][0]["kind"] == "main":
        for row in packet["units"]:
            if row["id"] == "U1":
                continue
            result["findings"].append({
                "targetId": row["id"], "category": "同组受试者计数需核实", "severity": "Warning",
                "minTier": "standard", "source": {"id": row["id"], "quote": row["text"]},
                "reason": "请结合总人数核实这一组的统计分母和访视时点，校验是否包括筛查未通过的数据和未观察到完整随访资料的受试者。",
            })
            next(r for r in result["receipts"] if r["id"] == row["id"])["verdict"] = "issue"
    if packet.get("finalSynthesis"):
        result["keepIds"] = [r["id"] for r in packet.get("priorFindings", [])]
    return result


def _extra(packet):
    return packet.get("finalSynthesis") and not packet["targets"][0]["id"].partition("P")[0] == "S1"


@pytest.mark.parametrize("count", [10, 180])
def test_final_opinion_batches_cover_every_id_while_small_drafts_keep_their_call_count(
        tmp_path, model, monkeypatch, count):
    service, task = _prepare(tmp_path, monkeypatch, count)
    model.respond = _answer
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    originals = {f["localId"] for f in result["findings"]}
    received = Counter(r["id"] for packet in model.requests if packet.get("finalSynthesis")
                       for r in packet.get("priorFindings", []))
    assert len(originals) == count and received == Counter(originals)
    assert result["status"] == "completed" and not full["gaps"]
    assert full["priorReview"] == dict(total=count, presented=count, sent=count, returned=count,
                                        confirmed=count, pending=0, pendingIds=[])
    assert full["calls"] == len(model.requests)
    assert full["groups"]["synthesis"]["total"] == full["groups"]["synthesis"]["confirmed"]
    if count == 10:
        assert len(model.requests) == 2 and not any(_extra(p) for p in model.requests)
    else:
        previous = [p for p in model.requests if p.get("finalSynthesis") is False]
        assert len({r["id"] for p in previous for r in p["priorFindings"]}) == count
        assert full["groups"]["synthesis"]["total"] == 2
        assert not model.requests[-1].get("priorOmitted")
        extra = [p for p in model.requests if _extra(p)]
        assert all(len(p["targets"]) == len(p["priorFindings"]) <= 18 for p in extra)
        all_targets = [t["id"] for packet in model.requests for t in packet["targets"]]
        assert len(all_targets) == len(set(all_targets))
        for p in extra:
            for target, prior in zip(p["targets"], p["priorFindings"], strict=True):
                assert target["kind"] == "synthesis" and target["refs"] == [prior["evidence"][0]["id"]]


def test_missing_opinion_receipt_only_reasks_that_id_and_preserves_the_original_decision(
        tmp_path, model, monkeypatch):
    service, task = _prepare(tmp_path, monkeypatch)
    omitted = {}

    def omit(packet):
        result = _answer(packet)
        if _extra(packet):
            if not omitted:
                omitted.update(target=packet["targets"][2]["id"], prior=packet["priorFindings"][2]["id"])
            result["receipts"] = [r for r in result["receipts"] if r["id"] != omitted["target"]]
        return result

    model.respond = omit
    first = start(service, task)
    full = first["coverage"]["fullReview"]
    check = full["priorReview"]
    assert first["status"] == full["status"] == "partial"
    assert check["confirmed"] == 179 and check["pendingIds"] == [omitted["prior"]]
    assert full["gaps"] == []  # one missing opinion, no unread document location
    assert check["pending"] == 1 and check["sent"] == check["returned"] == 180
    assert len(first["findings"]) == 180 and any(f["localId"] == omitted["prior"] for f in first["findings"])
    assert "1 条待复核" in first["restrictedNote"]
    gap, = [item for item in full["items"] if item["status"] == "pending"]
    assert gap["group"] == "synthesis" and gap["id"] == "S2" and gap["pendingOpinions"] == 1
    assert gap["confirmedParts"] == gap["parts"] - 1 and gap["retries"] == 2
    retries = [p for p in model.requests if p.get("validationFeedback")]
    assert len(retries) == 2
    assert all([r["id"] for r in p["priorFindings"]] == [omitted["prior"]] for p in retries)
    view = query_results(service.store, "pilot", first["taskId"], first["resultId"], "standard")
    sheet = next(r for r in _build_xlsx(view)["审查覆盖"].values if r[0] == "综合复核")
    table = next(r for r in _build_docx(view).tables[2].rows if r.cells[0].text == "综合复核")
    assert sheet[1:6] == tuple(c.text for c in table.cells[1:6]) == ("2", "2", "2", "2", "1")
    summary = next(r for r in _build_xlsx(view)["审查覆盖"].values if r[0] == "已有意见复核（条）")
    row = next(r for r in _build_docx(view).tables[2].rows if r.cells[0].text == "已有意见复核（条）")
    assert summary[1:6] == tuple(c.text for c in row.cells[1:6]) == ("180", "—", "180", "180", "179")

    original = service.store.results_dir("pilot") / (first["resultId"] + ".json")
    before = original.read_bytes()
    model.respond = _answer
    model.requests.clear()
    child = start(service, disposition(service, command(first, "repair", ["S2"])))
    only, = model.requests
    assert [t["id"] for t in only["targets"]] == [omitted["target"]]
    assert [r["id"] for r in only["priorFindings"]] == [omitted["prior"]]
    completed = child["coverage"]["fullReview"]
    assert completed["priorReview"]["confirmed"] == 180 and completed["priorReview"]["pending"] == 0
    assert child["status"] == "completed" and completed["calls"] == 1
    assert original.read_bytes() == before and child["findings"] == first["findings"]


@pytest.mark.parametrize("count", [160, 180])
def test_fixed_budget_reports_unsent_opinion_count_and_repair_continues_the_same_plan(
        tmp_path, monkeypatch, model, count):
    service, task = _prepare(tmp_path, monkeypatch, count=count, limit=24)
    model.respond = _answer
    first = start(service, task)
    full = first["coverage"]["fullReview"]
    stats = full["priorReview"]
    assert first["status"] == "partial" and len(first["findings"]) == count
    assert full["calls"] == 24 == len(model.requests)
    assert stats["pending"] == count - stats["confirmed"] > 0
    assert str(stats["pending"]) + " 条待复核" in first["restrictedNote"]
    pending = [i for i in full["items"] if i["status"] == "pending"]
    assert pending and all(i["group"] == "synthesis" for i in pending)
    if count == 160:
        assert 0 < stats["confirmed"] < count and [i["id"] for i in pending] == ["S2"]
    prior = set(stats["pendingIds"])
    old_confirmed = {r["id"] for i in full["items"] for r in i["receipts"] if r["status"] == "confirmed"}
    model.requests.clear()
    follow = start(service, disposition(service, command(first, "repair")))
    assert follow["status"] == "completed" and len(follow["findings"]) == count
    assert follow["coverage"]["fullReview"]["priorReview"]["confirmed"] == count
    assert not any(t["id"] in old_confirmed for p in model.requests for t in p["targets"])
    assert {r["id"] for p in model.requests if p.get("finalSynthesis") for r in p["priorFindings"]} == prior
    assert len(model.requests) <= 24


def test_pause_during_supplemental_window_reuses_every_completed_opinion(tmp_path, monkeypatch, model):
    service, task = _prepare(tmp_path, monkeypatch)
    runner = Orchestrator(service.store)
    interrupted = False
    def pause(packet):
        nonlocal interrupted
        if _extra(packet) and not interrupted:
            interrupted = True
            runner.request_interrupt("pilot", task["taskId"])
        return _answer(packet)
    model.respond = pause
    first = runner.start_review("pilot", task["taskId"])
    assert first["status"] == "interrupted"
    final = Orchestrator(Store(service.store.root)).resume_review("pilot", task["taskId"])
    assert final["status"] == "completed"
    counts = Counter(row["id"] for p in model.requests if p.get("finalSynthesis") for row in p["priorFindings"])
    assert len(counts) == 180 and set(counts.values()) == {1}
    assert final["coverage"]["fullReview"]["calls"] == len(model.requests)


def test_explicit_merge_in_the_additional_window_keeps_every_original_anchor(tmp_path, monkeypatch, model):
    service, task = _prepare(tmp_path, monkeypatch)
    choice = []
    def combine(packet):
        result = _answer(packet)
        if _extra(packet) and not choice:
            choice.extend(result["keepIds"][:2])
            result["keepIds"] = result["keepIds"][2:]
            result["merges"] = [{"keepId": choice[1], "mergeIds": choice[:1]}]
        return result
    model.respond = combine
    result = start(service, task)
    assert result["status"] == "completed" and len(result["findings"]) == 179
    assert result["coverage"]["fullReview"]["priorReview"]["confirmed"] == 180
    lead, = [f for f in result["findings"] if f["localId"] == choice[1]]
    assert lead["originalIds"] == choice[::-1] and lead["source"]["locationId"] != lead["related"][0]["locationId"]


@pytest.mark.parametrize("explicit_count", [0, 1, 9, 10])
def test_primary_window_counts_only_explicit_actions_and_supplemental_clear_is_sufficient(
        tmp_path, model, monkeypatch, explicit_count):
    service, task = _prepare(tmp_path, monkeypatch, 10)
    ids = []
    def respond(packet):
        out = _answer(packet)
        if _extra(packet):
            out.pop("keepIds")
        elif packet.get("finalSynthesis"):
            ids.extend(out["keepIds"])
            if explicit_count:
                out["keepIds"] = ids[:explicit_count]
            else:
                out.pop("keepIds")
        return out

    model.respond = respond
    result = start(service, task)
    assert result["status"] == "completed" and len(result["findings"]) == 10
    assert len(model.requests) == 2 + int(explicit_count < 10)
    extra = [row["id"] for p in model.requests if _extra(p) for row in p["priorFindings"]]
    assert len(ids) == 10 and extra == ids[explicit_count:]
    full = result["coverage"]["fullReview"]
    assert full["priorReview"]["confirmed"] == 10 and full["priorReview"]["pending"] == 0
    assert sum(len(r["keepIds"]) for r in full["decisions"]) == explicit_count
    journal = read_json(service.store.cache_dir("pilot")/task["documentVersion"]/"full-receipts.json")["state"]
    assert set(journal["priorFinalized"]) == set(ids[:explicit_count])
    assert [r["id"] for r in journal["priorTargets"]] == extra


def test_only_effective_actions_cover_the_original_ids_including_verified_replacements(
        tmp_path, model, monkeypatch):
    service, task = _prepare(tmp_path, monkeypatch, 10)
    prior = []
    def respond(packet):
        out = _answer(packet)
        if packet.get("finalSynthesis") and not _extra(packet):
            prior.extend(out["keepIds"])
            out["keepIds"] = prior[:1]
            out["merges"] = [{"keepId": prior[1], "mergeIds": [prior[2]]}]
            out["withdrawals"] = [{"id": prior[3], "reason": "该处附注已解释适用对象。"}]
            target = out["receipts"][0]
            target["verdict"] = "issue"
            unit = next(r for r in packet["units"] if r["id"] == "U6")
            out["findings"] = [{
                "targetId": target["id"], "severity": "Error", "minTier": "strict", "category": "口径核实",
                "source": {"id": unit["id"], "quote": unit["text"]}, "reason": "两处需要合并核查。",
                "mergeIds": prior[4:6],
            }]
        return out

    model.respond = respond
    result = start(service, task)
    assert result["status"] == "completed" and len(result["findings"]) == 7
    sent = [r["id"] for p in model.requests if _extra(p) for r in p["priorFindings"]]
    assert sent == prior[6:]
    assert result["coverage"]["fullReview"]["priorReview"]["confirmed"] == 10
    ids = {uid for row in result["findings"] for uid in row["originalIds"]}
    assert prior[3] not in ids and set(prior[:3] + prior[4:]) <= ids
    revised, = [row for row in result["findings"] if row["severity"] == "Error"]
    assert revised["minTier"] == "strict" and set(revised["originalIds"][1:]) == set(prior[4:6])


@pytest.mark.parametrize("case", ["contradictory-withdrawal", "unrelated-merge", "missing"])
@pytest.mark.parametrize("persistent", [False, True])
def test_supplemental_invalid_receipt_is_isolated_before_any_destructive_decision(
        tmp_path, model, monkeypatch, case, persistent):
    service, task = _prepare(tmp_path, monkeypatch, 10)
    victim, restored = {}, False
    def respond(packet):
        out = _answer(packet)
        if not packet.get("finalSynthesis"):
            return out
        if not _extra(packet):
            out["keepIds"] = out["keepIds"][:1]
            return out
        if restored or (victim and not persistent):
            out.pop("keepIds")
            return out
        if not victim:
            victim.update(target=packet["targets"][0]["id"], opinion=out["keepIds"][0])
        assert out["keepIds"].pop(0) == victim["opinion"]
        if case == "missing":
            out["receipts"] = out["receipts"][1:]
        else:
            out["receipts"][0]["verdict"] = "issue"
            if case == "contradictory-withdrawal":
                out["withdrawals"] = [{"id": victim["opinion"], "reason": "模型另称应撤回。"}]
            elif len(out["keepIds"]) > 1:
                a, b, *rest = out["keepIds"]
                out["merges"] = [{"keepId": a, "mergeIds": [b]}]
                out["keepIds"] = rest
        return out

    model.respond = respond
    result = start(service, task)
    assert result["status"] == ("partial" if persistent else "completed")
    assert len(result["findings"]) == 10 - int(case == "unrelated-merge")
    assert any(r["localId"] == victim["opinion"] for r in result["findings"])
    prior = result["coverage"]["fullReview"]["priorReview"]
    assert prior["confirmed"] == 10 - int(persistent)
    assert prior["pendingIds"] == ([victim["opinion"]] if persistent else [])
    followups = [p for p in model.requests if _extra(p)][1:]
    assert len(followups) == 1 + int(persistent)
    assert all([t["id"] for t in p["targets"]] == [victim["target"]] for p in followups)
    assert all([r["id"] for r in p["priorFindings"]] == [victim["opinion"]] for p in followups)
    if persistent:
        before = service.store.results_dir("pilot") / (result["resultId"] + ".json")
        prior_bytes = before.read_bytes()
        restored = True
        model.requests.clear()
        fixed = start(service, disposition(service, command(result, "repair", ["S2"])))
        assert fixed["status"] == "completed" and len(model.requests) == 1
        assert fixed["coverage"]["fullReview"]["priorReview"]["confirmed"] == 10
        assert [t["id"] for t in model.requests[0]["targets"]] == [victim["target"]]
        assert fixed["findings"] == result["findings"] and before.read_bytes() == prior_bytes


@pytest.mark.parametrize("contradict", [False, True])
def test_withdrawal_takes_effect_only_with_a_consistent_clear_receipt(
        tmp_path, model, monkeypatch, contradict):
    service, task = _prepare(tmp_path, monkeypatch, 10)
    selected = []
    def respond(packet):
        out = _answer(packet)
        if not packet.get("finalSynthesis"):
            return out
        if not _extra(packet):
            out["keepIds"] = out["keepIds"][:1]
            return out
        if selected:
            return out
        victim = out["keepIds"].pop(0)
        selected.append(victim)
        out["withdrawals"] = [{"id": victim, "reason": "其他位置有明确说明。"}]
        if contradict:
            target = packet["targets"][0]
            src = next(u for u in packet["units"] if u["id"] == target["refs"][0])
            out["findings"] = [{
                "targetId": target["id"], "severity": "Error", "minTier": "strict",
                "category": "口径差异", "source": {"id": src["id"], "quote": src["text"]},
                "reason": "需要保留疑点继续核实。", "mergeIds": [victim],
            }]
        return out
    model.respond = respond
    result = start(service, task)
    assert result["status"] == "completed" and result["coverage"]["fullReview"]["priorReview"]["confirmed"] == 10
    assert len(model.requests) == 3 + int(contradict)
    assert len(result["findings"]) == 9 + int(contradict)
    assert any(f["localId"] == selected[0] for f in result["findings"]) is contradict
    if contradict:
        assert [r["id"] for r in model.requests[-1]["priorFindings"]] == selected
