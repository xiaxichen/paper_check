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
import sys
import threading
import uuid
from urllib.parse import urlsplit

from .adapters import LocalModelGateway, _activate_profile, _flash_target, _forget_profile, _profile, _resolve
from .models import ApiError, ErrorCode
from .review_diagnostics import ReviewFormatError, connection_error, first_choice, read_model_reply
from .store import atomic_write_json, read_json
from .local_files import WINDOWS, local_path, publish_file, reading, remove_owned
from . import win_credentials

_ACCOUNT = re.compile(r"session-[0-9a-f]{32}")
_SERVICE = b"local.papercheck.review.v1"
_LOCK = threading.RLock()
_REQUEST_TIMEOUT = 12
_RESPONSE_LIMIT = 1024 * 1024


def _unavailable():
    return ApiError(ErrorCode.INVALID_REQUEST,
                    "本机凭据存储不可用或尚未解锁。可取消“记住此模型”，仅在本次运行中使用。", 409)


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
        if sec.SecKeychainAddGenericPassword(*self._args(model_id), len(secret), secret, None):
            raise _unavailable()

    def read(self, model_id):
        sec, _ = self._load()
        data, size = ct.c_void_p(), ct.c_uint32()
        status = sec.SecKeychainFindGenericPassword(*self._args(model_id), ct.byref(size), ct.byref(data), None)
        if status or not data.value:
            raise _unavailable()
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
            raise _unavailable()
        try:
            if sec.SecKeychainItemDelete(item):
                raise _unavailable()
        finally:
            cf.CFRelease(item)


def _bad_reply(code="response_invalid"):
    return ApiError(ErrorCode.INVALID_REQUEST, connection_error(code))


def _model_request(profile, verb):
    """One bounded metadata request or explicit connection probe. No redirects or draft data."""
    url = urlsplit(profile.endpoint)
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    headers = {"Accept": "application/json"}
    if profile.key:
        headers["Authorization"] = "Bearer " + profile.key
    conn = None
    try:
        conn = connection(url.hostname, url.port, timeout=_REQUEST_TIMEOUT)
        if verb == "GET":
            conn.request("GET", url.path.removesuffix("/chat/completions") + "/models", headers=headers)
        elif verb == "POST":
            sample = {"model": profile.model, "messages": [{"role": "user", "content": "Reply OK."}],
                      "stream": False, "max_tokens": 8}
            if url.hostname == "api.deepseek.com":
                sample["thinking"] = {"type": "disabled"}
            conn.request("POST", url.path, body=json.dumps(sample).encode(),
                         headers={**headers, "Content-Type": "application/json"})
        else:
            raise ValueError()
        response = conn.getresponse()
        if verb == "GET" and response.status in (404, 405, 501):
            return None
        if not 200 <= response.status < 300:
            raise _bad_reply(f"http_{int(response.status)}")
        # Only a complete 2xx catalog (even if unsupported) may fall through
        # to the existing manual probe. A broken transfer is a hard failure.
        return read_model_reply(response, _RESPONSE_LIMIT, catalog=verb == "GET")
    except ReviewFormatError as exc:
        raise _bad_reply(exc.code) from None
    except TimeoutError:
        raise _bad_reply("timeout") from None
    except (ConnectionResetError, ConnectionAbortedError, BrokenPipeError,
            http.client.RemoteDisconnected, http.client.IncompleteRead):
        raise _bad_reply("disconnected") from None
    except (OSError, http.client.HTTPException):
        raise _bad_reply("connection") from None
    except (ValueError, TypeError, RecursionError, AttributeError):
        raise _bad_reply() from None
    finally:
        if conn is not None:
            with suppress(OSError, http.client.HTTPException):
                conn.close()


def check_profile(profile):
    """Only explicit connection checks and activation can issue an inference probe."""
    catalog = _model_request(profile, "GET")
    rows = catalog.get("data") if catalog else None
    # Keyed services may publish their catalog before checking inference access.
    if not profile.key and isinstance(rows, list) and any(
            isinstance(row, dict) and row.get("id") == profile.model for row in rows):
        return
    # An eight-token probe may finish during reasoning. Check only the
    # envelope here. Every review checks its actual content separately.
    try:
        choice = first_choice(_model_request(profile, "POST"))
    except ReviewFormatError as exc:
        raise _bad_reply(exc.code) from None
    if not isinstance(choice.get("message"), dict):
        raise _bad_reply("missing_message")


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


def _validated_profile(endpoint, model, key):
    try:
        return _profile(endpoint, model, key)
    except ValueError as problem:
        raise ApiError(ErrorCode.INVALID_REQUEST, str(problem)) from None


