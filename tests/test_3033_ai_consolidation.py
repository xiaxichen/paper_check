"""Model-led consolidation in the last synthesis call, including repaired evidence."""
from pathlib import Path
import sys

import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "papercheck")]
from material_cases import word
from test_full_review import MAIN, answer, command, model, prepare, start
from test_3033_ai_engine import issue, ref
from server.review_scope import disposition


def test_last_window_sees_all_prior_ids_and_merges_only_named_groups(tmp_path, model):
    lines = [f"第 {n} 组观察记录。" for n in range(1, 65)]
    seen = []

    def reply(body):
        result = answer(body)
        if body["targets"][0]["kind"] == "main":
            for target in body["targets"]:
                key = target["id"]
                if key == "U1":
                    continue
                source = next(u for u in body["units"] if u["id"] == key)
                issue(result, key, ref(key, source["text"]), "请结合上下文及人群核实对应数据。" * 15,
                      severity="Warning" if key == "U3" else "Error", tier="strict")
        elif body.get("finalSynthesis"):
            assert not body.get("priorOmitted")
            prior = body["priorFindings"]
            assert len(prior) == len(lines)
            assert all(r["evidence"] and (r.get("reason") or r.get("reasonExcerpt")) for r in prior)
            ids = {p["evidence"][0]["id"]: p["id"] for p in prior}
            seen.append(ids)
            result.update(keepIds=[v for k, v in ids.items() if k not in ("U2", "U3", "U4", "U6")], merges=[{
                "keepId": ids["U3"], "mergeIds": [ids["U2"], ids["U4"]]}],
                withdrawals=[{"id": ids["U6"], "reason": "已由另一个时点的定义解释。"}])
        return result

    model.respond = reply
    service, task, _ = prepare(tmp_path, {MAIN: word("合成审稿", lines)})
    reviewed = start(service, task)
    assert reviewed["status"] == "completed"
    assert len(seen) == 1 and model.requests[-1]["finalSynthesis"]
    assert all(t["kind"] in ("main", "synthesis") for b in model.requests for t in b["targets"])
    assert len(reviewed["findings"]) == 61
    combined, = [r for r in reviewed["findings"] if r["mergedCount"] > 1]
    assert combined["originalIds"] == [seen[0][k] for k in ("U3", "U2", "U4")]
    assert combined["severity"] == "Warning" and combined["minTier"] == "strict"
    assert combined["source"]["excerpt"] == lines[1]
    assert {r["excerpt"] for r in combined["related"]} == {lines[0], lines[2]}
    assert all(r["source"]["excerpt"] != lines[4] for r in reviewed["findings"])
    assert any(r["source"]["excerpt"] == lines[-1] for r in reviewed["findings"])
    action, = reviewed["coverage"]["fullReview"]["decisions"]
    assert len(action["keepIds"]) == 60 and seen[0]["U5"] in action["keepIds"]
    assert action["merges"][0]["keepId"] == seen[0]["U3"]


def test_correction_enters_the_existing_final_call_and_all_anchors_survive_repair(tmp_path, model):
    lines = ["摘要人数 131。", "表中人数 117。", "备注待查。"]

    def reply(body):
        result = answer(body, keep=False)
        kind = body["targets"][0]["kind"]
        if kind == "main":
            result["receipts"] = [r for r in result["receipts"] if r["id"] != "U4"]
            if len(body["targets"]) > 1:
                issue(result, "U2", ref("U2", lines[0]), "请核对两处人数。")
                issue(result, "U3", ref("U3", "表中人数 999。"), "请检查表格和摘要。")
        elif kind == "recheck":
            issue(result, body["targets"][0]["id"], ref("U3", lines[1]), "请检查表格和摘要。")
        elif body.get("finalSynthesis"):
            first, corrected = body["priorFindings"]
            assert corrected["evidence"] == [{"id": "U3"}]
            result["merges"] = [{"keepId": first["id"], "mergeIds": [corrected["id"]]}]
        return result

    model.respond = reply
    service, task, _ = prepare(tmp_path, {MAIN: word("来源追溯", lines)})
    initial = start(service, task)
    assert initial["status"] == "partial"
    assert [b["targets"][0]["kind"] for b in model.requests] == [
        "main", "main", "main", "recheck", "synthesis"]
    combined, = initial["findings"]
    assert combined["source"]["excerpt"] == lines[0] and combined["related"][0]["excerpt"] == lines[1]
    model.respond = answer
    model.requests.clear()
    child = start(service, disposition(service, command(initial, "repair", ["U4"])))
    assert child["status"] == "completed" and len(model.requests) == 1
    carried, = child["findings"]
    assert carried["originalIds"] == combined["originalIds"] and carried["mergedCount"] == 2
    assert [x["excerpt"] for x in carried["related"]] == [lines[1]]


