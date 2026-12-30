"""PDF image authorization and outbound payloads. Synthetic files and mock HTTPS only."""

import base64
import json
from pathlib import Path
import struct
import sys
from unittest.mock import MagicMock
import zlib

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, model_settings, snapshot
from server.adapters import LocalModelGateway, LocalToolPermissionBroker, ModelRequestError
from server.models import ApiError
from server.orchestrator import Orchestrator
from server.pdf_png import MAX_IMAGE_BYTES, validate_pdf_png
from server.store import Store, atomic_write_json
import test_http_review_flow as http_flow
from test_http_review_flow import PROJECT, SECRET
from test_model_settings import DisconnectedKeychain


request_local = http_flow.request_local  # Expose the shared pytest fixture.
FLASH = {"model": "deepseek-flash", "endpoint": "https://api.deepseek.com", "apiKey": SECRET}
CHECK_PROFILE = model_settings.check_profile


@pytest.fixture(autouse=True)
def provider(monkeypatch):
    monkeypatch.setattr(adapters, "_profiles", {})
    for name in ("PAPERCHECK_BASE_URL", "PAPERCHECK_MODEL", "PAPERCHECK_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        model_settings.Keychain, "_load", lambda *_: pytest.fail("unexpected Keychain access")
    )
    monkeypatch.setattr(model_settings, "check_profile", lambda _: None)
    connection = MagicMock()
    response = connection.return_value.getresponse.return_value
    response.status = 200
    response.read.return_value = json.dumps(
        {
            "choices": [
                {
                    "finish_reason": "stop",
                    "message": {"reasoning_content": "private reasoning", "content": '{"findings":[]}'},
                }
            ]
        }
    ).encode()
    monkeypatch.setattr(adapters.http.client, "HTTPSConnection", connection)
    return connection


@pytest.fixture
def settings(tmp_path):
    return model_settings.SavedModels(Store(tmp_path / "models"), DisconnectedKeychain())


@pytest.fixture
def flash(settings):
    return settings.configure(FLASH)["modelConfigId"]


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "synthetic.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=200, height=200)
        page.insert_text((25, 75), "Review synthetic page.")
        doc.save(path)
    return path


@pytest.fixture
def png(source):
    with pymupdf.open(source) as doc:
        return doc[0].get_pixmap(dpi=120).tobytes("png")


def envelope(**extra):
    body = {"units": [{"id": "U1", "text": "表 1"}], "context": [{"id": "U2", "text": "正文"}], **extra}
    return {
        "messages": [
            {"role": "system", "content": "请返回 JSON。"},
            {"role": "user", "content": json.dumps(body, ensure_ascii=False)},
        ]
    }


@pytest.mark.parametrize(
    "model", ["deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"]
)
@pytest.mark.parametrize(
    "endpoint",
    [
        "https://api.deepseek.com",
        "https://API.deepseek.com:443/v1/",
        "https://api.deepseek.com/chat/completions",
    ],
)
def test_personal_flash_profiles_and_catalog_display_hint(settings, endpoint, model, provider):
    active = settings.configure({**FLASH, "endpoint": endpoint, "model": model, "remember": True})
    model_id = active["modelConfigId"]
    assert active["imageSupported"] is True
    assert LocalModelGateway().describe_capability(model_id)["imageSupported"] is True
    adapters._forget_profile(model_id)
    assert settings.list()[0]["imageSupported"] is True and not settings.keychain.reads
    assert not LocalModelGateway().describe_capability(model_id)["imageSupported"]
    assert settings.configure({"modelConfigId": model_id}) == active
    assert (
        SECRET not in settings.path.read_text() and "/chat/completions" not in settings.path.read_text()
    )
    provider.assert_not_called()


@pytest.mark.parametrize(
    "changes",
    [
        {"endpoint": "https://api.deepseek.com.invalid/v1"},
        {"endpoint": "https://api.deepseek.com:8443"},
        {"endpoint": "https://api.deepseek.com/beta"},
        {"endpoint": "https://api.deepseek.com/private/v1"},
        {"endpoint": "https://api.deepseek.com/v1/../v1"},
        {"endpoint": "http://127.0.0.1:41239"},
        {"model": "deepseek-v4-pro"},
        {"model": "deepseek-chat"},
        {"model": "deepseek-flash-extra"},
    ],
)
def test_unapproved_profiles_are_text_only(settings, changes, provider, png):
    account = settings.configure({**FLASH, **changes})
    assert not account["imageSupported"] and account["configured"]
    model_id = account["modelConfigId"]
    assert not adapters.verified_model_matches(
        {
            "modelConfigId": model_id,
            "format": "pdf",
            "modelBinding": adapters.model_binding(model_id),
            "pdfVision": True,
        }
    )
    with pytest.raises(ModelRequestError):
        LocalModelGateway().complete_pdf(model_id, envelope(), [png])
    provider.assert_not_called()


