"""Catalog and same-API model selection with disposable local services and fake credentials."""
from http.server import BaseHTTPRequestHandler
import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, model_settings
from server.model_settings import SavedModels
from server.models import ApiError
from server.store import Store
from test_http_review_flow import SECRET, listen, request_local
from test_model_settings import credentials, mock_connection, models, permit


@pytest.fixture(autouse=True)
def avoid_host_credentials(monkeypatch):
    monkeypatch.setattr(adapters, "_profiles", {})
    for name in ("PAPERCHECK_BASE_URL", "PAPERCHECK_API_KEY", "PAPERCHECK_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(model_settings.Keychain, "_load", lambda *_: pytest.fail("personal keychain"))


def test_catalog_only_get_with_safe_ids_and_no_activation(models, credentials, mock_connection):
    key = credentials["apiKey"]
    ids = ["vendor/clinical-2:latest", "模型乙", "模型乙", None, 3, [], "", "  ", " fake ", "x"*257,
           "a\nb", "x\u200b", key, "prefix-" + key, key.upper(), "Bearer another-key", "https://host.invalid"]
    conn = mock_connection(200, {"data": [None, 1, {"name": "ignored"},
        *[{"id": i, "private": key} for i in ids]], "secret": key})
    result = models.catalog({"endpoint": credentials["endpoint"] + "/chat/completions", "apiKey": key})
    assert result == {"models": ["vendor/clinical-2:latest", "模型乙"]}
    conn.request.assert_called_once_with("GET", "/private/v1/models",
        headers={"Accept": "application/json", "Authorization": "Bearer " + key})
    conn.getresponse.return_value.read.assert_called_once_with(1024 * 1024 + 1)
    conn.close.assert_called_once()
    assert not models.list() and not models.path.exists() and not adapters._profiles
    assert not models.keychain.reads and not models.keychain.private


@pytest.mark.parametrize("status, expected", [
    (401, "鉴权"), (403, "鉴权"), (404, "模型列表"), (405, "模型列表"), (501, "模型列表"),
    (301, "301"), (307, "307"), (429, "429"), (500, "500"),
])
def test_catalog_does_not_follow_redirects_or_fall_back_to_inference(models, credentials, mock_connection,
                                                                     status, expected):
    conn = mock_connection(status, {"error": credentials["apiKey"]})
    with pytest.raises(ApiError, match=expected) as problem:
        models.catalog({"endpoint": credentials["endpoint"], "apiKey": credentials["apiKey"]})
    assert "手动填写" in str(problem.value) and credentials["apiKey"] not in repr(problem.value)
    conn.getresponse.return_value.read.assert_not_called()
    conn.close.assert_called_once()
    assert conn.request.call_count == 1 and conn.request.call_args.args[0] == "GET"
    assert not models.list() and not adapters._profiles


@pytest.mark.parametrize("body", [
    b"bad json", b"null", b"[]", b"{}", b'{"models":["ignored"]}', b'{"data":{}}',
    b'{"data":[]}', b'{"data":[1, null, {}]}', pytest.param(b"x" * (1024 * 1024 + 1), id="oversize"),
    TimeoutError("private"),
])
def test_catalog_bad_response_can_be_entered_manually(models, mock_connection, body):
    conn = mock_connection()
    reader = conn.getresponse.return_value.read
    if isinstance(body, BaseException):
        reader.side_effect = body
    else:
        reader.return_value = body
    with pytest.raises(ApiError, match="手动填写") as problem:
        models.catalog({"endpoint": "http://localhost:54321"})
    assert "private" not in str(problem.value)
    conn.request.assert_called_once_with("GET", "/v1/models", headers={"Accept": "application/json"})
    conn.close.assert_called_once()
    mock_connection(404)
    probe = mock_connection(200, {"choices": [{"message": {"content": "OK"}}]})
    assert models.configure({"endpoint": "http://localhost:54321", "model": "manual"})["configured"]
    assert probe.request.call_args.args == ("POST", "/v1/chat/completions")


@pytest.mark.parametrize("raw", [b"<!DOCTYPE html><title>Model API</title>", b"not-json", b"{",
                                 b"", b"\xff", b"null", b"[]", b"{}"])
def test_persistently_invalid_catalog_manual_selection_can_probe(models, mock_connection, raw):
    endpoint = "http://localhost:54321/v1"
    for operation in ("catalog", "test", "apply"):
        listing = mock_connection(200)
        listing.getresponse.return_value.read.return_value = raw
        if operation == "catalog":
            with pytest.raises(ApiError, match="手动填写"):
                models.catalog({"endpoint": endpoint})
        else:
            probe = mock_connection(200, {"choices": [{"message": {"content": "OK"}}]})
            result = models.configure({"endpoint": endpoint, "model": "manual"}, activate=operation == "apply")
            assert result["ok" if operation == "test" else "configured"]
            assert probe.request.call_count == 1
            assert probe.request.call_args.args == ("POST", "/v1/chat/completions")
            assert json.loads(probe.request.call_args.kwargs["body"]) == {
                "model": "manual", "messages": [{"role": "user", "content": "Reply OK."}],
                "stream": False, "max_tokens": 8,
            }
        assert listing.request.call_count == 1
        assert listing.request.call_args.args == ("GET", "/v1/models")
        assert len(adapters._profiles) == (1 if operation == "apply" else 0)


@pytest.mark.parametrize("condition", ["oversize", "truncated", "timeout", "disconnect", "redirect", "unauthorized"])
def test_connection_failure_or_unsafe_response_rejects_explicit_probe(models, mock_connection, condition):
    conn = mock_connection({"redirect": 307, "unauthorized": 401}.get(condition, 200))
    response = conn.getresponse.return_value
    if condition == "oversize":
        response.read.return_value = b"!" * (1024 * 1024 + 1)
    elif condition == "truncated":
        response.length = 128
        response.read.return_value = b"short"
    elif condition in ("timeout", "disconnect"):
        response.read.side_effect = TimeoutError() if condition == "timeout" else ConnectionResetError()
    unused = mock_connection(200, {"choices": [{"message": {"content": "OK"}}]})
    with pytest.raises(ApiError):
        models.configure({"endpoint": "http://localhost:54321", "model": "manual"})
    unused.request.assert_not_called()
    assert not adapters._profiles and not models.list()


def test_http_continuous_html_catalog_and_incomplete_transfer(request_local, capsys):
    calls = []

    class Provider(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.command, self.path))
            assert self.headers.get("Authorization") == "Bearer " + SECRET
            data = f"<html>Directory unavailable {SECRET}</html>".encode()
            incomplete = self.path.startswith("/cut/")
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(data) + (100 if incomplete else 0)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            calls.append((self.command, self.path))
            assert self.headers.get("Authorization") == "Bearer " + SECRET
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert request == {"model": "manual", "messages": [{"role": "user", "content": "Reply OK."}],
                               "stream": False, "max_tokens": 8}
            data = b'{"choices":[{"message":{"content":"OK"}}]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    send = request_local
    with listen(Provider) as port:
        api = {"endpoint": f"http://127.0.0.1:{port}/html/v1", "apiKey": SECRET}
        for _ in range(2):
            assert "手动填写" in send("/api/model/catalog", api, expect=400)["error"]["message"]
        assert not adapters._profiles
        choice = {**api, "model": "manual"}
        assert send("/api/model/test", choice)["ok"] and not adapters._profiles
        assert send("/api/model/session", choice, expect=201)["configured"]
        send("/api/model/session", {**choice, "endpoint": f"http://127.0.0.1:{port}/cut/v1"}, expect=400)
        assert len(adapters._profiles) == 1
    lookup = ("GET", "/html/v1/models")
    probe = ("POST", "/html/v1/chat/completions")
    assert calls == [lookup, lookup, lookup, probe, lookup, probe, ("GET", "/cut/v1/models")]
    assert SECRET not in str(capsys.readouterr())


