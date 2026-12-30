"""BE07 结果固化与查询。

固化：接收已分级去重的候选 findings，校验四标识归属、锚点、minTier，
按主位置排序后分配稳定文本编号（01、02…），原子保存全量结果。

查询：返回完整结果（表头 + findings 全量），供 BE13/FE04/FE05/FE06 使用。

编号稳定：筛选、导出与重开复用同一编号；切档不改编号。
"""

from __future__ import annotations

import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import (
    STATUS_AGGREGATING,
    STATUS_COMPLETED,
    STATUS_PARTIAL,
    TIER_ORDER,
    ApiError,
    ErrorCode,
    review_model_fields,
)
from .local_files import WINDOWS, check_id
from . import review_summary
from .store import Store, atomic_write_json, read_json, utc_now_iso

logger = logging.getLogger(__name__)

# 档位顺序索引：relaxed=0, standard=1, strict=2
_TIER_INDEX: dict[str, int] = {t: i for i, t in enumerate(TIER_ORDER)}


def _tier_at_least(tier: str, min_tier: str) -> bool:
    """判断 finding 在所选 tier 下是否可见。

    档位按宽松、标准、严格递进包含（契约 §3）：
    - 选 relaxed → 仅展示 minTier 为 relaxed 的意见
    - 选 standard → 展示 minTier 为 relaxed 或 standard 的意见
    - 选 strict → 展示全部意见

    即：所选 tier 的索引 >= minTier 的索引时可见。
    """
    t_idx = _TIER_INDEX.get(tier)
    mt_idx = _TIER_INDEX.get(min_tier)
    if t_idx is None or mt_idx is None:
        return False
    return t_idx >= mt_idx


def _validate_min_tier(severity: str, category: str, min_tier: str, references: list[dict] | None) -> str | None:
    """Only the wire type is validated here. Labels belong to the model."""
    return None if isinstance(min_tier, str) and min_tier in _TIER_INDEX else "模型未给出有效显示档位"


def _sort_key(finding: dict[str, Any]) -> tuple[int, int, int]:
    """按主位置自然顺序排序的排序键。

    排序优先级：
    1. 格式类型（pdf 按页码行号，docx 按章节段落）
    2. PDF: pageNo → lineNo
    3. DOCX: sectionNo → paragraphNo
    无定位信息时排在最后。
    """
    source = finding.get("source", {})
    # 显式排序字段优先
    sort_order = source.get("sortOrder")
    if isinstance(sort_order, (int, float)):
        return (0, int(sort_order), 0)

    if (preview := source.get("preview")) and preview.get("page") and preview.get("line"):
        return (0, int(preview["page"]), int(preview["line"]))
    page = source.get("pageNo", source.get("page", 0))
    line = source.get("indexLineNo") or source.get("lineNo") or source.get("line")
    if page and line:
        return (0, int(page), int(line))
    if page:
        return (0, int(page), 0)

    section = source.get("sectionNo", 0)
    para = source.get("paragraphNo", 0)
    if section:
        return (0, int(section), int(para))

    # 兜底：按 locationId 字符串排序
    loc_id = source.get("locationId", "")
    if loc_id:
        # Python's salted string hash changes across processes. Keep the
        # fallback deterministic while preserving the order of numbered IDs.
        parts = [int(n) for n in re.findall(r"\d{1,9}", loc_id)]
        return (1, parts[0] if parts else 0, parts[1] if len(parts)>1 else 0)

    # 无定位信息：排在最后
    return (2, 0, 0)


