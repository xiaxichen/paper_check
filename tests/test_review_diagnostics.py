"""OPT-01. Synthetic content, isolated settings and in-memory HTTP responses."""
import http.client
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters
from server.ai import build_units, semantic
from server.ai.chapters import Assignment
from server.models import ApiError
from server.review_diagnostics import ReviewFormatError, diagnostic, parse_findings
from test_model_settings import credentials, mock_connection, models


PRIVATE = "private-draft-and-provider-detail"
KEY = "sk-synthetic-secret-1026"
EMPTY = '{"findings":[]}'
FENCE = "```"


@pytest.mark.parametrize("text", [
    EMPTY,
    " \ufeff\n" + EMPTY + "  ",
    FENCE + "json" + EMPTY + FENCE,
    FENCE + "\n" + EMPTY + "\n" + FENCE,
    "\ufeff" + FENCE + " JSON\r\n\ufeff" + EMPTY + "\r\n" + FENCE + " ",
    "~~~Json\n" + EMPTY + "\n~~~",
])
def test_valid_empty_result_and_exact_wrappers(text):
    assert parse_findings(text) == []


def test_maximum_array_is_valid_and_candidates_retain_order_and_quotes():
    rows = [{"reason": str(i), "source": {"quote": " JSON " + FENCE}} for i in range(30)]
    assert parse_findings(json.dumps({"findings": rows})) == rows


@pytest.mark.parametrize("text, code", [
    (None, "missing_content"),
    ([], "content_type"),
    (" \t\n", "empty_text"),
    ("\ufeff  ", "empty_text"),
    (PRIVATE, "invalid_json"),
    (PRIVATE + " " + EMPTY, "invalid_json"),
    (EMPTY + "\n" + PRIVATE, "invalid_json"),
    (FENCE + "html\n" + EMPTY + "\n" + FENCE, "invalid_json"),
    (FENCE + "json\n" + EMPTY, "invalid_json"),
    (EMPTY + "\n" + EMPTY, "invalid_json"),
    ('{"findings":[{}],"findings":[]}', "invalid_json"),
    ('{"findings":[{"reason":1,"reason":2}]}', "invalid_json"),
    ('{"findings":[],"value":NaN}', "invalid_json"),
    pytest.param("[" * 3000 + "?" + "]" * 3000, "invalid_json", id="deeply-nested"),
    ("[]", "root_type"),
    ("null", "root_type"),
    ('{"items":[]}', "missing_findings"),
    ('{"findings":{}}', "findings_type"),
    ('{"findings":null}', "findings_type"),
    ('{"findings":"[]"}', "findings_type"),
    (json.dumps({"findings": [PRIVATE] * 31}), "too_many_findings"),
])
def test_bad_review_envelopes_never_recover_prose_or_expose_response(text, code):
    with pytest.raises(ReviewFormatError) as error:
        parse_findings(text)
    assert error.value.code == code
    details = diagnostic(code)
    assert details["code"] == code and details["title"] == str(error.value)
    assert details == diagnostic(str(error.value))
    assert PRIVATE not in repr(error.value) + repr(details)
    assert "密钥" not in details["advice"]


@pytest.mark.parametrize("reason, code", [
    ("本轮 AI 审查请求全部失败。第 1 批的模型输出格式无效。", "invalid_format"),
    ("第 2 批模型访问超时。后续批次暂停。", "timeout"),
    ("第 1 批模型服务返回 HTTP 503。", "http_503"),
    ("模型服务连接失败。", "connection"),
    ("模型服务返回格式异常。", "response_invalid"),
    ("模型未完整返回文本结果。", "incomplete"),
    ("模型响应过长。", "response_too_large"),
    ("模型鉴权失败，请核对 API 密钥及权限。稿件尚未发送。", "access"),
    ("图文复核回复达到长度上限。", "truncated"),
    ("部分页图未取得有效的结构化回执。", "image"),
    ("模型响应含敏感信息，已丢弃。", "sensitive"),
    ("本轮 AI 审查请求全部失败。未收到有效的模型回执。", "unknown"),
    ("第 1 批达到意见数上限。", "findings_limit"),
    ("已达到语义审查批次上限。后续原文未送审，从第 24 个页面或章节起。", "limit"),
    ("HTTP 401123", "unknown"),
    ("", "unknown"),
])
def test_legacy_task_reasons_are_mapped_to_local_messages_only(reason, code):
    details = diagnostic(reason + PRIVATE + KEY)
    assert set(details) == {"code", "title", "advice"}
    assert details["code"] == code and details == diagnostic(code)
    assert PRIVATE not in repr(details) and KEY not in repr(details)
    if code in {"findings_limit", "limit", "image"}:
        assert "本批未取得" not in details["advice"]
    else:
        assert "本批未取得" in details["advice"]
    details["title"] = PRIVATE
    assert PRIVATE not in repr(diagnostic(code))


