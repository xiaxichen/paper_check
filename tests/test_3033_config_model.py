"""3033 model settings and request snapshots. In-memory credentials and transport only."""
from dataclasses import replace
from io import BytesIO
import json
from pathlib import Path
import sys

from docx import Document
import pymupdf
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "papercheck"))
from server import adapters, model_settings
from server.adapters import LocalModelGateway, ModelRequestError, full_request, model_task_fields
from server.model_settings import SavedModels
from server.models import ApiError, review_model_fields
from server.review_terms import save_terms, review_vocabulary
from server.snapshot import SnapshotService
from server.store import Store, atomic_write_json


KEY = "fake-token-3033-demo-only"
FLASH = {"endpoint": "https://api.deepseek.com/v1", "model": "deepseek-flash", "apiKey": KEY}
PAYLOAD = {"messages": [{"role": "system", "content": "返回 JSON"},
                        {"role": "user", "content": json.dumps({"units": [{"id": "U1", "text": "demo"}]})}]}


class MemoryOnly:
    def __init__(self):
        self.items = {}
        self.reads = []

    def add(self, key, value):
        assert key not in self.items
        self.items[key] = value

    def read(self, key):
        self.reads.append(key)
        return self.items[key]

    def delete(self, key):
        del self.items[key]


class Response(BytesIO):
    def __init__(self, data, status=200):
        self.status = status
        self.sse = isinstance(data, bytes)
        super().__init__(data if self.sse else json.dumps(data).encode())

    def getheader(self, name, default=""):
        return "text/event-stream; charset=utf-8" if self.sse else "application/json"


