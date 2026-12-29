"""合成长稿的跨批审查。替换整个网关，原文与模型答复均在进程内生成。"""

import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server.ai import build_units, semantic, validate_candidate


def _reply(*rows):
    return {"content": json.dumps({"findings": rows}, ensure_ascii=False)}


def _comparison(source, related):
    return {
        "category": "结论与明细",
        "source": {"id": source[0], "quote": source[1]},
        "related": [{"id": related[0], "quote": related[1]}],
        "reason": "两处给出的同一指标取值有差异。",
    }


@pytest.fixture
def gateway():
    with patch.object(semantic, "LocalModelGateway") as factory:
        local = factory.return_value
        local.describe_capability.return_value = {"configured": True}
        local.complete.return_value = _reply()
        yield local


def _bodies(gateway):
    return [json.loads(call.args[1]["messages"][1]["content"])
            for call in gateway.complete.call_args_list]


@pytest.mark.parametrize("summary_first", [True, False])
def test_distant_summary_and_appendix_map_to_original_units(gateway, summary_first):
    doc = build_units([
        {"kind": "header", "text": "Cmax 隐藏页眉"},
        {"text": "Cmax 为 12。", "section": "1. 摘 要", "page": 2, "line": 7,
         "unit_id": "internal-summary"},
        {"kind": "footer", "text": "Cmax 隐藏页脚"},
        {"text": "Cmax 隐藏未读", "unread": True},
        *[{"text": f"填充段落 {i}。"} for i in range(199)],
        {"text": "附录中 cMAX 为 8。", "page": 35, "line": 13, "unit_id": "internal-table",
         "section": "附录 internal-section", "kind": "table_row"},
    ])
    doc.source_name = "/internal-file"
    summary, detail = ("U1", "Cmax 为 12"), ("U201", "cMAX 为 8")
    row = _comparison(summary, detail) if summary_first else _comparison(detail, summary)
    gateway.complete.side_effect = [_reply(), _reply(), _reply(row)]
    result, meta = semantic.review_semantic(doc, "mock")
    assert meta == {"status": "completed", "calls": 3, "reason": ""}
    finding, = result.findings
    assert validate_candidate(finding) == []
    locations = [finding["source"], *finding["related"]]
    if not summary_first:
        locations.reverse()
    assert [(p["unitId"], p["page"], p["line"], p["excerpt"]) for p in locations] == [
        ("internal-summary", 2, 7, summary[1]), ("internal-table", 35, 13, detail[1]),
    ]
    bodies = _bodies(gateway)
    assert "context" not in bodies[0]
    assert bodies[-1]["context"] == [{"id": "U1", "text": "Cmax 为 12。"}]
    assert all(set(row) == {"id", "text"} for b in bodies for rows in b.values() for row in rows)
    assert "internal" not in repr(gateway.complete.call_args_list)
    assert "隐藏" not in repr(gateway.complete.call_args_list)


def test_context_only_findings_do_not_reappear(gateway, monkeypatch):
    monkeypatch.setattr(semantic, "_MAX_BATCH_UNITS", 2)
    doc = build_units([
        {"text": "摘要称有效样本为 13。"},
        {"text": "结论称有效样本为 11。"},
        {"text": "附表列有效样本为 8。"},
    ])
    old = _comparison(("U1", "有效样本为 13"), ("U2", "有效样本为 11"))
    new = _comparison(("U1", "有效样本为 13"), ("U3", "有效样本为 8"))
    gateway.complete.side_effect = [
        _reply(old),
        _reply(old, dict(old, category="疑似漏字", related=[]), dict(new, category="词语误用"), new),
    ]
    result, meta = semantic.review_semantic(doc, "mock")
    assert meta["status"] == "completed"
    assert [f["localId"] for f in result.findings] == ["semantic-1-1", "semantic-2-4"]


def test_can_only_quote_the_excerpt_supplied_in_this_call(gateway, monkeypatch):
    monkeypatch.setattr(semantic, "_MAX_BATCH_UNITS", 2)
    doc = build_units([
        {"section": "摘要", "text": "未选句。" + "甲" * 2400 + "原始条件下 AUC 为 34。"},
        {"text": "未选段。"},
        {"text": "AUC 为 42。"},
    ])
    target = ("U3", "AUC 为 42")
    gateway.complete.side_effect = [
        _reply(),
        _reply(*[_comparison(target, ref) for ref in [
            ("U1", "原始条件下 AUC 为 34"), ("U1", "未选句"), ("U1", "AUC 为 33"),
            ("U1", "甲" * 351), ("U2", "未选段"), ("malicious-id", "未选段"),
        ]]),
    ]
    result, meta = semantic.review_semantic(doc, "mock")
    context, = _bodies(gateway)[1]["context"]
    assert context["text"] in doc.units[0].text and "未选句" not in context["text"]
    assert len(context["text"]) <= 600
    finding, = result.findings
    assert finding["related"][0]["excerpt"] == "原始条件下 AUC 为 34"
    assert meta["status"] == "partial" and "5 条" in meta["reason"]
    assert "malicious-id" not in repr(meta)


