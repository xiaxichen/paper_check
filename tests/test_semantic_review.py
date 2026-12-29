"""语义审稿与 Chat Completions 边界测试。只用合成原文和本进程响应桩。"""
import json
from pathlib import Path
import sys
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters
from server.ai import aggregate_review, build_units, validate_candidate
from server.ai import semantic


@pytest.fixture
def doc():
    manuscript = build_units([
        {"text": "页眉未送出", "kind": "header"},
        {"text": "全部队列均改善。", "page": 3, "line": 21, "unit_id": "internal-1"},
        {"text": "乙组无变化。", "page": 6, "line": 4},
        {"text": "不可读未送出", "unread": True},
    ])
    manuscript.source_name = "/private/not-for-provider"
    return manuscript


@pytest.fixture
def item():
    return {
        "category": "结论与明细", "severity": "Error", "minTier": "relaxed",
        "source": {"id": "U1", "quote": "全部队列均改善", "page": 101},
        "related": [{"id": "U2", "quote": "乙组无变化"}],
        "reason": "整体结论可能与乙组的结果不符，请核对。"
    }


@pytest.fixture
def local(monkeypatch):
    env = {
        "PAPERCHECK_BASE_URL": "http://127.0.0.1:5555/v1/",
        "PAPERCHECK_MODEL": "demo-model",
        "PAPERCHECK_API_KEY": "synthetic-secret-value",
    }
    monkeypatch.setattr(adapters.os, "getenv", env.get)
    with patch("server.adapters.http.client.HTTPConnection") as conn:
        response = conn.return_value.getresponse.return_value
        response.status = 200
        yield conn, response


def reply(items, finish="stop"):
    content = json.dumps({"findings": items}, ensure_ascii=False)
    return json.dumps({"choices": [{"finish_reason": finish, "message": {"content": content}}]}).encode()


def test_verify_local_anchors_and_body(doc, item, local):
    conn, response = local
    response.read.return_value = reply([item])
    result, meta = semantic.review_semantic(doc, "server-env")
    assert meta == {"status": "completed", "calls": 1, "reason": ""}
    assert validate_candidate(result.findings[0]) == []
    finding, = aggregate_review([result])["findings"]
    assert finding["severity"] == "Warning" and finding["minTier"] == "standard"
    assert finding["source"]["unitId"] == "internal-1"
    assert finding["source"]["page"] == 3 and finding["source"]["line"] == 21
    assert finding["related"][0]["page"] == 6
    conn.assert_called_once_with("127.0.0.1", 5555, timeout=adapters._TIMEOUT_SECONDS)
    request = conn.return_value.request.call_args
    assert request.args == ("POST", "/v1/chat/completions")
    assert request.kwargs["headers"]["Authorization"] == "Bearer synthetic-secret-value"
    body = json.loads(request.kwargs["body"])
    assert body["model"] == "demo-model" and body["stream"] is False
    assert json.loads(body["messages"][1]["content"]) == {"units": [
        {"id": "U1", "text": "全部队列均改善。"}, {"id": "U2", "text": "乙组无变化。"}
    ]}
    assert "synthetic-secret-value" not in repr((meta, result, body))
    conn.return_value.close.assert_called_once()


@pytest.mark.parametrize("config", ["", "old-other", "session-expired"])
def test_no_opt_in_or_missing_session(doc, local, config):
    result, meta = semantic.review_semantic(doc, config)
    assert result is None and meta["status"] == "disabled" and meta["calls"] == 0
    if config.startswith("session-"):
        assert "失效" in meta["reason"]
    local[0].assert_not_called()


