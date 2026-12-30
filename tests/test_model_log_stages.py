"""Settings diagnostics with only disposable profile metadata and synthetic transports."""
import json
from pathlib import Path
import socket
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, diagnostic_log as diag, model_settings as settings
from server.models import ApiError
from server.store import Store, atomic_write_json


ID = "session-" + "1" * 32
HOST, NAME = "api.deepseek.com", "deepseek-flash"
PRIVATE = "case-private-token-123"
PROFILE = {"model": NAME, "host": HOST, "hasKey": True, "remote": True}
SECRET = {"endpoint": "https://api.deepseek.com/v1", "key": PRIVATE, "model": NAME}
CATALOG = {"data": [{"id": NAME}, {"id": PRIVATE}]}
REPLY = {"choices": [{"message": {"content": PRIVATE}}]}


@pytest.fixture
def journal(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "WINDOWS", False)
    monkeypatch.setattr(adapters, "_profiles", {})
    keychain = MagicMock()
    keychain.read.return_value = json.dumps(SECRET).encode()
    models = settings.SavedModels(Store(tmp_path), keychain)
    atomic_write_json(models.path, {ID: PROFILE})
    queued = []
    factory = MagicMock(side_effect=lambda *args, **kwargs: queued.pop(0))
    monkeypatch.setattr(settings.http.client, "HTTPSConnection", factory)
    monkeypatch.setattr(settings.http.client, "HTTPConnection", factory)

    def response(status=200, body=None):
        conn = MagicMock()
        reply = conn.getresponse.return_value
        reply.status = status
        reply.read.return_value = body if isinstance(body, bytes) else json.dumps(body).encode()
        queued.append(conn)
        return conn

    log = diag.DiagnosticLog(tmp_path)
    yield log, models, response, factory
    # Inspect both on-disk bytes and the reader after a restart.
    records = diag.DiagnosticLog(tmp_path).recent()
    assert records["events"] and not records["unavailable"] and not log.recent()["writeFailures"]
    serialized = json.dumps(records, ensure_ascii=False)
    raw = "".join(p.read_text() for p in log.folder.glob("*.jsonl"))
    for value in (PRIVATE, ID, "Bearer ", "Reply OK.", "secret-route", "private.invalid", str(tmp_path)):
        assert value not in raw + serialized


def finished(log, stage, outcome="ok"):
    events = [row for row in log.recent()["events"] if row["stage"] == stage]
    final = next(row for row in events if row["outcome"] == outcome)
    assert final["durationMs"] >= 0
    assert any(row["traceId"] == final["traceId"] and row["outcome"] == "started"
               and row["seq"] < final["seq"] for row in events)
    return final


@pytest.mark.parametrize("stage,label,requests", [
    ("model.catalog", "读取模型列表", 1), ("model.probe", "测试模型回复", 2),
])
@pytest.mark.parametrize("activate", [False, True])
def test_500_identifies_exact_stage_and_preserves_saved_entry(journal, stage, label, requests, activate):
    log, models, response, factory = journal
    original = models.path.read_bytes()
    if requests == 2:
        response(body=CATALOG)
    failed = response(500, {"error": PRIVATE})
    action = "model.session" if activate else "model.test"
    with pytest.raises(ApiError) as error, log.operation(action, method="POST"):
        models.configure({"modelConfigId": ID}, activate=activate)
    message = str(error.value)
    assert error.value.http_status == 400 and label in message and "HTTP 500" in message
    assert "稿件尚未发送" in message and PRIVATE not in message
    assert factory.call_count == requests and models.path.read_bytes() == original
    assert not adapters._profiles
    failed.getresponse.return_value.read.assert_not_called()
    entry = finished(log, stage, "failed")
    assert entry["code"] == "http_500" and entry["upstreamStatus"] == 500
    assert entry["phase"] == "headers" and entry["timeoutMs"] == 12000
    assert entry["provider"] == "deepseek" and entry["route"] == "v1" and entry["model"] == NAME
    assert entry["source"] == "saved" and entry["profileRef"] == diag.ref(ID)
    assert entry["traceId"] == finished(log, "credential.read")["traceId"]
    if requests == 2:
        assert finished(log, "model.catalog")["modelListed"]
        assert json.loads(failed.request.call_args.kwargs["body"]) == {
            "model": NAME, "messages": [{"role": "user", "content": "Reply OK."}],
            "max_tokens": 256, "stream": False, "thinking": {"type": "enabled"},
        }
    else:
        assert all(r["stage"] != "model.probe" for r in log.recent()["events"])