def assign_ids(findings: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按主位置排序后分配稳定文本编号（01、02…）。

    返回新列表，不修改原始 findings。编号为两位文本（不足补零），
    筛选、导出与重开复用同一编号；切档不改编号。
    """
    sorted_findings = sorted(findings, key=_sort_key)
    result = []
    for i, f in enumerate(sorted_findings, start=1):
        finding = dict(f)  # 浅拷贝
        finding["id"] = f"{i:02d}"
        result.append(finding)
    return result


def validate_findings(
    findings: list[dict[str, Any]],
    locator_query: Any | None = None,
    *,
    skip_anchor_check: bool = False,
) -> list[dict[str, Any]]:
    """校验 findings 的字段合规性，返回校验问题列表。

    每项问题：{"index": int, "field": str, "problem": str}
    locator_query 非 None 时校验锚点（BE05 validate_anchors）。
    skip_anchor_check=True 时跳过锚点校验（用于无定位索引的场景）。
    """
    problems: list[dict[str, Any]] = []

    for i, f in enumerate(findings):
        # severity
        severity = f.get("severity", "")
        if severity not in ("Error", "Warning"):
            problems.append({
                "index": i,
                "field": "severity",
                "problem": f"severity 必须为 Error 或 Warning，实际为 {severity}",
            })

        # category
        category = f.get("category", "")
        if not category:
            problems.append({
                "index": i,
                "field": "category",
                "problem": "category 不能为空",
            })

        # minTier
        min_tier = f.get("minTier", "")
        if not min_tier:
            problems.append({
                "index": i,
                "field": "minTier",
                "problem": "minTier 不能为空",
            })
        else:
            error = _validate_min_tier(
                severity, category, min_tier, f.get("references")
            )
            if error:
                problems.append({
                    "index": i,
                    "field": "minTier",
                    "problem": error,
                })

        # source
        source = f.get("source")
        if not source or not isinstance(source, dict):
            problems.append({
                "index": i,
                "field": "source",
                "problem": "source 不能为空且必须为对象",
            })

        # reason
        if not f.get("reason"):
            problems.append({
                "index": i,
                "field": "reason",
                "problem": "reason 不能为空",
            })

        # 锚点校验（BE05 validate_anchors）
        if locator_query is not None and not skip_anchor_check:
            from .locator import validate_anchors
            anchor_results = validate_anchors([f], locator_query)
            for ar in anchor_results:
                for prob in ar.get("problems", []):
                    problems.append({
                        "index": i,
                        "field": "source/related",
                        "problem": prob,
                    })

    return problems


def finalize_results(
    store: Store,
    project_id: str,
    document_version: str,
    task_id: str,
    result_id: str,
    findings: list[dict[str, Any]],
    coverage: dict[str, Any] | None = None,
    restricted_note: str = "",
    *,
    locator_query: Any | None = None,
    skip_anchor_check: bool = False,
    task_status: str = STATUS_COMPLETED,
) -> dict[str, Any]:
    """BE07 固化结果核心函数。

    1. 校验四标识归属（projectId、documentVersion、taskId、resultId）
    2. 校验 findings 字段（severity、category、minTier、source、reason）
    3. 校验锚点（locator validate_anchors，problems 非空拒绝或回查标记）
    4. 按主位置排序后分配稳定编号（01、02…文本编号）
    5. minTier 只核实可用的显示档位，保留模型的标签
    6. 原子保存全量结果（写临时文件再改名，重开可读）

    返回固化结果摘要。
    """
    # ---- 1. 四标识归属校验 ----
    task = store.verify_task_ownership(project_id, task_id)
    if task is None:
        raise ApiError(
            ErrorCode.NOT_FOUND,
            f"任务不存在或归属不匹配：projectId={project_id}, taskId={task_id}",
            404,
        )

    task_dv = task.get("documentVersion", "")
    if task_dv != document_version:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            f"documentVersion 不匹配：任务为 {task_dv}，提交为 {document_version}。"
            "请选取原项目与相应任务。",
        )

    # resultId 格式校验
    check_id(result_id, "resultId")

    # ---- 2-3. findings 字段与锚点校验 ----
    problems = validate_findings(
        findings,
        locator_query,
        skip_anchor_check=skip_anchor_check,
    )
    if problems:
        # 构建可读的错误信息
        lines = []
        for p in problems:
            lines.append(f"findings[{p['index']}].{p['field']}: {p['problem']}")
        msg = "findings 校验未通过：\n" + "\n".join(lines)
        raise ApiError(ErrorCode.INVALID_REQUEST, msg)

    # ---- 4. 排序与编号分配 ----
    numbered_findings = assign_ids(findings)

    # ---- 5. 本档统计 ----
    error_count = sum(1 for f in numbered_findings if f.get("severity") == "Error")
    warning_count = sum(1 for f in numbered_findings if f.get("severity") == "Warning")

    # ---- 6. 原子保存全量结果 ----
    result_data = {
        "resultId": result_id,
        "projectId": project_id,
        "documentVersion": document_version,
        "taskId": task_id,
        "status": task_status,
        "findings": numbered_findings,
        "findingsCount": len(numbered_findings),
        "errorCount": error_count,
        "warningCount": warning_count,
        "coverage": coverage or task.get("coverage", {}),
        "restrictedNote": restricted_note,
        "savedAt": utc_now_iso(),
        **review_model_fields(task),
    }

    results_dir = store.results_dir(project_id)
    result_path = results_dir / f"{result_id}.json"

    # 原子写入：写临时文件再改名
    try:
        atomic_write_json(result_path, result_data, exclusive=WINDOWS)
    except FileExistsError:
        raise ApiError(ErrorCode.REQUEST_CONFLICT, "同名清单已保存，请重新打开原任务。", 409) from None

    # 更新任务记录中的 resultId
    with store.edit_tasks(project_id) as tasks:
        for t in tasks:
            if t["taskId"] == task_id and t.get("documentVersion") == document_version:
                t["resultId"] = result_id
                t["finalizedAt"] = utc_now_iso()
                break

    logger.info(
        "结果固化完成：resultId=%s, projectId=%s, taskId=%s, findings=%d",
        result_id, project_id, task_id, len(numbered_findings),
    )

    return {
        "resultId": result_id,
        "projectId": project_id,
        "documentVersion": document_version,
        "taskId": task_id,
        "findingsCount": len(numbered_findings),
        "errorCount": error_count,
        "warningCount": warning_count,
        "status": task_status,
    }


def saved_list_ready(result: dict, task: dict) -> bool:
    """Validate the unfiltered list before announcing or presenting an outcome."""
    try:
        if not task or any(task[k] != result[k] for k in ("projectId", "taskId", "documentVersion", "resultId")):
            return False
        # A saved list may also be queried directly by the standalone results API.
        if result["status"] not in (STATUS_COMPLETED, STATUS_PARTIAL):
            return False
        if task.get("status") not in (result["status"], "queued"):
            return False
        rows = result["findings"]
        if (not isinstance(rows, list) or type(result["findingsCount"]) is not int
                or result["findingsCount"] != len(rows) or not isinstance(result.get("coverage", {}), dict)):
            return False
        if not all(isinstance(f, dict) and isinstance(f.get("id"), str) and f["id"] for f in rows):
            return False
        if validate_findings(rows, skip_anchor_check=True):
            return False
        return (result.get("errorCount") == sum(f["severity"] == "Error" for f in rows)
                and result.get("warningCount") == sum(f["severity"] == "Warning" for f in rows))
    except (TypeError, KeyError, AttributeError, ValueError, RecursionError):
        return False


def load_result(store: Store, project_id: str, result_id: str) -> dict[str, Any]:
    """从磁盘加载已固化的结果。

    四标识共同校验归属。项目或版本失配时拒绝读取。
    """
    check_id(result_id, "resultId")
    if not store.resolve_project_dir(project_id):
        raise ApiError(ErrorCode.PROJECT_NOT_FOUND,"请重新选择项目。",404)
    result_path = store.results_dir(project_id) / f"{result_id}.json"
    if (not result_path.is_file() or result_path.resolve() != result_path
            or not result_path.is_relative_to(store.root)):
        raise ApiError(ErrorCode.NOT_FOUND, f"结果不存在：{result_id}", 404)

    try:
        result = read_json(result_path)
        if not isinstance(result, dict) or result.get("resultId") != result_id:
            raise ValueError
    except (ValueError, OSError, RecursionError):
        raise ApiError(ErrorCode.IO_ERROR, "清单暂时无法读取，请检查已保存的文件后重新读取。", 409) from None

    # 四标识校验
    if result.get("projectId") != project_id:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            f"projectId 不匹配：结果属于 {result.get('projectId')}，请求 {project_id}。"
            "请选取原项目与相应任务。",
        )

    return result


def _window_time(value: Any) -> datetime | None:
    # Accept only the timestamp format used by the journal, including a zone.
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{1,6})?(?:Z|[+-]\d\d:[0-5]\d)", value, re.ASCII
    ):
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _unique_receipts(rows, key):
    """Withhold ambiguous entries, including a duplicate with a different status."""
    by_key = {}
    if isinstance(rows, list):
        for row in rows:
            name = row.get(key) if isinstance(row, dict) else None
            if isinstance(name, str):
                by_key[name] = row if name not in by_key else None
    return [row for row in by_key.values() if row is not None]


def _review_windows(task: dict, result: dict) -> dict:
    """Project completed unit intervals after saved_list_ready verified the four IDs."""
    from .ai.review_skills import HISTORY_STEPS
    from .ai.review_skills import expand_receipts

    created = _window_time(task.get("createdAt"))
    saved = _window_time(result.get("savedAt"))
    if not saved or task.get("status") != result["status"]:
        return {}

    def belongs(row):
        return all(row[k] == result[k] for k in ("projectId", "taskId", "documentVersion", "resultId") if k in row)

    windows = {}
    for row in _unique_receipts(task.get("executions"), "unitId"):
        unit, attempt, receipt = row["unitId"], row.get("attempt"), row.get("result")
        if (unit not in (*HISTORY_STEPS, "semantic") or row.get("status") != "completed"
                or not row.get("taskId") or not row.get("documentVersion") or not belongs(row)
                or type(attempt) is not int or not 1 <= attempt <= 3
                or not isinstance(receipt, dict) or receipt.get("direction") != unit
                or receipt.get("failed") or receipt.get("status", "completed") != "completed"
                or not belongs(receipt)):
            continue
        start, end = _window_time(row.get("startedAt")), _window_time(row.get("completedAt"))
        if not start or not end or not start <= end <= saved or (created and start < created):
            continue
        window = {key: row[key] for key in ("unitId", "startedAt", "completedAt", "attempt")}
        windows[unit] = window
        # Use exactly the parent/child relationships accepted during aggregation.
        children = _unique_receipts(receipt.get("additionalChecks"), "direction")
        for check in expand_receipts([{"direction": unit, "additionalChecks": children}])[1:]:
            if (isinstance(check.get("findings"), list) and not check.get("failed")
                    and check.get("status", "completed") == "completed" and belongs(check)):
                windows[check["direction"]] = window
    return windows


def query_results(
    store: Store,
    project_id: str,
    task_id: str,
    result_id: str,
    tier: str | None = None,
    *,
    include_context: bool = True,
) -> dict[str, Any]:
    """查询固化结果（BE13/FE04/FE05/FE06 使用）。

    返回完整结果：
    - 表头：文件名、版本、档位、检查范围、受限说明、本档 Error/Warning 数量
    - findings 全量（按所选档位筛选，保留原始编号）

    tier 为 None 时返回全部 findings（不筛选）。
    tier 指定时，返回 minTier 在该档及以下的全部意见（契约 §3 档位递进包含）。
    """
    result = load_result(store, project_id, result_id)

    # 四标识校验：确认 taskId 匹配
    if result.get("taskId") != task_id:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            f"taskId 不匹配：结果属于 {result.get('taskId')}，请求 {task_id}。"
            "请选取原项目与相应任务。",
        )

    task = store.verify_task_ownership(project_id, task_id)
    if not saved_list_ready(result, task):
        raise ApiError(ErrorCode.IO_ERROR, "本轮状态或清单内容暂未核对通过，请检查保存情况后重新读取。", 409)
    visible = display_result(result, task, tier)
    if include_context:
        from .context_view import project_contexts
        visible["contexts"] = project_contexts(store, task, visible["findings"])
    if windows := _review_windows(task, result):
        visible["reviewWindows"] = windows
    if task.get("archive"):
        from .project_outputs import public_archive
        visible["archive"] = visible["header"]["archive"] = public_archive(store,task)
    return visible


def display_result(result, task, tier):
    """Prepare a view of an already verified result, without issuing a second audit."""
    all_findings = result["findings"]

    # 按档位筛选
    if tier is not None:
        if tier not in _TIER_INDEX:
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                f"无效档位：{tier}。有效值：relaxed/standard/strict",
            )
        filtered = [f for f in all_findings if _tier_at_least(tier, f.get("minTier", "strict"))]
    else:
        filtered = all_findings

    # 本档统计
    error_count = sum(1 for f in filtered if f.get("severity") == "Error")
    warning_count = sum(1 for f in filtered if f.get("severity") == "Warning")

    # 从同一份任务记录获取文件名
    original_name = task.get("originalName", "") if task else ""
    model_fields = review_model_fields(result)
    # Visibility follows the current member set, while the immutable findings
    # stay exactly as saved, including when a peer was in trash at completion.
    if task and task.get("comparisonUnavailable"):
        model_fields.pop("comparisonId",None)
        model_fields["comparisonUnavailable"] = True
    elif task and task.get("comparisonId"):
        model_fields["comparisonId"] = task["comparisonId"]
        model_fields.pop("comparisonUnavailable",None)

    return {
        "header": {
            "originalName": original_name,
            "documentVersion": result.get("documentVersion", ""),
            "tier": tier,
            "checkedScope": ((task or {}).get("coverage", {}) if (task or {}).get("fullReview")
                             and task.get("resultId") == result.get("resultId") else result.get("coverage", {})),
            "restrictedNote": result.get("restrictedNote", ""),
            "errorCount": error_count,
            "warningCount": warning_count,
            **model_fields,
        },
        **model_fields,
        "resultId": result.get("resultId", ""),
        "projectId": result.get("projectId", ""),
        "taskId": result.get("taskId", ""),
        "documentVersion": result.get("documentVersion", ""),
        "status": result.get("status", ""),
        **review_summary.summary({**result,"format":(task or {}).get("format")}, filtered),
        "findings": filtered,
        "findingsCount": len(filtered),
        "errorCount": error_count,
        "warningCount": warning_count,
        "savedAt": result.get("savedAt", ""),
    }


class ResultService:
    """BE07 结果固化与查询服务。

    封装 finalize_results 和 query_results，提供与 Orchestrator 衔接的接口。
    """

    def __init__(self, store: Store):
        self.store = store
        self._lock = threading.Lock()

    def finalize(
        self,
        project_id: str,
        document_version: str,
        task_id: str,
        result_id: str,
        findings: list[dict[str, Any]],
        coverage: dict[str, Any] | None = None,
        restricted_note: str = "",
        locator_query: Any | None = None,
        skip_anchor_check: bool = False,
        task_status: str = STATUS_COMPLETED,
    ) -> dict[str, Any]:
        """固化结果（线程安全）。"""
        with self._lock:
            return finalize_results(
                self.store,
                project_id,
                document_version,
                task_id,
                result_id,
                findings,
                coverage,
                restricted_note,
                locator_query=locator_query,
                skip_anchor_check=skip_anchor_check,
                task_status=task_status,
            )

    def query(
        self,
        project_id: str,
        task_id: str,
        result_id: str,
        tier: str | None = None,
        *,
        include_context: bool = True,
    ) -> dict[str, Any]:
        """查询结果（线程安全）。"""
        with self._lock:
            return query_results(self.store, project_id, task_id, result_id, tier,
                                 include_context=include_context)

    def reload(self, project_id: str, result_id: str) -> dict[str, Any]:
        """重开读取（线程安全）。"""
        with self._lock:
            return load_result(self.store, project_id, result_id)
