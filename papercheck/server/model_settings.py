"""Saved model selections. Keyed profiles use macOS Keychain or user-scoped Windows DPAPI.

The settings index records a random account ID and display metadata. Only
keyless loopback models store their full address there. Reading a password
requires a specific saved account in this store and an explicit selection.
"""
from __future__ import annotations

import ctypes as ct
from contextlib import contextmanager, suppress
from dataclasses import replace
import http.client
import json
import os
from pathlib import Path
import re
import socket
import ssl
import sys
import threading
import uuid
from urllib.parse import urlsplit

from .adapters import (LocalModelGateway, _THINKING_MODELS, _THINKING_REJECTED, _activate_profile,
                       _flash_target, _forget_profile, _profile, _resolve, _thinking_refused)
from .models import ApiError, ErrorCode
from .review_diagnostics import ReviewFormatError, connection_error, first_choice, read_model_reply
from .store import atomic_write_json, read_json
from .local_files import WINDOWS, local_path, publish_file, reading, remove_owned
from . import diagnostic_log as diag, win_credentials

_ACCOUNT = re.compile(r"session-[0-9a-f]{32}")
_SERVICE = b"local.papercheck.review.v1"
_LOCK = threading.RLock()
_REQUEST_TIMEOUT = 12
_RESPONSE_LIMIT = 1024 * 1024


class _MissingCredential(ApiError):
    """A missing account is distinct from a locked or unavailable store."""


def _unavailable(*, missing=False, os_status=None):
    error = _MissingCredential if missing else ApiError
    problem = error(ErrorCode.INVALID_REQUEST,
                    "本机凭据存储不可用或尚未解锁。可取消“记住此模型”，仅在本次运行中使用。", 409)
    if os_status:
        problem.os_status = os_status
    return problem


class WindowsCredentials:
    """每个随机标识对应一份当前用户密文，目录继承桌面数据区的私有 ACL。"""

    def __init__(self, root: Path):
        self.folder = root / "credentials"

    @contextmanager
    def _entry(self, model_id):
        if not isinstance(model_id, str) or not _ACCOUNT.fullmatch(model_id):
            raise _unavailable()
        try:
            path = local_path(self.folder / (model_id + ".dpapi"), fixed=True)
            yield path, _SERVICE + b"\x00" + model_id.encode("ascii")
        except FileNotFoundError:
            raise _unavailable(missing=True) from None
        except (OSError, ApiError, ValueError, AttributeError, ct.ArgumentError):
            raise _unavailable() from None

    def add(self, model_id, secret):
        with self._entry(model_id) as (path, account):
            sealed = win_credentials.transform(secret, account)
            publish_file(path, lambda stream: stream.write(sealed))

    def read(self, model_id):
        with self._entry(model_id) as (path, account), reading(path) as stream:
            if os.fstat(stream.fileno()).st_nlink != 1:
                raise _unavailable()
            sealed = stream.read(win_credentials.MAX_BLOB + 1)
            return win_credentials.transform(sealed, account, decrypt=True)

    def delete(self, model_id):
        with self._entry(model_id) as (path, _):
            try:
                identity = path.lstat()
            except FileNotFoundError:
                return
            remove_owned(path, identity)
            if os.path.lexists(path):
                raise _unavailable()