@pytest.mark.parametrize("failure,code,phase", [
    ("dns", "connection", "connect"), ("timeout", "timeout", "headers"),
    ("bad_json", "response_json", "decode"), ("no_choices", "missing_choices", "validate"),
    ("no_message", "missing_message", "validate"),
])
def test_private_transport_errors(journal, failure, code, phase):
    log, models, response, _ = journal
    response(body=CATALOG)
    reply = {"bad_json": PRIVATE.encode(), "no_choices": {}, "no_message": {"choices": [{}]}}
    probe = response(body=reply.get(failure, REPLY))
    if failure == "dns":
        probe.request.side_effect = socket.gaierror(PRIVATE)
    if failure == "timeout":
        probe.getresponse.side_effect = TimeoutError(PRIVATE)
    with pytest.raises(ApiError, match="测试模型回复") as error, log.operation("model.test", method="POST"):
        models.configure({"modelConfigId": ID}, activate=False)
    assert PRIVATE not in str(error.value)
    event = finished(log, "model.probe", "failed")
    assert event["code"] == code and event["phase"] == phase
    if failure in {"dns", "timeout"}:
        assert event["errorType"] == ("gaierror" if failure == "dns" else "TimeoutError")


@pytest.mark.parametrize("kind,code", [
    ("missing", "credential_missing"), ("locked", "credential_unavailable"),
    ("bad_json", "credential_invalid"), ("missing_key", "credential_invalid"),
])
def test_unreadable_keychain_never_contacts_provider(journal, kind, code):
    log, models, _, factory = journal
    if kind == "missing":
        models.keychain.read.side_effect = KeyError(PRIVATE)
    elif kind == "locked":
        models.keychain.read.side_effect = PermissionError(PRIVATE)
    else:
        models.keychain.read.return_value = PRIVATE.encode() if kind == "bad_json" else b"{}"
    with pytest.raises(ApiError) as error, log.operation("model.session", method="POST"):
        models.configure({"modelConfigId": ID})
    assert error.value.http_status == 409 and PRIVATE not in str(error.value)
    factory.assert_not_called()
    event = finished(log, "credential.read", "failed")
    assert event["code"] == code and event["storage"] == "keychain"


@pytest.mark.parametrize("host", ["private.invalid", HOST + ":80", HOST + ":444", HOST + "/secret-route"])
def test_saved_host_mismatch_blocks_before_network(journal, host):
    log, models, _, factory = journal
    atomic_write_json(models.path, {ID: dict(PROFILE, host=host)})
    with pytest.raises(ApiError, match="不一致") as error, log.operation("model.test", method="POST"):
        models.configure({"modelConfigId": ID}, activate=False)
    assert host not in str(error.value) and error.value.http_status == 409
    factory.assert_not_called()
    assert finished(log, "profile.select", "failed")["code"] == "profile_mismatch"


@pytest.mark.parametrize("host", [None, "", HOST.upper(), HOST + ":443"])
def test_legacy_or_equivalent_host_requires_explicit_selection(journal, host):
    log, models, response, factory = journal
    row = dict(PROFILE, host=host)
    if host is None:
        del row["host"]
    atomic_write_json(models.path, {ID: row})
    with log.operation("projects.list", method="GET"):
        assert models.has_saved() and models.list()
    models.keychain.read.assert_not_called()
    factory.assert_not_called()
    response(404)
    response(body=REPLY)
    with log.operation("model.session", method="POST"):
        assert models.configure({"modelConfigId": ID})["imageSupported"]
    assert finished(log, "profile.index")["count"] == 1
    assert finished(log, "model.catalog", "skipped")["code"] == "http_404"
    assert finished(log, "profile.activate")["verified"]


@pytest.mark.parametrize("mode", ["missing", "invalid_json", "list", "empty", "unknown"])
def test_has_saved_reads_only_public_index(journal, mode):
    log, models, _, factory = journal
    if mode == "missing":
        models.path.unlink()
    elif mode == "invalid_json":
        models.path.write_text(PRIVATE)
    else:
        atomic_write_json(models.path, {"list": [], "empty": {}, "unknown": {PRIVATE: PROFILE}}[mode])
    with log.operation("projects.list", method="GET"):
        assert not models.has_saved()
    models.keychain.read.assert_not_called()
    factory.assert_not_called()
    if mode in {"list", "invalid_json"}:
        assert finished(log, "profile.index", "failed")["code"] == "index_invalid"
    elif mode == "missing":
        assert finished(log, "profile.index", "skipped")["code"] == "index_missing"
    else:
        assert finished(log, "profile.index")["count"] == 0


