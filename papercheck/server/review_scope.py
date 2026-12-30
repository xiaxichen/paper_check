"""Freeze the locally inventoried files and destination before a full review."""
from __future__ import annotations

import uuid
import sys
from pathlib import Path

from .adapters import model_binding
from .ai.chapters import fingerprint
from .local_files import check_id
from .material_batches import reference_sources
from .models import ApiError, ErrorCode
from .snapshot import sha256_of_file
from .store import utc_now_iso


def _require(ok, message="本轮审查范围或版本已变化，请重新核对。"):
    if not ok:
        raise ApiError(ErrorCode.INVALID_REQUEST, message, 409)


def prepare_readers(task, *, inherit=None):
    """Set the reader version only at intake, never when opening a saved task."""
    if inherit is not None:
        for field in ("wordTablesVersion", "materialOcr", "wordImageText"):
            if field in inherit:
                task[field]=inherit[field]
        return
    task["wordTablesVersion"]=2
    if sys.platform=="darwin" and task.get("modelCallLimit")=="all" and task.get("format")=="docx":
        task["wordImageText"]=True
    refs=(task.get("materials") or {}).get("files",[])[1:]
    if (sys.platform=="darwin" and task.get("modelCallLimit")=="all" and
            any(entry["path"].lower().endswith(".pdf") for entry in refs)):
        task["materialOcr"]=True


def _reader_grant(task):
    version = task.get("wordTablesVersion", 1)
    _require(type(version) is int and version in (1, 2), "该轮读取范围无法核实，请重新选择材料。")
    # Preserve the exact grant of versions up to and including 3034.
    parts = ["word-tables", version] if version == 2 else []
    if "wordImageText" in task:
        _require(version==2 and task["wordImageText"] is True and task.get("format")=="docx"
                 and task.get("modelCallLimit")=="all", "图中文字的识别范围已变化，请重新清点。")
        parts.append("visible-word-figure-text-v1")
    if "materialOcr" in task:
        _require(version==2 and task["materialOcr"] is True and task.get("modelCallLimit")=="all",
                 "扫描附件的识别范围已变化，请重新清点。")
        parts.append("visible-pdf-reference-text")
    return parts


def comparison_grant(task):
    # The membership is hidden while any peer is in trash. Pin a separate
    # receipt so a missing peer cannot invalidate an individual review grant.
    return fingerprint(["ai-comparison/1", task["projectId"],task["taskId"],
                        task["documentVersion"],task["sourceSha256"],task["modelBinding"],
                        task.get("thinkingMode"),task.get("comparisonMode"),
                        task.get("comparisonId"),task.get("comparisonMembers"),*_reader_grant(task)])


def require_comparison(task):
    _require(task.get("comparisonMode") == "ai" and task.get("comparisonId")
             and task.get("comparisonMembers") and task.get("comparisonGrant") == comparison_grant(task),
             "主报告互查范围已变化，请重新核对选中的文件。")


def _grant(task, hidden):
    return fingerprint(["ai-review/v2", task["projectId"], task["taskId"], task["documentVersion"],
                        task["sourceSha256"], task["originalName"], task.get("materials"),
                        task.get("modelBinding"), task.get("thinkingMode"), bool(task.get("pdfVision")),
                        task.get("modelCallLimit"), task.get("comparisonGrant"), hidden,*_reader_grant(task)])


def bind_limited(task):
    """The legacy API may explicitly select an AI and a bounded, visible-only scope."""
    limit = task.get("modelCallLimit")
    if type(limit) is int and limit in (24, 96, 240):
        _require(task.get("reviewMode") == "ai-only" and task.get("modelBinding"),
                 "请先选择模型和送审范围。")
        task.update(fullReview=True, includeHidden=False, scopeConfirmedAt=utc_now_iso(),
                    scopeGrant=_grant(task, False))


def require_permission(task):
    _require(task.get("reviewMode") == "ai-only",
             "旧版审查记录已保留。请从原稿另开 AI 审查，确认材料范围后再提交。")
    _require(task.get("fullReview") is True and type(task.get("includeHidden")) is bool
             and task.get("scopeGrant") == _grant(task, task.get("includeHidden")),
             "请先清点并确认本轮发送范围。")
    _require(task.get("modelBinding") and model_binding(task.get("modelConfigId")) == task["modelBinding"],
             "请先重新选择原模型和服务地址。")


