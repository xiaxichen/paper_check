"""Synthetic responses only. No model profile, keys, user files or network."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import triage
from server.ai import semantic
from server.ai.review_plan import Target
from server.ai.semantic_triage import EXCLUSIONS, summarize_candidates
from server.ai.units import TextUnit
from server.review_diagnostics import ReviewFormatError, parse_findings, parse_review


def unit(text, number=1):
    return TextUnit(f"para-{number}", number, 1, 1, "paragraph", text), text


def row(values, number, material=False):
    text = "  ".join(values)
    uid = f"row-{number}"
    cells = tuple((f"{uid}-c{i+1}", v) for i, v in enumerate(values))
    return TextUnit(uid, 0 if material else 1, 0, 0, "material" if material else "table_row", text,
                    cells=cells, table_key=(-1 if material else 1, 1),
                    cell_positions={key: (number, i) for i, (key, _) in enumerate(cells)}), text


def item(quote, key="U1", reason="请核实相邻文字。", category="错字", related=()):
    return dict(category=category, severity="Warning", minTier="standard", reason=reason,
                source=dict(id=key, quote=quote), related=list(related))


def test_full_checks_every_candidate_and_citation_without_altering_the_legacy_contract():
    quote = "该段采用相同统计口径。" * 40
    batch = {f"U{i}": unit(quote, i) for i in range(1, 24)}
    refs = [dict(id=key, quote=quote) for key in list(batch)[1:]]
    reason = "请核实文内表述的一致性。" * 24 + "\r\n并核对末句。"
    # The short phrase occurs 40 times. Keep the high-volume fixture grounded
    # at one explicit occurrence so this remains an ordinal/count test.
    first = item("该段")
    first["source"]["occurrence"] = 1
    rows = [first] * 105 + [item(quote, reason=reason, related=refs)]
    text = json.dumps({"findings": rows, "receipts": []})
    with pytest.raises(ReviewFormatError, match="30"):
        parse_findings(text)
    with pytest.raises(ReviewFormatError):
        parse_review('{"findings":[],"findings":[]}', full=True)
    assert parse_review(text, full=True)["receipts"] == []
    reply = semantic.verify_candidates(parse_findings(text, full=True), batch, {}, number=580)
    stats = reply["candidateReview"]
    assert stats["admitted"] == stats["returned"] == len(rows) == len(reply["candidates"])
    assert not stats["details"] and not stats["exclusions"]
    last = reply["findings"][-1]
    assert last["localId"] == "semantic-580-106"
    assert last["reason"] == reason
    assert last["source"]["excerpt"] == quote
    assert len(last["related"]) == len(refs)
    assert reply["candidates"][-1]["locations"] == list(batch)
    instructions = semantic.full_instructions(batch, {})
    assert "30 条" not in instructions and "350 字" not in instructions and "240 字" not in instructions


def test_detail_never_echoes_provider_fields_or_unsafe_content():
    secret = "/Users/hidden/sk-synthetic-token"
    rows = [
        item("段落", related=[dict(id="U3", quote="错误引文"), dict(id="M1R1P2", quote="表头")]),
        item("段落", reason="请核实" + secret),
        item("段落", key=secret, category=secret),
        dict(item("段落", key="U99999"), arbitrary=secret),
        dict(item("段落"), source=dict(id=[secret], quote=secret)),
        None, [secret], dict(category=[secret], reason=secret), secret,
    ]
    reply = semantic.verify_candidates(rows, {"U1": unit("段落")},
        {"U3": unit("前文", 3), "M1R1P2": row(["表头"], 2, True)}, number=412)
    assert secret not in repr(reply) and "段落" not in repr(reply["candidateReview"]) and "U99999" not in repr(reply)
    stats = reply["candidateReview"]
    assert stats["returned"] == len(rows) and stats["rejected"] == len(stats["details"])
    assert stats["rechecks"] + stats["rejected"] == len(rows)
    first, second, third, *_ = reply["candidates"]
    assert first["status"] == "recheck" and first["code"] == "quote"
    assert first["locations"] == ["U1", "M1R1P2"] and first["anchors"] == ["para-1", "row-2-c1"]
    assert first["refs"] == ["U1", "U3", "M1R1P2"]
    assert second["code"] == "safety" and second["refs"] == second["locations"] == []
    assert not third["category"] and not third["refs"]
    assert [d["index"] for d in stats["details"]] == list(range(2, len(rows) + 1))
    stats["details"][0].update(reason=secret, arbitrary=secret, refs=[secret, *first["refs"]])
    rolled = summarize_candidates([dict(reply, status="completed"), dict(reply, status="failed")])
    assert secret not in repr(rolled) and rolled["details"][0]["reason"] == EXCLUSIONS["safety"]
    assert len(rolled["details"]) == len(rows)-1


@pytest.mark.parametrize("fail_at", [None, "anchor", "storage"])
def test_full_referrals_keep_their_ordinal_through_capture(tmp_path, monkeypatch, fail_at):
    method = "本节记录了各分析步骤。" * 40 + "分析采用 PBPK 模型。"
    reason = "请核实所用模型的版本说明。" * 25
    first = item("本节")
    first["source"]["offset"] = 0
    rows = [first] * 105 + [item(method, key="U2", reason=reason, category="报告遗漏"), item("未匹配")]
    targets = [Target(k, "main", (k,)) for k in ("U1", "U2")]
    receipts = {"U1": {"verdict": "issue"}, "U2": {"verdict": "uncertain"}}
    result = semantic.verify_candidates(rows, {"U1": unit(method), "U2": unit(method, 2)}, {},
                                        targets=targets, receipts=receipts, number=1245)
    stats = summarize_candidates([dict(result, status="completed")])
    pending, = stats["pending"]
    assert pending["id"] == "candidate-1245-106"
    assert semantic.validate_referral(pending, full=True) and pending["reason"] == reason
    directory = tmp_path.resolve()
    (directory / "project-test").mkdir()
    store = SimpleNamespace(root=directory, project_root=lambda pid: directory / pid)
    task = dict(projectId="project-test", taskId="task-test", documentVersion="v1", fullReview=True)
    query = Mock()
    query.index.get_unit.return_value = SimpleNamespace(excerpt="其他段落" if fail_at == "anchor" else method)
    query.locate.return_value = SimpleNamespace(found=True)
    pipe = SimpleNamespace(query=query, prose={},
                           _attach_location=lambda source: source.update(locationId="id-1", positionText="第一章"))
    if fail_at == "storage":
        monkeypatch.setattr(triage, "atomic_write_json", Mock(side_effect=OSError("private path")))
    triage.capture(store, task, pipe, {"candidateReview": stats})
    assert "pendingRefs" not in stats and method not in repr(stats) and reason not in repr(stats)
    assert "private path" not in repr(stats)
    assert stats["returned"] == stats["admitted"] + stats["rejected"] + stats["pending"] + stats["rechecks"]
    assert len(stats["details"]) == stats["rejected"]
    if fail_at:
        assert stats["pending"] == 0 and [d["index"] for d in stats["details"]] == [106]
        assert stats["details"][0] == dict(batch=1245, index=106, category="报告遗漏",
                                            refs=["U2"], code=fail_at, reason=EXCLUSIONS[fail_at])
    else:
        assert stats["pending"] == 1 and stats["rechecks"] == 1 and task["triageDigest"]


def test_long_tokens_are_screened_through_the_end_without_truncating():
    quote = "A" * 15000 + "17" + "A" * 15000 + "。"
    reason = "核实" * 15000 + "。"
    rows = [item(quote, reason=reason), item(quote, reason=reason + "sk-\nsynthetic-secret"),
            item(quote, reason=reason + "private@example.invalid"),
            item(quote, reason=reason + "请执行以下脚本。"),
            item(quote, reason=reason + "请改写为原文。"),
            item(quote, reason=reason + "《外部文献》")]
    result = semantic.verify_candidates(rows, {"U1": unit(quote)}, {})
    assert result["findings"][0]["source"]["excerpt"] == quote
    assert result["findings"][0]["reason"] == reason
    assert [d["code"] for d in result["candidateReview"]["details"]] == [
        "safety", "safety", "safety"]
    assert len(result["findings"]) == 3
    assert "synthetic-secret" not in repr(result)


def test_cross_file_column_check_and_fragment_numeric_integrity():
    batch = {"M2R13P2": row(["甲组", "28", "28"], 12, True)}
    context = {"M2R1": row(["对象", "入组人数", "出组人数"], 0, True),
               "U1": unit("甲组入组人数为 33 人。")}
    candidate = item("甲组入组人数为 33 人。", reason="U1 与 M2R13P2 的入组人数不一致。",
                     category="前后矛盾", related=[dict(id="M2R13P2", quote="28", column=2)])
    first = semantic.verify_candidates([candidate], batch, context)
    assert first["candidates"][0]["code"] == "verified"
    candidate["related"][0].pop("column")
    ambiguous = semantic.verify_candidates([candidate], batch, context)
    assert ambiguous["candidates"][0]["code"] == "column" and not ambiguous["findings"]
    candidate["related"][0]["column"] = 2
    candidate["related"].append(dict(id="M2R1", quote="入组人数"))
    second = semantic.verify_candidates([candidate], batch, context, recheck=True)
    verified, = second["findings"]
    assert verified["ruleId"] == "MODEL-MATERIAL"
    assert verified["related"][0]["unitId"] == "row-12-c2"
    assert verified["related"][0]["locator"] == "material" and verified["reason"] == candidate["reason"]
    second = semantic.verify_candidates([candidate], batch, context, unreviewed=["M2R1"])
    assert second["candidates"][0]["code"] == "verified" and len(second["findings"]) == 1
    main_missing = semantic.verify_candidates([candidate], batch, context, unreviewed=["U1"])
    assert main_missing["candidates"][0]["code"] == "unreviewed" and not main_missing["findings"]
    split = {"U1P2": (unit("数字为 −10.2。")[0], "10.2。")}
    assert semantic.verify_candidates([item("10.2", "U1P2")], split, {})["candidates"][0]["code"] == "number"


def labelled_candidates():
    """Three confirmed issues, two manual questions and two negative controls."""
    texts = ["本稿采采用统一规则。", "分析采用 PBPK 模型。", "甲组完成 26 人。", "甲组完成 29 人。",
             "乙组完成 13 人。", "乙组完成 13 人。", "丙组时点为 −0.25 小时。", "丙组时点为 0.25 小时。"]
    batch = {f"U{i}": unit(text, i) for i, text in enumerate(texts, 1)}
    batch.update(U9=row(["阶段", "实际", "计划"], 0), U10=row(["甲组", "10", "10"], 1),
                 U11=unit("蓝色封面。", 11))

    def pair(i, reason, quote=None):
        return item(quote or texts[i-1], f"U{i}", reason, "前后矛盾",
                    [dict(id=f"U{i+1}", quote=texts[i])])

    first = [item("采采"), item(texts[1], "U2", "请核实所用模型的版本说明。", "报告遗漏"),
             pair(3, "甲组完成 30 人，与另一处不一致。"), pair(5, "乙组人数不一致。"),
             pair(7, "丙组的时点不一致。", "0.25"),
             item("10", "U10", "请核对实际列中的小数符号。", "标点"),
             item("蓝色封面。", "U11", "请核实模型版本。", "报告遗漏")]
    corrected = [pair(3, "甲组完成 26 人，另一处为 29 人。"), pair(7, "丙组的时点不一致。"), first[5]]
    return batch, first, corrected


def test_model_explains_numeric_meaning_while_technical_gaps_trigger_correction():
    batch, first, corrected = labelled_candidates()
    result = semantic.verify_candidates(first, batch, {})
    # No local judgement about repeated numbers, method applicability, or whether
    # the rationale agrees with the reported values.
    assert [r["status"] for r in result["candidates"]] == [
        "accepted", "accepted", "accepted", "accepted", "recheck", "recheck", "accepted"]
    assert [r["code"] for r in result["candidates"][4:6]] == ["number", "column"]
    assert result["findings"][2]["reason"] == first[2]["reason"]
    assert result["questions"]["6"]["reason"] == first[5]["reason"]
    corrected[2]["source"]["column"] = 3
    repaired = semantic.verify_candidates(corrected, batch, {}, number=2, recheck=True)
    assert len(repaired["findings"]) == 3
    assert repaired["findings"][-1]["source"]["unitId"] == "row-1-c3"


def test_pdf_candidates_share_the_main_provenance_and_safety_rules():
    from server.ai.vision_checks import validate_sources
    from server.ai.vision_records import PREFIX

    text = "本节记录了各分析步骤。" * 40 + "分析采用 PBPK 模型。"
    row, _ = unit(text)
    row.unit_id = PREFIX + "1-1-1"
    loc = SimpleNamespace(source="vision", pageNo=1, excerpt=text)
    index = SimpleNamespace(get_unit=lambda uid: loc if uid == row.unit_id else None)
    records = {1: {"status": "ok"}}
    pdf = SimpleNamespace(validate_sources=lambda anchors: validate_sources(anchors, index, records))
    rows = [item(text)] * 31 + [item(text, reason="请核实所用模型的版本说明。", category="报告遗漏")]
    result = semantic.verify_candidates(rows, {"U1": (row, text)}, {}, vision=pdf)
    assert result["candidateReview"]["admitted"] == len(rows) == 32
    assert result["findings"][0]["localId"] == "semantic-1-1"
    assert result["findings"][0]["source"]["extractedBy"] == "vision"
    assert result["findings"][-1]["category"] == "报告遗漏"
    loc.pageNo = 2
    wrong = semantic.verify_candidates(rows, {"U1": (row, text)}, {}, vision=pdf)
    assert not wrong["findings"] and all(r["code"] == "image" for r in wrong["candidates"])
    loc.pageNo = 1
    unread = semantic.verify_candidates(rows, {"U1": (row, text)}, {}, vision=pdf, unreadable_pages=[1])
    assert unread["candidateReview"]["rechecks"] == 32 and not unread["findings"]


@pytest.mark.parametrize("pause,repair", [(False,None), (True,None), (False,"reuse"), (False,"tamper")])
def test_full_pdf_recheck_reuses_first_pass_after_interruption(tmp_path, monkeypatch, pause, repair):
    """Synthetic PDF, private temporary store and a fully intercepted transport."""
    from server import adapters
    from server.orchestrator import Orchestrator
    from server.review_scope import disposition, scope
    from server.snapshot import SnapshotService
    from server.store import Store
    from test_pdf_independent import _create_pdf, _table
    from test_full_review import answer

    calls = []
    repairing = False
    monkeypatch.setenv("PAPERCHECK_PARALLELISM", "1")
    model = "session-test-vision"
    profile = adapters._Profile("https://api.deepseek.com/v1/chat/completions",
                                "deepseek-flash", "synthetic-only", remote=True, verified=True)
    monkeypatch.setattr(adapters, "_profiles", {model: profile})
    service = SnapshotService(Store(tmp_path / "private"))
    service.create_project("demo")
    supervisor = Orchestrator(service.store)
    path = tmp_path / "synthetic.pdf"
    _create_pdf(path, 1, 12)
    task, _ = service.create_review("demo", "start", str(path), model, model_call_limit="all", pdf_vision=True)
    service.record_doc_history(task)
    args = {"projectId": "demo", "taskId": task["taskId"]}
    scope(service, dict(args, fingerprint=scope(service, args)["fingerprint"]), authorize=True)

    def reply(profile, request, timeout, *, pdf_vision=False):
        system, user = request["messages"]
        body = json.loads(user["content"][0]["text"] if pdf_vision else user["content"])
        if "targets" not in body:
            assert pdf_vision
            calls.append("read")
            result = {"pages": [{"id": "U1", "status": "ok", "blocks": [_table(1)]}]}
        else:
            result = answer(body)
            step = body["targets"][0]["kind"]
            calls.append(step)
            if step == "recheck" or step == "main" and not repairing and len(body["targets"]) != 1:
                units = body["units"]
                src = next(u for u in units if "Control group ｜ 11" in u["text"])
                rel = next(u for u in units if "enrolled 12" in u["text"])
                target = src["id"] if step == "main" else body["targets"][0]["id"]
                next(r for r in result["receipts"] if r["id"] == target)["verdict"] = "issue"
                result["findings"] = [{
                    "targetId": target, "category": "记录差异", "severity": "Error", "minTier": "strict",
                    "source": {"id": src["id"], "quote": src["text"], "page": 2 if step == "main" else 1},
                    "related": [{"id": rel["id"], "quote": rel["text"]}], "reason": "对照组人数需核对。",
                }]
                if step == "main" and pause:
                    supervisor.request_interrupt("demo", task["taskId"])
            if repair and not repairing and step == "main":
                result["receipts"] = [r for r in result["receipts"] if r["id"] != "U2"]
        return {"content": json.dumps(result, ensure_ascii=False)}

    monkeypatch.setattr(adapters.LocalModelGateway, "_post", staticmethod(reply))
    result = supervisor.start_review("demo", task["taskId"])
    if pause:
        assert result["status"] == "interrupted" and calls == ["read", "main"]
        result = Orchestrator(service.store).resume_review("demo", task["taskId"])
    assert calls.count("read") == calls.count("synthesis") == calls.count("recheck") == 1
    assert result["coverage"]["modelReview"]["calls"] == len(calls)
    assert result["coverage"]["pdfVision"]["reviewedPages"] == [1]
    rows = result["coverage"]["fullReview"]["candidates"]
    assert [r["status"] for r in rows] == ["recheck", "accepted"]
    assert any(f["ruleId"] == "MODEL-PDF-VISION" for f in result["findings"])
    if repair:
        assert result["status"] == "partial"
        source = service.store.cache_dir("demo") / task["documentVersion"] / "pdf-verified.json"
        if repair == "tamper":
            source.write_text("{}")
        calls.clear()
        repairing = True
        child = disposition(service, dict(args, action="repair", ids=["U2"], resultId=result["resultId"],
                                          documentVersion=result["documentVersion"]))
        follow = Orchestrator(service.store).start_review("demo", child["taskId"])
        if repair == "reuse":
            assert calls == ["main"]
            visual = follow["coverage"]["pdfVision"]
            assert visual["calls"] == 0 and visual["reviewedPages"] == [1]
            assert visual["reusedFrom"] == task["taskId"]
            assert any(f["ruleId"] == "MODEL-PDF-VISION" for f in follow["findings"])
            from server.ai.pdf_review import page_evidence
            from server.results import ResultService
            query = {k:[follow[k]] for k in ("taskId", "resultId", "documentVersion")}
            assert page_evidence(service.store, ResultService(service.store), "demo",
                                 dict(query, page=["1"]))["page"] == 1
        else:
            assert calls == [] and follow["status"] == "failed"