def test_environment_and_unverified_session_remain_text_only(monkeypatch, provider, png):
    monkeypatch.setenv("PAPERCHECK_BASE_URL", FLASH["endpoint"])
    monkeypatch.setenv("PAPERCHECK_MODEL", FLASH["model"])
    monkeypatch.setenv("PAPERCHECK_API_KEY", SECRET)
    ephemeral = adapters.register_session_model(FLASH["endpoint"], FLASH["model"], SECRET)
    for identifier in ("server-env", ephemeral, "rules-only", "session-expired"):
        assert not LocalModelGateway().describe_capability(identifier)["imageSupported"]
        with pytest.raises(ModelRequestError):
            LocalModelGateway().complete_pdf(identifier, envelope(), [png])
        with pytest.raises(ValueError):
            adapters.model_task_fields(identifier, pdf_vision=True)
    provider.assert_not_called()


def test_connection_check_never_sends_a_page_or_activates_test_only(settings, monkeypatch, provider):
    monkeypatch.setattr(model_settings, "check_profile", CHECK_PROFILE)
    assert settings.configure(FLASH, activate=False)["ok"]
    assert not adapters._profiles and not settings.list()
    assert settings.configure(FLASH)["imageSupported"]
    actions = provider.return_value.request.call_args_list
    assert [action.args[0] for action in actions] == ["GET", "POST", "GET", "POST"]
    for probe in actions[1::2]:
        body = json.loads(probe.kwargs["body"])
        assert body["messages"] == [{"role": "user", "content": "Reply OK."}]
        assert body["thinking"] == {"type": "enabled"} and not body.get("tools")
        assert "reasoning_effort" not in body


def test_stale_saved_hint_does_not_authorize_custom_routes(settings, provider):
    active = settings.configure({**FLASH, "endpoint": "https://other.invalid/private", "remember": True})
    identifier = active["modelConfigId"]
    adapters._forget_profile(identifier)
    index = settings._entries()
    index[identifier]["imageSupported"] = True
    atomic_write_json(settings.path, index)
    assert "imageSupported" not in settings.list()[0] and not settings.keychain.reads
    assert not settings.configure({"modelConfigId": identifier})["imageSupported"]
    with pytest.raises(ValueError):
        adapters.model_task_fields(identifier, pdf_vision=True)
    provider.assert_not_called()


@pytest.mark.parametrize("thinking", [True, False])
def test_inline_png_order_enabled_and_disabled_thinking(settings, png, provider, thinking):
    flash = settings.configure({**FLASH, "thinking": thinking})["modelConfigId"]
    gateway = LocalModelGateway(adapters.model_task_fields(flash, pdf_vision=True))
    payload = envelope()
    pictures = [png, raster_png(), png] if thinking else [png]
    response = gateway.complete_pdf(flash, payload, pictures)
    assert response == {"content": '{"findings":[]}'}
    assert payload == envelope()
    provider.assert_called_once_with("api.deepseek.com", None, timeout=adapters._PDF_TIMEOUT_SECONDS)
    call = provider.return_value.request.call_args
    assert call.args == ("POST", "/v1/chat/completions")
    assert call.kwargs["headers"]["Authorization"] == "Bearer " + SECRET
    request = json.loads(call.kwargs["body"])
    assert request["model"] == FLASH["model"] and request["stream"] is False
    assert request["response_format"] == {"type": "json_object"}
    assert request["thinking"] == {"type": "enabled" if thinking else "disabled"}
    assert request["max_tokens"] >= 8192
    assert "reasoning_effort" not in request
    if thinking:
        assert "temperature" not in request
    else:
        assert "reasoning_effort" not in request and request["temperature"] == 0
    assert "tools" not in request and SECRET not in repr(request)
    system, user = request["messages"]
    assert system == payload["messages"][0] and user["role"] == "user"
    prompt, *images = user["content"]
    assert prompt == {"type": "text", "text": payload["messages"][1]["content"]}
    assert images == [
        {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64," + base64.b64encode(pic).decode()},
        }
        for pic in pictures
    ]
    provider.return_value.close.assert_called_once()

    gateway.complete(flash, payload)
    plain = json.loads(provider.return_value.request.call_args.kwargs["body"])
    assert plain["messages"] == payload["messages"] and plain["thinking"] == request["thinking"]
    assert "reasoning_effort" not in plain
    assert plain["max_tokens"] == 8192 and "image_url" not in repr(plain)
    broker = LocalToolPermissionBroker()
    assert broker.permission_snapshot("one")["inferenceFields"] == ["units", "context"]
    permission = broker.permission_snapshot("two", pdf_vision=True)
    assert "pdfPagePng" in permission["inferenceFields"] and not permission["allowedTools"]
    assert permission["externalSearch"] is False


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def raster_png(width=1, height=1, data=None, ancillary=b""):
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    if data is None:
        data = zlib.compress(b"\x00\x44\x55\x66")
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + ancillary
        + chunk(b"IDAT", data)
        + chunk(b"IEND", b"")
    )