def test_new_and_removed_saved_account_omit_custom_route(journal):
    log, models, response, _ = journal
    response(body={"data": []})
    response(body=REPLY)
    with log.operation("model.session", method="POST"):
        key = models.configure({"endpoint": "https://private.invalid/secret-route",
                                "model": "private-model", "apiKey": PRIVATE, "remember": True})["modelConfigId"]
    assert finished(log, "model.probe")["model"] == "other"
    assert finished(log, "model.catalog", "skipped")["code"] == "catalog_unavailable"
    assert finished(log, "credential.write")["profileRef"] == diag.ref(key)
    assert finished(log, "profile.save")["remember"]
    with log.operation("model.forget", method="POST"):
        models.forget(key)
    assert finished(log, "credential.delete")["profileRef"] == diag.ref(key)
    assert finished(log, "profile.forget")["source"] == "saved"
    assert "private-model" not in str(log.recent()) and key not in str(log.recent())


@pytest.mark.parametrize("store", ["keychain", "dpapi"])
def test_missing_native_account_is_logged_without_secrets(journal, store, monkeypatch):
    log, models, _, factory = journal
    if store == "dpapi":
        monkeypatch.setattr(settings, "WINDOWS", True)
        models.keychain = settings.WindowsCredentials(models.path.parent)
    else:
        security = MagicMock()
        security.SecKeychainFindGenericPassword.return_value = -25300
        models.keychain = settings.Keychain()
        monkeypatch.setattr(models.keychain, "_load", lambda: (security, None))
    with pytest.raises(ApiError), log.operation("model.session", method="POST"):
        models.configure({"modelConfigId": ID})
    event = finished(log, "credential.read", "failed")
    assert (event["code"], event["storage"]) == ("credential_missing", store)
    if store == "keychain":
        assert event["osStatus"] == -25300
    factory.assert_not_called()
    assert not adapters._profiles


@pytest.mark.parametrize("fail", ["write", "index", "delete"])
def test_credential_failure_and_save_rollback(journal, fail, monkeypatch):
    log, models, response, _ = journal
    before = models.path.read_bytes()
    if fail == "index":
        monkeypatch.setattr(settings, "atomic_write_json", MagicMock(side_effect=PermissionError(PRIVATE)))
    else:
        action = models.keychain.add if fail == "write" else models.keychain.delete
        action.side_effect = PermissionError(PRIVATE)
    if fail == "delete":
        with pytest.raises(ApiError), log.operation("model.forget", method="POST"):
            models.forget(ID)
    else:
        response(body=CATALOG)
        response(body=REPLY)
        with pytest.raises(ApiError), log.operation("model.session", method="POST"):
            models.configure({"endpoint": SECRET["endpoint"], "model": NAME, "apiKey": PRIVATE, "remember": True})
    assert models.path.read_bytes() == before and not adapters._profiles
    if fail == "index":
        assert finished(log, "profile.save", "failed")["code"] == "index_write_failed"
        assert finished(log, "credential.write")["profileRef"] == finished(log, "credential.delete")["profileRef"]
        models.keychain.delete.assert_called_once_with(models.keychain.add.call_args.args[0])
    else:
        assert finished(log, "credential." + fail, "failed")["code"] == "credential_unavailable"


def test_forget_with_unwritable_index_keeps_keychain_entry(journal,monkeypatch):
    log, models, _, _ = journal
    original = models.path.read_bytes()
    monkeypatch.setattr(settings, "atomic_write_json", MagicMock(side_effect=PermissionError(PRIVATE)))
    with pytest.raises(ApiError), log.operation("model.forget",method="POST"):
        models.forget(ID)
    assert finished(log, "profile.forget", "failed")["code"] == "index_write_failed"
    models.keychain.delete.assert_not_called()
    assert models.path.read_bytes() == original


def test_reuse_keyed_profile_does_not_save_unless_requested(journal):
    log, models, response, _ = journal
    before = models.path.read_bytes()
    response(body=CATALOG)
    response(body=REPLY)
    with log.operation("model.session", method="POST"):
        account = models.configure({"sourceModelConfigId": ID, "model": "custom-model"})["modelConfigId"]
    assert account != ID and models.path.read_bytes() == before
    assert finished(log, "profile.save", "skipped")["storage"] == "temporary"
    assert finished(log, "model.probe")["source"] == "reuse"
    assert finished(log, "model.catalog")["modelListed"] is False
    assert finished(log, "profile.activate")["profileRef"] == diag.ref(account)
    with log.operation("model.release", method="POST"):
        models.release(account)
    assert finished(log, "profile.forget")["source"] == "temporary"
    assert "custom-model" not in str(log.recent()) and account not in str(log.recent())


@pytest.mark.parametrize("private,display,accepted", [
    (HOST + ":443", HOST, True), (HOST + ":444", HOST, False),
    (HOST + ":444", HOST + ":444:443", False), (HOST + ":444", HOST + ":444", True),
])
def test_mac_display_host_port_is_tied_to_stored_endpoint(monkeypatch, private, display, accepted):
    monkeypatch.setattr(settings, "WINDOWS", False)
    profile = adapters._profile("https://" + private + "/v1", NAME, PRIVATE)
    assert settings._matches_host({"host": display}, profile) is accepted
