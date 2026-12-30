"""Cross-batch review and access checks on synthetic Office files and memory-only replies."""
from io import BytesIO
from pathlib import Path
import sys

from docx import Document
import pytest

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parents[1] / "papercheck")]
from material_cases import word
from test_full_review import MAIN, answer, model, prepare, start, intake
from server.ai import semantic
from server.ai.units import TextUnit
from server.models import ApiError
from server.snapshot import SnapshotService
from server.store import Store


def _comparison(source, related, *, target=None):
    return {"category": "结论与明细", "severity": "Error", "minTier": "standard",
            "source": {"id": source[0], "quote": source[1]},
            "related": [{"id": related[0], "quote": related[1]}],
            **({"targetId": target} if target else {}),
            "reason": "两处给出的同一指标取值有差异。"}


@pytest.mark.parametrize("summary_first", [True, False])
def test_distant_summary_and_appendix_map_to_actual_locations_without_hidden_content(
        tmp_path, model, monkeypatch, summary_first):
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS", "2048")
    doc = Document()
    doc.sections[0].header.paragraphs[0].text = "Cmax HIDDEN_HEADER"
    doc.sections[0].footer.paragraphs[0].text = "Cmax HIDDEN_FOOTER"
    doc.add_paragraph("Cmax 为 12。")
    doc.add_paragraph().add_run("Cmax HIDDEN_RUN").font.hidden = True
    for i in range(199):
        doc.add_paragraph(f"填充段落 {i}。")
    doc.add_paragraph("附录中 cMAX 为 8。")
    raw = BytesIO()
    doc.save(raw)
    summary, detail = ("U1", "Cmax 为 12"), ("U201", "cMAX 为 8")

    def response(body):
        result = answer(body)
        if body.get("finalSynthesis"):
            last = result["receipts"][-1]
            last["verdict"] = "issue"
            a, b = (summary, detail) if summary_first else (detail, summary)
            result["findings"] = [_comparison(a, b, target=last["id"])]
        return result
    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: raw.getvalue()})
    result = start(service, task)
    assert result["status"] == "completed" and len(model.requests) > 10
    opinion, = result["findings"]
    refs = [opinion["source"], *opinion["related"]]
    if not summary_first:
        refs.reverse()
    assert [(r["paragraphNo"], r["excerpt"]) for r in refs] == [(1, summary[1]), (202, detail[1])]
    for value in ("HIDDEN", MAIN, str(tmp_path), task["documentVersion"], task["projectId"]):
        assert value not in str(model.requests)
    submitted = [r for b in model.requests for t in b["targets"] if t["kind"] == "synthesis" for r in t["refs"]]
    assert len(submitted) == len(set(submitted)) == 201


def test_synthesis_can_use_an_explicitly_sent_context_only_comparison_without_repeating_it(
        tmp_path, model, monkeypatch):
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS", "1000")
    lines = ["原文人数为 13。", "另一处人数为 11。"] + [f"记录 {i}。" for i in range(28)]
    calls = []

    def response(body):
        result = answer(body)
        if body.get("finalSynthesis"):
            target = body["targets"][-1]
            assert set(target["refs"]).isdisjoint({"U2", "U3"})
            assert {"U2", "U3"} <= {r["id"] for r in body["context"]}
            result["receipts"][-1]["verdict"] = "issue"
            result["findings"] = [_comparison(("U2", lines[0]), ("U3", lines[1]), target=target["id"])]
            calls.append(body["batch"])
        return result

    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: word("说明", lines)})
    result = start(service, task)
    assert len(calls) == 1 and len(result["findings"]) == 1
    assert result["coverage"]["fullReview"]["groups"]["recheck"]["total"] == 0
    assert result["status"] == "completed"


def _unit(key, text, excerpt=None):
    return TextUnit(key, 1, 1, 1, "paragraph", text), excerpt or text


def test_can_only_quote_the_excerpt_supplied_in_this_call():
    target = ("U3", "AUC 为 42")
    background = "原始条件下 AUC 为 34。"
    batch = {"U3": _unit("local-3", "AUC 为 42。")}
    context = {"U1": _unit("local-1", "未选句。" + "甲" * 2400 + background, background)}
    findings = [_comparison(target, ref) for ref in [
        ("U1", "原始条件下 AUC 为 34"), ("U1", "未选句"), ("U1", "AUC 为 33"),
        ("U1", "甲" * 351), ("U2", "未选段"), ("malicious-id", "未选段"),
    ]]
    result = semantic.verify_candidates(findings, batch, context)
    finding, = result["findings"]
    assert finding["related"][0]["excerpt"] == "原始条件下 AUC 为 34"
    assert result["candidateReview"]["rechecks"] == 5
    assert "malicious-id" not in repr(result)
    assert "未选句" not in repr(result["candidateReview"])