def test_png_validation_rejects_other_sources_embedded_content_and_expansion(flash, png, provider):
    broken = png[:42] + bytes([png[42] ^ 1]) + png[43:]
    gateway = LocalModelGateway()
    for invalid in (
        [],
        [png] * 4,
        [bytearray(png)],
        [None],
        (png,),
        None,
        ["https://example.invalid/image.png"],
        [{"image_url": "file:///tmp/page.png"}],
        [png, "data:image/png;base64," + base64.b64encode(png).decode()],
        [png[:-1]],
        [broken],
        [png + b"appended private data"],
        [b"\x89PNG\r\n\x1a\n"],
        [png + bytes(MAX_IMAGE_BYTES)],
        [raster_png(8193)],
        [raster_png(4097, 4097)],
        [raster_png(0)],
        [raster_png(1, 50)],
        [raster_png(data=b"invalid")],
        [raster_png(data=zlib.compress(b"\x05abc"))],
        [raster_png(data=zlib.compress(bytes(100_000)))],
        [raster_png(data=zlib.compress(b"\x00abc") + zlib.compress(b"hidden"))],
        [raster_png(ancillary=chunk(b"tEXt", b"secret"))],
    ):
        with pytest.raises(ModelRequestError):
            gateway.complete_pdf(flash, envelope(), invalid)
    with pytest.raises(ModelRequestError):
        gateway.complete_pdf(flash, envelope(), [png], thinking="yes")
    provider.assert_not_called()


def test_png_row_filters_and_corruption_after_multiple_decompression_blocks():
    width, height = 1536, 768
    stride = 1 + width * 3
    raster = bytearray(stride * height)
    raster[::stride] = bytes(index % 5 for index in range(height))
    validate_pdf_png(raster_png(width, height, zlib.compress(raster)))
    raster[-stride] = 5
    with pytest.raises(ValueError):
        validate_pdf_png(raster_png(width, height, zlib.compress(raster)))
    # Correct size and checksums but a truncated zlib end marker.
    raster[-stride] = 0
    with pytest.raises(ValueError):
        validate_pdf_png(raster_png(width, height, zlib.compress(raster)[:-1]))


def test_both_gateways_validate_the_same_text_envelope(flash, png, provider):
    blob = {"type": "image_url", "image_url": {"url": "https://example.invalid/secret.png"}}
    blocked = envelope()
    blocked["messages"][1]["content"] = [blob]
    duplicate = envelope()
    duplicate["messages"][1]["content"] = '{"units":[],"units":[{"id":"U1","text":"正文"}]}'
    for invalid in (
        blocked,
        duplicate,
        {**envelope(), "tools": []},
        {**envelope(), "images": [png]},
        envelope(file_id="secret"),
        envelope(images=[blob]),
        envelope(units=[]),
        envelope(units=[{"id": "U1", "text": "x", "url": "http://localhost/"}]),
        envelope(context=[{"id": "U1", "text": "x" * 1801}]),
    ):
        with pytest.raises(ModelRequestError):
            LocalModelGateway().complete(flash, invalid)
        with pytest.raises(ModelRequestError):
            LocalModelGateway().complete_pdf(flash, invalid, [png])
    provider.assert_not_called()