def test_catalog_and_new_model_on_saved_api_after_restart(models, credentials, mock_connection):
    permit(mock_connection)
    original = models.configure(credentials)["modelConfigId"]
    original_entry = models.keychain.private[original]
    adapters._profiles.clear()
    reopened = SavedModels(Store(models.path.parent), models.keychain)
    listing = mock_connection(200, {"data": [{"id": "second"}]})
    assert reopened.catalog({"modelConfigId": original}) == {"models": ["second"]}
    assert listing.request.call_args.args == ("GET", "/private/v1/models")
    assert models.keychain.reads == [original] and not adapters._profiles
    payload = {"sourceModelConfigId": original, "model": "second", "remember": True, "verify": True}
    permit(mock_connection)
    assert reopened.configure(payload, activate=False)["ok"]
    assert not adapters._profiles and len(reopened.list()) == 1 and len(models.keychain.private) == 1
    _, probe = permit(mock_connection)
    new = reopened.configure(payload)
    assert probe.request.call_args.args == ("POST", "/private/v1/chat/completions")
    assert probe.request.call_args.kwargs["headers"]["Authorization"] == "Bearer " + credentials["apiKey"]
    assert json.loads(probe.request.call_args.kwargs["body"])["model"] == "second"
    new_id = new["modelConfigId"]
    assert original != new_id and new["host"] == "service.invalid" and new["model"] == "second"
    assert len(reopened.list()) == len(models.keychain.private) == 2
    assert models.keychain.private[original] == original_entry
    assert adapters._resolve(original) is None
    assert credentials["apiKey"] not in repr(new) + models.path.read_text()
    assert "/private/" not in repr(new) + models.path.read_text()
    reopened.forget(original)
    assert original not in models.keychain.private and new_id in models.keychain.private
    adapters._profiles.clear()
    permit(mock_connection)
    assert reopened.configure({"modelConfigId": new_id}) == new
    reopened.forget(new_id)
    assert not models.keychain.private and not adapters._profiles