def answer(text="完成", **fields):
    return {"choices": [{"message": {"content": text, **fields}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 42, "completion_tokens": 15, "total_tokens": 57, "other": KEY}}


class Wire:
    def __init__(self):
        self.posts = []
        self.responses = []

    def request(self, method, path, **kwargs):
        self.catalog = method == "GET"
        if not self.catalog:
            self.posts.append(json.loads(kwargs["body"]))

    def getresponse(self):
        if self.catalog:
            return Response({"data": [{"id": "deepseek-flash"}]})
        return self.responses.pop(0) if self.responses else Response(answer())

    def close(self):
        pass


@pytest.fixture
def config(tmp_path, monkeypatch):
    wire = Wire()
    store = Store(tmp_path / "model-fixture")
    models = SavedModels(store, MemoryOnly())
    monkeypatch.setattr(adapters, "_profiles", {})
    monkeypatch.setattr(adapters.http.client, "HTTPSConnection", lambda *args, **kwargs: wire)
    monkeypatch.setattr(adapters.http.client, "HTTPConnection", lambda *args, **kwargs: wire)
    monkeypatch.setattr(model_settings.Keychain, "_load", lambda *_: pytest.fail("Unexpected credential lookup"))
    return store, models, wire


@pytest.mark.parametrize("model", ["deepseek-flash", "deepseek-v4-pro", "deepseek-v4-flash",
                                    "deepseek-v4-flash-vision-exp"])
def test_first_default_test_only_and_durable_preference(config, model):
    store, models, wire = config
    initial = models.configure({**FLASH, "model": model, "remember": True})
    key = initial["modelConfigId"]
    assert initial["thinkingMode"] == "enabled" and initial["thinkingProbe"] == "sent"
    assert wire.posts[0]["thinking"] == {"type": "enabled"}
    assert "reasoning_effort" not in wire.posts[0]
    assert "thinking" not in models._entries()[key] and KEY not in models.path.read_text()
    probe = models.configure({"modelConfigId": key, "thinking": False}, activate=False)
    assert probe["thinkingMode"] == "disabled" and "未单独确认" in probe["note"]
    assert LocalModelGateway().describe_capability(key)["thinkingMode"] == "enabled"
    old = model_task_fields(key)
    stored = dict(models.keychain.items)
    changed = models.configure({"modelConfigId": key, "thinking": False})
    assert changed["modelConfigId"] == key and changed["thinking"] is False
    assert stored == models.keychain.items
    other = models.configure({"sourceModelConfigId": key, "model": "deepseek-v4-pro", "remember": True})
    assert other["thinkingMode"] == "enabled" and other["modelConfigId"] != key
    adapters._profiles.clear()
    fresh = SavedModels(store, models.keychain)
    fresh.keychain.reads.clear()
    assert [row["thinkingMode"] for row in fresh.list()] == ["disabled", "enabled"]
    assert not fresh.keychain.reads
    assert fresh.configure({"modelConfigId": key}) == changed
    assert model_task_fields(key, inherit=old)["thinkingMode"] == "enabled"
    assert model_task_fields(key)["thinkingMode"] == "disabled"
    active = LocalModelGateway(old)
    old["thinkingMode"] = "disabled"
    assert active.complete(key, PAYLOAD) == {"content": "完成", "usage": {
        "prompt_tokens": 42, "completion_tokens": 15, "total_tokens": 57}}
    assert wire.posts[-1]["thinking"]["type"] == "enabled" and "temperature" not in wire.posts[-1]
    LocalModelGateway(model_task_fields(key)).complete(key, PAYLOAD)
    assert wire.posts[-1]["thinking"]["type"] == "disabled"


def test_old_profile_and_real_round_snapshot(config, tmp_path):
    store, models, wire = config
    key = models.configure({**FLASH, "remember": True})["modelConfigId"]
    rows = models._entries()
    rows[key].pop("thinkingEndpoint")
    rows[key].pop("imageSupported")
    atomic_write_json(models.path, rows)
    adapters._profiles.clear()
    assert models.configure({"modelConfigId": key})["thinkingMode"] == "enabled"
    service = SnapshotService(store)
    service.create_project("project-a")
    path = tmp_path / "合成原稿.docx"
    doc = Document()
    doc.add_paragraph("合成测试 WGT。")
    doc.save(path)
    revision = save_terms(store, "project-a", "project", ["WGT"], "0")["revision"]
    original, _ = service.create_review("project-a", "original", str(path), key, model_call_limit="all")
    save_terms(store, "project-a", "project", ["CL/F"], revision)
    models.configure({"modelConfigId": key, "thinking": False})
    repair, _ = service.create_review("project-a", "repair", original["snapshotPath"], key,
                                      model_call_limit="all", _retry_from=original, _retain_terms=True)
    later, _ = service.create_review("project-a", "later", str(path), key, model_call_limit="all")
    assert review_model_fields(repair)["thinkingMode"] == original["thinkingMode"] == "enabled"
    assert review_model_fields(later)["thinkingMode"] == "disabled"
    assert "thinkingMode" not in review_model_fields({"modelConfigId": key})
    assert review_vocabulary(store, repair) == ("WGT",) and review_vocabulary(store, later) == ("CL/F",)
    assert "WGT" not in json.dumps(repair, ensure_ascii=False)
    with pytest.raises(ValueError):
        model_task_fields(key, inherit={**original, "modelBinding": "wrong"})
    with pytest.raises(ValueError):
        model_task_fields(key, inherit={"modelBinding": original["modelBinding"]})


@pytest.mark.parametrize("mode", [True, False])
def test_text_vision_and_conversation_use_same_pinned_value(config, mode):
    _, models, wire = config
    key = models.configure({**FLASH, "thinking": mode})["modelConfigId"]
    task = model_task_fields(key, require_verified=True, pdf_vision=True)
    models.configure({"modelConfigId": key, "thinking": not mode})
    gateway = LocalModelGateway(task)
    with pymupdf.open() as doc:
        page = doc.new_page(width=128, height=128)
        png = page.get_pixmap().tobytes("png")
    gateway.complete(key, PAYLOAD)
    gateway.complete_pdf(key, PAYLOAD, [png], thinking=not mode, effort="low")
    output, calls = [], []
    with full_request(task["modelBinding"], PAYLOAD, lambda: calls.append(True), 4096):
        reply = gateway.stream(key, PAYLOAD, output.append, lambda: False)
    assert calls == [True] and output == ["完成"] and KEY not in repr(reply)
    for request in wire.posts[-3:]:
        assert request["thinking"]["type"] == ("enabled" if mode else "disabled")
        assert ("temperature" in request) != mode
    assert all(not {"reasoning_effort", "effort", "reasoning"}.intersection(req) for req in wire.posts)
    assert wire.posts[-2]["max_tokens"] == (24576 if mode else 8192)
    assert wire.posts[-1]["stream"] and "response_format" not in wire.posts[-1]


@pytest.mark.parametrize("limit", [8192, 16384, 32768])
def test_image_budget_and_truncated_usage_survive_validation(config,limit):
    _, models, wire = config
    key = models.configure(FLASH)["modelConfigId"]
    task = model_task_fields(key, pdf_vision=True)
    with pymupdf.open() as doc:
        png = doc.new_page(width=128,height=128).get_pixmap().tobytes("png")
    reply = answer(None, reasoning_content=KEY)
    reply["choices"][0]["finish_reason"] = "length"
    reply["usage"].update(other=KEY, prompt_tokens=True, completion_tokens=8192, total_tokens=9001)
    wire.responses.append(Response(reply))
    with full_request(task["modelBinding"], PAYLOAD, lambda: None, limit), pytest.raises(ModelRequestError) as error:
        LocalModelGateway(task).complete_pdf(key, PAYLOAD, [png])
    assert wire.posts[-1]["max_tokens"] == max(limit,24576)
    assert wire.posts[-1]["thinking"] == {"type":"enabled"} and "reasoning_effort" not in wire.posts[-1]
    assert error.value.code == "truncated"
    assert error.value.usage == {"completion_tokens":8192,"total_tokens":9001}
    assert KEY not in str(error.value)


@pytest.mark.parametrize("changes", [
    {"endpoint": "https://api.deepseek.com.invalid"}, {"endpoint": "https://api.deepseek.com/private"},
    {"endpoint": "https://api.deepseek.com:8443"}, {"model": "deepseek-flash-shadow"},
    {"model": "deepseek-chat"}, {"endpoint": "http://127.0.0.1:1234"}])
def test_unknown_service_stays_in_control(config, changes):
    _, models, wire = config
    active = models.configure({**FLASH, **changes})
    assert active["thinkingMode"] == "service" and active["thinkingSupported"] is False
    key = active["modelConfigId"]
    task = model_task_fields(key)
    gateway = LocalModelGateway(task)
    gateway.complete(key, PAYLOAD)
    with full_request(task["modelBinding"], PAYLOAD, lambda: None, 4096):
        gateway.stream(key, PAYLOAD, lambda _: None, lambda: False)
    assert all(not (set(req) & {"thinking", "reasoning_effort", "stream_options"}) for req in wire.posts)
    with pytest.raises(ApiError):
        models.configure({"modelConfigId": key, "thinking": True})
    assert len(wire.posts) == 3


@pytest.mark.parametrize("bad", [None, "true", 1, [], 0, "0"])
def test_bad_preference_rejected_before_secrets_or_network(config, bad):
    _, models, wire = config
    with pytest.raises(ApiError):
        models.configure({**FLASH, "thinking": bad})
    assert not wire.posts and not models.keychain.reads


def test_rejected_parameter_no_retry_or_secret_echo(config):
    _, models, wire = config
    active = models.configure({**FLASH, "remember": True, "thinking": False})
    key = active["modelConfigId"]
    before = models.path.read_bytes()
    for code in (400, 422):
        wire.responses.append(Response({"error": {"param": "thinking", "message": KEY}}, code))
    with pytest.raises(ApiError, match="拒绝了思考参数") as error:
        models.configure({"modelConfigId": key, "thinking": True})
    assert KEY not in str(error.value) and len(wire.posts) == 2
    assert before == models.path.read_bytes() and model_task_fields(key)["thinkingMode"] == "disabled"
    with pytest.raises(ModelRequestError) as failed:
        LocalModelGateway().complete(key, PAYLOAD)
    assert failed.value.code == "thinking_rejected" and len(wire.posts) == 3
    assert KEY not in str(failed.value)


def test_connection_is_not_mode_confirmation_and_reasoning_only_is_incomplete(config):
    _, models, wire = config
    wire.responses.append(Response(answer(reasoning_content="demo diagnostic")))
    assert models.configure(FLASH, activate=False)["thinkingProbe"] == "confirmed"
    wire.responses.append(Response(answer("", reasoning_content="demo hidden")))
    with pytest.raises(ApiError):
        models.configure(FLASH, activate=False)
    key = models.configure(FLASH)["modelConfigId"]
    wire.responses.append(Response(answer(None, reasoning_content="demo hidden")))
    with pytest.raises(ModelRequestError) as failed:
        LocalModelGateway().complete(key, PAYLOAD)
    assert failed.value.code == "missing_content" and "demo hidden" not in str(failed.value)


def sse(*deltas, done=True):
    lines = [b": keep-alive\n\n"]
    for delta in deltas:
        lines.append(("data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n").encode())
    if done:
        lines.extend([b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n',
                      b'data: {"choices":[],"usage":{"total_tokens":39}}\n\n', b'data: [DONE]\n\n'])
    return Response(b"".join(lines))


def test_stream_safe_deltas_and_usage(config):
    _, models, wire = config
    key = models.configure(FLASH)["modelConfigId"]
    task = model_task_fields(key)
    gateway = LocalModelGateway(task)
    output, calls = [], []
    wire.responses.append(sse({"reasoning_content": "never forwarded"}, {"content": "一"}, {"content": "二"}))
    with full_request(task["modelBinding"], PAYLOAD, lambda: calls.append(1), 2048):
        reply = gateway.stream(key, PAYLOAD, output.append, lambda: False)
    assert reply == {"content": "一二", "usage": {"total_tokens": 39}}
    assert output == ["一", "二"] and calls == [1]
    for response in (sse({"reasoning_content": "private"}), sse({"content": "部分"}, done=False),
                     sse({"content": KEY[:8]}, {"content": KEY[8:]}),
                     sse({"content": KEY[:3]}, {"content": r"\u0065" + KEY[4:]})):
        output.clear()
        wire.responses.append(response)
        with full_request(task["modelBinding"], PAYLOAD, lambda: calls.append(1), 2048), \
                pytest.raises(ModelRequestError):
            gateway.stream(key, PAYLOAD, output.append, lambda: False)
        assert output in ([], ["部分"])
    assert len(calls) == 5
    output.clear()
    wire.responses.append(sse({"content": "先到"}, {"content": "已停止，不应显示"}))
    with full_request(task["modelBinding"], PAYLOAD, lambda: calls.append(1), 2048), \
            pytest.raises(ModelRequestError, match="已停止"):
        gateway.stream(key, PAYLOAD, output.append, lambda: bool(output))
    assert output == ["先到"] and len(calls) == 6
    with full_request(task["modelBinding"], PAYLOAD, lambda: calls.append(1), 2048), \
            pytest.raises(ModelRequestError):
        gateway.stream(key, PAYLOAD, output.append, lambda: True)
    assert len(calls) == 6
    adapters._activate_profile(key, replace(adapters._resolve(key), model="deepseek-v4-pro"))
    with pytest.raises(ModelRequestError):
        gateway.complete(key, PAYLOAD)