@pytest.mark.parametrize(
    "failure", ["timeout", "redirect", "too-long", "partial", "secret", "image", "broken"]
)
def test_pdf_errors_are_sanitized_and_not_retried(flash, png, provider, failure):
    connection = provider.return_value
    response = connection.getresponse.return_value
    if failure == "timeout":
        connection.request.side_effect = TimeoutError(SECRET)
    elif failure == "redirect":
        response.status = 307
    elif failure == "too-long":
        response.read.return_value = bytes(adapters._RESPONSE_LIMIT + 1)
    elif failure == "partial":
        response.length = 4096
    elif failure in ("secret", "image"):
        value = (
            SECRET if failure == "secret" else "data:image/png;base64," + base64.b64encode(png).decode()
        )
        response.read.return_value = json.dumps({"choices": [{"message": {"content": value}}]}).encode()
    else:
        response.read.return_value = SECRET.encode()
    with pytest.raises(ModelRequestError) as exc:
        LocalModelGateway().complete_pdf(flash, envelope(), [png])
    assert all(s not in str(exc.value) for s in (SECRET, "image/png", "表 1", "private reasoning"))
    connection.request.assert_called_once()
    connection.close.assert_called_once()
    if failure == "redirect":
        response.read.assert_not_called()


def test_opt_in_requires_a_pdf_and_a_live_verified_profile(
    source, settings, flash, provider, monkeypatch
):
    service = snapshot.SnapshotService(Store(source.parent / "rounds"))
    service.create_project(PROJECT)
    docx = source.with_suffix(".docx")
    Document().save(docx)
    legacy, _ = service.create_review(PROJECT, "docx", str(docx), flash)
    assert "pdfVision" not in legacy
    with pytest.raises(ApiError):
        service.create_review(PROJECT, "docx-vision", str(docx), flash, pdf_vision=True)
    other = settings.configure({**FLASH, "endpoint": "https://other.invalid"})["modelConfigId"]
    temporary = adapters.register_session_model(FLASH["endpoint"], FLASH["model"], SECRET)
    for model in ("", "rules-only", "server-env", "session-expired", other, temporary):
        with pytest.raises(ApiError):
            service.create_review(PROJECT, "invalid", str(source), model, pdf_vision=True)
    original_copy = snapshot._copy_snapshot

    def expire(*args):
        digest = original_copy(*args)
        adapters._forget_profile(flash)
        return digest

    monkeypatch.setattr(snapshot, "_copy_snapshot", expire)
    with pytest.raises(ApiError, match="变更"):
        service.create_review(PROJECT, "expired", str(source), flash, pdf_vision=True)
    assert [legacy] == service.list_tasks(PROJECT)
    assert len(list(service.store.snapshots_dir(PROJECT).iterdir())) == 1
    provider.assert_not_called()


