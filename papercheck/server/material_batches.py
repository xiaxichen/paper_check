"""Material intake, scoped previews, committed report groups and serialized processing.

A preview is private to the current server and timed out. Once the user confirms,
only the reports and explicitly assigned references become project snapshots.
"""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass, field
from pathlib import Path
import hashlib
import json
import os
import re
import secrets
import tempfile
import threading

from . import diagnostic_log as diag
from . import materials, progress, workspace, project_library
from .adapters import model_task_fields, verified_model_matches
from .local_files import check_id, remove_owned
from .models import ApiError, ErrorCode, TaskRecord, STATUS_QUEUED
from .snapshot import _copy_snapshot, _new_id, sha256_of_file
from .store import utc_now_iso


def _require(ok, message, status=400):
    if not ok:
        raise ApiError(ErrorCode.REQUEST_CONFLICT if status == 409 else ErrorCode.INVALID_REQUEST,
                       message, status)


def _digest(obj):
    raw = json.dumps(obj, ensure_ascii=True, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


@dataclass
class _Preview:
    folder: tempfile.TemporaryDirectory
    data: dict
    project: str | None
    expiry: threading.Timer
    directory: tuple | None = None
    excerpts: dict[str, str] = field(default_factory=dict, repr=False)
    suggesting: bool = False


class MaterialBatches:
    """One cache per make_handler. No document text or paths in server logs."""
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.lock = threading.RLock()
        self.previews: dict[str, _Preview] = {}
        self.committed = {}
        self.generations = {}
        self._preparing = threading.BoundedSemaphore(2)

    def release(self, preview_id):
        check_id(preview_id, "previewId")
        with self.lock:
            old = self.previews.pop(preview_id, None)
        if old:
            old.expiry.cancel()
            old.folder.cleanup()
        return {"released": True}

    def invalidate_catalog(self,project,*,all_previews=False):
        with self.lock:
            self.generations[project]=self.generations.get(project,0)+1
            affected = [k for k,v in self.previews.items() if v.project==project
                        and (all_previews or v.data.get("catalog") or v.data.get("inPlace"))]
            for key in affected:
                self.release(key)
            # Retries may carry a committed receipt whose original preview
            # is gone. Only discard receipts for the affected project.
            for key in [k for k,v in self.committed.items() if v[2]==project]:
                self.committed.pop(key,None)

    def close(self):
        with self.lock:
            for key in list(self.previews):
                self.release(key)
            self.committed.clear()

    def preview(self, handler=None, *, project=None, catalog=False):
        from .material_read import plan_materials
        from .materials import MAX_BODY_BYTES
        _require(self._preparing.acquire(blocking=False), "正在整理其他材料，请稍后重试。", 429)
        scratch = None
        try:
            scratch = tempfile.TemporaryDirectory(prefix="papercheck-materials-")
            root = Path(scratch.name).resolve()
            target = root / "files"
            target.mkdir(mode=0o700)
            directory = None
            generation = token = None
            if handler is None:
                token = self.store.project_token(project)
                generation = self.generations.get(project,0)
                directory = workspace.bound_folder(self.service, project)
                data = (project_library.latest if catalog else project_library.scan)(directory,project,target)
                _require(workspace.bound_folder(self.service, project) == directory,
                         "读取期间工作目录发生变化，请重新导入。", 409)
            else:
                bound = handler.headers.get_all("X-Papercheck-Project", [])
                _require(len(bound)<=1,"请重新选择当前项目。")
                if bound:
                    project = check_id(bound[0],"projectId")
                    token = self.store.project_token(project)
                    generation = self.generations.get(project,0)
                    self.service.ensure_project(project)
                    directory = workspace.target(self.store, project)
                _require(handler.headers.get_content_type() == "application/octet-stream" and
                         "Transfer-Encoding" not in handler.headers and
                         len(handler.headers.get_all("Content-Length", [])) == 1,
                         "材料请求格式无效，请重新选择。")
                try:
                    length = int(handler.headers.get("Content-Length"))
                except (ValueError, TypeError):
                    length = 0
                _require(4 < length <= MAX_BODY_BYTES, "材料为空或总量超过 500 MiB，请拆分后再导入。", 413)
                envelope = root / "input"
                with envelope.open("xb") as stream:
                    while length:
                        chunk = handler.rfile.read(min(length, 1024 * 1024))
                        _require(chunk, "材料接收中断，请重新选择。")
                        stream.write(chunk)
                        length -= len(chunk)
                data = materials.unpack_preview(envelope, target)
                envelope.unlink()
                project_library.filter_rescan(directory,project,data)
            preview_id = "pv-" + secrets.token_hex(20)
            excerpts = {}
            result = plan_materials(data["items"], roles=data.get("roles"), excerpts=excerpts)
            response = {**result, "previewId": preview_id, "fingerprint": data["fingerprint"],
                        "kind": data["kind"], "skipped": data["skipped"]}
            if data.get("catalog"):
                archived={f["path"]:f["archivedPath"] for f in data["items"]}
                for row in response["files"]:
                    row["archivedPath"]=archived[row["path"]]
                response.update(catalog=True,revision=data["revision"],materialCount=data["materialCount"])
            if project:
                _require(workspace.target(self.store,project)==directory,
                         "读取期间工作目录发生变化，请重新导入。",409)
            timer = threading.Timer(3600, self.release, (preview_id,))
            timer.daemon = True
            with self.lock:
                if project:
                    _require(token==self.store.project_token(project) and generation==self.generations.get(project,0)
                             and directory==workspace.target(self.store,project),
                             "读取期间项目或材料已变化，请重新导入。",409)
                while len(self.previews) >= 5:
                    self.release(next(iter(self.previews)))
                self.previews[preview_id] = _Preview(scratch, data, project, timer, directory, excerpts)
                timer.start()
                scratch = None
            return response
        finally:
            self._preparing.release()
            if scratch is not None:
                scratch.cleanup()

    def suggest(self, body):
        """Use exactly this preview, without authorizing or creating a review."""
        from .ai.material_suggestions import suggest, prepare

        key = check_id(body.get("previewId"), "previewId")
        project = body.get("projectId")
        project = None if project in ("", None) else check_id(project, "projectId")
        _require(body.get("confirmed") is True, "请先核对文件和发送范围，再让 AI 识别用途。")
        with self.lock:
            preview = self.previews.get(key)
            _require(preview and project == preview.project and
                     body.get("fingerprint") == preview.data["fingerprint"],
                     "材料或项目已变更，请重新选择。", 409)
            _require(not preview.suggesting, "AI 正在识别这批材料，请稍候。", 409)
            if project:
                _require(preview.directory == workspace.target(self.store,project),
                         "工作目录已更换，请重新导入。", 409)
            rows = project_library.validate_plan(preview.data["items"], body.get("included"), body.get("roles"))
            roles = {p:r for p,r in preview.data.get("roles",{}).items() if p in body["included"]}
            roles.update(body["roles"])
            packet = prepare(rows, roles, preview.excerpts, body.get("modelConfigId"))
            preview.suggesting = True
        try:
            result = suggest(*packet)
            with self.lock:
                _require(self.previews.get(key) is preview, "这组材料已更换，识别结果已作废。", 409)
            return {**result, "previewId": key, "fingerprint": preview.data["fingerprint"]}
        finally:
            with self.lock:
                preview.suggesting = False

    def commit(self,project,body):
        """Save one intake independently of model configuration and audit tasks."""
        check_id(project,"projectId")
        key=check_id(body.get("previewId"),"previewId")
        bound=workspace.bound_folder(self.service,project)
        replay=_digest([project,workspace.pin(bound),body])
        with self.lock:
            if key in self.committed:
                prior,receipt,owner=self.committed[key]
                _require(owner==project,"材料与项目不符，请重新选择。",409)
                _require(replay==prior,"该预览已提交，请从项目重新选择材料。",409)
            else:
                preview=self.previews.get(key)
                _require(preview and preview.project==project and preview.directory==bound
                         and body.get("fingerprint")==preview.data["fingerprint"],
                         "本批资料已过期或工作目录发生变化，请重新选择。",409)
                receipt=project_library.submit(bound,project,preview.data,body.get("included"),
                                               body.get("roles",{}))
                self.committed[key]=(replay,receipt,project)
                while len(self.committed)>24:
                    self.committed.pop(next(iter(self.committed)))
                self.release(key)
        try:
            data=self.preview(project=project,catalog=True)
        except (ApiError,OSError) as exc:
            raise ApiError(ErrorCode.IO_ERROR,"本批材料已归档。暂时无法合并预览，请打开「已提交材料」重试。",409) from exc
        return {**data,"archive":receipt}

    def submit(self, body):
        project = check_id(body.get("projectId"), "projectId")
        request = check_id(body.get("requestId"), "requestId")
        key = check_id(body.get("previewId"), "previewId")
        self.service.ensure_project(project)
        request_data = {k:v for k,v in body.items() if k != "previewId"}
        if "comparison" in body:
            option = body["comparison"]
            _require(isinstance(option,dict) and set(option)=={"mode","members"} and
                     option.get("mode")=="ai", "请重新确认允许所选 AI 模型互查这些主报告，可能增加用量。")
            members = option["members"]
            _require(isinstance(members,list) and 2 <= len(members) <= 10 and
                     all(isinstance(p,str) and p for p in members) and len(set(members))==len(members),
                     "主报告互查每组请选择 2–10 份不同的主报告。也可取消互查，继续逐份审查。")
            request_data["comparison"] = {"mode":"ai", "members":sorted(members)}
            plans = body.get("plans")
            if isinstance(plans,list) and all(isinstance(p,dict) and isinstance(p.get("main"),str) for p in plans):
                request_data["plans"] = sorted(plans, key=lambda p:p["main"])
        digest = _digest(request_data)
        with self.lock:
            # A lost HTTP reply must be recoverable even after removing the preview.
            self.store.ensure_new_request(project,request)
            current = self.store.load_tasks(project)
            other = next((t for t in current if t.get("requestId")==request), None)
            if not other:
                _require(not any(t.get("requestId")==request for t in self.store.all_task_records(project)),
                         "该轮审查已移入回收站，请重新选择。",409)
            created = other is None
            if other:
                _require(other.get("batchRequest") == digest, "本次请求已绑定其他材料或模型，请重新提交。", 409)
                group = other["materials"]["groupId"]
                jobs = sorted([t for t in current if t.get("batchRequest") == digest
                               and t.get("materials",{}).get("groupId")==group],
                              key=lambda t:t["materials"]["index"])
                _require(len(jobs) == other["materials"]["count"], "材料任务记录不完整，请检查项目历史。", 409)
            else:
                preview = self.previews.get(key)
                _require(preview and preview.project in (project,None) and
                         body.get("fingerprint") == preview.data["fingerprint"],
                         "这组材料已过期或项目已变更，请重新导入。", 409)
                if preview.project or preview.directory:
                    _require(workspace.target(self.store,project)==preview.directory,
                             "项目工作目录已更换，请重新导入。", 409)
                jobs = self._commit(project, request, body, preview.data, digest, preview.directory)
                group = jobs[0]["materials"]["groupId"]
                self.release(key)
            self.service.record_material_history(project, jobs)
        extras={}
        if jobs[0].get("archive"):
            details=workspace.describe(self.store, self.service.get_project(project))
            extras={k:details.get(k,0) for k in ("materialCount","revision")}
        return {"tasks": jobs, "groupId": group, **extras}, created

    def _commit(self, project, request, body, prepared, receipt, bound=None):
        from .docxparse import DocxParseEngine
        from .pdfparse import PDFParseEngine
        choices = body.get("plans")
        _require(isinstance(choices,list) and 1 <= len(choices) <= materials.MAX_FILES, "请至少选择一份报告。")
        # All members share one start action. A bounded request carries its
        # visible-only grant at intake, while full review needs a later grant.
        # Reject this incompatible combination before copying or queuing data.
        _require(len({p.get("modelCallLimit",24) == "all" for p in choices if isinstance(p,dict)}) <= 1,
                 "同一批报告请统一选择全量审查或限次审查。需要不同授权范围时，请分两次提交。")
        catalog = {f["path"]:f for f in prepared["items"]}
        seen = set()
        config = body.get("modelConfigId")
        _require(isinstance(config,str) and (config == "server-env" or config.startswith("session-")), "请先验证并选用 AI 模型。")
        # Nothing is persisted until *all* proposed memberships are validated.
        tasks, required = [], {}
        group = _new_id("group")
        for i, plan in enumerate(choices,1):
            _require(isinstance(plan,dict) and not plan.keys()-{"main","references","pdfVision","modelCallLimit"},
                     "报告分组格式无效。")
            main = plan.get("main")
            _require(isinstance(main,str) and main in catalog and main not in seen and
                     Path(main).suffix.lower() in {".pdf",".docx"}, "请核对主报告，PDF 或 Word 每份只提交一次。")
            seen.add(main)
            refs = plan.get("references",[])
            _require(isinstance(refs,list) and len(refs)<materials.MAX_FILES and
                     all(isinstance(p,str) and p in catalog and p!=main for p in refs)
                     and len(refs)==len(set(refs)), "关联材料超出预览范围或存在重复。")
            limit = plan.get("modelCallLimit",24)
            vision = plan.get("pdfVision",False)
            fmt = Path(main).suffix[1:].lower()
            _require((limit == "all" or type(limit) is int and limit in (24,96,240)) and type(vision) is bool
                     and (not vision or fmt=="pdf"), "请核对本轮的审查范围和模型次数。")
            src = catalog[main]
            try:
                fields = model_task_fields(config, require_verified=config.startswith("session-") or vision,
                                           pdf_vision=vision)
                _require(fields.get("modelBinding"), "请先选用有效的 AI 模型。")
                fields.update(reviewMode="ai-only")
            except ValueError as exc:
                raise ApiError(ErrorCode.INVALID_REQUEST,str(exc)) from None
            engine = PDFParseEngine if fmt=="pdf" else DocxParseEngine
            try:
                engine(self.store).validate_snapshot(src["file"])
            except ApiError as exc:
                raise ApiError(exc.code, f"报告「{main}」校验失败，{exc.message} 可先将它移出本轮。") from None
            file_rows = [{k:catalog[p][k] for k in ("path","size","sha256")} for p in [main,*refs]]
            for ref in refs:
                required[_reference_name(catalog[ref])] = catalog[ref]
            version = _new_id("dv")
            path = self.store.snapshots_dir(project) / version / ("report."+fmt)
            task = TaskRecord(project_id=project,task_id=_new_id("task"),
                              request_id=request if i==1 else _new_id("req"),document_version=version,
                              original_name=Path(main).name,source_path="",source_sha256=src["sha256"],
                              snapshot_path=str(path),size_bytes=src["size"],format=fmt,status=STATUS_QUEUED,
                              model_config_id=config,created_at=utc_now_iso()).to_dict()
            task.update(fields, progress=progress.initial(), modelCallLimit=limit, batchRequest=receipt,
                        materials={"kind":prepared["kind"], "groupId":group,"index":i,"count":len(choices),
                                   "main":main,"files":file_rows,"fingerprint":_digest(file_rows)})
            from .review_scope import prepare_readers
            prepare_readers(task)
            tasks.append(task)

        _require(not seen.intersection(p for plan in choices for p in plan.get("references",[])),
                 "同一份文件在本轮只能担任一种角色，请分开主报告和佐证。")
        if "comparison" in body:
            main_hashes = {catalog[p]["sha256"] for p in seen}
            _require(not any(catalog[p]["sha256"] in main_hashes
                             for plan in choices for p in plan.get("references",[])),
                     "所选佐证包含另一份主报告的副本，请核对后再开始互查。")
            members = sorted(body["comparison"]["members"])
            _require(set(members) <= seen,"互查范围仅限本次确认的主报告，请重新勾选。")
            _require(len({catalog[p]["sha256"] for p in members})==len(members),
                     "互查成员中有内容相同的副本，请保留其中一份或取消互查。")
            comparison_id = _new_id("cmp")
            selected = {t["materials"]["main"]: t for t in tasks if t["materials"]["main"] in members}
            manifest = [dict(path=p, **{k:selected[p][k] for k in ("taskId","documentVersion","sourceSha256")})
                        for p in members]
            from .review_scope import comparison_grant
            for t in selected.values():
                t.update(comparisonId=comparison_id, comparisonMembers=manifest, comparisonMode="ai")
                t["comparisonGrant"] = comparison_grant(t)

        with ExitStack() as rollback:
            from .review_terms import bind_terms
            bind_terms(self.store, project, tasks, rollback)
            from .review_scope import bind_limited
            for current in tasks:
                bind_limited(current)
            def snapshot(folder, entry, target):
                copied, info = _copy_snapshot(entry["file"], target)
                rollback.callback(remove_owned, target, info)
                actual = target.lstat()
                _require(os.path.samestat(info,actual) and actual.st_size == entry["size"] and copied == entry["sha256"]
                         and target.resolve()==target and target.parent==folder,
                         "导入材料已变化，请重新选择后提交。",409)
            if required:
                shared = self.store.snapshots_dir(project) / group
                shared.mkdir(mode=0o700)
                rollback.callback(shared.rmdir)
                for filename, entry in required.items():
                    snapshot(shared,entry,shared / filename)
            for task in tasks:
                target = Path(task["snapshotPath"])
                target.parent.mkdir(mode=0o700)
                rollback.callback(target.parent.rmdir)
                snapshot(target.parent,catalog[task["materials"]["main"]],target)
            if bound:
                _require(workspace.bound_folder(self.service,project)==bound,
                         "项目工作目录已更换，请重新导入。",409)
                included=list(dict.fromkeys(f["path"] for t in tasks for f in t["materials"]["files"]))
                receipt=project_library.submit(bound, project, prepared, included, {})
                for t in tasks:
                    project_library.associate(t,bound,receipt)
            with self.store.edit_tasks(project) as rows:
                self.store.ensure_new_request(project,request)
                _require(not any(t["requestId"]==request for t in rows), "该组任务已经提交，请查阅项目历史。",409)
                if config.startswith("session-"):
                    _require(all(verified_model_matches(t) for t in tasks), "所选模型配置已变更，请重新验证。")
                rows.extend(tasks)
            rollback.pop_all()
        return tasks


def _reference_name(record):
    sha = record.get("sha256","")
    suffix = Path(record["path"]).suffix.lower()
    _require(re.fullmatch("[0-9a-f]{64}", sha) and suffix in (".docx",".pdf",".xlsx"),"材料索引无效。")
    return sha + suffix


def reference_sources(store, task):
    """Resolve only the current task's assigned snapshots, never browse shared siblings."""
    meta = task["materials"]
    group = check_id(meta.get("groupId"),"groupId")
    files = meta["files"]
    _require(files and _digest(files)==meta.get("fingerprint") and
             files[0].get("path")==meta.get("main") and files[0].get("sha256")==task.get("sourceSha256"),
             "关联材料清单已变化，请重新导入。")
    shared = store.snapshots_dir(task["projectId"]) / group
    for entry in files[1:]:
        path = shared / _reference_name(entry)
        try:
            _require(path.resolve()==path and path.is_file() and path.stat().st_size==entry["size"]
                     and sha256_of_file(path)==entry["sha256"], "关联材料快照校验失败，请重新导入。")
        except OSError:
            raise ApiError(ErrorCode.INVALID_REQUEST,"关联材料快照无法读取，请重新导入。") from None
        yield path,entry["path"]


class ReportQueue:
    """One explicit start queues the remaining approved reports in that group.
    Queued snapshots survive a shutdown. A manual pause stops automatic handoff.
    Rechecks only run their own task, even if the original group has queued work.
    """
    def __init__(self, service, activity, runner, worker_lock):
        self.service = service
        self.activity = activity
        self.runner = runner
        self.worker_lock = worker_lock
        self.gate = threading.Lock()
        self.reserved = set()
        from .comparisons import Comparisons
        self.comparisons = Comparisons(service.store)

    def invoke(self, project, task_id, *, resume=False, model_id=None):
        check_id(project,"projectId")
        check_id(task_id,"taskId")
        stack = ExitStack()
        with self.gate:
            rows = self.service.store.load_tasks(project) if self.service.store.resolve_project_dir(project) else []
            first = next((r for r in rows if r["taskId"]==task_id),{})
            receipt = first.get("batchRequest")
            if receipt:
                _require((project,receipt) not in self.reserved,"本组报告已经在审查队列中。",409)
            waiting = [r for r in rows if receipt and r.get("batchRequest")==receipt
                       and r["taskId"]!=task_id and r["status"]==STATUS_QUEUED]
            # Rebind only still-queued members of this same, explicitly authorized
            # job. Completed records keep their original profile and audit metadata.
            if model_id is not None and first and first.get("reviewMode")=="ai-only":
                from .review_scope import selected_profile, require_permission
                _require(first.get("status")==("interrupted" if resume else "queued"),
                         "本轮已经开始或结束，请刷新审查进度。",409)
                selected_profile(first, model_id)
                targets = waiting if resume else [first, *waiting]
                changed = []
                for record in targets:
                    _require(record.get("reviewMode")=="ai-only","请从原稿另开 AI 审查。",409)
                    selected_profile(record, model_id)
                    require_permission({**record,"modelConfigId":model_id})
                    if record["modelConfigId"] != model_id:
                        changed.append(record)
                if changed:
                    with self.service.store.edit_tasks(project) as current:
                        by_id={t["taskId"]:t for t in current}
                        for record in changed:
                            live=by_id.get(record["taskId"])
                            _require(live and live.get("status")==STATUS_QUEUED and
                                     live.get("scopeGrant")==record["scopeGrant"] and
                                     live.get("modelConfigId")==record["modelConfigId"] and
                                     live.get("documentVersion")==record["documentVersion"] and
                                     not live.get("_trash"),"任务已更新，请核对后重试。",409)
                            live["modelConfigId"]=record["modelConfigId"]=model_id
            if receipt:
                self.reserved.add((project,receipt))
                stack.callback(self._release,project,receipt)
        try:
            # Announce all pending reports before the first one takes the worker.
            if waiting:
                stack.enter_context(self.activity.wait_for_reports(waiting))
            try:
                with self.activity.submitting(project,task_id,resuming=resume), self.worker_lock:
                    response = (self.runner.resume_review(project,task_id,model_id) if resume
                                else self.runner.start_review(project,task_id))
            except Exception:
                # A failed first member must not strand its queued siblings.
                # Only a persisted transition by this attempt permits handoff.
                saved = self.service.store.verify_task_ownership(project,task_id) if receipt else None
                if (not saved or saved["status"]!="failed" or first.get("status") not in ("queued","interrupted")
                        or (not waiting and not first.get("comparisonId"))):
                    raise
                response = saved
            if first.get("comparisonId"):
                self.comparisons.after_review(project,first)
            if waiting and response.get("status") in ("completed","partial","failed"):
                rest = stack.pop_all()
                try:
                    threading.Thread(target=diag.bind(self._continue), args=(project, waiting, rest),
                                     daemon=True,name="papercheck-report-queue").start()
                except Exception:
                    rest.close()
                    raise
            return response
        finally:
            stack.close()

    def _release(self, project, receipt):
        with self.gate:
            self.reserved.discard((project,receipt))

    def _continue(self, project, waiting, contexts):
        with contexts:
            for row in waiting:
                try:
                    with self.worker_lock:
                        result = self.runner.start_review(project,row["taskId"])
                    if result.get("status")=="interrupted":
                        break
                except Exception:
                    # A malformed report with a saved failure must not lose later
                    # reports. A service/model interruption needs explicit resume.
                    saved = self.service.store.verify_task_ownership(project,row["taskId"])
                    if not saved or saved.get("status")!="failed":
                        break
                finally:
                    if row.get("comparisonId"):
                        self.comparisons.after_review(project,row)
