"""Bounded, local diagnostics shared by HTTP handlers and review workers.

Only enumerated fields reach the journal. Never attach a general-purpose logging
handler, request objects, provider bodies, arbitrary exception messages or paths.
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import stat
import sys
import threading
import time
from collections import deque
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import __version__
from .local_files import WINDOWS, file_lock, local_path, pin_directory, reading
from .models import ApiError, ErrorCode
from .review_diagnostics import _MESSAGES

MAX_BYTES = 1024 * 1024
FILE_COUNT = 4
_LOCK = threading.RLock()
_SCOPE = ContextVar("papercheck_diagnostics", default=None)
_BASE = Path(__file__).parent
_ACTIONS = frozenset("""
    service.start service.stop service.bind request.invalid health
    model.profiles model.capability model.catalog model.test model.session model.release model.forget
    projects.list projects.create projects.directory projects.history projects.tasks
    materials.preview materials.suggest materials.release materials.current materials.commit
    review.scope review.authorize review.coverage review.create review.upload review.materials review.start review.retry review.recheck
    review.interrupt review.resume review.progress review.results review.evidence review.archive
    review.export review.download review.vision review.skills review.activity
    comparison round.diff office.preview triage.list triage.decide triage.download
    chat.list chat.send chat.events chat.source chat.stop
    review-terms.list review-terms.save review-terms.template review-terms.preview
    trash.list trash.move trash.restore trash.purge
""".split())
_STAGES = frozenset("""
    service request profile.index profile.select profile.check credential.read credential.write credential.delete
    model.catalog model.probe profile.save profile.activate profile.forget
    review.task review.unit review.batch review.pause model.text model.vision
""".split())
_CODES = set(_MESSAGES) | {
    v for k, v in vars(ErrorCode).items() if k.isupper() and isinstance(v, str)
} | set("""
    index_missing index_invalid profile_missing profile_mismatch profile_expired
    credential_missing credential_unavailable credential_invalid catalog_unavailable
    index_write_failed desktop_busy origin_denied desktop_session_required
    dns tls certificate refused reset permission_denied storage_unavailable unknown