@pytest.mark.parametrize("claim, detail", [
    ("Cmax 为 12.5。", "Cmax 为 8。"),
    ("Cmax12.5。", "Cmax8。"),
])
def test_metric_near_window_edge_keeps_value_and_conditions(gateway, monkeypatch, claim, detail):
    monkeypatch.setattr(semantic, "_MAX_BATCH_UNITS", 1)
    quote = f"空腹时{claim}按原方案检测。"
    doc = build_units([{"text": "甲" * 593 + quote + "乙" * 900}, {"text": detail}])
    gateway.complete.side_effect = [_reply(), _reply(_comparison(("U1", quote), ("U2", detail)))]
    result, meta = semantic.review_semantic(doc, "mock")
    assert meta["status"] == "completed"
    assert result.findings[0]["source"]["excerpt"] == quote
    excerpt, = _bodies(gateway)[1]["context"]
    assert quote in excerpt["text"] and len(excerpt["text"]) <= 600


@pytest.mark.parametrize("padding, expected", [(0, 8), (400, 4)])
def test_both_context_limits_and_anchor_priority(gateway, monkeypatch, padding, expected):
    monkeypatch.setattr(semantic, "_MAX_BATCH_UNITS", 12)
    fillers = [{"text": f"峰浓度指标分组第 {i} 项。"} for i in range(8)]
    previous = [
        *fillers, {"text": "表 1 峰浓度", "kind": "table_caption"},
        {"text": "峰浓度为本次观测的最高值。", "section": "指标定义"},
        {"text": "结论中峰浓度较低。"},
        {"text": "峰浓度偏高。", "section": "摘要"},
    ]
    for spec in previous:
        spec["text"] += "甲" * padding
    doc = build_units([*previous, {"text": "峰浓度指标分组明细。"}])
    semantic.review_semantic(doc, "mock")
    context = _bodies(gateway)[1]["context"]
    assert len(context) == expected
    assert sum(len(c["text"]) for c in context) <= 1800
    assert context[0]["id"] == "U12"
    assert {c["id"] for c in context[:4]} == {"U9", "U10", "U11", "U12"}


def test_full_batches_and_long_unit_keep_every_character(gateway):
    body = "摘要：总体有效率 90%。" + "丙" * 24_001 + "总体有效率 82%。"
    doc = build_units([{"text": body}])
    _, meta = semantic.review_semantic(doc, "mock")
    assert meta == {"status": "completed", "calls": 3, "reason": ""}
    requests = _bodies(gateway)
    assert [r["units"][0]["id"] for r in requests] == ["U1", "U2", "U3"]
    assert "".join(r["units"][0]["text"] for r in requests) == body
    assert [len(r["units"][0]["text"]) for r in requests[:2]] == [12_000, 12_000]
    assert requests[2]["context"][0]["text"].startswith("摘要：总体有效率")


def test_full_unit_capacity_then_explicit_gap(gateway):
    doc = build_units([{"text": f"有效样本第 {i} 条。", "page": i} for i in range(1, 2402)])
    _, meta = semantic.review_semantic(doc, "mock")
    assert meta["status"] == "partial" and meta["calls"] == 24
    assert "上限" in meta["reason"] and "2401" in meta["reason"]
    bodies = _bodies(gateway)
    assert len(bodies) == 24 and all(len(b["units"]) == 100 for b in bodies)
    assert [u["id"] for b in bodies for u in b["units"]] == [f"U{i}" for i in range(1, 2401)]
    assert all(0 < len(b["context"]) <= 8 for b in bodies[1:])


def test_single_pass_unrelated_batches_and_invalid_reply(gateway, monkeypatch):
    monkeypatch.setattr(semantic, "_MAX_BATCH_UNITS", 1)
    doc = build_units([{"text": "摘要称峰浓度较高。"}, {"text": "年龄分组。"}, {"text": "峰浓度低。"}])
    doc.units = iter(doc.units)
    gateway.complete.side_effect = [
        {"content": "无效答复不再传递"},
        _reply(),
        _reply(_comparison(("U3", "峰浓度低"), ("U1", "峰浓度较高"))),
    ]
    result, meta = semantic.review_semantic(doc, "mock")
    assert meta["status"] == "partial" and meta["calls"] == 3 and "第 1 批" in meta["reason"]
    assert len(result.findings) == 1
    bodies = _bodies(gateway)
    assert "context" not in bodies[1]
    assert bodies[2]["context"] == [{"id": "U1", "text": "摘要称峰浓度较高。"}]
    assert "无效答复" not in repr(bodies)


def test_disabled_before_iteration(gateway):
    gateway.describe_capability.return_value = {"configured": False, "note": "已停用"}
    doc = build_units([{"text": "摘要。"}] * 201)
    with patch.object(semantic, "_batches") as batches:
        result, meta = semantic.review_semantic(doc)
        batches.assert_not_called()
    gateway.complete.assert_not_called()
    assert result is None and meta["status"] == "disabled" and meta["calls"] == 0