@pytest.mark.parametrize("remember", [None, False, True])
def test_temporary_source_requires_explicit_save(models, credentials, mock_connection, remember):
    permit(mock_connection)
    old = models.configure({**credentials, "remember": False})["modelConfigId"]
    previous = adapters._resolve(old)
    listing = mock_connection(200, {"data": [{"id": "other"}]})
    assert models.catalog({"modelConfigId": old}) == {"models": ["other"]}
    assert listing.request.call_args.kwargs["headers"]["Authorization"] == "Bearer " + credentials["apiKey"]
    permit(mock_connection)
    body = {"sourceModelConfigId": old, "model": "other"}
    if remember is not None:
        body["remember"] = remember
    new = models.configure(body)["modelConfigId"]
    assert new != old and adapters._resolve(old) is previous
    assert adapters._resolve(new).endpoint == previous.endpoint and adapters._resolve(new).model == "other"
    assert not models.keychain.reads
    if remember:
        assert [p["modelConfigId"] for p in models.list()] == [new] and list(models.keychain.private) == [new]
        models.forget(new)
    else:
        assert not models.list() and not models.keychain.private and not models.path.exists()
        models.release(new)
    assert adapters._resolve(old) is previous and not adapters._resolve(new)


def test_invalid_or_mixed_source_rejected_before_private_read(models, credentials, mock_connection):
    permit(mock_connection)
    source = models.configure(credentials)["modelConfigId"]
    for bad in ("server-env", "rules-only", "session-bad", "session-" + "0"*32, None, [], {}):
        with pytest.raises(ApiError):
            models.catalog({"modelConfigId": bad})
        with pytest.raises(ApiError):
            models.configure({"sourceModelConfigId": bad, "model": "other"})
    for extra in ({"endpoint": "https://external.invalid"}, {"apiKey": SECRET}, {"model": "foo"},
                  {"sourceModelConfigId": source}, {"remember": True}):
        with pytest.raises(ApiError):
            models.catalog({"modelConfigId": source, **extra})
    for extra in ({"endpoint": "https://external.invalid"}, {"apiKey": ""}, {"modelConfigId": None},
                  {"modelConfigId": source}, {"model": ""}, {"model": []}, {"model": "x"*257},
                  {"model": "a\nb"}, {"remember": 1}, {"verify": False}):
        with pytest.raises(ApiError):
            models.configure({"sourceModelConfigId": source, "model": "other", **extra})
    for endpoint in ("http://external.invalid", "file:///secret", "https://user:pw@external.invalid",
                     "https://external.invalid?apiKey=example", "https://external.invalid"):
        with pytest.raises(ApiError):
            models.catalog({"endpoint": endpoint})
    assert not models.keychain.reads and len(models.list()) == 1