def test_http_upload_and_create_binding_and_public_history(request_local, tmp_path, source, provider):
    send = request_local
    profile = send("/api/model/session", FLASH, expect=201)
    model = profile["modelConfigId"]
    assert (
        profile["imageSupported"]
        and send("/api/model/capability?modelConfigId=" + model)["imageSupported"]
    )
    headers = {
        "X-Papercheck-Name": "test.pdf",
        "X-Papercheck-Model": model,
        "X-Papercheck-Project": PROJECT,
        "X-Papercheck-Request": "upload",
    }
    flag = "X-Papercheck-Pdf-Vision"
    for value in ("true", "1, 0", "2", "-1", ""):
        send("/api/reviews/upload", source.read_bytes(), {**headers, flag: value}, expect=400)
    send(
        "/api/reviews/upload", source.read_bytes(), {**headers, flag: "1", flag.lower(): "0"}, expect=400
    )
    first = send("/api/reviews/upload", source.read_bytes(), headers, expect=201)
    assert "pdfVision" not in first
    assert first == send("/api/reviews/upload", source.read_bytes(), {**headers, flag: "0"})
    send("/api/reviews/upload", source.read_bytes(), {**headers, flag: "1"}, expect=409)
    on = {**headers, "X-Papercheck-Request": "upload-opt-in", flag: "1"}
    second = send("/api/reviews/upload", source.read_bytes(), on, expect=201)
    assert second["pdfVision"] is True and adapters.verified_model_matches(second)
    assert second == send("/api/reviews/upload", source.read_bytes(), on)
    send("/api/reviews/upload", source.read_bytes(), {**on, flag: "0"}, expect=409)
    send("/api/reviews/upload", source.read_bytes(), {**on, "X-Papercheck-Call-Limit": "96"}, expect=409)

    options = {
        "projectId": PROJECT,
        "requestId": "from-path",
        "modelConfigId": model,
        "file": str(source),
        "modelCallLimit": 96,
    }
    third = send("/api/reviews", {**options, "pdfVision": True}, expect=201)
    assert third["pdfVision"] is True and third["modelCallLimit"] == 96
    send("/api/reviews", options, expect=409)
    other = send("/api/model/session", FLASH, expect=201)["modelConfigId"]
    send("/api/reviews", {**options, "pdfVision": True, "modelConfigId": other}, expect=409)
    store = Store(tmp_path / "store")
    coverage = {
        "pdfVision": {
            "enabled": True,
            "reviewedPages": [1],
            "textBatches": 3,
            "details": [{"quote": "private material"}],
        },
        "modelReview": {"calls": 5, "reason": "unneeded note"},
    }
    store.replace_task(PROJECT, {**third, "status": "interrupted", "coverage": coverage})
    history = send(f"/api/projects/{PROJECT}/history")["history"]
    assert [item.get("pdfVision", False) for item in history] == [False, True, True]
    assert history[-1]["coverage"]["pdfVision"] == {
        "enabled": True,
        "reviewedPages": [1],
        "textBatches": 3,
    }
    assert history[-1]["coverage"]["modelReview"] == {"calls": 5}
    assert "private material" not in repr(history)
    for record in (history[-1], send(f"/api/reviews/{third['taskId']}/progress?projectId={PROJECT}")):
        assert record["pdfVision"] is True and record["modelCallLimit"] == 96
    assert all(SECRET.encode() not in f.read_bytes() for f in tmp_path.rglob("*") if f.is_file())
    provider.assert_not_called()


def test_http_rejects_ambiguous_boolean_and_client_supplied_blocks(request_local, source, provider):
    send = request_local
    model = send("/api/model/session", FLASH, expect=201)["modelConfigId"]
    draft = {"projectId": PROJECT, "requestId": "legacy", "modelConfigId": model, "file": str(source)}
    for value in (1, 0, "1", "true", None, ["true"], {"images": ["https://example.invalid/"]}):
        send("/api/reviews", {**draft, "pdfVision": value}, expect=400)
    duplicate = json.dumps(draft)[:-1] + ', "pdfVision": false, "pdfVision": true}'
    send("/api/reviews", duplicate.encode(), expect=400)
    for key in ("images", "url", "messages", "image_url", "tools", "file_id", "modelBinding"):
        send("/api/reviews", {**draft, key: ["unexpected"]}, expect=400)
        send("/api/model/session", {**FLASH, key: ["unexpected"]}, expect=400)
    assert send(f"/api/projects/{PROJECT}/tasks")["tasks"] == []
    record = send("/api/reviews", draft, expect=201)
    current = {"projectId": PROJECT, "taskId": record["taskId"]}
    for route in ("start", "resume"):
        send("/api/reviews/" + route, {**current, "pdfVision": True}, expect=400)
        send("/api/reviews/" + route, {**current, "images": ["external"]}, expect=400)
    assert [record] == send(f"/api/projects/{PROJECT}/tasks")["tasks"]
    provider.assert_not_called()