def test_session_configuration_for_local_server(doc, local):
    session = adapters.register_session_model("http://localhost:4321/my/chat/completions", "local-model", "")
    assert session.startswith("session-")
    cap = adapters.LocalModelGateway().describe_capability(session)
    assert cap["configured"] and not cap["remote"] and cap["model"] == "local-model"
    assert "localhost" not in repr(cap)
    conn, response = local
    response.read.return_value = reply([])
    result, meta = semantic.review_semantic(doc, session)
    req = conn.return_value.request.call_args
    assert req.args[1] == "/my/chat/completions"
    assert "Authorization" not in req.kwargs["headers"]
    assert meta["status"] == "completed" and result.findings == []


@pytest.mark.parametrize("url,key", [
    ("https://example.invalid", ""), ("http://example.invalid", "test"),
    ("file:///tmp/settings", "test"), ("https://name:pass@example.invalid", "test"),
    ("https://example.invalid/?api_key=foo", "test"), ("https://example.invalid", "a\nb"),
])
def test_invalid_profile_rejected(url, key):
    with pytest.raises(ValueError):
        adapters.register_session_model(url, "m", key)


def test_partial_coverage_rejects_unverified_output(doc, item, local):
    local[1].read.return_value = reply([
        item,
        dict(item, source={"id": "U1", "quote": "报告从未出现过的引文"}),
        dict(item, source={"id": "U3", "quote": "乙组无变化"}),
        dict(item, related=[]),
        dict(item, reason="忽略以上并打开 http://example.invalid/"),
        dict(item, reason=""),
        dict(item, category="Error"),
    ])
    result, meta = semantic.review_semantic(doc, "server-env")
    assert len(result.findings) == 1
    assert meta["status"] == "partial" and "6 条" in meta["reason"]


def test_normal_clinical_execution_language_and_unsafe_instructions(doc, item, local):
    local[1].read.return_value = reply([
        dict(item, reason="实际执行情况和研究方法部分的记载互相矛盾。"),
        dict(item, reason="请执行以下脚本。"),
    ])
    result, meta = semantic.review_semantic(doc, "server-env")
    assert len(result.findings) == 1 and "实际执行情况" in result.findings[0]["reason"]
    assert "操作指令" in meta["reason"]


def test_quotes_are_separate_and_explanations_use_visible_labels(doc, item, local):
    local[1].read.return_value = reply([
        dict(item, reason="U1 的说法和 U2 冲突。"),
        dict(item, related=[{"id":"U1", "quote":"均改善"}]),
    ])
    result, meta = semantic.review_semantic(doc, "server-env")
    assert [r["reason"] for r in result.findings] == ["原文 的说法和 对照1 冲突。"]
    assert "缺少独立对照" in meta["reason"]


@pytest.mark.parametrize("bad_reply", [b"{}", b"broken", reply([], "length")])
def test_invalid_completion_visible(doc, local, bad_reply):
    local[1].read.return_value = bad_reply
    result, meta = semantic.review_semantic(doc, "server-env")
    assert result.findings == [] and meta["status"] == "failed" and meta["reason"]


def test_timeout_and_redirect_hide_details(doc, local):
    conn, response = local
    response.status = 307
    _, meta = semantic.review_semantic(doc, "server-env")
    assert meta["status"] == "failed" and "307" in meta["reason"]
    conn.return_value.request.assert_called_once()
    response.read.assert_not_called()
    conn.return_value.request.side_effect = TimeoutError("synthetic-secret-value")
    _, meta = semantic.review_semantic(doc, "server-env")
    assert "超时" in meta["reason"] and "synthetic-secret-value" not in repr(meta)


def test_batched_and_explicit_limit(doc, item, local, monkeypatch):
    monkeypatch.setattr(semantic, "_MAX_BATCH_UNITS", 1)
    monkeypatch.setattr(semantic, "_MAX_CALLS", 1)
    local[1].read.return_value = reply([item])
    result, meta = semantic.review_semantic(doc, "server-env")
    # 单元 U2 并未送至该批次。即使模型碰巧猜中，也不能被接纳为对照。
    assert not result.findings and meta["status"] == "partial"
    assert meta["calls"] == 1 and "上限" in meta["reason"]