def test_failed_same_api_probe_preserves_original_and_creates_nothing(models, credentials, mock_connection):
    permit(mock_connection)
    original = models.configure(credentials)["modelConfigId"]
    before = models.path.read_bytes()
    active = adapters._resolve(original)
    mock_connection(200, {"data": [{"id": "unavailable"}]})
    mock_connection(401, {"error": credentials["apiKey"]})
    with pytest.raises(ApiError, match="鉴权") as problem:
        models.configure({"sourceModelConfigId": original, "model": "unavailable", "remember": True})
    assert credentials["apiKey"] not in str(problem.value)
    assert models.path.read_bytes() == before and list(models.keychain.private) == [original]
    assert adapters._profiles == {original: active}


def test_catalog_isolates_temporary_profile_and_sanitizes_connection_errors(models, credentials,
                                                                           mock_connection, monkeypatch):
    permit(mock_connection)
    original = models.configure({**credentials, "remember": False})["modelConfigId"]
    other = SavedModels(Store(models.path.parent), models.keychain)
    with pytest.raises(ApiError):
        other.catalog({"modelConfigId": original})
    with pytest.raises(ApiError):
        other.configure({"sourceModelConfigId": original, "model": "other"})

    def timeout(host, port, *, timeout):
        assert 0 < timeout <= 12
        raise TimeoutError(credentials["apiKey"])

    monkeypatch.setattr(model_settings.http.client, "HTTPSConnection", timeout)
    with pytest.raises(ApiError, match="超时") as error:
        models.catalog({"modelConfigId": original})
    assert credentials["apiKey"] not in str(error.value)


@pytest.mark.parametrize("temporary", [True, False])
@pytest.mark.parametrize("operation", ["catalog", "test", "create"])
def test_deletion_during_probe_never_restores_or_clones_source(models, credentials, mock_connection,
                                                               monkeypatch, temporary, operation):
    permit(mock_connection)
    old = models.configure({**credentials, "remember": not temporary})["modelConfigId"]
    def removed(profile, verb):
        (models.release if temporary else models.forget)(old)
        return {"data": [{"id": "second"}]}
    monkeypatch.setattr(model_settings, "_model_request", removed)
    monkeypatch.setattr(model_settings, "check_profile", lambda p: removed(p, "GET"))
    with pytest.raises(ApiError, match="已移除"):
        if operation == "catalog":
            models.catalog({"modelConfigId": old})
        else:
            models.configure({"sourceModelConfigId": old, "model": "second", "remember": True},
                             activate=operation == "create")
    assert not models.list() and not adapters._profiles and not models.keychain.private


def test_http_keyless_loopback_model_list_and_reuse(request_local):
    calls = []
    class Provider(BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append((self.command, self.path, self.headers.get("Authorization")))
            raw = b'{"data":[{"id":"first"},{"id":"second"}]}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        def do_POST(self):
            calls.append((self.command, self.path, self.headers.get("Authorization")))
            self.send_error(400)
    send = request_local
    with listen(Provider) as port:
        endpoint = f"http://127.0.0.1:{port}/tenant/v1"
        expected = {"models": ["first", "second"]}
        assert send("/api/model/catalog", {"endpoint": endpoint}) == expected
        assert not adapters._profiles
        first = send("/api/model/session", {"endpoint": endpoint, "model": "first"}, expect=201)
        source = first["modelConfigId"]
        assert send("/api/model/catalog", {"modelConfigId": source}) == expected
        other = {"sourceModelConfigId": source, "model": "second", "remember": False}
        assert send("/api/model/test", other)["ok"]
        second = send("/api/model/session", other, expect=201)
        assert second["modelConfigId"] != source and second["host"] == first["host"]
        send("/api/model/catalog", {"modelConfigId": "server-env"}, expect=400)
        send("/api/model/catalog", {"modelConfigId": source, "endpoint": endpoint}, expect=400)
        send("/api/model/session", {**other, "apiKey": SECRET}, expect=400)
        assert calls == [("GET", "/tenant/v1/models", None)] * 5
