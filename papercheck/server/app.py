"""应用入口：本机 HTTP 服务（单稿审查、模型设置、证据和双导出）。

绑定 127.0.0.1（TL02 §1.1 裁决的 V1 承载形态）。
实现契约第 1 节「创建审查」「项目与历史」「进度与恢复」「按档查询」「导出」操作。

启动：
    cd papercheck && .venv/bin/python -m server.app --root data --port 8765

日志只记录标识与错误码，不记录密钥与稿件正文（BE02 风险项）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import socket
import socketserver
import sys
import tempfile
import threading
from contextlib import ExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from . import __version__
from . import diagnostic_log as diag, workspace
from .material_batches import MaterialBatches, ReportQueue

from .adapters import LocalModelGateway
from .browser import accept_upload, evidence, preview_path
from .exporter import export_to_docx, export_to_xlsx
from .models import ApiError, ErrorCode, unique_json_fields
from .model_settings import SavedModels
from .local_files import (
    WINDOWS, file_lock, local_path, pin_directory, storage_error, valid_windows_name, windows_path,
)
from .orchestrator import Orchestrator
from .results import ResultService
from .snapshot import SnapshotService
from .store import Store
from .activity import ReviewActivity
from .progress import snapshot as progress_snapshot

# 单实例内对创建请求加锁，防并发重发竞态（同 requestId 只受理一次）。
_REQUEST_LOCK = threading.Lock()
# 编排器锁（防止同一任务并发执行）
_ORCHESTRATE_LOCK = threading.Lock()
_ROUND_OPTIONS = {"projectId", "requestId", "modelConfigId", "modelCallLimit", "pdfVision"}
_MODEL_OPTIONS = {"modelConfigId", "sourceModelConfigId", "model", "endpoint", "apiKey", "remember", "verify", "thinking"}


class WindowsHTTPServer(ThreadingHTTPServer):
    """独占回环端口，避免 HTTPServer 默认复用和启动时反查主机名。"""
    allow_reuse_address = False
    allow_reuse_port = False

    def server_bind(self):
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        print("[papercheck] HTTP request failed", file=sys.stderr)


def _read_body(handler: BaseHTTPRequestHandler, allowed: set[str] | None = None, *, max_bytes=1024 * 1024) -> dict:
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        raise ApiError(ErrorCode.INVALID_JSON, "请求长度无效。")
    if length < 0 or length > max_bytes:
        raise ApiError(ErrorCode.INVALID_REQUEST, "请求长度超出限制。")
    if length == 0:
        return {}
    raw = handler.rfile.read(length)
    if len(raw) != length:
        raise ApiError(ErrorCode.INVALID_JSON, "接收请求时连接中断。")
    try:
        payload = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_json_fields)
    except (ValueError, RecursionError):
        raise ApiError(ErrorCode.INVALID_JSON, "请检查请求的 JSON 格式。") from None
    if not isinstance(payload, dict):
        raise ApiError(ErrorCode.INVALID_REQUEST, "请求体必须是 JSON 对象")
    if allowed is not None and payload.keys() - allowed:
        raise ApiError(ErrorCode.INVALID_REQUEST, "本次请求含有未支持的字段，请重新提交。")
    return payload


def make_handler(
    service: SnapshotService,
    orchestrator: Orchestrator,
    frontend_dir: Path | None = None,
    result_service: ResultService | None = None,
    *,
    desktop_session: str | None = None,
    diagnostics: diag.DiagnosticLog | None = None,
):
    models = SavedModels(service.store)
    journal = diagnostics or diag.DiagnosticLog(service.store.root, mode="desktop" if desktop_session else "standalone")
    session_lock = threading.Lock()
    pending = 0
    closing = False
    activity = getattr(orchestrator,"activity",None)
    if activity is None:
        activity = ReviewActivity(service.store)
        previous = getattr(orchestrator,"on_progress",None)
        def on_progress(task):
            activity.observe(task)
            if previous:
                previous(task)
        orchestrator.activity = activity
        orchestrator.on_progress = on_progress
    batches = MaterialBatches(service)
    report_queue = ReportQueue(service, activity, orchestrator, _ORCHESTRATE_LOCK)
    from .trash import TrashService
    trash = TrashService(service, batches, activity, report_queue)
    from .review_chat import ChatService, FIELDS as CHAT_FIELDS
    chat = ChatService(service.store, activity.lock)

    class Handler(BaseHTTPRequestHandler):
        server_version = "papercheck/" + __version__
        _operation = None

        def log_request(self, code="-", size="-"):
            # 查询参数含任务标识，日志仅留方法和响应状态。
            if self._operation is not None and isinstance(code, int):
                self._operation["localStatus"] = int(code)
            sys.stderr.write(f"[papercheck] {self.command} {code}\n")

        def end_headers(self):
            if self._operation is not None:
                self.send_header("X-Papercheck-Trace", self._operation["traceId"])
            super().end_headers()

        def log_error(self, *args):
            sys.stderr.write("[papercheck] HTTP 请求异常\n")

        def _local_request(self):
            host = self.headers.get("Host", "").lower()
            try:
                parsed = urlparse("//" + host)
                valid = (parsed.hostname in {"127.0.0.1", "localhost", "::1"}
                         and not parsed.username and not parsed.password
                         and not parsed.path and not parsed.query and not parsed.fragment
                         and (parsed.port or 80) == self.server.server_port)
            except ValueError:
                valid = False
            if desktop_session:
                valid = (valid and host == f"127.0.0.1:{self.server.server_port}"
                         and self.path.startswith("/") and "Transfer-Encoding" not in self.headers
                         and all(len(self.headers.get_all(k, [])) <= 1 for k in (
                             "Host", "Origin", "Cookie", "Content-Length", "Sec-Fetch-Site", "X-Papercheck-Desktop")))
            origin = self.headers.get("Origin")
            if (not valid or (origin and origin != "http://" + host)
                    or self.headers.get("Sec-Fetch-Site") == "cross-site"):
                self._send(403, {"error": {"code": "origin_denied", "message": "请通过本机工作台访问。"}})
                return False
            # The standalone desktop owns an isolated, nonpersistent browser
            # cookie store. A different local process gets health status only.
            if desktop_session and not (self.command=="GET" and self.path=="/api/health"):
                boot = self.headers.get("X-Papercheck-Desktop","")
                cookies = [v.strip().partition("=")[2] for v in self.headers.get("Cookie","").split(";")
                           if v.strip().partition("=")[0] == "pc_session"]
                cookie = cookies[0] if len(cookies) == 1 else ""
                opening = self.command=="GET" and self.path in ("/","/index.html")
                if not ((opening and boot.isascii() and secrets.compare_digest(boot,desktop_session))
                        or (cookie.isascii() and secrets.compare_digest(cookie,desktop_session))):
                    self._send(403, {"error":{"code":"desktop_session_required",
                                              "message":"请在当前桌面应用内打开工作台。"}})
                    return False
            return True

        def do_OPTIONS(self):
            if self._local_request():
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()

        def _send(self, status: int, payload: dict) -> None:
            if self._operation is not None and isinstance(payload,dict):
                if status >= 400:
                    self._operation["code"] = (payload.get("error") or {}).get("code")
                if payload.get("taskId"):
                    self._operation["taskRef"] = diag.ref(payload["taskId"])
                if payload.get("modelConfigId"):
                    self._operation["profileRef"] = diag.ref(payload["modelConfigId"])
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_png(self, target: Path) -> None:
            png = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Length", str(len(png)))
            self.end_headers()
            self.wfile.write(png)

        _STATIC_TYPES = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
        }

        def _serve_static(self, path: str) -> bool:
            if frontend_dir is None:
                return False
            rel = path.lstrip("/") or "index.html"
            if WINDOWS and not all(valid_windows_name(part) for part in rel.split("/")):
                return False
            target = (frontend_dir / rel).resolve()
            if not target.is_relative_to(frontend_dir) or not target.is_file():
                return False
            body = target.read_bytes()
            ctype = self._STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            if desktop_session and rel=="index.html":
                self.send_header("Set-Cookie",f"pc_session={desktop_session}; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; connect-src 'self'; img-src 'self' data: blob:; "
                             "style-src 'self' 'unsafe-inline'; script-src 'self'; object-src 'none'; "
                             "base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return True

        def do_GET(self):
            if not self._local_request():
                return
            parsed = urlparse(self.path)
            path = parsed.path
            if not path.startswith("/api/") and self._serve_static(path):
                return
            self._route("GET", parsed)

        @staticmethod
        def _check_config(model_id):
            if not isinstance(model_id, str):
                raise ApiError(ErrorCode.INVALID_REQUEST, "模型配置标识无效。")
            if model_id != "server-env" and not model_id.startswith("session-"):
                raise ApiError(ErrorCode.INVALID_REQUEST, "请先在模型设置中验证并选用一个 AI 模型。未发送审查资料。")
            if model_id == "server-env" or model_id.startswith("session-"):
                with diag.step("profile.check",profileRef=diag.ref(model_id)) as info:
                    if not LocalModelGateway().describe_capability(model_id).get("configured"):
                        info["code"] = "profile_expired"
                        raise ApiError(ErrorCode.INVALID_REQUEST, "模型配置不可用或已过期，请重新选用。")

        def _download(self, task_id: str):
            body = _read_body(self)
            fmt = body.get("format")
            if fmt not in ("xlsx", "docx"):
                raise ApiError(ErrorCode.INVALID_REQUEST, "请选择 Excel 或 Word。")
            args = [service.store, body.get("projectId", ""), task_id,
                    body.get("resultId", ""), body.get("tier")]
            export = export_to_xlsx if fmt == "xlsx" else export_to_docx
            with tempfile.TemporaryDirectory(prefix="papercheck-download-") as folder:
                target = Path(folder) / ("review." + fmt)
                info = export(*args, str(target))
                payload = target.read_bytes()
            self._office_bytes(fmt,payload,info["findingsCount"])

        def _office_bytes(self,fmt,payload,count):
            kind = "spreadsheetml" if fmt == "xlsx" else "wordprocessingml"
            self.send_response(200)
            self.send_header("Content-Type", f"application/vnd.openxmlformats-officedocument.{kind}.{'sheet' if fmt == 'xlsx' else 'document'}")
            self.send_header("Content-Disposition", f'attachment; filename="review.{fmt}"')
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("X-Papercheck-Count", str(count))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def _route(self, method: str, parsed: urlparse, *, busy=False) -> None:
            action = diag.request_action(method, parsed.path)
            quiet = (method == "GET" and action in {"health", "review.activity", "review.progress"} or
                     method == "POST" and action in {"chat.events", "chat.list"})
            # Office previews are strictly read-only, even on rejected input.
            # Reading the journal itself should not mask the last failure.
            if not busy and (action == "office.preview" or
                             (method == "GET" and parsed.path.rstrip("/") == "/api/diagnostics")):
                return self._dispatch(method, parsed)
            with journal.operation(action,method=method,quiet=quiet) as op:
                self._operation = op
                try:
                    if busy:
                        self._send(409, {"error": {"code": "desktop_busy", "message": "工作台仍在处理请求，请稍后重试。"}})
                    else:
                        self._dispatch(method, parsed)
                finally:
                    self._operation = None

        def _dispatch(self, method: str, parsed: urlparse) -> None:
            path = parsed.path.rstrip("/")
            query = parse_qs(parsed.query)
            try:
                # The Windows window owns file selection and final publication. Its
                # private browser must pass bytes, never arbitrary local filesystem paths.
                if (WINDOWS and desktop_session and method == "POST"
                        and (path == "/api/reviews" or path.endswith("/export"))):
                    raise ApiError(ErrorCode.INVALID_REQUEST, "请使用窗口选稿或另存为。", 403)
                # ---- 健康检查 ----
                if method == "GET" and path == "/api/health":
                    self._send(200, {"status": "ok", "version": __version__})

                elif method == "GET" and path == "/api/diagnostics":
                    filters = parse_qs(parsed.query, keep_blank_values=True)
                    ids = filters.get("traceId", [])
                    if filters and (set(filters) != {"traceId"} or len(ids) != 1 or
                                    not re.fullmatch(r"[0-9a-f]{16}", ids[0])):
                        raise ApiError(ErrorCode.INVALID_REQUEST,"诊断编号格式无效。")
                    self._send(200, journal.recent(ids[0],limit=2000) if ids else journal.recent())

                elif method == "GET" and path == "/api/review-skills":
                    from .ai.review_skills import catalog
                    self._send(200, catalog())

                elif method == "POST" and path in {"/api/chat/" + name for name in CHAT_FIELDS}:
                    action = path.rsplit("/", 1)[1]
                    self._send(200, chat.handle(action, _read_body(self, CHAT_FIELDS[action])))

                elif method == "POST" and path == "/api/review-terms/preview":
                    from .review_terms import preview_import
                    self._send(200, preview_import(service.store, _read_body(self, max_bytes=7 * 1024 * 1024)))

                elif method == "POST" and path == "/api/review-terms/template":
                    from .review_terms import term_template
                    self._send(200, term_template(_read_body(self, {"format"}).get("format")))

                elif path == "/api/review-terms" and method in ("GET", "POST"):
                    from .review_terms import load_terms, save_terms
                    if method == "GET":
                        fields = parse_qs(parsed.query, keep_blank_values=True)
                        if (not fields.keys() <= {"scope", "projectId"} or "scope" not in fields
                                or any(len(values) != 1 for values in fields.values())):
                            raise ApiError(ErrorCode.INVALID_REQUEST, "词表查询参数无效。")
                        with _REQUEST_LOCK:
                            value = load_terms(service.store, fields.get("projectId", [""])[0], fields["scope"][0])
                    else:
                        body = _read_body(self, {"scope","projectId","terms","revision"})
                        with _REQUEST_LOCK:
                            value = save_terms(service.store, body.get("projectId",""), body.get("scope"),
                                               body.get("terms"), body.get("revision"))
                    self._send(200, value)

                elif method == "POST" and path in ("/api/triage/list", "/api/triage/decide", "/api/triage/download"):
                    from .triage import FIELDS, handle
                    action = path.rsplit("/", 1)[1]
                    body = _read_body(self, FIELDS[action])
                    if action == "download":
                        with trash.saving(body.get("projectId")):
                            content, count = handle(service.store, action, body)
                        self._office_bytes(body["format"], content, count)
                    else:
                        self._send(200, handle(service.store, action, body))

                elif method == "GET" and path == "/api/model/capability":
                    model_id = query.get("modelConfigId", ["server-env"])[0]
                    self._send(200, LocalModelGateway().describe_capability(model_id, include_host=True))

                elif method == "GET" and path == "/api/model/profiles":
                    self._send(200, {"profiles":models.list()})

                elif method == "POST" and path == "/api/model/catalog":
                    self._send(200, models.catalog(_read_body(self)))

                elif method == "POST" and path == "/api/model/forget":
                    self._send(200, models.forget(_read_body(self).get("modelConfigId")))

                elif method == "POST" and path == "/api/model/release":
                    self._send(200, models.release(_read_body(self).get("modelConfigId")))

                elif method == "POST" and path == "/api/model/test":
                    self._send(200, models.configure(_read_body(self, _MODEL_OPTIONS), activate=False))

                elif method == "POST" and path == "/api/model/session":
                    self._send(201, models.configure(_read_body(self, _MODEL_OPTIONS)))

                elif method == "POST" and path == "/api/materials/preview":
                    self._send(200, batches.preview(self))

                elif method == "POST" and path == "/api/materials/suggest":
                    body = _read_body(self, {"projectId","previewId","fingerprint","included","roles",
                                             "modelConfigId","confirmed"})
                    self._send(200, batches.suggest(body))

                elif method == "POST" and path == "/api/materials/release":
                    self._send(200, batches.release(_read_body(self,{"previewId"}).get("previewId")))

                elif method == "POST" and re.fullmatch(r"/api/projects/[^/]+/directory",path):
                    body = _read_body(self, {"directory"})
                    with _REQUEST_LOCK:
                        project = workspace.bind(service,path.split("/")[3],body.get("directory"))
                    self._send(200, project)

                elif method == "POST" and re.fullmatch(r"/api/projects/[^/]+/materials/preview",path):
                    _read_body(self, set())
                    self._send(200,batches.preview(project=path.split("/")[3]))

                elif method == "POST" and re.fullmatch(r"/api/projects/[^/]+/materials/commit",path):
                    body = _read_body(self, {"previewId","fingerprint","included","roles"})
                    with _REQUEST_LOCK:
                        receipt = batches.commit(path.split("/")[3], body)
                    self._send(200,receipt)

                elif method == "POST" and re.fullmatch(r"/api/projects/[^/]+/materials/current",path):
                    _read_body(self,set())
                    self._send(200,batches.preview(project=path.split("/")[3],catalog=True))

                elif method == "GET" and path == "/api/trash":
                    values = parse_qs(parsed.query, keep_blank_values=True)
                    if set(values)-{"projectId"} or len(values.get("projectId",[]))>1:
                        raise ApiError(ErrorCode.INVALID_REQUEST,"请选择有效的项目。")
                    self._send(200,trash.list(values.get("projectId",[""])[0]))

                elif method == "POST" and path in ("/api/trash/move","/api/trash/restore","/api/trash/purge"):
                    body = _read_body(self)
                    with _REQUEST_LOCK:
                        result = trash.apply(path.rsplit("/",1)[1],body)
                    self._send(200,result)

                elif method == "POST" and path == "/api/office/preview":
                    from .office_preview import PREVIEW_FIELDS, preview
                    self._send(200,preview(service.store,_read_body(self,PREVIEW_FIELDS)))

                elif method == "POST" and path in ("/api/round-diff","/api/round-diff/evidence"):
                    from .round_diff import round_diff
                    want_evidence = path.endswith("/evidence")
                    fields = {"projectId","kind","beforeId","afterId"}
                    if want_evidence:
                        fields.update(("itemId","side","index"))
                    self._send(200,round_diff(service.store,_read_body(self,fields),evidence=want_evidence))

                elif method == "GET" and re.fullmatch(r"/api/comparisons/[^/]+(?:/evidence)?",path):
                    param = lambda name:query.get(name,[""])[0]
                    group = report_queue.comparisons.group(param("projectId"),path.split("/")[3])
                    if path.endswith("/evidence"):
                        self._send(200,group.evidence(param("resultId"),param("findingId"),param("index")))
                    else:
                        self._send(200,group.view())

                elif method == "POST" and re.fullmatch(r"/api/comparisons/[^/]+/(?:archive|pause|resume|download)",path):
                    cid,action = path.split("/")[3:]
                    fields = {"projectId"}
                    if action=="resume":
                        fields.add("modelConfigId")
                    if action in ("archive","download"):
                        fields.add("resultId")
                    if action=="download":
                        fields.update(("format","tier"))
                    body = _read_body(self,fields)
                    if action=="download":
                        group = report_queue.comparisons.group(body.get("projectId"),cid)
                        self._office_bytes(body.get("format"),*group.download(
                            body.get("resultId"),body.get("format"),body.get("tier","strict")))
                    elif action=="archive":
                        with trash.saving(body.get("projectId")):
                            response = report_queue.comparisons.command(body.get("projectId"),cid,action,body.get("resultId"))
                        self._send(200,response)
                    else:
                        self._send(200,report_queue.comparisons.command(body.get("projectId"),cid,action,
                                                                      body.get("resultId"),model_id=body.get("modelConfigId")))

                elif method == "POST" and path == "/api/reviews/materials":
                    body = _read_body(self, {"previewId","fingerprint","projectId","requestId","modelConfigId","plans","comparison"})
                    self._check_config(body.get("modelConfigId"))
                    with _REQUEST_LOCK:
                        group, created = batches.submit(body)
                    self._send(201 if created else 200, group)

                elif method == "POST" and path == "/api/reviews/upload":
                    model_id = self.headers.get("X-Papercheck-Model", "")
                    self._check_config(model_id)
                    record, created = accept_upload(self, service, model_id, _REQUEST_LOCK, batches=batches)
                    self._send(201 if created else 200, record)

                # ---- BE12 项目与历史 ----
                elif method == "POST" and path == "/api/projects":
                    body = _read_body(self)
                    directory = body.get("directory","")
                    with _REQUEST_LOCK:
                        result = service.create_project(
                            project_id=body.get("projectId"),
                            name=body.get("name", ""),
                            directory=directory,
                            bind_directory=bool(desktop_session and not WINDOWS),
                        )
                    self._send(201, workspace.describe(service.store,result))

                elif method == "GET" and path == "/api/projects":
                    # 列出所有项目
                    projects = service.store.list_projects()
                    count=sum("_trash" in entry for entry in service.store.load_registry().values())
                    self._send(200, {"projects": [workspace.describe(service.store,p) for p in projects],
                                     "trashedProjectCount":count,"hasSavedModels":models.has_saved()})

                elif method == "GET" and path.startswith("/api/projects/"):
                    parts = path.split("/")
                    # /api/projects/<id>
                    if len(parts) == 4:
                        self._send(200, workspace.describe(service.store,service.get_project(parts[3])))
                    # /api/projects/<id>/tasks
                    elif len(parts) == 5 and parts[4] == "tasks":
                        self._send(200, {"tasks": service.list_tasks(parts[3])})
                    # /api/projects/<id>/history（BE12 文档历史）
                    elif len(parts) == 5 and parts[4] == "history":
                        self._send(200, {"history": service.get_doc_history(parts[3])})
                    elif len(parts) == 5 and parts[4] == "pdf-vision":
                        if result_service is None:
                            raise ApiError(ErrorCode.NOT_FOUND, "结果查询服务未初始化", 503)
                        from .ai.pdf_review import page_evidence
                        page = page_evidence(service.store, result_service, parts[3], query)
                        if isinstance(page, Path):
                            self._send_png(page)
                        else:
                            self._send(200, page)
                    else:
                        raise ApiError(ErrorCode.NOT_FOUND, f"未知路径：{path}", 404)

                elif method == "GET" and path == "/api/reviews/activity":
                    params = parse_qs(parsed.query, keep_blank_values=True)
                    if (set(params)-{"native","eventId"} or len(params)>1 or
                            any(len(v)!=1 for v in params.values()) or params.get("native",["1"])!=["1"]):
                        raise ApiError(ErrorCode.INVALID_REQUEST,"进度查询参数不完整。")
                    self._send(200,activity.list(native="native" in params,event_id=params.get("eventId",[None])[0]))
                elif method == "POST" and path in ("/api/reviews/activity/claim",
                        "/api/reviews/activity/read","/api/reviews/activity/preferences"):
                    self._send(200,activity.update(path.split("/")[-1], _read_body(self)))

                # ---- BE06 进度与恢复 ----
                elif method == "GET" and path.startswith("/api/reviews/"):
                    parts = path.split("/")
                    if len(parts) == 5 and parts[4] == "evidence":
                        if result_service is None:
                            raise ApiError(ErrorCode.NOT_FOUND, "结果查询服务未初始化", 503)
                        proof = evidence(service.store, result_service, parts[3], query)
                        if query.get("preview") == ["page"]:
                            target = preview_path(service.store, proof, query.get("locationId", [""])[0])
                            self._send_png(target)
                        else:
                            self._send(200, proof)
                        return
                    # /api/reviews/<taskId>/progress?projectId=xxx&afterSequence=N
                    if len(parts) == 5 and parts[4] == "progress":
                        project_id = query.get("projectId", [""])[0]
                        after_seq = int(query.get("afterSequence", ["0"])[0])
                        if not project_id:
                            raise ApiError(
                                ErrorCode.INVALID_REQUEST,
                                "缺少 projectId 参数",
                            )
                        progress = orchestrator.get_progress(
                            project_id, parts[3], after_seq
                        )
                        self._send(200, progress)
                    # /api/reviews/<taskId>/results/<resultId>?projectId=xxx&tier=standard
                    elif len(parts) == 6 and parts[4] == "results":
                        project_id = query.get("projectId", [""])[0]
                        tier = query.get("tier", [None])[0]
                        if not project_id:
                            raise ApiError(
                                ErrorCode.INVALID_REQUEST,
                                "缺少 projectId 参数",
                            )
                        if result_service is None:
                            raise ApiError(
                                ErrorCode.NOT_FOUND,
                                "结果查询服务未初始化",
                                503,
                            )
                        result = result_service.query(
                            project_id, parts[3], parts[5], tier
                        )
                        owner = service.store.verify_task_ownership(project_id,parts[3])
                        if (owner and owner.get("resultId")==parts[5]
                                and owner.get("documentVersion")==result.get("documentVersion")
                                and owner.get("status") in ("completed","partial")):
                            result["progress"] = progress_snapshot(owner)
                        self._send(200, result)
                    else:
                        raise ApiError(ErrorCode.NOT_FOUND, f"未知路径：{path}", 404)

                # ---- 创建审查（BE02） ----
                elif method == "POST" and path == "/api/reviews":
                    body = _read_body(self, _ROUND_OPTIONS | {"file"})
                    self._check_config(body.get("modelConfigId", ""))
                    with _REQUEST_LOCK:
                        record, created = service.create_review(
                            project_id=body.get("projectId", ""),
                            request_id=body.get("requestId", ""),
                            file_path=body.get("file", ""),
                            model_config_id=body.get("modelConfigId", ""),
                            model_call_limit=body.get("modelCallLimit",24),
                            pdf_vision=body.get("pdfVision", False),
                        )
                        service.record_doc_history(record)
                    self._send(201 if created else 200, record)

                elif method == "POST" and path == "/api/reviews/recheck":
                    body = _read_body(self, _ROUND_OPTIONS | {"taskId", "documentVersion", "resultId"})
                    with _REQUEST_LOCK:
                        record, created = service.recheck_review(
                            project_id=body.get("projectId"), task_id=body.get("taskId"),
                            document_version=body.get("documentVersion"), result_id=body.get("resultId"),
                            request_id=body.get("requestId"), model_config_id=body.get("modelConfigId"),
                            model_call_limit=body.get("modelCallLimit", 24),
                            pdf_vision=body.get("pdfVision", False),
                        )
                    self._send(201 if created else 200, record)

                # ---- BE06 启动审查 ----
                elif method == "POST" and path == "/api/reviews/retry":
                    body = _read_body(self, _ROUND_OPTIONS | {"taskId"})
                    model_id = body.get("modelConfigId")
                    self._check_config(model_id)
                    with _REQUEST_LOCK:
                        record, created = service.retry_review(
                            body.get("projectId"), body.get("taskId"), body.get("requestId"), model_id,
                            body.get("modelCallLimit", 24), pdf_vision=body.get("pdfVision", False),
                        )
                    self._send(201 if created else 200, record)
                elif method == "POST" and path in ("/api/reviews/scope", "/api/reviews/authorize"):
                    from .review_scope import scope
                    body = _read_body(self, {"projectId", "taskId", "includeHidden", "fingerprint","modelConfigId"})
                    with _REQUEST_LOCK:
                        response = scope(service, body, authorize=path.endswith("/authorize"))
                    self._send(200, response)
                elif method == "POST" and path == "/api/reviews/coverage":
                    from .review_scope import disposition
                    body = _read_body(self, {"projectId", "taskId", "documentVersion", "resultId",
                                             "ids", "action", "modelConfigId",
                                             "manualRevision", "decision", "mainId"})
                    with _REQUEST_LOCK:
                        response = disposition(service, body)
                    self._send(200, response)
                elif method == "POST" and path == "/api/reviews/start":
                    body = _read_body(self, {"projectId", "taskId","modelConfigId"})
                    project_id = body.get("projectId", "")
                    task_id = body.get("taskId", "")
                    if not project_id or not task_id:
                        raise ApiError(
                            ErrorCode.INVALID_REQUEST,
                            "缺少 projectId 或 taskId",
                        )
                    result = report_queue.invoke(project_id,task_id,model_id=body.get("modelConfigId"))
                    self._send(200, result)

                elif method == "POST" and path == "/api/reviews/interrupt":
                    body = _read_body(self,{"projectId","taskId","interruptKind"})
                    kind = body.get("interruptKind","manual")
                    if kind not in ("manual","exit"):
                        raise ApiError(ErrorCode.INVALID_REQUEST,"暂停操作无效。")
                    self._send(202, orchestrator.request_interrupt(body.get("projectId"), body.get("taskId"),kind))

                # ---- BE06 恢复中断任务 ----
                elif method == "POST" and path == "/api/reviews/resume":
                    body = _read_body(self, {"projectId", "taskId", "modelConfigId"})
                    project_id = body.get("projectId", "")
                    task_id = body.get("taskId", "")
                    if not project_id or not task_id:
                        raise ApiError(
                            ErrorCode.INVALID_REQUEST,
                            "缺少 projectId 或 taskId",
                        )
                    result = report_queue.invoke(project_id,task_id,resume=True,model_id=body.get("modelConfigId"))
                    self._send(200, result)

                elif method == "POST" and re.fullmatch(r"/api/reviews/[^/]+/archive",path):
                    from .project_outputs import retry_archive
                    body = _read_body(self,{"projectId","resultId"})
                    with trash.saving(body.get("projectId")):
                        item = retry_archive(service.store, body.get("projectId"), path.split("/")[3],
                                             body.get("resultId"))
                    self._send(200,{"archive":item})

                elif method == "POST" and path.startswith("/api/reviews/") and path.endswith("/download"):
                    parts = path.split("/")
                    if len(parts) != 5:
                        raise ApiError(ErrorCode.NOT_FOUND, "找不到需要下载的结果。", 404)
                    self._download(parts[3])

                # ---- BE08 Excel 导出 + BE09 Word 导出 ----
                elif method == "POST" and path.startswith("/api/reviews/") and path.endswith("/export"):
                    parts = path.split("/")
                    # /api/reviews/<taskId>/export
                    if len(parts) == 5:
                        body = _read_body(self)
                        project_id = body.get("projectId", "")
                        result_id = body.get("resultId", "")
                        tier = body.get("tier")
                        save_path = body.get("savePath", "")
                        fmt = body.get("format", "xlsx")

                        if not project_id:
                            raise ApiError(
                                ErrorCode.INVALID_REQUEST,
                                "缺少 projectId",
                            )
                        if not result_id:
                            raise ApiError(
                                ErrorCode.INVALID_REQUEST,
                                "缺少 resultId",
                            )
                        if not save_path:
                            raise ApiError(
                                ErrorCode.INVALID_REQUEST,
                                "缺少 savePath（保存目标路径）",
                            )
                        if fmt == "xlsx":
                            export_result = export_to_xlsx(
                                service.store, project_id, parts[3], result_id, tier, save_path
                            )
                        elif fmt == "docx":
                            export_result = export_to_docx(
                                service.store, project_id, parts[3], result_id, tier, save_path
                            )
                        else:
                            raise ApiError(
                                ErrorCode.INVALID_REQUEST,
                                f"导出仅支持 xlsx 或 docx 格式，收到：{fmt}。",
                            )

                        self._send(200, export_result)
                    else:
                        raise ApiError(ErrorCode.NOT_FOUND, f"未知路径：{path}", 404)

                else:
                    raise ApiError(ErrorCode.NOT_FOUND, f"未知路径：{path}", 404)

            except ApiError as exc:
                if self._operation is not None:
                    self._operation.update(diag.failure(exc))
                self._send(exc.http_status, {"error": exc.to_dict()})
            except OSError as exc:
                if self._operation is not None:
                    self._operation.update(diag.failure(exc))
                error = storage_error(exc)
                self._send(error.http_status, {"error": error.to_dict()})
            except Exception as exc:
                if self._operation is not None:
                    self._operation.update(diag.failure(exc))
                self._send(500, {"error": {"code": ErrorCode.INTERNAL_ERROR,
                                          "message": "服务内部错误"}})

        def do_POST(self):
            nonlocal pending, closing
            if not self._local_request():
                return
            parsed = urlparse(self.path)
            if not desktop_session:
                self._route("POST", parsed)
                return
            shutdown = self.path == "/api/desktop/shutdown"
            if shutdown:
                try:
                    _read_body(self, set())
                except ApiError as exc:
                    self._send(exc.http_status, {"error": exc.to_dict()})
                    return
            # Count commands before reading uploads. No new submission may
            # slip between the idle check and shutdown acknowledgement.
            with session_lock:
                busy = closing or (shutdown and (pending or activity.list(native=True)["active"] or report_queue.comparisons.busy() or chat.busy()))
                if not busy:
                    if shutdown:
                        closing = True
                    else:
                        pending += 1
            if busy:
                self._route("POST",parsed,busy=True)
            elif shutdown:
                try:
                    self._send(202, {"accepted": True})
                finally:
                    self.server.shutdown()
            else:
                try:
                    self._route("POST", parsed)
                finally:
                    with session_lock:
                        pending -= 1

    Handler.material_batches = batches
    return Handler


def _windows_desktop_paths(root, env):
    """核对桌面端预建的私有目录。拒绝临时目录失效后回退到系统或当前目录。"""
    base = windows_path(env.get("LOCALAPPDATA", "")) / "Papercheck"
    data = windows_path(root)
    temp = windows_path(env.get("TEMP", ""))
    if (data != base / "Data" or temp != windows_path(env.get("TMP", ""))
            or temp.parent.parent != base / "Sessions" or temp.name != "Temp"
            or not re.fullmatch(r"[a-f0-9]{32}", temp.parent.name)):
        raise ApiError(ErrorCode.INVALID_REQUEST, "请从桌面应用启动工作台。")
    return data, temp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="文档自查系统 V1 本机后端（本地联调版）")
    parser.add_argument("--root", default=None if WINDOWS else str(Path(__file__).resolve().parent.parent / "data"),
                        help="存储根目录（默认 papercheck/data）")
    parser.add_argument("--host", default="127.0.0.1",
                        help="监听地址（默认仅本机回环）")
    parser.add_argument("--port", type=int, default=0 if WINDOWS else 8765)
    parser.add_argument("--private-desktop", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--open", action="store_true", help="服务就绪后打开本机工作台")
    parser.add_argument("--frontend", default=str(Path(__file__).resolve().parent.parent / "frontend"),
                        help="桌面前端静态目录（默认 papercheck/frontend）")
    args = parser.parse_args(argv)

    if args.host not in ("localhost", "127.0.0.1"):
        parser.error("仅支持本机地址 localhost 或 127.0.0.1")
    if WINDOWS and (not args.root or not args.private_desktop or args.host != "127.0.0.1" or args.port != 0):
        parser.error("请从 Windows 桌面应用启动私有工作台。")
    session = None
    if args.private_desktop:
        raw = sys.stdin.buffer.readline(67) if sys.stdin is not None else b""
        if not re.fullmatch(rb"[0-9a-f]{64}\r?\n", raw) or args.open:
            parser.error("缺少有效的桌面窗口会话。")
        session = raw[:64].decode("ascii")
    os.umask(0o077)
    with ExitStack() as stack:
        if WINDOWS:
            try:
                data, temp = _windows_desktop_paths(args.root, os.environ)
                args.root = local_path(data, fixed=True)
                temp = local_path(temp, fixed=True)
                stack.enter_context(pin_directory(args.root))
                stack.enter_context(pin_directory(temp))
                stack.enter_context(file_lock(args.root / ".service.lock"))
                previous = tempfile.tempdir
                tempfile.tempdir = str(temp)
                stack.callback(setattr, tempfile, "tempdir", previous)
                args.frontend = local_path(args.frontend)
                if not (args.frontend / "index.html").is_file():
                    raise FileNotFoundError()
            except (OSError, ApiError):
                print("[papercheck] desktop storage or installation unavailable", file=sys.stderr)
                return 1
        try:
            return _serve(args, session)
        except (OSError, ApiError, ValueError):
            if not WINDOWS:
                raise
            print("[papercheck] desktop startup failed", file=sys.stderr)
            return 1


def _serve(args, session):
    store = Store(args.root)
    mode = "standalone"
    if session:
        mode = "workspace" if store.root == Path(__file__).resolve().parents[1] / "data-user" else "desktop"
    log = diag.DiagnosticLog(store.root,mode=mode)
    service = SnapshotService(store)
    result_service = ResultService(store)
    orchestrator = Orchestrator(store, result_service=result_service)

    frontend_dir = Path(args.frontend).resolve()
    if not frontend_dir.is_dir():
        frontend_dir = None
    try:
        server_type = WindowsHTTPServer if WINDOWS else ThreadingHTTPServer
        with log.operation("service.start"):
            server = server_type(
                (args.host, args.port),
                make_handler(service, orchestrator, frontend_dir, result_service, desktop_session=session,
                             diagnostics=log),
            )
    except OSError as exc:
        print("[papercheck] loopback bind failed" if WINDOWS else
              f"无法启动本机服务（端口 {args.port}）。请检查已有工作台或改用其他端口。{exc}", file=sys.stderr)
        return 1
    url = f"http://{args.host}:{server.server_port}"
    print(f"papercheck server listening on {url} "
          f"(root={'private' if WINDOWS else store.root})", file=sys.stderr, flush=True)
    if args.open:
        import webbrowser
        threading.Thread(target=webbrowser.open, args=(url,), daemon=True).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        with log.operation("service.stop"):
            server.server_close()
            server.RequestHandlerClass.material_batches.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
