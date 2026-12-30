"""File the strict result, using only the verified task's original project binding."""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import re
import tempfile
import threading
import unicodedata
from zipfile import ZipFile

from . import workspace, workspace_archive as disk, exporter, results
from .local_files import check_id
from .models import ApiError, ErrorCode, STATUS_COMPLETED, STATUS_PARTIAL
from .project_library import associate, submit

_RETRY = threading.Lock()
_DONE = (STATUS_COMPLETED, STATUS_PARTIAL)


def attach_submission(store, task, snapshot, prior):
    """Also support the single-upload, revision and manual retry routes."""
    if prior and prior.get("archive") and prior.get("archivePin"):
        data=deepcopy(prior["archive"])
        data["results"]={"status":"pending","message":"等待本轮审查完成。","paths":[]}
        data.pop("available",None)
        task.update(archive=data,archivePin=prior["archivePin"])
        return
    bound=workspace.target(store,task["projectId"])
    if not bound or prior and prior.get("materials"):
        return
    task["originalName"]=unicodedata.normalize("NFC",task["originalName"])
    expanded=0
    if task["format"]=="docx":
        from .materials import _Batch
        check=_Batch(snapshot.parent)
        if reason:=check._document_error(snapshot):
            raise ApiError(ErrorCode.CORRUPT_FILE,reason)
        expanded=check.office_bytes
    item={"file":snapshot,"path":task["originalName"],"size":task["sizeBytes"],
          "sha256":task["sourceSha256"],"expandedSize":expanded}
    receipt=submit(bound,task["projectId"],{"kind":"files","items":[item]},[item["path"]],{})
    associate(task,bound,receipt)


def _correct_target(store, task):
    try:
        current=workspace.target(store,task["projectId"])
    except (ApiError,OSError):
        return None
    if current and workspace.pin(current)==task.get("archivePin"):
        return current
    return None


def public_archive(store,task):
    view=dict(task["archive"])
    view["available"] = _correct_target(store,task) is not None
    return view


def _name(original):
    stem=unicodedata.normalize("NFC",Path(original).stem)
    stem=re.sub(r'[\x00-\x1f<>:"/\\|?*]',"_",stem).strip(" .")
    # Leave space for the human-readable date, task discriminator, and suffix.
    return stem.encode("utf-8")[:132].decode("utf-8",errors="ignore").rstrip(" .") or "报告"


def _write(store,task):
    project=task["projectId"]
    bound=_correct_target(store,task)
    if not bound:
        raise ApiError(ErrorCode.REQUEST_CONFLICT,
                       "工作目录已移动、更换或解除。请恢复原目录后重试归档，也可手动另存清单。",409)
    result=results.load_result(store,project,task["resultId"])
    current=store.verify_task_ownership(project,task["taskId"])
    if (not current or any(current.get(k)!=task.get(k) for k in
                         ("documentVersion","taskId","projectId","resultId","archivePin"))
            or not results.saved_list_ready(result,task)):
        raise ApiError(ErrorCode.IO_ERROR,"本轮清单和项目记录需要核对，请重新打开审查历史。",409)
    data=results.display_result(result, task, "strict")
    from .context_view import project_contexts
    data["contexts"] = project_contexts(store, task, data["findings"])
    base=_name(task["originalName"])
    date=re.sub("[^0-9]","",result.get("savedAt","")[:19])
    time=f"{date[:4]}-{date[4:6]}-{date[6:8]} {date[8:10]}{date[10:12]}{date[12:14]}"
    filename=f"{base} - 审查清单"
    folder=f"{time} {base} [{task['taskId'][-8:]}]"
    main=task.get("materials",{}).get("main",task["originalName"])
    archive=task["archive"]
    records={item["path"]:item for item in archive["materials"]["files"]}
    metadata={"report":records[main]["archivedPath"],"tier":"strict","status":task["status"],
              "references":[row["archivedPath"] for p,row in records.items() if p!=main],
              "revision":archive["revision"],"savedAt":result["savedAt"],
              "errors":data["errorCount"],"warnings":data["warningCount"],
              "documentVersion":task["documentVersion"]}
    with tempfile.TemporaryDirectory(prefix="papercheck-result-pair-") as tmp:
        folder_path=Path(tmp)
        targets={f"{filename}.{ext}":folder_path/("result."+ext) for ext in ("xlsx","docx")}
        # Keep both files in a private staging directory until both are verified.
        for path,build in zip(targets.values(),(exporter._build_xlsx,exporter._build_docx)):
            document=build(data)
            try:
                document.save(path)
            finally:
                if hasattr(document,"close"):
                    document.close()
            with ZipFile(path) as z:
                if z.testzip() is not None:
                    raise ApiError(ErrorCode.IO_ERROR,"清单文件校验未通过，请重试归档。")
        with workspace.BINDINGS:
            if _correct_target(store,task)!=bound:
                raise ApiError(ErrorCode.REQUEST_CONFLICT,"项目工作目录已变更，请恢复后重试。",409)
            saved=disk.write_result_pair(*bound,project,folder=folder,files=targets,
                                         task_id=task["taskId"],result_id=task["resultId"],
                                         metadata=metadata)
    return {"status":"saved","paths":list(saved.values()),
            "message":"严格档 Excel 和 Word 已保存到工作目录的「审查结果」。"}


def file_result(store,task):
    """Archival I/O failures never turn a valid review into a model retry."""
    if not task.get("archive") or task.get("status") not in _DONE:
        return
    try:
        receipt=_write(store,task)
    except Exception as exc:
        message="清单已保存在应用中。请检查原工作目录的权限和剩余空间，重试归档或手动另存。"
        if isinstance(exc,ApiError) and "工作目录" in exc.message:
            message=exc.message
        receipt={"status":"failed","paths":[],"message":message}
    task["archive"]["results"]=receipt
    task["archive"]["available"]=_correct_target(store,task) is not None


def retry_archive(store, project, task_id, result_id):
    for value,kind in ((project,"projectId"),(task_id,"taskId"),(result_id,"resultId")):
        check_id(value,kind)
    with _RETRY:
        if not store.resolve_project_dir(project):
            raise ApiError(ErrorCode.PROJECT_NOT_FOUND,"请重新选择原项目。",404)
        task=store.verify_task_ownership(project,task_id)
        if (not task or not task.get("archive") or task.get("status") not in _DONE
                or task.get("resultId")!=result_id):
            raise ApiError(ErrorCode.REQUEST_CONFLICT,"本次归档与已保存的审查记录不匹配。",409)
        if not _correct_target(store,task):
            raise ApiError(ErrorCode.REQUEST_CONFLICT,"请先恢复提交时的工作目录，再重试归档。",409)
        previous = task["archive"].get("results",{})
        file_result(store,task)
        if previous.get("status")=="saved" and task["archive"]["results"]["status"]!="saved":
            raise ApiError(ErrorCode.REQUEST_CONFLICT,"重试归档未成功，已保留上次保存位置。请检查工作目录。",409)
        with store.edit_tasks(project) as rows:
            row=next((r for r in rows if r["taskId"]==task_id),None)
            if (not row or row.get("resultId")!=result_id or
                    row.get("documentVersion")!=task["documentVersion"]):
                raise ApiError(ErrorCode.REQUEST_CONFLICT,"项目记录发生变化，请重开清单。",409)
            row["archive"]=task["archive"]
        return task["archive"]
