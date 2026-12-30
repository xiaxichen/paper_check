"""DSH 适配点与本机 Chat Completions 连接。任务保存模型标识和展示信息。"""

from __future__ import annotations

import base64
import hashlib
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import threading
import uuid
from abc import ABC, abstractmethod
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from . import diagnostic_log as diag
from .models import unique_json_fields
from .pdf_png import validate_pdf_png
from .review_diagnostics import ReviewFormatError, diagnostic, first_choice, read_model_reply


# Official Chat Completions model IDs, including Flash's two legacy aliases.
_PDF_MODELS = frozenset({"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-flash-vision-exp"})
_THINKING_MODELS = _PDF_MODELS | {"deepseek-v4-pro"}
_THINKING_REJECTED = "模型服务拒绝了思考参数。请在模型设置中核对服务地址、模型名称和思考模式后重试。"


def _flash_target(host: str, model: str) -> bool:
    return (isinstance(host, str) and host.lower() in {"api.deepseek.com", "api.deepseek.com:443"}
            and isinstance(model, str) and model in _PDF_MODELS)


class ModelGateway(ABC):
    """个人模型调用适配点。端点、密钥由用户设置管理，不经过本接口传值。"""

    @abstractmethod
    def describe_capability(self, model_config_id: str) -> dict[str, Any]:
        """返回模型名称、图像可用性、预览能力和缺配项（契约第 1 节「读取能力」）。"""

    @abstractmethod
    def complete(self, model_config_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """向已配置端点发送本轮必要材料。关闭外部检索。"""


class ToolPermissionBroker(ABC):
    """审稿任务工具权限适配点：只读本稿材料、无外查、无越权路径（AI01 清单）。"""

    @abstractmethod
    def permission_snapshot(self, task_id: str) -> dict[str, Any]:
        """返回本任务运行期权限快照，供 QA 与 AI01 预设清单核对。"""


class SubtaskDispatcher(ABC):
    """子任务分派适配点：检查单元分派与回执（BE06/AI08 使用）。"""

    @abstractmethod
    def execute(self, role, assignments, worker, call_limit=None):
        """按当前任务与稿件版本分派分组，按输入顺序汇合回执。"""


@dataclass(frozen=True)
class _Profile:
    endpoint: str = field(repr=False)
    model: str
    key: str = field(repr=False)
    remote: bool
    verified: bool = False
    thinking: bool | None = None
    probe: str = "untested"

    @property
    def host(self) -> str:
        url = urlsplit(self.endpoint)
        name = url.hostname or ""
        if ":" in name:
            name = f"[{name}]"
        return f"{name}:{url.port}" if url.port else name

    @property
    def binding(self) -> str:
        return hashlib.sha256((self.endpoint + "\n" + self.model).encode()).hexdigest()

    @property
    def thinking_endpoint(self) -> bool:
        url = urlsplit(self.endpoint)
        return (url.scheme == "https" and url.netloc.lower() in {"api.deepseek.com", "api.deepseek.com:443"}
                and url.path in {"/chat/completions", "/v1/chat/completions"}
                and not url.query and not url.fragment)

    @property
    def thinking_mode(self) -> str:
        if not self.thinking_endpoint or self.model not in _THINKING_MODELS:
            return "service"
        return "disabled" if self.thinking is False else "enabled"

    def thinking_fields(self) -> dict:
        return {"thinkingMode": self.thinking_mode, "thinkingSupported": self.thinking_mode != "service",
                "thinkingEndpoint": self.thinking_endpoint, "thinkingProbe": self.probe,
                **({"thinking": self.thinking} if self.thinking is not None else {})}

    @property
    def image_supported(self) -> bool:
        """Only a verified personal profile at the exact official Chat endpoint."""
        url = urlsplit(self.endpoint)
        return (self.verified is True and self.remote and bool(self.key)
                and url.scheme == "https" and _flash_target(url.netloc, self.model)
                and url.path in {"/chat/completions", "/v1/chat/completions"}
                and not url.query and not url.fragment)


_profiles: dict[str, _Profile] = {}
_profiles_lock = threading.Lock()
_RESPONSE_LIMIT = 1024 * 1024
_TIMEOUT_SECONDS = 45
_PDF_TIMEOUT_SECONDS = 180


class ModelRequestError(RuntimeError):
    """只包含可展示的错误摘要，不透传供应商响应、请求或凭据。"""

    def __init__(self, message: str, *, usage=None):
        super().__init__(message)
        self.usage = _usage(usage)

    @property
    def code(self) -> str:
        if str(self) == _THINKING_REJECTED:
            return "thinking_rejected"
        return diagnostic(str(self))["code"]


def _usage(values):
    return {key: values[key] for key in ("prompt_tokens", "completion_tokens", "total_tokens")
            if isinstance(values, dict) and type(values.get(key)) is int and 0 <= values[key] <= 2**53 - 1}


def _thinking_refused(response, request) -> bool:
    """Classify only an explicit parameter rejection. Never expose the provider body."""
    if "thinking" not in request or response.status not in (400, 422):
        return False
    try:
        raw = response.read(16384)
        return isinstance(raw, bytes) and bool(re.search(rb"\bthinking\b", raw, re.I))
    except (OSError, http.client.HTTPException, ValueError):
        return False


def _sensitive_reply(text: str, key: str, pdf_vision: bool) -> bool:
    # The content field can contain another JSON document. Check escaped
    # ASCII as well, before any quotation or reason from that document is used.
    def sensitive(value: str) -> bool:
        return (bool(key) and key in value) or (pdf_vision and "data:image/" in value.lower())

    if sensitive(text):
        return True
    if "\\" not in text or not (key or pdf_vision):
        return False
    decoded = re.sub(r'\\(u[0-9a-fA-F]{4}|[\\/"])',
                     lambda m: chr(int(m[1][1:], 16)) if m[1][0] == "u" else m[1], text)
    return sensitive(decoded)


def _profile(endpoint: str, model: str, key: str) -> _Profile:
    if any(not isinstance(x, str) for x in (endpoint, model, key)):
        raise ValueError("请检查模型配置字段。")
    endpoint, model, key = endpoint.strip(), model.strip(), key.strip()
    if not model or len(model) > 256 or not model.isprintable():
        raise ValueError("请填写有效模型名称。")
    if len(endpoint) > 2048 or not endpoint.isascii() or not endpoint.isprintable() or any(
        x in endpoint for x in (" ", "@", "?", "#", "\\")
    ):
        raise ValueError("模型地址应为服务基础地址，密钥请单独填写。")
    try:
        parts = urlsplit(endpoint)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        raise ValueError("请检查模型地址和端口。") from None
    if not host or port == 0 or parts.scheme not in {"http", "https"}:
        raise ValueError("请检查模型地址和端口。")
    if key and (key == model or len(key) >= 8 and (key in model or key.lower() in host.lower())):
        raise ValueError("请分别填写服务地址、模型名与密钥。")
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host == "localhost"
    if not local and parts.scheme != "https":
        raise ValueError("远程模型服务请使用 HTTPS。")
    if (not local and not key) or len(key) > 8192 or any(not 33 <= ord(c) <= 126 for c in key):
        raise ValueError("请检查模型密钥。")
    path = parts.path.rstrip("/") or "/v1"
    if not path.endswith("/chat/completions"):
        path += "/chat/completions"
    if path.startswith("//"):
        raise ValueError("请检查模型地址路径。")
    return _Profile(parts._replace(path=path).geturl(), model, key, not local)


def model_binding(config_id: str) -> str:
    """Pin the destination and model of an opted-in job, without retaining any key."""
    try:
        profile = _resolve(config_id)
    except ValueError:
        return ""
    return profile.binding if profile else ""


def model_task_fields(config_id: str, *, require_verified: bool = False, pdf_vision: bool = False,
                      inherit: dict | None = None) -> dict:
    """Capture one immutable profile for both the destination pin and display name.

    Only a successfully activated personal configuration can authorize a new
    recheck. Legacy server environment settings keep their hosts private.
    """
    try:
        profile = _resolve(config_id)
    except ValueError:
        profile = None
    if require_verified and (not profile or not profile.verified):
        raise ValueError("请先选择并验证本轮要使用的 AI 模型。")
    if type(pdf_vision) is not bool or (pdf_vision and (not profile or not profile.image_supported)):
        raise ValueError("PDF 图文审查需要已验证的 DeepSeek 官方 Flash 配置。")
    if not profile:
        if inherit is not None:
            raise ValueError("补查需重新选用原轮模型。")
        return {"modelBinding": ""}
    mode = profile.thinking_mode
    if inherit is not None:
        original = inherit.get("thinkingMode")
        if inherit.get("modelBinding") != profile.binding or original not in ("enabled", "disabled", "service"):
            raise ValueError("请核对原轮模型及思考设置。原设置未记录时，请另开一轮审查。")
        if mode == "service" and original != "service":
            raise ValueError("当前模型未确认支持原轮思考设置，请核对模型设置。")
        mode = original
    return {
        "modelBinding": profile.binding,
        "thinkingMode": mode,
        **({"pdfVision": True} if pdf_vision else {}),
        "modelIdentity": {
            "model": profile.model,
            "host": profile.host if config_id != "server-env" else "",
            "remote": profile.remote,
        },
    }


def verified_model_matches(task: dict) -> bool:
    """The selection can expire while a snapshot is copied or queued."""
    vision = task.get("pdfVision", False)
    if vision and task.get("format") != "pdf":
        return False
    try:
        current = model_task_fields(task.get("modelConfigId"), require_verified=True, pdf_vision=vision)
    except ValueError:
        return False
    return current["modelBinding"] == task.get("modelBinding")


def register_session_model(endpoint: str, model: str, api_key: str) -> str:
    """只在本进程内保存配置。每次注册分配新 ID，避免改变旧任务的发送目标。"""
    profile = _profile(endpoint, model, api_key)
    model_id = "session-" + uuid.uuid4().hex
    _activate_profile(model_id, profile)
    return model_id


def _activate_profile(model_id: str, profile: _Profile) -> None:
    with _profiles_lock:
        if len(_profiles) >= 64 and model_id not in _profiles:
            _profiles.pop(next(iter(_profiles)))
        _profiles[model_id] = profile


def _forget_profile(model_id: str) -> None:
    with _profiles_lock:
        _profiles.pop(model_id, None)


def _resolve(model_config_id: str) -> _Profile | None:
    if model_config_id == "server-env":
        return _profile(
            os.getenv("PAPERCHECK_BASE_URL", ""),
            os.getenv("PAPERCHECK_MODEL", ""),
            os.getenv("PAPERCHECK_API_KEY", ""),
        )
    if isinstance(model_config_id, str) and model_config_id.startswith("session-"):
        with _profiles_lock:
            return _profiles.get(model_config_id)
    return None


# A pinned envelope is scoped to the current worker and to a single destination.
# Legacy calls continue through the original broker and its original limits.
_FULL_REQUEST = ContextVar("papercheck_full_request", default=None)


@contextmanager
def full_request(binding, payload, on_send, output_tokens):
    signature = hashlib.sha256(json.dumps(payload, ensure_ascii=False).encode()).digest()
    token = _FULL_REQUEST.set((binding, signature, on_send, output_tokens))
    try:
        yield
    finally:
        _FULL_REQUEST.reset(token)


class LocalModelGateway(ModelGateway):
    """显式选定会话配置或 server-env 时才使用该端点。"""

    def __init__(self, task: dict | None = None):
        # Copy the two scalar values once, including in worker threads. A later
        # profile edit affects new rounds only, even when the profile ID is reused.
        self._binding = None if task is None else task.get("modelBinding", "")
        self._mode = None if task is None else task.get("thinkingMode", "service")

    def describe_capability(self, model_config_id: str, *, include_host: bool = False) -> dict[str, Any]:
        note = "请先在模型设置中选用 AI 模型，再开始审查。"
        missing = ["endpoint", "apiKey", "model"]
        try:
            profile = _resolve(model_config_id)
        except ValueError as exc:
            profile = None
            note = str(exc)
        if profile:
            note = ("此模型支持 PDF 图文审查，选用后会发送当前 PDF 各页图像与已选文字。"
                    if profile.image_supported else "文本模型已配置，连通性以本轮实际调用为准。")
            missing = []
        elif isinstance(model_config_id, str) and model_config_id.startswith("session-"):
            note = "本次模型配置已失效，请重新配置。"
        return {
            "modelConfigId": model_config_id,
            "configured": bool(profile),
            "model": profile.model if profile else "",
            **({"host": profile.host if profile else ""} if include_host else {}),
            "remote": bool(profile and profile.remote),
            "imageSupported": bool(profile and profile.image_supported),
            **(profile.thinking_fields() if profile else {}),
            "missing": missing,
            "note": note,
        }

    def _configured_profile(self, model_config_id: str) -> _Profile:
        try:
            profile = _resolve(model_config_id)
        except ValueError:
            profile = None
        if not profile:
            raise ModelRequestError("模型配置未就绪，请重新配置。")
        if self._binding is not None and (
                profile.binding != self._binding or self._mode not in ("enabled", "disabled", "service")
                or (self._mode != "service" and profile.thinking_mode == "service")):
            raise ModelRequestError("模型身份变更，请核对原轮模型及思考设置。")
        pinned = _FULL_REQUEST.get()
        if pinned and profile.binding != pinned[0]:
            raise ModelRequestError("模型身份变更")
        return profile

    def _request_options(self, profile, tokens, *, structured=True):
        mode = self._mode or profile.thinking_mode
        if mode == "service":
            return {}
        options = {"thinking": {"type": mode}, "max_tokens": tokens}
        if structured:
            options["response_format"] = {"type": "json_object"}
        if mode == "disabled":
            options["temperature"] = 0
        return options

    def complete(self, model_config_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        LocalToolPermissionBroker.check_inference(payload)
        profile = self._configured_profile(model_config_id)
        pinned = _FULL_REQUEST.get()
        request = {
            "model": profile.model,
            "messages": payload["messages"],
            "stream": False,
        }
        request.update(self._request_options(profile, pinned[3] if pinned else 8192))
        with diag.context(profileRef=diag.ref(model_config_id)):
            return self._post(profile, request, _PDF_TIMEOUT_SECONDS if pinned else _TIMEOUT_SECONDS)

    def stream(self, model_config_id, payload, on_delta, stopped):
        """One pinned conversation request, with final answer deltas only."""
        LocalToolPermissionBroker.check_inference(payload)
        profile = self._configured_profile(model_config_id)
        pinned = _FULL_REQUEST.get()
        if not pinned or not callable(stopped) or not callable(on_delta):
            raise ModelRequestError("请从本轮意见开启查证对话。")
        if stopped():
            raise ModelRequestError("已停止生成。")
        request = {"model": profile.model, "messages": payload["messages"], "stream": True,
                   **self._request_options(profile, pinned[3], structured=False)}
        if "thinking" in request:
            request["stream_options"] = {"include_usage": True}
        with diag.context(profileRef=diag.ref(model_config_id)):
            return self._post(profile, request, _PDF_TIMEOUT_SECONDS, stream=(on_delta, stopped))

    def complete_pdf(self, model_config_id: str, payload: dict[str, Any], images: list[bytes],
                     *, thinking: bool | None = None, effort: str | None = None) -> dict[str, Any]:
        """Use the round switch and the model's own effort for every image.

        The legacy keyword arguments remain accepted for existing callers.
        Neither can override the frozen profile or set an inference strength.
        """
        LocalToolPermissionBroker.check_inference(payload)
        profile = self._configured_profile(model_config_id)
        if not profile.image_supported:
            raise ModelRequestError("当前配置未验证 PDF 图文审查能力，未发送图片。")
        if ((thinking is not None and type(thinking) is not bool)
                or type(images) is not list or not 1 <= len(images) <= 3):
            raise ModelRequestError("PDF 图文审查每次需要 1 至 3 张本机生成的 PNG。")
        system, user = payload["messages"]
        parts = [{"type": "text", "text": user["content"]}]
        for image in tuple(images):
            try:
                validate_pdf_png(image)
            except ValueError:
                raise ModelRequestError("PDF 页图格式或大小无效，未发送图片。") from None
            data_url = "data:image/png;base64," + base64.b64encode(image).decode("ascii")
            parts.append({"type": "image_url", "image_url": {"url": data_url}})
        # Legacy callers may still pass the page heuristic. The round/profile
        # always takes precedence, including for pages without charts.
        enabled = (self._mode or profile.thinking_mode) == "enabled"
        pinned = _FULL_REQUEST.get()
        budget = max(24576, pinned[3] if pinned else 0) if enabled else 8192
        request = {
            "model": profile.model,
            "messages": [{"role": "system", "content": system["content"]}, {"role": "user", "content": parts}],
            "stream": False,
            **self._request_options(profile, budget),
        }
        with diag.context(profileRef=diag.ref(model_config_id), imageCount=len(images)):
            return self._post(profile, request, _PDF_TIMEOUT_SECONDS, pdf_vision=True)

    @staticmethod
    def _post(profile: _Profile, request: dict, timeout: int, *, pdf_vision: bool = False, stream=None) -> dict:
        stage = "model.vision" if pdf_vision else "model.text"
        with diag.step(stage, **diag.target(profile), timeoutMs=timeout*1000, hasKey=bool(profile.key)) as info:
            try:
                return LocalModelGateway._exchange(profile, request, timeout, pdf_vision, info, stream)
            except ModelRequestError as exc:
                info["code"] = exc.code
                raise

    @staticmethod
    def _exchange(profile: _Profile, request: dict, timeout: int, pdf_vision: bool, info: dict, stream=None) -> dict:
        url = urlsplit(profile.endpoint)
        # 直接连接指定主机，不读取系统代理，不跟随重定向。
        connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
        headers = {"Content-Type": "application/json",
                   "Accept": "text/event-stream, application/json" if stream else "application/json"}
        if profile.key:
            headers["Authorization"] = "Bearer " + profile.key
        conn = None
        watcher = None
        usage = {}
        try:
            body = json.dumps(request, ensure_ascii=False).encode("utf-8")
            info["phase"] = "connect"
            conn = connection(url.hostname, url.port, timeout=timeout)
            # http.client also opens the underlying socket lazily during request().
            info["phase"] = "send"
            if stream and stream[1]():
                raise ModelRequestError("已停止生成。")
            conn.request("POST", url.path, body=body, headers=headers)
            if pinned := _FULL_REQUEST.get():
                pinned[2]()
            if stream:
                from .model_stream import watch_stop
                watcher = watch_stop(getattr(conn, "sock", None), stream[1])
            info["phase"] = "headers"
            response = conn.getresponse()
            info["upstreamStatus"] = int(response.status)
            if not 200 <= response.status < 300:
                if _thinking_refused(response, request):
                    raise ModelRequestError(_THINKING_REJECTED)
                raise ModelRequestError(f"模型服务返回 HTTP {int(response.status)}。")
            info["phase"] = "read"
            if stream and "text/event-stream" in str(response.getheader("Content-Type", "")).lower():
                from .model_stream import read_stream
                reply = read_stream(response, _RESPONSE_LIMIT, profile.key, *stream)
                stream = None  # All safe deltas have already been emitted.
            else:
                reply = read_model_reply(response, _RESPONSE_LIMIT)
            info["phase"] = "validate"
            # Even a truncated answer can carry valid metering. Record just the
            # integer counters, before validating the generated text.
            usage = _usage(reply.get("usage"))
            info.update(usage)
            choice = first_choice(reply)
            finish = choice.get("finish_reason")
            if finish in ("length", "max_tokens", "max_output_tokens"):
                raise ReviewFormatError("truncated")
            if finish == "content_filter":
                raise ReviewFormatError("filtered")
            if finish not in (None, "stop"):
                raise ReviewFormatError("incomplete")
            message = choice.get("message")
            if not isinstance(message, dict):
                raise ReviewFormatError("missing_message")
            if message.get("refusal"):
                raise ReviewFormatError("filtered")
            text = message.get("content")
            if text is None:
                raise ReviewFormatError("missing_content")
            if not isinstance(text, str):
                raise ReviewFormatError("content_type")
            if not text.strip().removeprefix("\ufeff").strip():
                raise ReviewFormatError("empty_text")
            if _sensitive_reply(text, profile.key, pdf_vision):
                raise ReviewFormatError("sensitive")
            if stream:
                if stream[1]():
                    raise ModelRequestError("已停止生成。")
                stream[0](text)
            return {"content": text, **({"usage": usage} if usage else {})}
        except ReviewFormatError as exc:
            if exc.code in ("response_json", "response_invalid") and info["phase"] == "read":
                info["phase"] = "decode"
            raise ModelRequestError(str(exc), usage=usage) from None
        except TimeoutError:
            raise ModelRequestError("模型服务请求超时。") from None
        except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
                http.client.RemoteDisconnected, http.client.IncompleteRead):
            if stream and stream[1]():
                raise ModelRequestError("已停止生成。") from None
            raise ModelRequestError(diagnostic("disconnected")["title"]) from None
        except (OSError, http.client.HTTPException) as exc:
            if stream and stream[1]():
                raise ModelRequestError("已停止生成。") from None
            if info.get("phase") == "send" and isinstance(exc, (socket.gaierror, ssl.SSLError, ConnectionRefusedError)):
                info["phase"] = "connect"
            raise ModelRequestError("模型服务连接失败。") from None
        except (ValueError, KeyError, IndexError, TypeError, RecursionError, AttributeError):
            raise ModelRequestError("模型服务返回格式异常。") from None
        finally:
            if watcher:
                watcher.set()
            if conn is not None:
                with suppress(OSError, http.client.HTTPException):
                    conn.close()


_ACTIVE_MATERIALS = ContextVar("papercheck_materials", default=())


class LocalToolPermissionBroker(ToolPermissionBroker):
    @staticmethod
    @contextmanager
    def selected_rows(context):
        """Pin exact local rows to this chapter on this request's worker thread."""
        rows=[]
        for key,(unit,excerpt) in context.items():
            if not key.startswith("M"):
                continue
            if (not re.fullmatch(r"M[1-9][0-9]{0,2}R[1-9][0-9]{0,4}",key)
                    or unit.kind != "material" or unit.text != excerpt
                    or not re.fullmatch(r"mat-[a-f0-9]{32}",unit.unit_id)):
                raise ModelRequestError("本批佐证和本机摘录不一致，请重新核对。")
            rows.append((key,key.split("R",1)[0],excerpt))
        if len(rows)>12 or any(len(r[2])>800 for r in rows) or sum(len(r[2]) for r in rows)>2800:
            raise ModelRequestError("本批佐证摘录已达上限。")
        token = _ACTIVE_MATERIALS.set(tuple(rows))
        try:
            yield
        finally:
            _ACTIVE_MATERIALS.reset(token)

    def permission_snapshot(self, task_id: str, *, pdf_vision: bool = False) -> dict[str, Any]:
        fields = ["units", "context"]
        if pdf_vision is True:
            fields.append("pdfPagePng")
        return {"taskId":task_id,"policy":"readonly-current-document","enforced":True,
                "allowedTools":[],"externalSearch":False,"inferenceFields":fields}

    @staticmethod
    def check_inference(payload):
        """Only the fixed two-message, text-and-local-ID review envelope may leave the kernel."""
        failure = "本次材料超出报告及已选佐证范围，未向模型提交。"
        if not isinstance(payload,dict) or set(payload)!={"messages"}:
            raise ModelRequestError(failure)
        messages=payload["messages"]
        if not isinstance(messages,list) or len(messages)!=2:
            raise ModelRequestError(failure)
        for message,role in zip(messages,("system","user")):
            if (not isinstance(message,dict) or set(message)!={"role","content"}
                    or message["role"]!=role or not isinstance(message["content"],str)):
                raise ModelRequestError(failure)
        if pinned := _FULL_REQUEST.get():
            raw = json.dumps(payload, ensure_ascii=False).encode()
            if len(raw) > 8*1024*1024 or hashlib.sha256(raw).digest() != pinned[1]:
                raise ModelRequestError(failure)
            return
        try:
            body=json.loads(messages[-1]["content"], object_pairs_hook=unique_json_fields)
            if not isinstance(body,dict) or set(body)-{"units","context"} or not body.get("units"):
                raise ValueError()
            for key,limit,count in (("units",12000,100),("context",1800,8)):
                rows=body.get(key,[])
                if not isinstance(rows,list):
                    raise ValueError()
                allowed = _ACTIVE_MATERIALS.get() if key=="context" else ()
                if len(rows)>count+len(allowed):
                    raise ValueError()
                if allowed:
                    # Existing in-report context stays within its own 1,800/8 cap.
                    # Added material rows match the locally pinned order and content.
                    boundary = len(rows)-len(allowed)
                    if boundary<0 or rows[boundary:]!=[
                            {"id":rid,"file":fid,"text":excerpt} for rid,fid,excerpt in allowed]:
                        raise ValueError()
                    rows=rows[:boundary]
                total=0
                for row in rows:
                    if (not isinstance(row,dict) or set(row)!={"id","text"} or not isinstance(row["text"],str)
                            or not isinstance(row["id"],str) or not row["id"].startswith("U")
                            or not row["id"][1:].isdecimal()):
                        raise ValueError()
                    total+=len(row["text"])
                if total>limit:
                    raise ValueError()
        except (ValueError,TypeError,RecursionError):
            raise ModelRequestError(failure) from None