def inventory(store, task, hidden):
    from .source_coverage import preflight
    path = Path(task["snapshotPath"])
    version = check_id(task["documentVersion"], "documentVersion")
    _require(path.parent == store.snapshots_dir(task["projectId"]) / version and path.resolve() == path
             and path.is_file() and sha256_of_file(path) == task["sourceSha256"], "主稿快照已变化，请重新选稿。")
    sources = [(path, (task.get("materials") or {}).get("main") or task["originalName"])]
    if task.get("materials"):
        sources.extend(reference_sources(store, task))
    _reader_grant(task)
    return preflight(sources, include_hidden=hidden, word_tables_version=task.get("wordTablesVersion", 1),
                     **({"material_ocr": True} if task.get("materialOcr") else {}),
                     **({"word_image_text": True} if task.get("wordImageText") else {}))


def selected_profile(task, selected):
    """Allow a user to reselect an identical destination, never a changed model/route."""
    from .adapters import verified_model_matches
    selected = selected or task.get("modelConfigId")
    _require(isinstance(selected,str) and task.get("modelBinding") and
             model_binding(selected)==task["modelBinding"],"请先重新选择原模型和服务地址。")
    if task.get("modelConfigId")!=selected:
        _require(verified_model_matches(dict(task,modelConfigId=selected)),
                 "请先验证原有模型，原轮范围和思考模式会保留。")
    return selected


def scope(service, body, *, authorize=False):
    store = service.store
    project = check_id(body.get("projectId"), "projectId")
    tid = check_id(body.get("taskId"), "taskId")
    hidden = body.get("includeHidden", False)
    _require(type(hidden) is bool)
    rows = store.load_tasks(project)
    first = next((t for t in rows if t["taskId"] == tid), None)
    _require(first and first["status"] == "queued")
    group = [t for t in rows if t["status"] == "queued" and (t["taskId"] == tid or
             first.get("batchRequest") and t.get("batchRequest") == first["batchRequest"])]
    view = {"files": [], "gaps": [], "excluded": [], "warnings": [], "known": True, "includeHidden": hidden}
    view["sendPdfImages"] = any(t.get("pdfVision") for t in group)
    if any(t.get("wordImageText") for t in group):
        view["wordImageText"]=True
    if any(t.get("materialOcr") for t in group):
        view["materialOcr"]=True
    view["comparisonMembers"] = sorted(t["materials"]["main"] for t in group
                                       if t.get("comparisonMode")=="ai")
    grants, sessions = {}, {}
    for task in group:
        if task.get("comparisonMode") == "ai" or task.get("comparisonGrant"):
            require_comparison(task)
        _require(task.get("reviewMode") == "ai-only" and task.get("modelCallLimit") == "all" and not task.get("fullReview"),
                 "该轮已有原授权，请按原范围继续。")
        sessions[task["taskId"]] = selected_profile(task, body.get("modelConfigId"))
        part = inventory(store, task, hidden)
        report = (task.get("materials") or {}).get("main") or task["originalName"]
        for key in ("files", "gaps", "excluded", "warnings"):
            view[key].extend(dict(item, report=report) for item in part[key])
        view["known"] &= part["known"]
        grants[task["taskId"]] = _grant(task, hidden)
    view["fingerprint"] = fingerprint([grants, sessions, view])
    if not authorize:
        return view
    _require(body.get("fingerprint") == view["fingerprint"])
    with store.edit_tasks(project) as records:
        _require([t for t in records if t["taskId"] in grants] == group)
        for task in records:
            if task["taskId"] in grants:
                task.update(fullReview=True, modelConfigId=sessions[task["taskId"]], includeHidden=hidden, scopeGrant=grants[task["taskId"]],
                            scopeConfirmedAt=utc_now_iso())
    return {"fullReview": True}