class Keychain:
    """Generic password entries scoped to the PaperCheck service and an opaque account."""

    def __init__(self, reference=None):
        self.reference = reference

    def _load(self):
        if sys.platform != "darwin":
            raise _unavailable()
        try:
            security = ct.CDLL("/System/Library/Frameworks/Security.framework/Security")
            cf = ct.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        except OSError:
            raise _unavailable() from None
        ref = ct.c_void_p
        str_arg = ct.c_char_p
        n = ct.c_uint32
        prefix = [ref, n, str_arg, n, str_arg]
        security.SecKeychainAddGenericPassword.argtypes = prefix + [n, str_arg, ct.POINTER(ref)]
        security.SecKeychainFindGenericPassword.argtypes = prefix + [
            ct.POINTER(n), ct.POINTER(ref), ct.POINTER(ref)]
        security.SecKeychainItemFreeContent.argtypes = [ref, ref]
        security.SecKeychainItemDelete.argtypes = [ref]
        cf.CFRelease.argtypes = [ref]
        cf.CFRelease.restype = None
        return security, cf

    def _args(self, model_id):
        if not _ACCOUNT.fullmatch(model_id):
            raise _unavailable()
        account = model_id.encode("ascii")
        return self.reference, len(_SERVICE), _SERVICE, len(account), account

    def add(self, model_id, secret):
        sec, _ = self._load()
        status = sec.SecKeychainAddGenericPassword(*self._args(model_id), len(secret), secret, None)
        if status:
            raise _unavailable(os_status=status)

    def read(self, model_id):
        sec, _ = self._load()
        data, size = ct.c_void_p(), ct.c_uint32()
        status = sec.SecKeychainFindGenericPassword(*self._args(model_id), ct.byref(size), ct.byref(data), None)
        if status or not data.value:
            raise _unavailable(missing=status == -25300, os_status=status)
        try:
            return ct.string_at(data, size.value)
        finally:
            sec.SecKeychainItemFreeContent(None, data)

    def delete(self, model_id):
        sec, cf = self._load()
        item = ct.c_void_p()
        status = sec.SecKeychainFindGenericPassword(*self._args(model_id), None, None, ct.byref(item))
        if status == -25300:  # The owner may already have removed it in Keychain Access.
            return
        if status or not item.value:
            raise _unavailable(os_status=status)
        try:
            status = sec.SecKeychainItemDelete(item)
            if status:
                raise _unavailable(os_status=status)
        finally:
            cf.CFRelease(item)


def _request_error(verb, info, code):
    info["code"] = code
    label = "读取模型列表时，" if verb == "GET" else "测试模型回复时，"
    return ApiError(ErrorCode.INVALID_REQUEST, label + connection_error(code))


def _model_request(profile, verb):
    """One bounded metadata request or explicit connection probe. No redirects or draft data."""
    catalog = verb == "GET"
    stage = "model.catalog" if catalog else "model.probe"
    with diag.step(stage, timeoutMs=1000 * _REQUEST_TIMEOUT, hasKey=bool(profile.key),
                   **diag.target(profile)) as info:
        try:
            return _send_profile_request(profile, verb, info)
        except (OSError, http.client.HTTPException, ValueError, TypeError, RecursionError, AttributeError) as exc:
            if isinstance(exc, ReviewFormatError):
                code = exc.code
                if code == "response_json":
                    info["phase"] = "decode"
            elif isinstance(exc, TimeoutError):
                code = "timeout"
            elif isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
                                  http.client.RemoteDisconnected, http.client.IncompleteRead)):
                code = "disconnected"
            elif isinstance(exc, (OSError, http.client.HTTPException)):
                # http.client connects lazily during request().
                if info["phase"] == "send" and isinstance(exc, (socket.gaierror, ssl.SSLError, ConnectionRefusedError)):
                    info["phase"] = "connect"
                code = "connection"
            else:
                code = "response_invalid"
            raise _request_error(verb, info, code) from None