def _post():
    profile = adapters._profile("https://fake.invalid", "test-model", KEY)
    return adapters.LocalModelGateway._post(profile, {"messages": [PRIVATE]}, 5)


def _gateway_error(connection, code):
    with pytest.raises(adapters.ModelRequestError) as exc:
        _post()
    assert exc.value.code == code
    details = diagnostic(str(exc.value))
    assert details == diagnostic(code)
    for secret in (PRIVATE, KEY):
        assert secret not in repr(exc.value) + repr(details)
    connection.request.assert_called_once()
    connection.close.assert_called_once()
    return str(exc.value)


@pytest.mark.parametrize("status, hint", [
    (301, "最终服务地址"), (400, "Chat Completions"), (401, "API 密钥"),
    (402, "余额"), (403, "访问权限"), (408, "网络"), (413, "输入长度"),
    (429, "请求频率"), (500, "稍后重试"), (503, "稍后重试"), (599, "稍后重试"),
])
def test_http_review_and_settings_preserve_status_and_never_read_error_body(
        status, hint, models, credentials, mock_connection):
    code = f"http_{status}"
    connection = mock_connection(status, {"error": PRIVATE + KEY})
    assert _gateway_error(connection, code) == f"模型服务返回 HTTP {status}。"
    connection.getresponse.return_value.read.assert_not_called()
    details = diagnostic(code)
    assert f"HTTP {status}" in details["title"]
    assert diagnostic(str(status)) == details
    assert hint in details["advice"]
    if status != 401:
        assert "密钥" not in repr(details)

    denied = mock_connection(status, {"error": PRIVATE + credentials["apiKey"]})
    with pytest.raises(ApiError) as exc:
        models.configure(credentials, activate=False)
    message = str(exc.value)
    assert hint in message and f"HTTP {status}" in message
    assert "稿件尚未发送" in message and "本批" not in message
    assert credentials["apiKey"] not in message and PRIVATE not in message
    denied.request.assert_called_once()
    denied.getresponse.return_value.read.assert_not_called()
    denied.close.assert_called_once()


def _reply(content, finish="stop"):
    return {"choices": [{"finish_reason": finish, "message": {"content": content}}]}


@pytest.mark.parametrize("reply, code", [
    (b"", "empty_response"),
    (b" \r\n", "empty_response"),
    (PRIVATE.encode(), "response_json"),
    (b'{"choices":[],"choices":[]}', "response_json"),
    ([], "response_invalid"),
    ({"error": PRIVATE}, "missing_choices"),
    ({"choices": []}, "missing_choices"),
    ({"choices": {}}, "response_invalid"),
    ({"choices": [None]}, "response_invalid"),
    ({"choices": [{}]}, "missing_message"),
    ({"choices": [{"message": {}}]}, "missing_content"),
    (_reply(None), "missing_content"),
    (_reply(["text"]), "content_type"),
    (_reply(" \ufeff\t "), "empty_text"),
    (_reply(EMPTY, "length"), "truncated"),
    ({"choices": [{"finish_reason": "max_tokens"}]}, "truncated"),
    (_reply(None, "content_filter"), "filtered"),
    ({"choices": [{"message": {"refusal": PRIVATE}}]}, "filtered"),
    (_reply(EMPTY, PRIVATE), "incomplete"),
    (_reply(KEY), "sensitive"),
    (_reply('{"findings":[{"reason":"' + KEY.replace("s", r"\u0073") + '"}]}'), "sensitive"),
])
def test_gateway_envelope_errors_are_distinct_and_sanitized(mock_connection, reply, code):
    if isinstance(reply, bytes):
        connection = mock_connection()
        connection.getresponse.return_value.read.return_value = reply
    else:
        connection = mock_connection(200, reply)
    _gateway_error(connection, code)
    connection.getresponse.return_value.read.assert_called_once_with(adapters._RESPONSE_LIMIT + 1)