""".split())
_ENUMS = {
    "action": _ACTIONS, "stage": _STAGES,
    "outcome": {"started","ok","failed","partial","skipped","cancelled"},
    "method": {"GET","POST","OPTIONS"},
    "mode": {"workspace","desktop","standalone"},
    "platform": {"macOS","Windows","other"},
    "storage": {"keychain","dpapi","keyless","temporary","env"},
    "source": {"new","saved","temporary","reuse","env"},
    "phase": {"connect","send","headers","read","decode","validate"},
    "provider": {"deepseek","loopback","custom"},
    "route": {"v1","standard","custom"},
    "model": {"deepseek-flash","deepseek-v4-pro","deepseek-v4-flash",
              "deepseek-v4-flash-vision-exp","deepseek-chat","deepseek-reasoner","other"},
    "role": {"text","semantic","vision"},
    "status": {"queued","indexing","reviewing","aggregating","interrupted","completed",
               "failed","partial","running","pending","skipped","retry_limit","cancelled"},
    "unit": {"semantic"} | {f"AI{n:02d}" for n in range(2,32)},
    "errorType": set("""
        ApiError ModelRequestError ReviewFormatError ReviewPaused TimeoutError
        SSLCertVerificationError SSLError ConnectionRefusedError ConnectionAbortedError
        ConnectionResetError BrokenPipeError RemoteDisconnected IncompleteRead HTTPException
        gaierror PermissionError FileNotFoundError OSError JSONDecodeError UnicodeDecodeError
        ValueError TypeError KeyError RuntimeError AssertionError AttributeError IndexError
        RecursionError OverflowError other
    """.split()),
    "component": set("""
        app adapters model_settings win_credentials store local_files browser progress
        orchestrator chapters material_batches semantic pdf_review review_diagnostics
        results snapshot pdfparse docxparse exporter activity
    """.split()),
}
_NUMBERS = {"durationMs","timeoutMs","count","batch","attempt","workers","imageCount","line","seq",
            "prompt_tokens","completion_tokens","total_tokens"}
_FLAGS = {"hasKey","remember","imageSupported","verified","modelListed"}
_REFS = {"profileRef","taskRef","targetRef","runId","spanId"}
_REQUIRED = {"timestamp","seq","version","platform","mode","runId","traceId","action","stage","outcome"}


def _valid(key, value):
    if key in _FLAGS:
        return type(value) is bool
    if key in _NUMBERS:
        return type(value) is int and 0 <= value < 2**53
    if key in {"localStatus","upstreamStatus"}:
        return type(value) is int and 100 <= value <= 599
    if key in {"osStatus","errno","winError","verifyCode"}:
        return type(value) is int and -(2**31) <= value < 2**32
    if type(value) is not str or len(value) > 64:
        return False
    if key in _ENUMS:
        return value in _ENUMS[key]
    if key == "code":
        return value in _CODES or re.fullmatch(r"http_[3-5][0-9]{2}", value)
    if key in _REFS:
        return re.fullmatch(r"[a-f0-9]{12}", value)
    if key == "traceId":
        return re.fullmatch(r"[a-f0-9]{16}", value)
    if key == "timestamp":
        return re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z", value)
    if key == "version":
        return re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:-(?:rc|beta|alpha)\.[0-9]+)?", value)
    return False


def _safe(row):
    if not isinstance(row, dict):
        return {}
    fields = {k: v for k, v in row.items() if _valid(k, v)}
    return fields if _REQUIRED <= fields.keys() else {}


def ref(identifier):
    """Short reference for a task or account identifier. Never pass a credential."""
    if not isinstance(identifier, str) or not identifier:
        return ""
    return hashlib.sha256(identifier.encode("utf-8", errors="replace")).hexdigest()[:12]


def target(profile):
    """Use a route fingerprint and known vendor labels instead of custom host/path/model text."""
    try:
        url = urlsplit(profile.endpoint)
        official = url.scheme == "https" and url.hostname == "api.deepseek.com" and url.port in (None,443)
        return {
            "provider": "deepseek" if official else "custom" if profile.remote else "loopback",
            "route": {"/v1/chat/completions":"v1","/chat/completions":"standard"}.get(url.path,"custom"),
            "model": profile.model if official and profile.model in _ENUMS["model"] else "other",
            "targetRef": ref(profile.binding),
        }
    except (AttributeError, ValueError, TypeError):
        return {}


def failure(exc):
    """Identify the cause even if the public API replaces it with a safe message."""
    data = {}
    for _ in range(5):
        if exc is None:
            break
        kind = type(exc).__name__
        data["errorType"] = kind if kind in _ENUMS["errorType"] else "other"
        if isinstance(exc, ApiError) and _valid("code",exc.code):
            data.setdefault("code",exc.code)
            if hasattr(exc, "os_status"):
                data["osStatus"] = exc.os_status
        if isinstance(exc, OSError):
            for name,field in (("errno","errno"),("winerror","winError"),("verify_code","verifyCode")):
                value = getattr(exc,name,None)
                if _valid(field,value):
                    data[field] = value
        tb = exc.__traceback__
        while tb:
            path = Path(tb.tb_frame.f_code.co_filename)
            if path.parent in (_BASE, _BASE / "ai") and path.stem in _ENUMS["component"]:
                data.update(component=path.stem, line=tb.tb_lineno)
            tb = tb.tb_next
        if isinstance(exc, (TimeoutError,socket.gaierror,ssl.SSLError,ConnectionError,http.client.HTTPException)):
            break
        exc = exc.__cause__ or exc.__context__
    return data


def request_action(method, path):
    """Normalize known routes. Identifiers, query parameters and unknown paths are discarded."""
    parts = path.strip("/").split("/")
    if len(parts) < 2 or parts[0] != "api":
        return "request.invalid"
    name, *tail = parts[1:]
    if name == "reviews":
        if not tail:
            return "review.create"
        if tail[0] == "activity":
            return "review.activity"
        action = "review." + (tail[1] if len(tail) > 1 else tail[0])
    elif name == "projects":
        if not tail:
            return "projects.create" if method == "POST" else "projects.list"
        if len(tail) >= 3 and tail[1] == "materials":
            action = "materials." + tail[2]
        elif len(tail) > 1 and tail[1] == "pdf-vision":
            return "review.vision"
        else:
            action = "projects." + (tail[1] if len(tail) > 1 else "list")
    elif name == "comparisons":
        return "comparison"
    elif name == "round-diff":
        return "round.diff"
    elif name == "review-skills":
        return "review.skills"
    elif name == "health":
        return "health"
    elif name == "desktop" and tail == ["shutdown"]:
        return "service.stop"
    elif name == "review-terms":
        action = "review-terms." + (tail[0] if tail else ("list" if method=="GET" else "save"))
    elif name in {"chat","model","materials","triage","office","trash"}:
        action = name + "." + (tail[0] if tail else "list")
    else:
        return "request.invalid"
    return action if action in _ACTIONS else "request.invalid"


@contextmanager
def context(**fields):
    scope = _SCOPE.get()
    if scope is None:
        yield
        return
    log, base = scope
    token = _SCOPE.set((log, {**base, **fields}))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def trace_id():
    scope = _SCOPE.get()
    return scope[1]["traceId"] if scope else ""


def bind(func):
    """Propagate diagnostics alone, without copying grants or other context variables."""
    scope = _SCOPE.get()
    def run(*args, **kwargs):
        token = _SCOPE.set(scope)
        try:
            return func(*args, **kwargs)
        finally:
            _SCOPE.reset(token)
    return run


@contextmanager
def step(stage, **fields):
    scope = _SCOPE.get()
    if scope is None:
        yield fields
        return
    log, base = scope
    started = time.monotonic_ns()
    fields["spanId"] = secrets.token_hex(6)
    log._emit(base,stage,"started",fields)
    try:
        yield fields
    except BaseException as exc:
        for k,v in failure(exc).items():
            fields.setdefault(k,v)
        fields.setdefault("outcome","cancelled" if type(exc).__name__ == "ReviewPaused" else "failed")
        raise
    finally:
        fields["durationMs"] = max(0, (time.monotonic_ns() - started) // 1_000_000)
        log._emit(base,stage,fields.get("outcome","ok"),fields)


class DiagnosticLog:
    """One journal per application data root. Failure to log must never block a review."""

    def __init__(self, root, *, mode="standalone", max_bytes=MAX_BYTES):
        self.folder = Path(root).absolute() / "diagnostics"
        self.mode = mode
        self.max_bytes = max_bytes
        self.run_id = secrets.token_hex(6)
        self._seq = 0
        self._fallback = deque(maxlen=500)
        self._failed = 0

    @contextmanager
    def operation(self, action, *, method=None, quiet=False):
        if action not in _ACTIONS:
            action = "request.invalid"
        base = {"traceId":secrets.token_hex(8), "action":action, "method":method}
        token = _SCOPE.set((self,base))
        started = time.monotonic_ns()
        info = dict(base)
        stage = "service" if action.startswith("service.") else "request"
        if not quiet:
            self._emit(base,stage,"started",info)
        try:
            yield info
        except BaseException as exc:
            info.update(failure(exc),outcome="failed")
            raise
        finally:
            _SCOPE.reset(token)
            if info.get("localStatus",200) >= 400:
                info["outcome"] = "failed"
            if not quiet or info.get("outcome") == "failed":
                info["durationMs"] = max(0, (time.monotonic_ns() - started) // 1_000_000)
                self._emit(base,stage,info.get("outcome","ok"),info)

    def _emit(self, base, stage, outcome, fields):
        try:
            with _LOCK:
                self._seq += 1
                record = _safe({
                    **fields, **base, "stage":stage, "outcome":outcome,
                    "runId":self.run_id, "seq":self._seq, "version":__version__, "mode":self.mode,
                    "platform":{"darwin":"macOS","win32":"Windows"}.get(sys.platform,"other"),
                    "timestamp":datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00","Z"),
                })
                if record:
                    try:
                        self._append(record)
                    except Exception:
                        self._failed += 1
                        self._fallback.append(record)
        except Exception:
            # A broken diagnostic field must not change model or storage behavior.
            self._failed += 1

    @contextmanager
    def _directory(self):
        folder = local_path(self.folder, fixed=True)
        folder.mkdir(mode=0o700, exist_ok=True)
        meta = folder.lstat()
        if (not stat.S_ISDIR(meta.st_mode) or folder.resolve() != folder or
                not WINDOWS and (meta.st_uid != os.getuid() or meta.st_mode & 0o077)):
            raise OSError("unsafe diagnostics folder")
        with pin_directory(folder), ExitStack() as leases:
            lock = self._path("journal.lock")
            # A second local process may be rotating the same journal. Never
            # wait indefinitely behind a reader, or replay the body on failure.
            for attempt in range(5):
                try:
                    leases.enter_context(file_lock(lock))
                    break
                except BlockingIOError:
                    if attempt == 4:
                        raise
                    time.sleep(0.004 * (2 ** attempt))
            yield

    def _path(self, name):
        path = local_path(self.folder / name, fixed=True)
        try:
            meta = path.lstat()
        except FileNotFoundError:
            return path
        if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or
                not WINDOWS and (meta.st_uid != os.getuid() or
                                 name != "journal.lock" and meta.st_mode & 0o077)):
            raise OSError("unsafe diagnostics file")
        return path

    def _files(self):
        return [self._path("events.jsonl")] + [self._path(f"events.{i}.jsonl") for i in range(1,FILE_COUNT)]

    def _append(self, record):
        line = json.dumps(record,separators=(",",":"),allow_nan=False).encode("ascii") + b"\n"
        with self._directory():
            paths = self._files()
            # Reserve one byte to terminate an interrupted final record.
            if paths[0].exists() and paths[0].stat().st_size + len(line) + 1 > self.max_bytes:
                for src,dst in reversed(list(zip(paths, paths[1:]))):
                    if src.exists():
                        os.replace(src, dst)
            flags = os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os,"O_NOFOLLOW",0)
            flags |= getattr(os,"O_BINARY",0) | getattr(os,"O_NONBLOCK",0)
            fd = os.open(paths[0], flags, 0o600)
            try:
                meta = os.fstat(fd)
                if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or
                        not os.path.samestat(meta,paths[0].lstat()) or
                        not WINDOWS and (meta.st_uid != os.getuid() or meta.st_mode & 0o077)):
                    raise OSError("unsafe diagnostics output")
                if meta.st_size:
                    os.lseek(fd,-1,os.SEEK_END)
                    if os.read(fd,1) != b"\n":
                        line = b"\n" + line
                if os.write(fd,line) != len(line):
                    raise OSError("incomplete diagnostics write")
            finally:
                os.close(fd)

    def recent(self, trace_id=None, *, limit=600):
        """Re-validate on read, including files left by earlier application versions."""
        events = []
        unavailable = False
        with _LOCK:
            try:
                with self._directory():
                    for path in self._files():
                        if not path.exists():
                            continue
                        with reading(path) as source:
                            content = source.read(self.max_bytes + 1)
                        if len(content) > self.max_bytes:
                            unavailable = True
                            continue
                        for raw in reversed(content.splitlines()):
                            if len(raw) > 4096 or (trace_id and trace_id.encode("ascii") not in raw):
                                continue
                            try:
                                event = _safe(json.loads(raw))
                            except (ValueError,RecursionError):
                                continue
                            if event and (not trace_id or event["traceId"] == trace_id):
                                events.append(event)
                            if len(events) > limit:
                                break
                        if len(events) > limit:
                            break
            except Exception:
                unavailable = True
            if self._fallback:
                events.extend(r for r in self._fallback if not trace_id or r["traceId"] == trace_id)
                events.sort(key=lambda r: (r["timestamp"],r["runId"],r["seq"]), reverse=True)
        return {"events":events[:limit], "truncated":len(events)>limit,
                "writeFailures":self._failed, "unavailable":unavailable, "mode":self.mode,
                "fileCount":FILE_COUNT, "fileBytes":self.max_bytes}