def _send_profile_request(profile, verb, info):
    """Report only fixed phase names, status codes and catalog statistics."""
    info["phase"] = "connect"
    url = urlsplit(profile.endpoint)
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    headers = {"Accept": "application/json"}
    if profile.key:
        headers["Authorization"] = "Bearer " + profile.key
    conn = None
    try:
        conn = connection(url.hostname, url.port, timeout=_REQUEST_TIMEOUT)
        info["phase"] = "send"
        if verb == "GET":
            conn.request("GET", url.path.removesuffix("/chat/completions") + "/models", headers=headers)
        elif verb == "POST":
            sample = {"model": profile.model, "messages": [{"role": "user", "content": "Reply OK."}],
                      "stream": False, "max_tokens": 8}
            if profile.thinking_mode != "service":
                sample["thinking"] = {"type": profile.thinking_mode}
                if profile.thinking_mode == "enabled":
                    sample["max_tokens"] = 256
            conn.request("POST", url.path, body=json.dumps(sample).encode(),
                         headers={**headers, "Content-Type": "application/json"})
        else:
            raise ValueError()
        info["phase"] = "headers"
        response = conn.getresponse()
        info["upstreamStatus"] = response.status
        if verb == "GET" and response.status in (404, 405, 501):
            info.update(code=f"http_{response.status}", outcome="skipped")
            return None
        if not 200 <= response.status < 300:
            if verb == "POST" and _thinking_refused(response, sample):
                info["code"] = "thinking_rejected"
                raise ApiError(ErrorCode.INVALID_REQUEST, _THINKING_REJECTED + "稿件尚未发送。")
            raise _request_error(verb, info, f"http_{int(response.status)}")
        # Only a complete 2xx catalog (even if unsupported) may fall through
        # to the existing manual probe. A broken transfer is a hard failure.
        info["phase"] = "read"
        reply = read_model_reply(response, _RESPONSE_LIMIT, catalog=verb == "GET")
        info["phase"] = "validate"
        if verb == "GET":
            rows = reply.get("data") if reply else None
            if isinstance(rows, list) and rows:
                info["count"] = len(rows)
                if profile.model != "模型列表":
                    info["modelListed"] = _listed(rows, profile.model)
            else:
                info.update(count=0, outcome="skipped", code="catalog_unavailable")
        else:
            choice = first_choice(reply)
            message = choice.get("message")
            if not isinstance(message, dict):
                raise ReviewFormatError("missing_message")
            if choice.get("finish_reason") not in (None, "stop"):
                raise ReviewFormatError("incomplete")
            if message.get("refusal"):
                raise ReviewFormatError("filtered")
            if not isinstance(message.get("content"), str) or not message["content"].strip():
                raise ReviewFormatError("empty_text")
        return reply
    finally:
        if conn is not None:
            with suppress(OSError, http.client.HTTPException):
                conn.close()


def _listed(rows, model):
    return isinstance(rows, list) and any(
        isinstance(row, dict) and row.get("id") == model for row in rows)


def check_profile(profile):
    """Only explicit connection checks and activation can issue an inference probe."""
    catalog = _model_request(profile, "GET")
    rows = catalog.get("data") if catalog else None
    # Keyed services may publish their catalog before checking inference access.
    if not profile.key and _listed(rows, profile.model):
        return "catalog"
    response = _model_request(profile, "POST")
    if profile.thinking_mode == "service":
        return "connected"
    # A valid final message proves connectivity, not that the mode was honored.
    # Use provider confirmation or positive reasoning evidence, never absence.
    message = first_choice(response)["message"]
    reasoning = message.get("reasoning_content")
    if ((profile.thinking_mode == "enabled" and isinstance(reasoning, str) and reasoning.strip())
            or response.get("thinking") == {"type": profile.thinking_mode}):
        return "confirmed"
    return "sent"


def _probe_note(profile):
    mode = "开启" if profile.thinking_mode == "enabled" else "关闭"
    if profile.probe == "catalog":
        return "已连接并在模型列表中找到所选名称，尚未测试推理。思考模式跟随服务设置。"
    if profile.probe == "confirmed":
        return f"已收到最终答复，服务返回的结果已确认思考模式{mode}。实际审查格式将在送审时核对。"
    if profile.probe == "sent":
        return f"已收到最终答复。已按选择发送思考{mode}参数，服务未单独确认是否生效。"
    return "已连接，思考模式跟随服务设置。实际审查格式将在送审时核对。"


def _catalog_models(profile):
    """A catalog lookup never falls back to inference. Return only safe model IDs."""
    try:
        reply = _model_request(profile, "GET")
    except ApiError as problem:
        raise ApiError(ErrorCode.INVALID_REQUEST, problem.message + "可手动填写模型名称。") from None
    rows = reply.get("data") if reply else None
    models = {}
    key = profile.key.casefold()
    if isinstance(rows, list):
        for row in rows:
            name = row.get("id") if isinstance(row, dict) else None
            if (not isinstance(name, str) or not 1 <= len(name) <= 256
                    or not name.isprintable() or name != name.strip()
                    or name.casefold().startswith("bearer ") or "://" in name
                    or (key and key in name.casefold())):
                continue
            models[name] = None
    if not models:
        raise ApiError(ErrorCode.INVALID_REQUEST, "此服务未提供可用的模型列表，请手动填写模型名称。")
    return list(models)