@pytest.mark.parametrize("problem, code", [
    (TimeoutError(PRIVATE), "timeout"),
    (ConnectionRefusedError(PRIVATE), "connection"),
    (ConnectionResetError(PRIVATE), "disconnected"),
    (http.client.RemoteDisconnected(PRIVATE), "disconnected"),
    (http.client.IncompleteRead(PRIVATE.encode()), "disconnected"),
    ("too_large", "response_too_large"),
    ("short", "incomplete_response"),
])
def test_broken_transfer_exposes_no_payload_and_never_triggers_a_probe(
        mock_connection, models, credentials, problem, code):
    def broken():
        connection = mock_connection(200, _reply(EMPTY))
        response = connection.getresponse.return_value
        if problem == "short":
            response.length = 4096
        elif problem == "too_large":
            response.length = adapters._RESPONSE_LIMIT + 1
        else:
            response.read.side_effect = problem
        return connection

    model = broken()
    reason = _gateway_error(model, code)
    if code in {"connection", "disconnected"}:
        assert "连接失败" in reason
    catalog = broken()
    unused = mock_connection(200, _reply("ok"))
    with pytest.raises(ApiError) as exc:
        models.configure(credentials)
    assert diagnostic(code)["title"] in str(exc.value)
    assert PRIVATE not in repr(exc.value) and "稿件尚未发送" in str(exc.value)
    catalog.request.assert_called_once()
    unused.request.assert_not_called()
    if problem == "too_large":
        model.getresponse.return_value.read.assert_not_called()
        catalog.getresponse.return_value.read.assert_not_called()


@pytest.mark.parametrize("message", [{}, {"content": None}, {"content": " "}, {"reasoning_content": PRIVATE}])
def test_short_connectivity_probe_does_not_claim_structured_output(
        mock_connection, models, credentials, message):
    catalog = mock_connection(200, {"data": [{"id": credentials["model"]}]})
    probe = mock_connection(200, {"choices": [{"finish_reason": "length", "message": message}]})
    result = models.configure(credentials, activate=False)
    assert result["ok"] and "仅检查接口连通性" in result["note"]
    assert "审查格式" in result["note"] and PRIVATE not in repr(result)
    assert not models.list() and not adapters._profiles
    catalog.request.assert_called_once()
    probe.request.assert_called_once()
    assert json.loads(probe.request.call_args.kwargs["body"]) == {
        "model": credentials["model"], "messages": [{"role": "user", "content": "Reply OK."}],
        "max_tokens": 8, "stream": False,
    }


def test_valid_nested_bom_and_empty_array_need_no_second_request(mock_connection):
    connection = mock_connection()
    text = "\ufeff" + FENCE + "JSON\n" + EMPTY + "\n" + FENCE
    connection.getresponse.return_value.read.return_value = json.dumps(_reply(text)).encode("utf-8-sig")
    assert parse_findings(_post()["content"]) == []
    connection.request.assert_called_once()
    connection.close.assert_called_once()


@pytest.mark.parametrize("status, reply, code, retryable, stop", [
    (401, {"error": PRIVATE}, "http_401", False, True),
    (402, {"error": PRIVATE}, "http_402", False, True),
    (403, {"error": PRIVATE}, "http_403", False, True),
    (429, {"error": PRIVATE}, "http_429", True, False),
    (503, {"error": PRIVATE}, "http_503", True, False),
    (200, _reply(PRIVATE, "length"), "truncated", False, True),
    (200, _reply(KEY), "sensitive", False, True),
    (200, _reply(" \t"), "empty_text", False, False),
    (200, _reply(PRIVATE + EMPTY), "invalid_json", False, False),
    (200, _reply("{}"), "missing_findings", False, False),
    (200, _reply('{"findings":1}'), "findings_type", False, False),
    (200, _reply(json.dumps({"findings": [PRIVATE] * 31})), "too_many_findings", False, False),
    (200, _reply("\ufeff" + FENCE + "JSON\n" + EMPTY + "\n" + FENCE), None, False, False),
])
def test_review_receipt_carries_safe_diagnostic_without_an_extra_request(
        mock_connection, monkeypatch, status, reply, code, retryable, stop):
    monkeypatch.setattr(adapters, "_profiles", {})
    model = adapters.register_session_model("https://fake.invalid", "test-model", KEY)
    connection = mock_connection(status, reply)
    doc = build_units([{"text": PRIVATE, "page": 2}])
    job = Assignment(2, 2, 2, (next(semantic._batches(doc)), {}), "synthetic")
    result = semantic._check_batch(job, adapters.LocalModelGateway(), model)
    assert PRIVATE not in repr(result) and KEY not in repr(result)
    assert result["calls"] == 1
    connection.request.assert_called_once()
    connection.close.assert_called_once()
    assert bool(result.get("retryable")) is retryable and bool(result.get("stop")) is stop
    if code:
        assert result["status"] == "failed"
        assert result["diagnostic"] == diagnostic(code) == diagnostic(result["reason"])
        assert "第 2 批" in result["reason"]
    else:
        assert result["status"] == "completed" and not result["findings"]
        assert "diagnostic" not in result