@pytest.mark.parametrize("route", ["retry", "recheck"])
def test_http_repeat_uses_fresh_consent_per_round(route, request_local, tmp_path, source, provider):
    send = request_local
    store = Store(tmp_path / "store")
    model = send("/api/model/session", FLASH, expect=201)["modelConfigId"]
    draft = {
        "projectId": PROJECT,
        "requestId": "parent",
        "modelConfigId": model,
        "file": str(source),
        "pdfVision": True,
    }
    old = send("/api/reviews", draft, expect=201)
    body = {"projectId": PROJECT, "taskId": old["taskId"], "requestId": "fresh", "modelConfigId": model}
    if route == "retry":
        old.update(status="failed")
    else:
        old.update(status="completed", resultId="r-synthetic")
        atomic_write_json(store.results_dir(PROJECT) / "r-synthetic.json", {**old, "findingsCount": 0})
        body.update(documentVersion=old["documentVersion"], resultId=old["resultId"])
    store.replace_task(PROJECT, old)
    endpoint = "/api/reviews/" + route
    for invalid in ({"pdfVision": 1}, {"tools": []}, {"images": ["external"]}, {"pdfVision": "true"}):
        send(endpoint, {**body, **invalid}, expect=400)
    plain = send(endpoint, body, expect=201)
    assert "pdfVision" not in plain and plain["sourceSha256"] == old["sourceSha256"]
    send(endpoint, {**body, "pdfVision": True}, expect=409)
    approved = {**body, "requestId": "approved", "pdfVision": True}
    current = send(endpoint, approved, expect=201)
    assert current["pdfVision"] is True and current["documentVersion"] != old["documentVersion"]
    assert send(endpoint, approved) == current
    send(endpoint, {**approved, "pdfVision": False}, expect=409)
    assert store.verify_task_ownership(PROJECT, old["taskId"]) == old
    provider.assert_not_called()


def test_resume_preserves_original_grant_and_rechecks_live_binding(
    source, flash, settings, provider, monkeypatch
):
    service = snapshot.SnapshotService(Store(source.parent / "resume"))
    service.create_project(PROJECT)
    approved, _ = service.create_review(PROJECT, "approved", str(source), flash, pdf_vision=True)
    legacy, _ = service.create_review(PROJECT, "legacy", str(source), flash)
    adapters._forget_profile(flash)
    runner = Orchestrator(service.store)
    started = []
    monkeypatch.setattr(runner, "_run_with_checkpoint", lambda project, task: started.append(task))
    with pytest.raises(ApiError):
        runner.start_review(PROJECT, approved["taskId"])
    for task in (approved, legacy):
        service.store.replace_task(
            PROJECT, {**task, "status": "interrupted", "interruptedAtPhase": "indexing"}
        )
    other = settings.configure({**FLASH, "model": "deepseek-v4-flash"})["modelConfigId"]
    unverified = adapters.register_session_model(FLASH["endpoint"], FLASH["model"], SECRET)
    assert adapters.model_binding(unverified) == approved["modelBinding"]
    for config in (None, unverified, other):
        with pytest.raises(ApiError):
            runner.resume_review(PROJECT, approved["taskId"], config)
    assert not started
    verified = settings.configure(FLASH)["modelConfigId"]
    runner.resume_review(PROJECT, approved["taskId"], verified)
    runner.resume_review(PROJECT, legacy["taskId"], verified)
    assert [task.get("pdfVision", False) for task in started] == [True, False]
    assert all(task["modelConfigId"] == verified for task in started)
    provider.assert_not_called()