def _validated_profile(endpoint, model, key, *, source="new"):
    with diag.step("profile.select", source=source, phase="validate") as info:
        try:
            selected = _profile(endpoint, model, key)
        except ValueError as problem:
            info["code"] = "configuration"
            raise ApiError(ErrorCode.INVALID_REQUEST, str(problem)) from None
        info.update(diag.target(selected), hasKey=bool(selected.key))
        return selected


def _matches_host(row, selected):
    host = row.get("host")
    if WINDOWS:
        return host == selected.host
    if host is None or host == "":  # Older macOS profiles have no display host.
        return True
    if not isinstance(host, str):
        return False
    endpoint = urlsplit(selected.endpoint)
    default = ":443" if endpoint.scheme == "https" else ":80"
    actual = selected.host.lower()
    equivalent = actual + default if endpoint.port is None else actual.removesuffix(default)
    return host.lower() in (actual, equivalent)


class SavedModels:
    def __init__(self, store, keychain=None):
        self.path = store.root/"model-profiles.json"
        self.keychain = keychain or (WindowsCredentials(store.root) if WINDOWS else Keychain())
        # These opaque IDs belong to this running service. Credentials stay in
        # the gateway's bounded in-memory cache, never in the settings index.
        self._temporary: set[str] = set()

    def _entries(self):
        with diag.step("profile.index", phase="read") as info:
            try:
                path = local_path(self.path)
                if not path.exists():
                    info.update(outcome="skipped", code="index_missing", count=0)
                    return {}
                if not path.is_file():
                    raise ValueError()
                info["phase"] = "decode"
                entries = read_json(path)
                info["phase"] = "validate"
                if not isinstance(entries, dict):
                    raise ValueError()
                count = 0
                for identifier, row in entries.items():
                    if _ACCOUNT.fullmatch(identifier):
                        if (not isinstance(row, dict) or not isinstance(row.get("model"), str)
                                or ("thinking" in row and type(row["thinking"]) is not bool)):
                            raise ValueError()
                        count += 1
                info["count"] = count
                return entries
            except (OSError, ApiError, ValueError, TypeError, RecursionError):
                info["code"] = "index_invalid"
                raise ApiError(ErrorCode.IO_ERROR, "本机模型配置索引读取失败。请检查已保存的模型设置。", 409) from None

    def has_saved(self) -> bool:
        """Read the public index only. A bad index must not block access to projects."""
        with _LOCK:
            try:
                return any(_ACCOUNT.fullmatch(identifier) for identifier in self._entries())
            except ApiError:
                return False

    def _write_entries(self, entries, info):
        try:
            atomic_write_json(self.path, entries)
        except (OSError, ApiError):
            info["code"] = "index_write_failed"
            raise

    @contextmanager
    def _credential(self, stage, identifier):
        with diag.step(stage, storage="dpapi" if WINDOWS else "keychain",
                       profileRef=diag.ref(identifier)) as info:
            try:
                yield info
            except (_MissingCredential, FileNotFoundError, KeyError):
                info["code"] = "credential_missing"
                raise _unavailable(missing=True) from None
            except (ApiError, OSError, ct.ArgumentError):
                info.setdefault("code", "credential_unavailable")
                raise _unavailable() from None

    def list(self):
        with _LOCK:
            accounts = []
            for identifier, row in self._entries().items():
                if not _ACCOUNT.fullmatch(identifier):
                    continue
                entry = {"modelConfigId": identifier, "model": row["model"], "host": row.get("host", ""),
                         "hasKey": bool(row.get("hasKey")), "remote": row.get("remote", False)}
                # Display hint only. No credential read and no grant of permission.
                # Pre-upgrade rows lack the route hint until explicitly selected.
                active = _resolve(identifier)
                supported = active.image_supported if active else row.get("imageSupported") is True
                if (supported and entry["hasKey"] and entry["remote"] is True
                        and _flash_target(entry["host"], entry["model"])):
                    entry["imageSupported"] = True
                official = (active.thinking_endpoint if active else
                            row.get("thinkingEndpoint", row.get("imageSupported")) is True)
                if (official and entry["hasKey"] and entry["remote"] is True
                        and isinstance(entry["host"], str)
                        and entry["host"].lower() in {"api.deepseek.com", "api.deepseek.com:443"}):
                    entry["thinkingEndpoint"] = True
                    if entry["model"] in _THINKING_MODELS:
                        entry["thinkingSupported"] = True
                        entry["thinkingMode"] = "disabled" if row.get("thinking") is False else "enabled"
                        if "thinking" in row:
                            entry["thinking"] = row["thinking"]
                accounts.append(entry)
            return accounts

    def _select(self, identifier):
        with _LOCK:
            source = "env" if identifier == "server-env" else "temporary" if identifier in self._temporary else "saved"
            with diag.step("profile.select", source=source, profileRef=diag.ref(identifier)) as info:
                if source == "env":
                    info["storage"] = "env"
                    try:
                        selected = _resolve(identifier)
                    except ValueError:
                        info["code"] = "configuration"
                        raise ApiError(ErrorCode.INVALID_REQUEST,"尚未设置服务端模型。请先完成配置。") from None
                elif source == "temporary":
                    info["storage"] = "temporary"
                    selected = _resolve(identifier)
                    if not selected or not selected.verified:
                        self._temporary.discard(identifier)
                        info["code"] = "profile_expired"
                        raise ApiError(ErrorCode.INVALID_REQUEST,"本次临时模型已失效，请重新配置。")
                else:
                    if not _ACCOUNT.fullmatch(identifier):
                        raise ApiError(ErrorCode.INVALID_REQUEST,"请选择有效的模型配置。")
                    row = self._entries().get(identifier)
                    if not row:
                        info["code"] = "profile_missing"
                        raise ApiError(ErrorCode.INVALID_REQUEST,"未找到此模型配置，请重新选择。")
                    selected = self._saved_profile(identifier, row, info)
                info.update(diag.target(selected), hasKey=bool(selected.key), verified=selected.verified)
                return selected

    def _saved_profile(self, identifier, row, info):
        if row.get("hasKey"):
            with self._credential("credential.read", identifier) as credential:
                credential["phase"] = "read"
                stored = self.keychain.read(identifier)
                try:
                    credential["phase"] = "decode"
                    private = json.loads(stored)
                    credential["phase"] = "validate"
                    selected = _profile(private["endpoint"], private["model"], private["key"])
                except (ValueError, KeyError, TypeError, RecursionError):
                    credential["code"] = "credential_invalid"
                    raise _unavailable() from None
        else:
            info["storage"] = "keyless"
            try:
                selected = _profile(row["endpoint"], row["model"], "")
            except (ValueError, KeyError, TypeError):
                info["code"] = "index_invalid"
                raise _unavailable() from None
        info["phase"] = "validate"
        if (selected.model != row["model"] or selected.remote != row.get("remote")
                or bool(selected.key) != bool(row.get("hasKey"))
                or not _matches_host(row, selected)):
            info["code"] = "profile_mismatch"
            raise ApiError(ErrorCode.INVALID_REQUEST,
                           "保存的模型信息与本机凭据中的配置不一致，请核对服务地址和模型名称。稿件尚未发送。", 409)
        return replace(selected, thinking=row.get("thinking"))

    def _personal_selection(self, identifier):
        if not isinstance(identifier, str) or not _ACCOUNT.fullmatch(identifier):
            raise ApiError(ErrorCode.INVALID_REQUEST, "请选择已有的个人 API 配置。")
        with _LOCK:
            return self._select(identifier), identifier in self._temporary

    def _require_current(self, identifier, selection):
        """Called under the settings lock after a network request has completed."""
        profile, temporary = selection
        if temporary:
            available = identifier in self._temporary and _resolve(identifier) is profile
        else:
            row = self._entries().get(identifier)
            available = row is not None
            if available and row.get("thinking") is not profile.thinking:
                raise ApiError(ErrorCode.REQUEST_CONFLICT, "此模型的思考设置已在其他窗口更新，请重开模型设置。", 409)
        if not available:
            with diag.step("profile.select", profileRef=diag.ref(identifier), phase="validate") as info:
                info["code"] = "profile_expired"
                raise ApiError(ErrorCode.INVALID_REQUEST, "所选模型已移除或过期，请重新配置。")

    def catalog(self, body):
        """Use either new endpoint fields or one existing account, never a mixture."""
        selection = None
        if set(body) == {"modelConfigId"}:
            selection = self._personal_selection(body["modelConfigId"])
            profile = selection[0]
        elif "endpoint" in body and not set(body) - {"endpoint", "apiKey"}:
            # The validator expects a model. Use a non-ASCII placeholder so it
            # can never match a credential. GET /models sends no model name.
            profile = _validated_profile(body["endpoint"], "模型列表", body.get("apiKey", ""))
        else:
            raise ApiError(ErrorCode.INVALID_REQUEST, "请填写服务地址或选择一组已有 API 配置。")
        fields = {"source": "new"}
        if selection:
            fields = {"source": "temporary" if selection[1] else "saved",
                      "profileRef": diag.ref(body["modelConfigId"])}
        with diag.context(**fields):
            names = _catalog_models(profile)
        if selection:
            with _LOCK:
                self._require_current(body["modelConfigId"], selection)
        return {"models": names}

    def _new_account(self, selected, remember):
        """Assign an independent ID. A source account never implies consent to persist."""
        identifier = "session-" + uuid.uuid4().hex
        with diag.step("profile.save", profileRef=diag.ref(identifier), remember=remember,
                       **diag.target(selected)) as info:
            if remember:
                self._persist(identifier, selected, info)
            else:
                info.update(storage="temporary", outcome="skipped")
                self._temporary = {key for key in self._temporary if _resolve(key)}
                self._temporary.add(identifier)
        return identifier

    def _persist(self, identifier, selected, info):
        entries = self._entries()
        if identifier in entries:
            raise _unavailable()
        row = {"model": selected.model, "remote": selected.remote, "hasKey": bool(selected.key),
               "host": selected.host}
        if selected.image_supported:
            row["imageSupported"] = True
        if selected.thinking_endpoint:
            row["thinkingEndpoint"] = True
        if selected.thinking is not None:
            row["thinking"] = selected.thinking
        if selected.key:
            secret = json.dumps({"model": selected.model, "key": selected.key,
                                 "endpoint": selected.endpoint}).encode("utf-8")
            with self._credential("credential.write", identifier):
                self.keychain.add(identifier, secret)
        else:
            info["storage"] = "keyless"
            row["endpoint"] = selected.endpoint
        try:
            entries[identifier] = row
            self._write_entries(entries, info)
        except (OSError, ApiError):
            if selected.key:
                with self._credential("credential.delete", identifier):
                    self.keychain.delete(identifier)
            raise _unavailable() from None

    def configure(self, body, *, activate=True):
        identifier = body.get("modelConfigId")
        selection = None
        if "thinking" in body and type(body["thinking"]) is not bool:
            raise ApiError(ErrorCode.INVALID_REQUEST, "请选择开启或关闭思考模式。")
        if "sourceModelConfigId" in body:
            # Check the entire shape before touching private credentials.
            if (set(body) - {"sourceModelConfigId", "model", "remember", "verify", "thinking"}
                    or not isinstance(body.get("remember", False), bool)
                    or body.get("verify", True) is not True):
                raise ApiError(ErrorCode.INVALID_REQUEST, "沿用此 API 时请只填写新模型名称和保存选项。")
            model = body.get("model")
            if not isinstance(model, str) or not model.strip() or len(model) > 256 or not model.isprintable():
                raise ApiError(ErrorCode.INVALID_REQUEST, "请填写有效模型名称。")
            source_id = body["sourceModelConfigId"]
            selection = self._personal_selection(source_id)
            source = selection[0]
            origin = "reuse"
            selected = _validated_profile(source.endpoint, model, source.key, source="reuse")
        elif identifier == "server-env":
            origin = "env"
            selected = self._select(identifier)
        elif identifier:
            source_id = identifier
            selection = self._personal_selection(source_id)
            origin = "temporary" if selection[1] else "saved"
            selected = selection[0]
        else:
            origin = "new"
            selected = _validated_profile(body.get("endpoint", ""), body.get("model", ""), body.get("apiKey", ""))
        if "thinking" in body:
            if selected.thinking_mode == "service" or origin == "env":
                raise ApiError(ErrorCode.INVALID_REQUEST, "此配置的思考模式跟随服务设置，请重新核对模型。")
            selected = replace(selected, thinking=body["thinking"])
        with diag.context(source=origin, profileRef=diag.ref(source_id if selection else identifier)):
            probe = check_profile(selected)
            selected = replace(selected, probe=probe or "untested")
        with _LOCK:
            # Probing may overlap removal. Recheck the original account before
            # creating a second credential, activating it, or reporting success.
            if selection:
                self._require_current(source_id, selection)
            if not activate:
                return {"ok": True, "model": selected.model, "remote": selected.remote,
                        **selected.thinking_fields(), "note": _probe_note(selected)}
            if identifier != "server-env" and not selected.verified:
                selected = replace(selected, verified=True)
            if not identifier:
                identifier = self._new_account(selected, body.get("remember") is True)
            elif origin == "saved" and (selected.thinking_endpoint or "thinking" in body):
                # A preference update touches the public index only. Keep the opaque
                # identifier and the existing credential exactly as they were.
                entries = self._entries()
                row = entries[identifier]
                updated = {**row, "thinkingEndpoint": selected.thinking_endpoint}
                if selected.thinking is not None:
                    updated["thinking"] = selected.thinking
                if row != updated:
                    with diag.step("profile.save", source=origin, profileRef=diag.ref(identifier)) as info:
                        entries[identifier] = updated
                        try:
                            self._write_entries(entries, info)
                        except OSError:
                            raise ApiError(ErrorCode.IO_ERROR, "思考设置保存失败，请检查本机存储后重试。", 409) from None
            with diag.step("profile.activate", source=origin, profileRef=diag.ref(identifier),
                           **diag.target(selected)) as info:
                if identifier != "server-env":
                    _activate_profile(identifier, selected)
                info.update(verified=selected.verified, imageSupported=selected.image_supported)
                return LocalModelGateway().describe_capability(identifier, include_host=True)

    def release(self, model_id):
        """Discard a temporary credential, leaving saved personal profiles intact."""
        if not isinstance(model_id,str) or not _ACCOUNT.fullmatch(model_id):
            raise ApiError(ErrorCode.INVALID_REQUEST,"需要本次临时模型的配置标识。")
        with _LOCK, diag.step("profile.forget", source="temporary", profileRef=diag.ref(model_id)) as info:
            if model_id in self._entries():
                raise ApiError(ErrorCode.INVALID_REQUEST,"已保存的个人配置请在个人设置中管理。",409)
            if model_id in self._temporary:
                self._temporary.remove(model_id)
                _forget_profile(model_id)
            else:
                info["outcome"] = "skipped"
            return {"ok":True}

    def forget(self, model_id):
        if not isinstance(model_id,str) or not _ACCOUNT.fullmatch(model_id):
            raise ApiError(ErrorCode.NOT_FOUND,"没有对应的已保存模型。",404)
        with _LOCK, diag.step("profile.forget", source="saved", profileRef=diag.ref(model_id)) as info:
            entries=self._entries()
            if model_id not in entries:
                info["code"] = "profile_missing"
                raise ApiError(ErrorCode.NOT_FOUND,"没有对应的已保存模型。",404)
            row=entries[model_id]
            # Commit the index first. A failed index write must leave the user's
            # saved credential usable. Repair the row if private deletion fails.
            try:
                self._write_entries({k:v for k,v in entries.items() if k != model_id}, info)
                if row.get("hasKey"):
                    try:
                        with self._credential("credential.delete", model_id):
                            self.keychain.delete(model_id)
                    except (ApiError, OSError):
                        self._write_entries(entries, info)
                        raise
            except OSError:
                raise _unavailable() from None
            _forget_profile(model_id)
            return {"ok":True}