def _human_review(store, old, body):
    """An expert acknowledgement is a reversible overlay, never an AI receipt."""
    ids=body.get("ids")
    _require(isinstance(ids,list) and len(ids)==1 and isinstance(ids[0],str),
             "请逐项核对人工记录。")
    with store.edit_tasks(old["projectId"]) as records:
        task=next((row for row in records if row.get("taskId")==old["taskId"]),None)
        _require(task==old, "该轮核查状态已更新，请重新打开。")
        full=task["coverage"]["fullReview"]
        matches=[r for r in full["items"] if r.get("id")==ids[0] and r.get("status")=="manual"]
        _require(len(matches)==1, "只有待人工位置可以登记人工核对。")
        item=matches[0]
        prior=item.get("manualReview") or {}
        _require(body.get("manualRevision")==prior.get("revision",""),
                 "这条人工核对记录已更新，请重新打开。")
        decision=body.get("decision")
        main_id=body.get("mainId","")
        if body.get("action")=="undo":
            _require(prior and main_id==prior.get("mainId") and decision==prior.get("decision"),
                     "请重新读取这条人工记录。")
            del item["manualReview"]
        else:
            _require(not prior, "该位置已有人工记录，如需更改请先撤销。")
            relation=item.get("group")=="relation" and item.get("attempts")==0
            if relation:
                _require(decision in ("matched","different") and isinstance(main_id,str)
                         and any(r.get("group")=="main" and r.get("id")==main_id and r.get("sources")
                                 for r in full["items"]), "请在本轮选择可对照的主稿位置。")
            else:
                _require(decision=="reviewed" and main_id=="", "请确认本轮人工核对的位置。")
            item["manualReview"]={"at":utc_now_iso(),"revision":uuid.uuid4().hex,
                                  "decision":decision,"mainId":main_id}
        return full


def disposition(service, body):
    """User decisions are overlays. Original, numbered results remain immutable."""
    store = service.store
    project = check_id(body.get("projectId"), "projectId")
    tid = check_id(body.get("taskId"), "taskId")
    old = store.verify_task_ownership(project, tid)
    _require(old and old.get("fullReview") and old.get("status") == "partial" and old.get("resultId")
             and all(old.get(k) == body.get(k) for k in ("documentVersion", "resultId")))
    full = old["coverage"].get("fullReview", {})
    if body.get("action") in ("confirm","undo"):
        return _human_review(store,old,body)
    _require(not ({"manualRevision","decision","mainId"} & body.keys()))
    pending = {r["id"] for r in full.get("items", []) if r["status"] == "pending"}
    ids = body.get("ids", [])
    _require(isinstance(ids, list) and all(isinstance(i, str) and i in pending for i in ids)
             and len(ids) == len(set(ids)) and pending, "请选择仍需补查的位置。")
    if body.get("action") == "manual":
        _require(ids)
        with store.edit_tasks(project) as records:
            task = next((r for r in records if r["taskId"] == tid), None)
            _require(task == old)
            full = task["coverage"]["fullReview"]
            for item in full["items"]:
                if item["id"] in ids:
                    item.update(status="manual", manualAt=utc_now_iso(), reason="已转人工核实 · " + item["reason"])
            return full
    _require(body.get("action") == "repair")
    _require(old.get("reviewMode") == "ai-only", "旧轮结果已保留。请使用原稿另开 AI 审查。")
    _require(old.get("scopeGrant")==_grant(old, old.get("includeHidden")), "原轮次的授权范围已变化，请重新选稿。")
    model = body.get("modelConfigId") or old["modelConfigId"]
    _require(isinstance(model, str) and old.get("modelBinding") and model_binding(model) == old["modelBinding"],
             "补查需选择同一模型与服务地址。")
    source = service._recheck_source(old)
    record, _ = service.create_review(project, "req-" + uuid.uuid4().hex[:12], str(source), model,
        uploaded_name=old["originalName"], model_call_limit=old["modelCallLimit"], pdf_vision=bool(old.get("pdfVision")),
        _retry_from=old, _retain_terms=True)
    with store.edit_tasks(project) as records:
        task = next(r for r in records if r["taskId"] == record["taskId"])
        _require(task["status"] == "queued" and task["modelBinding"] == old["modelBinding"])
        task.update(fullReview=True, includeHidden=old["includeHidden"], repairOf=tid,
                    repairIds=ids or sorted(pending), scopeConfirmedAt=old["scopeConfirmedAt"],
                    scopeGrant=_grant(task, old["includeHidden"]))
    service.record_doc_history(task)
    return task