def test_http_persisted_review_page_json_and_png_with_verified_identities(
    request_local, tmp_path, provider, monkeypatch
):
    """Exercise page transcription, per-target review and synthesis. Mock only HTTPS."""
    send = request_local
    columns = ["Group", "Count"]
    rows = [["Control", "12"], ["Test", "16"]]
    with pymupdf.open() as pdf:
        page = pdf.new_page(width=420, height=490)
        page.insert_text((50, 70), "Synthetic trial report for review. See Table 1 below.")
        page.insert_text((50, 120), "Table 1. Population")
        for x in (50, 190, 330):
            page.draw_line((x, 130), (x, 220))
        for y in (130, 160, 190, 220):
            page.draw_line((50, y), (330, y))
        for i, line in enumerate([columns, *rows]):
            for j, cell in enumerate(line):
                page.insert_text((55 + 140 * j, 149 + 30 * i), cell)
        file = pdf.tobytes()
    monkeypatch.setattr(model_settings, "check_profile", CHECK_PROFILE)
    model = send("/api/model/session", FLASH, expect=201)["modelConfigId"]
    assert provider.call_count == 2
    provider.reset_mock()
    block = {"kind": "table", "label": "Table 1. Population", "columns": columns, "rows": rows}

    def reply(_):
        sent = json.loads(provider.return_value.request.call_args.kwargs["body"])
        prompt = sent["messages"][1]["content"]
        data = json.loads(prompt if isinstance(prompt, str) else prompt[0]["text"])
        if "targets" in data:
            units = {u["id"]: u["text"] for u in data["units"]}
            content = {"batch": data["batch"], "findings": [], "receipts": [
                {"id": t["id"], "verdict": "clear", "quotes": {k: units[k] for k in t["refs"]}}
                for t in data["targets"]]}
            if "imagePages" in data:
                content.update(checkedPages=data["imagePages"], unreadablePages=[])
        else:
            content = {"pages": [{"id": "U1", "blocks": [block], "status": "ok", "pageRole": "table"}]}
        return json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(content)}}]}).encode()

    provider.return_value.getresponse.return_value.read.side_effect = reply
    headers = {
        "X-Papercheck-Name": "table.pdf",
        "X-Papercheck-Model": model,
        "X-Papercheck-Project": PROJECT,
        "X-Papercheck-Request": "legacy",
    }
    legacy = send("/api/reviews/upload", file, headers, expect=201)
    plain = send("/api/reviews/start", {"projectId": PROJECT, "taskId": legacy["taskId"]})
    assert plain["status"] in ("completed", "partial") and "pdfVision" not in plain
    assert plain["coverage"]["permissions"]["inferenceFields"] == ["units", "context"]
    assert provider.call_count >= 2
    for call in provider.return_value.request.call_args_list:
        text_only = json.loads(call.kwargs["body"])
        assert isinstance(text_only["messages"][1]["content"], str) and "image_url" not in repr(text_only)
        assert text_only["thinking"]["type"] == "enabled"
    provider.reset_mock()
    approved = {**headers, "X-Papercheck-Request": "table", "X-Papercheck-Pdf-Vision": "1"}
    queued = send("/api/reviews/upload", file, approved, expect=201)
    result = send("/api/reviews/start", {"projectId": PROJECT, "taskId": queued["taskId"]})
    assert result["status"] in ("completed", "partial")
    assert result["coverage"]["pdfVision"]["reviewedPages"] == [1]
    calls = provider.call_count
    assert calls >= 3 and result["coverage"]["modelReview"]["calls"] == calls
    images, text_reviews = 0, 0
    for call in provider.return_value.request.call_args_list:
        payload = json.loads(call.kwargs["body"])
        assert payload["thinking"] == {"type": "enabled"}
        assert "reasoning_effort" not in payload
        blocks = payload["messages"][1]["content"]
        if isinstance(blocks, str):
            text_reviews += 1
            continue
        images += 1
        assert 2 <= len(blocks) <= 4 and blocks[0]["type"] == "text"
        assert all(b["image_url"]["url"].startswith("data:image/png;base64,") for b in blocks[1:])
    assert images >= 2 and text_reviews >= 1
    adapters._forget_profile(model)
    tid, rid, dv = (result[key] for key in ("taskId", "resultId", "documentVersion"))
    info = send(f"/api/reviews/{tid}/results/{rid}?projectId={PROJECT}")
    assert info["pdfVision"] is True and info["header"]["pdfVision"] is True
    older, history = send(f"/api/projects/{PROJECT}/history")["history"]
    assert "pdfVision" not in older and older["sourceSha256"] == history["sourceSha256"]
    assert history["coverage"]["pdfVision"]["reviewedPages"] == [1]
    assert history["coverage"]["modelReview"]["calls"] == calls
    route = f"/api/projects/{PROJECT}/pdf-vision?taskId={tid}&resultId={rid}&documentVersion={dv}&page=1"
    assert send(route)["blocks"] == [block]
    response, data = send(route + "&preview=page", download=True)
    assert response.get("Content-Type") == "image/png" and data.startswith(b"\x89PNG")
    for target in (
        route.replace(tid, "other"),
        route.replace(dv, "other"),
        route.replace(rid, "other"),
        route[:-1] + "2",
    ):
        send(target, expect=404)
    send(route + "&page=2", expect=400)
    send(route + "&path=private", expect=400)
    cache = Store(tmp_path / "store").cache_dir(PROJECT) / dv
    record = cache / "pdf-vision" / "page-0001.json"
    record.write_text(record.read_text().replace("Control", "Changed"))
    send(route, expect=404)
    send(route + "&preview=page", expect=404)
    assert provider.call_count == calls
    assert all(b"data:image/png;base64," not in p.read_bytes() for p in tmp_path.rglob("*.json"))