class SavedModels:
    def __init__(self, store, keychain=None):
        self.path = store.root/"model-profiles.json"
        self.keychain = keychain or (WindowsCredentials(store.root) if WINDOWS else Keychain())
        # These opaque IDs belong to this running service. Credentials stay in
        # the gateway's bounded in-memory cache, never in the settings index.
        self._temporary: set[str] = set()

    def _entries(self):
        return read_json(self.path) if local_path(self.path).is_file() else {}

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
                accounts.append(entry)
            return accounts

    def _select(self, identifier):
        if identifier=="server-env":
            try:
                return _resolve(identifier)
            except ValueError:
                raise ApiError(ErrorCode.INVALID_REQUEST,"尚未设置服务端模型。请先完成配置。") from None
        with _LOCK:
            if not _ACCOUNT.fullmatch(identifier):
                raise ApiError(ErrorCode.INVALID_REQUEST,"请选择有效的模型配置。")
            if identifier in self._temporary:
                active = _resolve(identifier)
                if active and active.verified:
                    return active
                self._temporary.discard(identifier)
                raise ApiError(ErrorCode.INVALID_REQUEST,"本次临时模型已失效，请重新配置。")
            row=self._entries().get(identifier)
            if not row:
                raise ApiError(ErrorCode.INVALID_REQUEST,"未找到此模型配置，请重新选择。")
            if row.get("hasKey"):
                try:
                    private=json.loads(self.keychain.read(identifier))
                    selected=_profile(private["endpoint"],private["model"],private["key"])
                except (ValueError,KeyError,TypeError):
                    raise _unavailable() from None
            else:
                try:
                    selected=_profile(row["endpoint"],row["model"],"")
                except (ValueError,KeyError,TypeError):
                    raise _unavailable() from None
            if (selected.model != row["model"] or selected.remote != row["remote"]
                    or WINDOWS and selected.host != row.get("host")):
                raise _unavailable()
            return selected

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
            available = identifier in self._entries()
        if not available:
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
        names = _catalog_models(profile)
        if selection:
            with _LOCK:
                self._require_current(body["modelConfigId"], selection)
        return {"models": names}

    def _new_account(self, selected, remember):
        """Assign an independent ID. A source account never implies consent to persist."""
        identifier = "session-" + uuid.uuid4().hex
        if not remember:
            self._temporary = {key for key in self._temporary if _resolve(key)}
            self._temporary.add(identifier)
            return identifier
        entries = self._entries()
        if identifier in entries:
            raise _unavailable()
        row = {"model": selected.model, "remote": selected.remote, "hasKey": bool(selected.key),
               "host": selected.host}
        if selected.image_supported:
            row["imageSupported"] = True
        if selected.key:
            secret = json.dumps({"model": selected.model, "key": selected.key,
                                 "endpoint": selected.endpoint}).encode("utf-8")
            self.keychain.add(identifier, secret)
        else:
            row["endpoint"] = selected.endpoint
        try:
            entries[identifier] = row
            atomic_write_json(self.path, entries)
        except (OSError, ApiError):
            if selected.key:
                self.keychain.delete(identifier)
            raise _unavailable() from None
        return identifier

    def configure(self, body, *, activate=True):
        identifier = body.get("modelConfigId")
        selection = None
        if "sourceModelConfigId" in body:
            # Check the entire shape before touching private credentials.
            if (set(body) - {"sourceModelConfigId", "model", "remember", "verify"}
                    or not isinstance(body.get("remember", False), bool)
                    or body.get("verify", True) is not True):
                raise ApiError(ErrorCode.INVALID_REQUEST, "沿用此 API 时请只填写新模型名称和保存选项。")
            model = body.get("model")
            if not isinstance(model, str) or not model.strip() or len(model) > 256 or not model.isprintable():
                raise ApiError(ErrorCode.INVALID_REQUEST, "请填写有效模型名称。")
            source_id = body["sourceModelConfigId"]
            selection = self._personal_selection(source_id)
            source = selection[0]
            selected = _validated_profile(source.endpoint, model, source.key)
        elif identifier == "server-env":
            selected = self._select(identifier)
        elif identifier:
            source_id = identifier
            selection = self._personal_selection(source_id)
            selected = selection[0]
        else:
            selected = _validated_profile(body.get("endpoint", ""), body.get("model", ""), body.get("apiKey", ""))
        check_profile(selected)
        with _LOCK:
            # Probing may overlap removal. Recheck the original account before
            # creating a second credential, activating it, or reporting success.
            if selection:
                self._require_current(source_id, selection)
            if not activate:
                return {"ok": True, "model": selected.model, "remote": selected.remote,
                        "note": "此次仅检查接口连通性，审查格式以实际回复为准。"}
            if identifier != "server-env" and not selected.verified:
                selected = replace(selected, verified=True)
            if not identifier:
                identifier = self._new_account(selected, body.get("remember") is True)
            if identifier != "server-env":
                _activate_profile(identifier, selected)
            return LocalModelGateway().describe_capability(identifier, include_host=True)

    def release(self, model_id):
        """Discard a temporary credential, leaving saved personal profiles intact."""
        if not isinstance(model_id,str) or not _ACCOUNT.fullmatch(model_id):
            raise ApiError(ErrorCode.INVALID_REQUEST,"需要本次临时模型的配置标识。")
        with _LOCK:
            if model_id in self._entries():
                raise ApiError(ErrorCode.INVALID_REQUEST,"已保存的个人配置请在个人设置中管理。",409)
            if model_id in self._temporary:
                self._temporary.remove(model_id)
                _forget_profile(model_id)
            return {"ok":True}

    def forget(self, model_id):
        with _LOCK:
            entries=self._entries()
            if not isinstance(model_id,str) or model_id not in entries:
                raise ApiError(ErrorCode.NOT_FOUND,"没有对应的已保存模型。",404)
            row=entries.pop(model_id)
            if not WINDOWS:
                if row.get("hasKey"):
                    self.keychain.delete(model_id)
                _forget_profile(model_id)
                atomic_write_json(self.path, entries)
                return {"ok": True}
            # Commit the index first. A failed index write must leave the user's
            # saved credential usable. Repair the row if private deletion fails.
            try:
                atomic_write_json(self.path,entries)
                if row.get("hasKey"):
                    try:
                        self.keychain.delete(model_id)
                    except (ApiError, OSError):
                        entries[model_id] = row
                        atomic_write_json(self.path, entries)
                        raise
            except OSError:
                raise _unavailable() from None
            _forget_profile(model_id)
            return {"ok":True}
