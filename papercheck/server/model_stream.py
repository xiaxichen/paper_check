"""Read bounded OpenAI-compatible server-sent events without forwarding provider envelopes."""
from __future__ import annotations

import json
import socket
import threading
from contextlib import suppress

from .models import unique_json_fields
from .review_diagnostics import ReviewFormatError, first_choice


def watch_stop(sock, stopped):
    """A stalled upstream may be blocked on headers or a line with no newline."""
    finished = threading.Event()

    def interrupt():
        while not finished.wait(.15):
            if stopped():
                with suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
                break

    if isinstance(sock, socket.socket):
        threading.Thread(target=interrupt, daemon=True, name="model-stream-stop").start()
    return finished


def _safe_prefix(value, key):
    """Keep a possible credential prefix private, even when split across deltas."""
    if not key:
        return len(value)
    if key in value:
        raise ReviewFormatError("sensitive")
    # Escaped JSON can encode a credential. Defer that suffix to the same final
    # check as a non-streamed reply. It is never forwarded before validation.
    bare = value.partition("\\")[0]
    start = max(0, len(bare) - len(key) + 1)
    while (i := bare.find(key[0], start)) != -1:
        if key.startswith(bare[i:]):
            return i
        start = i + 1
    return len(bare)


def read_stream(response, limit, key, on_delta, stopped):
    from .adapters import ModelRequestError, _sensitive_reply

    def check():
        if stopped():
            raise ModelRequestError("已停止生成。")

    length = getattr(response, "length", None)
    if isinstance(length, int) and length > limit:
        raise ReviewFormatError("response_too_large")
    remaining = limit
    parts, pending, usage, finish = [], "", {}, None
    while True:
        check()
        line = response.readline(remaining + 1)
        check()
        remaining -= len(line)
        if remaining < 0:
            raise ReviewFormatError("response_too_large")
        if not line:
            if finish is None:
                raise ReviewFormatError("incomplete_response")
            break
        line = line.strip()
        if not line or line.startswith((b":", b"event:", b"id:", b"retry:")):
            continue
        if not line.startswith(b"data:"):
            raise ReviewFormatError("response_invalid")
        chunk = line[5:].strip()
        if chunk == b"[DONE]":
            break
        try:
            data = json.loads(chunk, object_pairs_hook=unique_json_fields)
        except (ValueError, RecursionError):
            raise ReviewFormatError("response_json") from None
        if not isinstance(data, dict) or "error" in data:
            raise ReviewFormatError("response_invalid")
        if isinstance(data.get("usage"), dict):
            usage = data["usage"]
            if data.get("choices") == []:
                continue
        choice = first_choice(data)
        delta = choice.get("delta")
        if not isinstance(delta, dict) or finish is not None or choice.get("index", 0) != 0:
            raise ReviewFormatError("response_invalid")
        if delta.get("refusal") or choice.get("finish_reason") == "content_filter":
            raise ReviewFormatError("filtered")
        finish = choice.get("finish_reason")
        text = delta.get("content")
        if text is None:
            continue
        if not isinstance(text, str):
            raise ReviewFormatError("content_type")
        text.encode("utf-8")
        parts.append(text)
        pending += text
        take = _safe_prefix(pending, key)
        if take:
            on_delta(pending[:take])
            pending = pending[take:]
    check()
    text = "".join(parts)
    if _sensitive_reply(text, key, False):
        raise ReviewFormatError("sensitive")
    if pending:
        on_delta(pending)
    # The shared final-message validator handles truncation, empty content
    # (including reasoning-only responses), and usage field selection.
    return {"choices": [{"message": {"content": text}, "finish_reason": finish}], "usage": usage}