@pytest.mark.parametrize("actions", [
    {"merges": [{"keepId": "semantic-1-1", "mergeIds": ["semantic-1-1"]}]},
    {"merges": [{"keepId": "semantic-1-1", "mergeIds": ["semantic-9-1"]}]},
    {"merges": [{"keepId": "semantic-1-1", "mergeIds": ["semantic-1-2"]}],
     "withdrawals": [{"id": "semantic-1-2", "reason": "另一项"}]},
    {"keepIds": ["semantic-1-2"], "withdrawals": [{"id": "semantic-1-2", "reason": "另项"}]},
    {"withdrawals": [{"id": "semantic-1-2", "reason": "https://private.invalid"}]},
])
def test_invalid_actions_leave_original_decisions_and_evidence_in_place(tmp_path, model, actions):
    def response(body):
        out = answer(body, keep=False)
        if body["targets"][0]["kind"] == "main":
            issue(out, "U2", ref("U2", "上文"), "同一数值的判断。")
            issue(out, "U3", ref("U3", "下文"), "同一数值的判断。")
        else:
            out.update(actions)
        return out
    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: word("试稿", ["上文。", "下文。"])})
    result = start(service, task)
    assert result["status"] == "partial" and len(result["findings"]) == 2
    assert len(model.requests) == 4 and all(b["finalSynthesis"] for b in model.requests[1:])
    assert not result["coverage"]["fullReview"]["decisions"]
    assert "private.invalid" not in str(result)
    assert [f["source"]["excerpt"] for f in result["findings"]] == ["上文", "下文"]


@pytest.mark.parametrize("omitted", [True, False])
def test_missing_independent_receipt_does_not_delete_another_targets_valid_issue(tmp_path, model, omitted):
    lines = ["原文共有 118 人。", "附录共有 108 人。"]
    def response(body):
        data = answer(body)
        if len(model.requests) == 1:
            issue(data, "U2", ref("U2", lines[0]), "原文与附录总人数不符。", category="前后矛盾",
                  refs=[ref("U3", lines[1])], tier="standard")
            if omitted:
                data["receipts"] = [r for r in data["receipts"] if r["id"] != "U3"]
        return data
    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: word("说明", lines)})
    result = start(service, task)
    assert result["status"] == "completed" and len(model.requests) == 2 + int(omitted)
    if omitted:
        assert [r["id"] for r in model.requests[1]["targets"]] == ["U3"]
    finding, = result["findings"]
    assert finding["severity"] == "Error" and finding["minTier"] == "standard"
    assert finding["reason"] == "原文与附录总人数不符。"
    assert [r["excerpt"] for r in [finding["source"], *finding["related"]]] == lines
    assert model.requests[-1]["priorFindings"][0]["id"] == finding["localId"]
    stats = result["coverage"]["modelReview"]["candidateReview"]
    assert stats["admitted"] == stats["returned"] == 1 and stats["rejected"] == 0


@pytest.mark.parametrize("resolution", ["issue", "uncertain", "clear", "pending"])
@pytest.mark.parametrize("only_target", [False, True])
def test_missing_primary_receipt_preserves_the_question_in_its_own_retry(
        tmp_path, model, resolution, only_target):
    from server import triage
    lines = ["原文共有 118 人。", "附录共有 108 人。"]
    reason = "两处人数需要核对。"
    def respond(body):
        result = answer(body)
        if body["targets"][0]["kind"] != "main":
            return result
        if len(model.requests) == 1:
            issue(result, "U2", ref("U2", lines[0]), reason, refs=[ref("U3", lines[1])])
            result["receipts"] = [] if only_target else [r for r in result["receipts"] if r["id"] != "U2"]
        else:
            original, = body["receiptQuestions"]["U2"]
            assert original["reason"] == reason and original["severity"] == "Error"
            assert original["related"][0] == ref("U3", lines[1])
            assert "U3" in {r["id"] for r in body["units"] + body["context"]}
            if resolution == "pending":
                result["receipts"] = [r for r in result["receipts"] if r["id"] != "U2"]
            elif resolution == "issue":
                issue(result, "U2", ref("U2", lines[0]), reason, refs=[ref("U3", lines[1])])
            else:
                next(r for r in result["receipts"] if r["id"] == "U2")["verdict"] = resolution
        return result

    model.respond = respond
    service, task, _ = prepare(tmp_path, {MAIN: word("说明", lines)})
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    item = next(i for i in full["items"] if i["id"] == "U2")
    assert item["originalQuestion"]["reason"] == reason
    assert result["status"] == ("partial" if resolution in ("uncertain", "pending") else "completed")
    assert len(result["findings"]) == int(resolution == "issue")
    assert full["groups"]["recheck"]["total"] == 0
    assert len(model.requests) == (4 if resolution == "pending" else 3)
    assert result["coverage"]["modelReview"]["candidateReview"]["rejected"] == 0
    if resolution == "uncertain":
        pending, = triage.handle(service.store, "list", {k: result[k] for k in triage.IDS})["items"]
        assert pending["reason"] == reason and pending["severity"] == "Error"
        assert [p["excerpt"] for p in [pending["source"], *pending["related"]]] == lines
    if resolution == "pending":
        assert item["status"] == "pending" and not item["confirmedParts"]


def test_undecided_expert_referral_does_not_require_formal_grading(tmp_path, model):
    def respond(body):
        data = answer(body)
        if body["targets"][0]["kind"] == "main":
            data["receipts"][1]["verdict"] = "uncertain"
            data["findings"] = [{"targetId": "U2", "category": "口径待核", "source": ref("U2", "需核资料"),
                                 "reason": "尚缺使用解释。"}]
        return data
    model.respond = respond
    service, task, _ = prepare(tmp_path, {MAIN: word("说明", ["需核资料"])})
    result = start(service, task)
    assert result["status"] == "partial" and not result["findings"]
    assert result["coverage"]["modelReview"]["candidateReview"]["pending"] == 1
    assert len(model.requests) == 2