@pytest.mark.parametrize("claim, detail", [
    ("Cmax 为 12.5。", "Cmax 为 8。"), ("Cmax12.5。", "Cmax8。")])
def test_metric_near_window_edge_keeps_original_value_and_conditions(tmp_path, model, monkeypatch, claim, detail):
    monkeypatch.setenv("PAPERCHECK_OUTPUT_TOKENS", "150")
    quote = f"空腹时{claim}按原方案检测。"
    first = "甲" * 593 + quote + "乙" * 900

    def response(body):
        result = answer(body)
        if body["targets"][0]["id"] == "U3":
            assert any(r["id"] == "U2" and r["text"] == first for r in body["context"])
            result["receipts"][0]["verdict"] = "issue"
            result["findings"] = [_comparison(("U2", quote), ("U3", detail), target="U3")]
        return result
    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: word("测量", [first, detail])})
    result = start(service, task)
    assert result["status"] == "completed"
    assert result["findings"][0]["source"]["excerpt"] == quote
    assert result["findings"][0]["source"]["offset"] == 593


@pytest.mark.parametrize("padding", [0, 400])
def test_every_source_is_scheduled_once_per_pass_including_unfamiliar_titles(tmp_path, model, padding):
    lines = [f"峰浓度指标分组第 {i} 项。" for i in range(8)]
    lines += ["表 1 峰浓度", "峰浓度为本次观测的最高值。", "结论中峰浓度较低。", "峰浓度偏高。"]
    lines = [s + "甲"*padding for s in lines] + ["陌生标题", "峰浓度指标分组明细。"]
    service, task, _ = prepare(tmp_path, {MAIN: word("随机章节", lines)})
    result = start(service, task)
    assert result["status"] == "completed" and not result["findings"]
    for kind in ("main", "synthesis"):
        assigned = [k for body in model.requests for t in body["targets"] if t["kind"] == kind for k in t["refs"]]
        assert sorted(assigned) == sorted(f"U{i}" for i in range(1, len(lines)+2))
    assert all(len(t["refs"]) <= 12 for b in model.requests for t in b["targets"])


def test_long_unit_keeps_every_character(tmp_path, model):
    body = "摘要：总体有效率 90%。" + "丙" * 24001 + "总体有效率 82%。"
    service, task, _ = prepare(tmp_path, {MAIN: word("拆分", [body])})
    result = start(service, task)
    assert result["status"] == "completed"
    chunks = [u for b in model.requests if b["targets"][0]["kind"] == "main" for u in b["units"]
              if u.get("origin") == "U2"]
    assert len(chunks) > 2 and "".join(r["text"] for r in chunks) == body
    assert all(row["offset"] == sum(len(previous["text"]) for previous in chunks[:i])
               for i, row in enumerate(chunks))


def test_fixed_budget_leaves_every_unsent_target_as_an_explicit_gap(tmp_path, model):
    lines = [f"有效样本第 {i} 条。" for i in range(1, 2402)]
    service, (task,) = intake(tmp_path, {MAIN: word("合成主稿", lines)},
                              [dict(main=MAIN, references=[], modelCallLimit=24)], config="server-env")
    result = start(service, task)
    full = result["coverage"]["fullReview"]
    assert result["status"] == "partial" and full["calls"] == len(model.requests) == 24
    assert "上限" in result["coverage"]["modelReview"]["reason"]
    assigned = [t["id"] for b in model.requests for t in b["targets"]]
    assert assigned == [f"U{i}" for i in range(1, len(assigned)+1)]
    pending = [t for t in full["items"] if t["group"] == "main" and t["status"] == "pending"]
    assert len(pending) == len(lines) + 1 - len(assigned) > 0
    assert all(t["attempts"] == 0 and "尚未发送" in t["reason"] for t in pending)


def test_invalid_reply_never_enters_later_context(tmp_path, model):
    def response(body):
        if len(model.requests) == 1:
            return "无效答复不再传递"
        return answer(body)
    model.respond = response
    service, task, _ = prepare(tmp_path, {MAIN: word("摘要", ["年龄分组。", "峰浓度低。"])})
    result = start(service, task)
    assert result["status"] == "completed"
    assert "无效答复" not in repr(model.requests) + repr(result)
    assert result["coverage"]["fullReview"]["groups"]["main"]["confirmed"] == 3


def test_no_profile_never_submits_a_manuscript(tmp_path, model):
    service = SnapshotService(Store(tmp_path / "isolated"))
    service.create_project("pilot")
    source = tmp_path / "local.docx"
    source.write_bytes(word("摘要", ["原文。"]))
    with pytest.raises(ApiError):
        service.create_review("pilot", "no-model", str(source), "session-missing")
    assert model.requests == []
