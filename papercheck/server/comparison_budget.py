"""Cross-document charges belong to the specific, immutable member rounds.

Mirror counts inside each member's private cache. Removing a peer hides/removes
the shared report but must never restore a survivor's consumed request budget.
Counters contain no text or model settings. Limited tasks share the chat lease.
"""
from contextlib import contextmanager, ExitStack

from .local_files import check_id, local_path, file_lock
from .models import ApiError, ErrorCode
from .store import atomic_write_json, read_json


def _path(store,task):
    folder = store.cache_dir(check_id(task["projectId"],"projectId"))
    path = local_path(folder / check_id(task["documentVersion"],"documentVersion") / "cross-usage.json")
    if path.resolve()!=path or path.is_symlink() or (path.exists() and
            (not path.is_file() or path.lstat().st_nlink!=1)):
        raise ApiError(ErrorCode.IO_ERROR,"互查用量记录已变化，请核对项目。",409)
    return path


def _owner(task):
    return {key:task[key] for key in ("taskId","projectId","documentVersion","sourceSha256","comparisonGrant")}


def used_for_task(store,task):
    if not task.get("comparisonGrant"):
        return 0
    try:
        path=_path(store,task)
        if not path.exists():
            return 0
        data=read_json(path)
        if (not isinstance(data,dict) or data.get("owner")!=_owner(task)
                or type(data.get("calls")) is not int or data["calls"]<0):
            raise ValueError()
        return data["calls"]
    except (TypeError,KeyError,ValueError,OSError):
        raise ApiError(ErrorCode.IO_ERROR,"互查用量无法核实，请重开本轮记录。",409) from None


def record_send(store,task):
    path=_path(store,task)
    count=used_for_task(store,task)+1
    atomic_write_json(path, {"owner":_owner(task),"calls":count})
    return count


@contextmanager
def reserve(group):
    """Check prior usage while serializing any overlapping limit-bound discussions."""
    from .review_chat import _paths, used_for_task as chat_sends
    with ExitStack() as stack:
        limits={}
        for t in sorted(group.tasks,key=lambda item:item["taskId"]):
            if type(t.get("modelCallLimit")) is not int or t.get("status")=="failed":
                continue
            root=group.store.resolve_project_dir(t["projectId"])
            if not root:
                raise ApiError(ErrorCode.NOT_FOUND,"原项目已变化。",404)
            stack.enter_context(file_lock(_paths(root,t)[1]))
            count=(t.get("coverage",{}).get("modelReview") or {}).get("calls",0)
            if type(count) is not int or count<0:
                raise ValueError("审查次数无法核对。")
            limits[t["taskId"]]=max(0,t["modelCallLimit"]-count-chat_sends(group.store,t)-used_for_task(group.store,t))
        yield limits
