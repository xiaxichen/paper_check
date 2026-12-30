"""BE08 Excel 导出、BE09 Word 导出与 BE13 导出契约。

导出取发起时所选档位的完整清单（契约 §3），不受临时筛选影响。
七列统一口径：序号、等级、问题类别、原文位置、原文摘录、对照位置与内容、判断依据。
表头：文件名、版本、档位、检查范围、受限说明、本档 Error/Warning 数量。

Excel 防公式注入：以 =+-@ 开头的单元格文本加前缀单引号并设为文本格式。
Word（DOCX）为纯文本承载，无公式语义，长摘录完整不截断。
零条保留摘要与表头。导出动作不改任务状态。成功返回路径，失败/取消保留清单。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, BinaryIO

from docx import Document
from docx.enum.section import WD_ORIENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.shared import Cm, Pt
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

from .models import ApiError, ErrorCode, STATUS_FAILED, STATUS_COMPLETED, STATUS_PARTIAL
from .local_files import WINDOWS, local_path, publish_file, storage_error
from .results import query_results
from .store import Store

logger = logging.getLogger(__name__)

TIER_LABELS: dict[str, str] = {
    "relaxed": "宽松",
    "standard": "标准",
    "strict": "严格",
}

REFERENCE_KIND_LABELS: dict[str, str] = {
    "domestic": "国内依据",
    "international": "国际补充依据",
    "model": "模型提及，出处待核",
}

SEVERITY_LABELS: dict[str, str] = {
    "Error": "Error",
    "Warning": "Warning",
}

# 契约 §3 七列统一口径
SEVEN_COLUMNS = [
    "序号",
    "等级",
    "问题类别",
    "原文位置",
    "原文摘录",
    "对照位置与内容",
    "判断依据",
]

# 表头行标签
HEADER_LABELS = [
    "文件名",
    "版本",
    "档位",
    "检查范围",
    "受限说明",
    "Error 数量",
    "Warning 数量",
]

# 公式注入前缀字符
_FORMULA_PREFIXES = ("=", "+", "-", "@")

# 列宽（字符数，近似）
_COLUMN_WIDTHS = [16, 14, 19, 30, 46, 50, 58]


def _display_category(finding: dict) -> str:
    value = str(finding.get("category", ""))
    return {"I01": "图形疑似复用", "I02": "表内数据重复"}.get(value, value)


def _sanitize_text(value: Any) -> str:
    """保留原文的负号等符号，公式保护通过 XLSX 类型和样式实现。"""
    return str(value) if value is not None else ""


def _write_cell(ws, row: int, col: int, value: Any, *, bold: bool = False) -> None:
    """写入单元格，文本类型防公式注入。"""
    cell = ws.cell(row=row, column=col)
    text = _sanitize_text(value)
    if len(text) > 16383 and len(text.encode("utf-16-le")) > 65534:
        # Excel limits a single cell to 32,767 UTF-16 units. Preserve every
        # code point in an explicitly indexed continuation sheet.
        book = ws.parent
        if "长文本" not in book.sheetnames:
            extra = book.create_sheet("长文本")
            for n, label in enumerate(("清单位置","原编号或摘要","片段序号","完整内容（按片段序号连续读取）"),1):
                _write_cell(extra,1,n,label,bold=True)
            extra.freeze_panes = "D2"
            for col_id,width in zip("ABCD",(14,20,12,96)):
                extra.column_dimensions[col_id].width=width
            extra.sheet_properties.pageSetUpPr.fitToPage = True
            extra.page_setup.fitToWidth = 1
            extra.page_setup.fitToHeight = 0
            extra.print_title_rows = "1:1"
        extra = book["长文本"]
        first = extra.max_row+1
        for part,off in enumerate(range(0,len(text),840),1):
            line = first + part - 1
            for n, content in enumerate((cell.coordinate,ws.cell(row,1).value,str(part),text[off:off+840]),1):
                _write_cell(extra,line,n,content)
            extra.row_dimensions[line].height = 365
        extra.auto_filter.ref = f"A1:D{extra.max_row}"
        text = text[:240] + f"…【全文见“长文本”表第{first}–{extra.max_row}行】"
    cell.value = text
    cell.data_type = "s"  # 强制字符串类型
    if text.lstrip().startswith(_FORMULA_PREFIXES):
        cell.quotePrefix = True
    if bold:
        cell.font = Font(bold=True)
    cell.alignment = Alignment(wrap_text=True, vertical="top")


def _format_source_location(source: dict) -> str:
    from .position import format_location
    return format_location(source)


def _format_related(related: list[dict] | None, checked_scope: list[str] | None) -> str:
    """格式化对照列：保留全部 related 证据和 checkedScope 已查范围。"""
    parts = []
    if related:
        for i, r in enumerate(related, 1):
            loc = _format_source_location(r)
            excerpt = r.get("excerpt", r.get("text", ""))
            if excerpt:
                parts.append(f"对照{i}：{loc} — {excerpt}")
            else:
                parts.append(f"对照{i}：{loc}")
    if checked_scope:
        scope_text = "、".join(str(s) for s in checked_scope)
        parts.append(f"已查范围：{scope_text}")
    return "\n".join(parts) if parts else ""


def _format_references(references: list[dict] | None) -> str:
    """格式化依据列中的 references 标注。

    每份指南各一项，分别标"国内依据"或"国际补充依据"，
    保留 title、version、section、relevance。
    """
    if not references:
        return ""
    parts = []
    for ref in references:
        kind = ref.get("kind", "")
        kind_label = REFERENCE_KIND_LABELS.get(kind, "出处待核")
        if not ref.get("referenceId") and kind != "model":
            kind_label = "出处待核"
        title = ref.get("title", "")
        version = ref.get("version", "")
        section = ref.get("section", "")
        relevance = ref.get("relevance", "")
        items = [kind_label]
        if title:
            items.append(title)
        if version:
            items.append(f"版本：{version}")
        if section:
            items.append(f"章节：{section}")
        if relevance:
            items.append(f"适用理由：{relevance}")
        parts.append("｜".join(items))
    return "\n".join(parts)


def _format_reason_with_refs(reason: str, references: list[dict] | None, basis: dict | None = None) -> str:
    """组合判断依据列：reason + references 标注。"""
    parts = [reason] if reason else []
    if isinstance(basis, dict):
        for key, label in (("criterion", "比较口径"), ("alternative", "已核对的其他解释"), ("limitation", "仍需核实")):
            if basis.get(key):
                parts.append(f"{label}　{basis[key]}")
    refs_text = _format_references(references)
    if refs_text:
        parts.append(refs_text)
    return "\n".join(parts)


_REVIEW_GROUPS = {"main": "主稿", "material": "佐证", "relation": "对照关系", "synthesis": "综合复核",
                  "recheck": "候选复核"}
_REVIEW_FIELDS = ("类型", "编号", "原文位置", "状态", "原因", "批次", "重试次数", "诊断编号")


def _full_review(query_result: dict):
    scope = query_result.get("header", {}).get("checkedScope")
    return scope.get("fullReview") if isinstance(scope, dict) else None


def _review_note(review: dict) -> str:
    """Only per-item acknowledgements enter the coverage numerator."""
    counts = []
    for key, label in _REVIEW_GROUPS.items():
        group = review.get("groups", {}).get(key, {})
        if group.get("total"):
            counts.append(f"{label} {group.get('confirmed', 0)}/{group['total']}")
    prior = review.get("priorReview") or {}
    if prior.get("total"):
        counts.append(f"已有意见复核 {prior['confirmed']}/{prior['total']} 条")
    manual = sum(item.get("status") == "manual" for item in review.get("items", []))
    seen = sum(bool(i.get("manualReview")) for i in review.get("items",[]) if i.get("status")=="manual")
    gaps = len(review.get("gaps", []))
    pending = sum(item.get("status") not in {"confirmed", "manual"} for item in review.get("items", []))
    ready = not prior.get("pending") and all(r.get("confirmed")==r.get("total") for r in review.get("groups",{}).values())
    status = "自动核查完成" if review.get("status") == "complete" and ready and not (gaps or pending or manual) else "部分完成"
    return " · ".join([status, *counts, f"待补查 {pending}", f"读取缺口 {gaps}", f"待人工 {manual-seen}",
                       *([f"人工已核对 {seen}（单独记录）"] if seen else []),
                       "详见「审查覆盖」"])


def _review_rows(review: dict):
    """Share all outstanding items and scope exceptions between the two exports."""
    main = {r["id"]:r.get("location","") for r in review.get("items",[]) if r.get("group")=="main"}
    for item in review.get("items", []):
        if item.get("status") == "confirmed":
            continue
        retries = item.get("retries", max(0, item.get("attempts", 0) - 1))
        status = "待人工核实" if item.get("status") == "manual" else "待补查"
        reason = item.get("reason")
        mark = item.get("manualReview")
        if mark:
            status = {"reviewed":"人工已核对","matched":"人工确认一致","different":"人工确认有差异"}.get(mark.get("decision"),"人工已核对")
            original = main.get(mark.get("mainId"))
            reason = " · ".join(filter(None,[reason,"人工对照 " + original if original else "",mark.get("at"),"未计入 AI 确认"]))
        elif item.get("attempts")==0 and item.get("status")=="pending":
            reason = "本项尚未发送，请核对待补查范围。"
        elif item.get("priorAttempts"):
            reason = f"本轮请求 {item.get('currentSent',0)} 次，历史尝试 {item['priorAttempts']} 次 · " + (reason or "")
        yield (_REVIEW_GROUPS.get(item.get("group"), "核查项"), item.get("id"), item.get("location"),
               status, reason, item.get("batch"), retries, item.get("diagnostic"))
    for key, status in (("gaps", "读取缺口"), ("excluded", "范围外")):
        for item in review.get(key, []):
            yield ("清点", item.get("id"), " · ".join(filter(None, (item.get("path"), item.get("location")))),
                   status, item.get("reason"), "", "", "")


def _review_counts(review: dict):
    yield ("核查类型", "应核查", "已读取", "已发出", "有效返回", "逐项确认")
    for key, label in _REVIEW_GROUPS.items():
        group = review.get("groups", {}).get(key)
        if group:
            yield (label, *(group.get(k, "—") for k in ("total", "read", "sent", "returned", "confirmed")))
    prior = review.get("priorReview") or {}
    if prior.get("total"):
        # Report the number of saved opinions separately from the number of
        # synthesis batches. Opinions are not additional document fragments.
        yield ("已有意见复核（条）", prior["total"], "—", prior["sent"], prior["returned"], prior["confirmed"])


def _build_header_rows(query_result: dict) -> list[tuple[str, str]]:
    """构建表头行：(标签, 值) 列表。"""
    header = query_result.get("header", {})
    tier = header.get("tier", "")
    tier_label = TIER_LABELS.get(tier, tier)
    checked_scope = header.get("checkedScope", {})
    restricted_note = header.get("restrictedNote", "")

    # 检查范围格式化
    if isinstance(checked_scope, dict):
        scope_parts = []
        ai_only = header.get("reviewMode") == "ai-only"
        if checked_scope.get("fixedPreviewPageCount"):
            scope_parts.append(f"Word 固定预览 {checked_scope['fixedPreviewPageCount']} 页")
        elif checked_scope.get("totalPageCount"):
            scope_parts.append(f"本稿 {checked_scope['totalPageCount']} 页")
        if not ai_only and "totalUnits" in checked_scope:
            scope_parts.append(f"总单元数：{checked_scope['totalUnits']}")
        if not ai_only and "completedUnits" in checked_scope:
            scope_parts.append(f"已完成：{checked_scope['completedUnits']}")
        if not ai_only and "failedUnits" in checked_scope:
            scope_parts.append(f"失败：{checked_scope['failedUnits']}")
        if not ai_only and "restrictedUnits" in checked_scope and checked_scope["restrictedUnits"]:
            scope_parts.append(f"受限单元：{len(checked_scope['restrictedUnits'])}")
        if domain := checked_scope.get("discipline",{}).get("label"):
            scope_parts.append(domain)
        summary = query_result.get("reviewSummary", {})
        for key, name in (() if ai_only else (("text","文字"), ("semantic","AI 语义"))):
            group = checked_scope.get("chapterReview",{}).get(key)
            if group:
                returned = summary.get("returnedBatches") if key == "semantic" else None
                if type(returned) is int:
                    scope_parts.append(f"{name}有效返回 {returned}/{group['total']} 批")
                else:
                    scope_parts.append(f"{name} {group['completed']}/{group['total']} 组")
        pdf = checked_scope.get("pdfVision") or {}
        if pdf.get("enabled"):
            count = len(pdf.get("plannedPages", []))
            checked = len(pdf.get("reviewedPages", []))
            scope_parts.append(f"PDF 图文复核 {checked}/{count} 页")
            if not ai_only and pdf.get("textBatches"):
                scope_parts.append(f"正文 {pdf.get('coveredTextBatches',0)}/{pdf.get('textBatches',0)} 批")
            if pdf.get("unreviewedPages"):
                scope_parts.append(f"图文未完整复核 {len(pdf['unreviewedPages'])} 页")
        model = checked_scope.get("modelReview", {})
        if ai_only:
            mode = {"enabled":"思考开启","disabled":"思考关闭","service":"跟随服务设置"}.get(header.get("thinkingMode"))
            scope_parts.append("AI 独立审稿")
            if mode:
                scope_parts.append(mode)
            if type(model.get("calls")) is int:
                scope_parts.append(f"本轮请求 {model['calls']} 次")
        elif model:
            labels = {"disabled": "仅本机规则", "completed": "本机规则及 AI 语义审稿",
                      "failed": "AI 服务受限，保留规则结果", "partial": "AI 语义审稿部分受限"}
            if summary.get("legacy") and model.get("status") == "partial" and summary.get("coverageLimited") is False:
                restricted_note = "旧版已核验并筛选模型候选，未保存被过滤的逐条意见。"
                scope_parts.append(labels["completed"])
            else:
                scope_parts.append(labels.get(model.get("status"), "模型状态待核实"))
        if review := checked_scope.get("fullReview"):
            scope_parts.insert(0, _review_note(review))
        elif model and model.get("status") != "disabled":
            scope_parts.append("旧版记录，逐项核验情况未知")
        # The version already disambiguates rounds. Keep private endpoint and
        # configuration details out of both the spreadsheet and the document.
        name = header.get("modelIdentity", {}).get("model")
        if name and "://" not in name and not name.startswith(("/", "\\")):
            scope_parts.append(f"模型 {name}")
        checked_scope_text = "，".join(scope_parts) if scope_parts else ""
    else:
        checked_scope_text = str(checked_scope) if checked_scope else ""

    return [
        ("文件名", str(header.get("originalName", ""))),
        ("版本", str(header.get("documentVersion", ""))),
        ("档位", tier_label),
        ("检查范围", checked_scope_text),
        ("受限说明", restricted_note),
        ("Error 数量", str(header.get("errorCount", 0))),
        ("Warning 数量", str(header.get("warningCount", 0))),
    ]


def _destination_conflict() -> ApiError:
    return ApiError(
        ErrorCode.REQUEST_CONFLICT,
        "目标文件已存在。原文件和清单已保留，请换一个文件名。",
        409,
    )


def _export_destination(store: Store, task: dict, path: str | Path, suffix: str) -> Path:
    """补齐文件扩展名，拒绝覆盖或写入任一项目的数据目录。"""
    if not isinstance(path, (str, Path)) or not str(path).strip() or "\x00" in str(path):
        raise ApiError(ErrorCode.INVALID_REQUEST, "请指定有效的导出文件名。")
    target = local_path(path)
    if not target.name or target.name == ".." or target.name.endswith("."):
        raise ApiError(ErrorCode.INVALID_REQUEST, "请指定有效的导出文件名。")
    if target.suffix and target.suffix.lower() != suffix:
        raise ApiError(ErrorCode.INVALID_REQUEST, f"所选格式需要 {suffix} 扩展名。")
    try:
        if target.is_dir():
            raise ApiError(ErrorCode.INVALID_REQUEST, "目标为目录，请指定导出文件名。")
        if not target.suffix:
            target = target.with_suffix(suffix)
        # 只解析父目录。文件名本身若是链接（即使悬空）也按已占用处理。
        target = target.parent.resolve() / target.name
        # macOS 上目录可能有不同的大小写或规范化形式。
        if target.is_relative_to(store.root) or any(
            parent.exists() and parent.samefile(store.root) for parent in target.parents
        ):
            raise ApiError(
                ErrorCode.INVALID_REQUEST, "导出目标位于快照区或系统数据目录，请另选位置。"
            )
        if task.get("sourcePath") and target == Path(task["sourcePath"]):
            raise ApiError(ErrorCode.INVALID_REQUEST, "请为清单另选文件名，保留原稿。")
        if os.path.lexists(target):
            raise _destination_conflict()
    except RuntimeError as exc:
        raise ApiError(ErrorCode.INVALID_REQUEST, "目标路径含循环链接，请另选位置。") from exc
    except OSError as exc:
        raise _save_failure_to_api_error(exc, target) from exc
    return target


def _preflight_export(
    store: Store,
    project_id: str,
    task_id: str,
    result_id: str,
    tier: str | None,
    save_path: str | Path,
    suffix: str,
) -> tuple[dict[str, Any], Path]:
    """校验同一任务和结果版本，取得所选档位的清单及实际导出路径。"""
    for identifier in (project_id, task_id, result_id):
        if (not isinstance(identifier, str) or not identifier or identifier in {".", ".."}
                or "/" in identifier or "\\" in identifier or "\x00" in identifier):
            raise ApiError(ErrorCode.INVALID_REQUEST, "导出标识无效。")
    task = store.verify_task_ownership(project_id, task_id)
    if task is None:
        raise ApiError(ErrorCode.NOT_FOUND, "找不到对应的审查任务。", 404)
    if task.get("status") == STATUS_FAILED:
        raise ApiError(
            ErrorCode.INVALID_REQUEST,
            "任务状态为 failed，清单导出关闭。请修复后重试。",
        )
    query_result = query_results(store, project_id, task_id, result_id, tier)
    if (task.get("resultId") != result_id
            or query_result.get("resultId") != result_id
            or task.get("documentVersion") != query_result.get("documentVersion")
            or query_result.get("status") not in {STATUS_COMPLETED, STATUS_PARTIAL}):
        raise ApiError(ErrorCode.INVALID_REQUEST, "任务与清单版本不符，请重新选择审查结果。")
    return query_result, _export_destination(store, task, save_path, suffix)


def _save_failure_to_api_error(exc: OSError, save_path: Path) -> ApiError:
    """写入失败转为 ApiError，清单保留可重试状态（BE08/BE09 共用）。"""
    if WINDOWS:
        error = storage_error(exc)
        return ApiError(error.code, error.message + "原清单已保留。", error.http_status)
    if isinstance(exc, PermissionError):
        return ApiError(
            ErrorCode.IO_ERROR,
            f"文件写入权限不足：{exc}。清单已保留，请检查目标路径后重试。",
        )
    return ApiError(
        ErrorCode.IO_ERROR,
        f"文件写入失败：{exc}。清单已保留，请检查目标路径后重试。",
    )


def _save_new_export(save_path: Path, writer: Callable[[BinaryIO], None], root: Path) -> None:
    """在目标目录暂存完整文件，以排他方式发布，保留并发创建的同名文件。"""
    try:
        publish_file(save_path, writer, protected_root=root)
    except FileExistsError as exc:
        raise _destination_conflict() from exc
    except OSError as exc:
        raise _save_failure_to_api_error(exc, save_path) from exc


def _build_export_result(
    project_id: str,
    task_id: str,
    result_id: str,
    tier: str | None,
    save_path: Path,
    query_result: dict[str, Any],
) -> dict[str, Any]:
    """构建导出成功返回值（BE08/BE09 共用）。"""
    findings = query_result.get("findings", [])
    return {
        "status": "success",
        "path": str(save_path.resolve()),
        "resultId": result_id,
        "projectId": project_id,
        "taskId": task_id,
        "documentVersion": query_result.get("documentVersion", ""),
        "tier": tier,
        "findingsCount": len(findings),
        "errorCount": query_result.get("errorCount", 0),
        "warningCount": query_result.get("warningCount", 0),
    }


def export_to_xlsx(
    store: Store,
    project_id: str,
    task_id: str,
    result_id: str,
    tier: str | None,
    save_path: str | Path,
) -> dict[str, Any]:
    """BE08 Excel 导出核心函数。

    1. 通过 query_results 取发起时所选档位的完整清单
    2. 生成可筛选 XLSX：表头（摘要）+ 七列内容
    3. 零条保留摘要与列头
    4. 防公式注入：=+-@ 开头加前缀单引号并设文本格式
    5. 导出动作不改任务状态
    6. 成功返回路径，失败/取消保留清单

    返回 {"status": "success", "path": str, ...} 或抛 ApiError。
    """
    # 前置检查：取本档清单、failed 拒导出、路径保护（BE09 共用同一逻辑）
    query_result, save_path = _preflight_export(
        store, project_id, task_id, result_id, tier, save_path, ".xlsx"
    )

    wb = _build_xlsx(query_result)
    _save_new_export(save_path, wb.save, store.root)
    logger.info("Excel 导出完成，清单共 %d 条", len(query_result.get("findings", [])))
    return _build_export_result(project_id, task_id, result_id, tier, save_path, query_result)


def _build_xlsx(query_result):
    """Build the same seven columns for manual export and automatic project filing."""
    findings = query_result.get("findings", [])
    header_rows = _build_header_rows(query_result)

    # 创建 Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "审查清单"

    # ---- 表头区（摘要） ----
    row = 1
    for label, value in header_rows:
        _write_cell(ws, row, 1, label, bold=True)
        _write_cell(ws, row, 2, value)
        ws.merge_cells(start_row=row, start_column=2, end_row=row, end_column=7)
        ws.cell(row, 1).fill = PatternFill(fill_type="solid", fgColor="E6F3F1")
        ws.row_dimensions[row].height = min(405, 20 * (1 + len(str(value)) // 90))
        row += 1

    # 空行分隔
    row += 1

    # ---- 七列表头 ----
    header_font = Font(bold=True)
    header_fill = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
    for col_idx, col_name in enumerate(SEVEN_COLUMNS, 1):
        cell = ws.cell(row=row, column=col_idx)
        cell.value = col_name
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(wrap_text=True, vertical="top", horizontal="center")
    header_row = row
    row += 1

    # ---- 数据行 ----
    for finding in findings:
        source = finding.get("source", {})
        related = finding.get("related", [])
        checked_scope = finding.get("checkedScope", [])
        references = finding.get("references", [])
        reason = finding.get("reason", "")

        # 列1：序号（保留前导零的文本编号）
        _write_cell(ws, row, 1, finding.get("id", ""))
        # 列2：等级
        _write_cell(ws, row, 2, SEVERITY_LABELS.get(finding.get("severity", ""), finding.get("severity", "")))
        # 列3：问题类别
        _write_cell(ws, row, 3, _display_category(finding))
        # 列4：原文位置
        _write_cell(ws, row, 4, _format_source_location(source))
        # 列5：原文摘录
        _write_cell(ws, row, 5, source.get("excerpt", source.get("text", "")))
        # 列6：对照位置与内容（保留全部 related 与 checkedScope）
        _write_cell(ws, row, 6, _format_related(related, checked_scope))
        # 列7：判断依据（reason + references 标注）
        _write_cell(ws, row, 7, _format_reason_with_refs(reason, references, finding.get("reviewBasis")))
        error = finding.get("severity") == "Error"
        ws.cell(row, 2).font = Font(bold=True, color="A62623" if error else "804200")
        ws.cell(row, 2).fill = PatternFill(fill_type="solid", fgColor="FDECEA" if error else "FFF2D8")
        row += 1

    # ---- 设置列宽 ----
    for col_idx, width in enumerate(_COLUMN_WIDTHS, 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = width
    ws.freeze_panes = f"B{header_row + 1}"
    ws.row_dimensions[header_row].height = 24
    ws.sheet_view.showGridLines = False
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.orientation = "landscape"
    ws.page_setup.paperSize = ws.PAPERSIZE_A3
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = f"{header_row}:{header_row}"
    ws.page_margins.left = ws.page_margins.right = 0.28
    ws.page_margins.top = ws.page_margins.bottom = 0.5
    ws.oddFooter.center.text = "&P / &N"

    # ---- 添加自动筛选（可筛选 XLSX） ----
    if findings:
        last_col = get_column_letter(len(SEVEN_COLUMNS))
        ws.auto_filter.ref = f"A{header_row}:{last_col}{row - 1}"

    if review := _full_review(query_result):
        extra = wb.create_sheet("审查覆盖")
        extra.sheet_view.showGridLines = False
        extra.sheet_properties.pageSetUpPr.fitToPage = True
        extra.page_setup.orientation = "landscape"
        extra.page_setup.fitToWidth, extra.page_setup.fitToHeight = 1, 0
        for col, width in zip("ABCDEFGH", (18, 20, 49, 17, 58, 16, 13, 26)):
            extra.column_dimensions[col].width = width

        def write_row(n, values, heading=False):
            for col, value in enumerate(values, 1):
                _write_cell(extra, n, col, value, bold=heading)
                if heading:
                    extra.cell(n, col).fill = header_fill

        for n, values in enumerate(_review_counts(review), 1):
            write_row(n, values, n == 1)
        first = n + 2
        write_row(first, _REVIEW_FIELDS, True)
        extra.freeze_panes = f"C{first + 1}"
        extra.print_title_rows = f"{first}:{first}"
        for n, values in enumerate(_review_rows(review), first + 1):
            write_row(n, values)
        if extra.max_row > first:
            extra.auto_filter.ref = f"A{first}:H{extra.max_row}"
    from .context_export import add_sheet
    add_sheet(wb, query_result)
    return wb


def export_to_xlsx_with_lock(
    store: Store,
    project_id: str,
    task_id: str,
    result_id: str,
    tier: str | None,
    save_path: str | Path,
) -> dict[str, Any]:
    """保留原调用入口，Excel 导出通过排他发布防止同名并发覆盖。

    导出在发起时锁定结果与档位（契约 §1「导出」）。
    导出动作不改任务状态。
    """
    return export_to_xlsx(store, project_id, task_id, result_id, tier, save_path)

# ---------------------------------------------------------------------------
# BE09 Word（DOCX）导出
# ---------------------------------------------------------------------------

# 中文字体（可打印清单，Windows/DSH 桌面常见字体名）
_DOCX_CJK_FONT = "宋体"
_DOCX_ASCII_FONT = "Times New Roman"
_DOCX_BODY_SIZE = Pt(10.5)
_DOCX_HEADER_SIZE = Pt(10.5)
_DOCX_TITLE_SIZE = Pt(14)

# A4 landscape with 1.5 cm page margins on each side.
_DOCX_COL_WIDTHS_CM = [1.3, 2.1, 2.5, 3.0, 5.8, 5.8, 6.2]

# 长文本完整不截断（与 Excel 单元格 32767 字符上限的口径差异登记：
# DOCX 无此上限，长摘录/长依据完整写入，见 BE09 验收记录 §六）
_DOCX_MAX_TEXT_LEN = None  # None = 不截断


def _set_run_font(run, *, size: Pt, bold: bool = False) -> None:
    """设置 run 的中文字体与西文字体（可打印 DOCX）。"""
    run.font.name = _DOCX_ASCII_FONT
    run.font.size = size
    run.font.bold = bold
    # 东亚字体需写入 w:eastAsia，python-docx 无直接 API
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn("w:rFonts"))
    if rfonts is None:
        rfonts = rpr.makeelement(qn("w:rFonts"), {})
        rpr.append(rfonts)
    rfonts.set(qn("w:eastAsia"), _DOCX_CJK_FONT)


def _add_cell_text(cell, text: str, *, bold: bool = False) -> None:
    """向单元格写入文本，保留换行（长句/长摘录完整，不截断）。"""
    text = text if text is not None else ""
    lines = str(text).split("\n")
    first = True
    for line in lines:
        para = cell.paragraphs[0] if first else cell.add_paragraph()
        first = False
        para.paragraph_format.space_before = Pt(0)
        para.paragraph_format.space_after = Pt(0)
        run = para.add_run(line)
        _set_run_font(run, size=_DOCX_BODY_SIZE, bold=bold)


def _set_repeat_table_header(row) -> None:
    """设置表格首行为表头行，跨页时重复显示（w:tblHeader）。"""
    tr_pr = row._tr.get_or_add_trPr()
    tbl_header = tr_pr.find(qn("w:tblHeader"))
    if tbl_header is None:
        tbl_header = tr_pr.makeelement(qn("w:tblHeader"), {})
        tr_pr.append(tbl_header)
    tbl_header.set(qn("w:val"), "true")


def _build_docx(
    query_result: dict[str, Any],
) -> Document:
    """构建可打印 DOCX 文档：标题 + 表头区 + 七列清单表。

    - 表头区（摘要）：文件名、版本、档位、检查范围、受限说明、
      本档 Error/Warning 数量（与 BE08 逐项一致）
    - 七列清单表：与 BE08 Excel 逐项一致；表头行跨页重复
    - 零条时保留表头区与七列表头
    - 原稿页码（第X页）为稿件定位；清单自身页码由 Word 页脚承载
    """
    doc = Document()

    # ---- 页面：A4 横向（七列需要宽度） ----
    section = doc.sections[0]
    section.orientation = WD_ORIENT.LANDSCAPE
    section.page_width = Cm(29.7)
    section.page_height = Cm(21.0)
    section.left_margin = Cm(1.5)
    section.right_margin = Cm(1.5)
    section.top_margin = Cm(1.5)
    section.bottom_margin = Cm(1.5)

    # 页脚页码域（清单自身页码，与稿件页码区分）
    footer = section.footer
    footer_para = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    footer_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = footer_para.add_run()
    _set_run_font(run, size=Pt(9))
    fld_begin = run._element.makeelement(qn("w:fldChar"), {qn("w:fldCharType"): "begin"})
    instr = run._element.makeelement(qn("w:instrText"), {qn("xml:space"): "preserve"})
    instr.text = "PAGE"
    fld_end = run._element.makeelement(qn("w:fldChar"), {qn("w:fldCharType"): "end"})
    run._element.append(fld_begin)
    run._element.append(instr)
    run._element.append(fld_end)

    # ---- 标题 ----
    title_para = doc.add_paragraph()
    title_para.alignment = WD_ALIGN_PARAGRAPH.CENTER
    title_run = title_para.add_run("文档审查清单")
    _set_run_font(title_run, size=_DOCX_TITLE_SIZE, bold=True)

    # ---- 表头区（摘要），与 BE08 的 _build_header_rows 一致 ----
    header_rows = _build_header_rows(query_result)
    summary_table = doc.add_table(rows=len(header_rows), cols=2)
    summary_table.style = "Table Grid"
    summary_table.autofit = False
    summary_table.columns[0].width = Cm(4.0)
    summary_table.columns[1].width = Cm(22.7)
    for i, (label, value) in enumerate(header_rows):
        label_cell = summary_table.rows[i].cells[0]
        value_cell = summary_table.rows[i].cells[1]
        label_cell.width = Cm(4.0)
        value_cell.width = Cm(22.7)
        _add_cell_text(label_cell, label, bold=True)
        _add_cell_text(value_cell, value)

    spacer = doc.add_paragraph()
    if query_result.get("contexts"):
        _set_run_font(spacer.add_run("按意见序号查看文末「原文上下文」，可同时核对主引和对照。"), size=Pt(9))

    # ---- 七列清单表 ----
    findings = query_result.get("findings", [])
    table = doc.add_table(rows=1, cols=len(SEVEN_COLUMNS))
    table.style = "Table Grid"
    table.autofit = False
    for index, width in enumerate(_DOCX_COL_WIDTHS_CM):
        table.columns[index].width = Cm(width)

    # 表头行（跨页重复）
    header_row = table.rows[0]
    _set_repeat_table_header(header_row)
    for col_idx, col_name in enumerate(SEVEN_COLUMNS):
        cell = header_row.cells[col_idx]
        cell.width = Cm(_DOCX_COL_WIDTHS_CM[col_idx])
        _add_cell_text(cell, col_name, bold=True)
        # 表头居中
        for para in cell.paragraphs:
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER

    # 数据行（与 BE08 Excel 数据行逐项一致：编号、等级、类别、位置、
    # 摘录、对照、依据；长文本完整写入不截断）
    for finding in findings:
        source = finding.get("source", {})
        row = table.add_row()
        cells = row.cells
        for col_idx, width in enumerate(_DOCX_COL_WIDTHS_CM):
            cells[col_idx].width = Cm(width)

        _add_cell_text(cells[0], str(finding.get("id", "")))
        _add_cell_text(
            cells[1],
            SEVERITY_LABELS.get(
                finding.get("severity", ""), finding.get("severity", "")
            ),
        )
        _add_cell_text(cells[2], _display_category(finding))
        _add_cell_text(cells[3], _format_source_location(source))
        _add_cell_text(cells[4], str(source.get("excerpt", source.get("text", ""))))
        _add_cell_text(
            cells[5],
            _format_related(finding.get("related", []), finding.get("checkedScope", [])),
        )
        _add_cell_text(
            cells[6],
            _format_reason_with_refs(
                finding.get("reason", ""), finding.get("references", []), finding.get("reviewBasis")
            ),
        )

    if review := _full_review(query_result):
        title = doc.add_paragraph()
        title.paragraph_format.page_break_before = True
        _set_run_font(title.add_run("审查覆盖"), size=_DOCX_TITLE_SIZE, bold=True)
        _set_run_font(doc.add_paragraph().add_run(_review_note(review)), size=_DOCX_BODY_SIZE)

        def add_table(labels, widths, rows):
            details = doc.add_table(rows=1, cols=len(labels))
            details.style, details.autofit = "Table Grid", False
            top = details.rows[0]
            _set_repeat_table_header(top)
            for col, cell, width, label in zip(details.columns, top.cells, widths, labels):
                col.width = cell.width = Cm(width)
                _add_cell_text(cell, label, bold=True)
            for values in rows:
                for cell, width, value in zip(details.add_row().cells, widths, values):
                    cell.width = Cm(width)
                    _add_cell_text(cell, value)

        counts = _review_counts(review)
        add_table(next(counts), (5, 4, 4, 4, 4, 5.7), counts)
        if (review.get("gaps") or review.get("excluded") or
                any(item.get("status") != "confirmed" for item in review.get("items", []))):
            _set_run_font(doc.add_paragraph().add_run("未完成项与范围说明"), size=_DOCX_HEADER_SIZE, bold=True)
            add_table(_REVIEW_FIELDS, (2.4, 2.6, 5.5, 2.5, 6.1, 2.1, 1.8, 3.7), _review_rows(review))
    from .context_export import add_appendix
    add_appendix(doc, query_result)
    return doc


def export_to_docx(
    store: Store,
    project_id: str,
    task_id: str,
    result_id: str,
    tier: str | None,
    save_path: str | Path,
) -> dict[str, Any]:
    """BE09 Word 导出核心函数。

    1. 复用 BE13 query_results 取发起时所选档位的完整清单（与 BE08 同源）
    2. 复用 BE08 保存保护逻辑（failed 拒导出、快照区路径保护、写入失败保留清单）
    3. 生成可打印 DOCX：标题 + 表头区（摘要）+ 七列清单表
       - 明细与同档 Excel 编号、顺序和内容一致（同一 query_results 结果）
       - 表头行跨页重复（w:tblHeader）
       - 长摘录/长依据完整写入，不截断
       - 中文字体（宋体/Times New Roman）
       - 零条保留表头区与七列表头
    4. 导出动作不改任务状态；成功返回路径，失败/取消保留清单

    返回 {"status": "success", "path": str, ...} 或抛 ApiError。
    """
    query_result, save_path = _preflight_export(
        store, project_id, task_id, result_id, tier, save_path, ".docx"
    )
    findings = query_result.get("findings", [])

    doc = _build_docx(query_result)

    _save_new_export(save_path, doc.save, store.root)

    logger.info("Word 导出完成，清单共 %d 条", len(findings))

    return _build_export_result(project_id, task_id, result_id, tier, save_path, query_result)


def export_to_docx_with_lock(
    store: Store,
    project_id: str,
    task_id: str,
    result_id: str,
    tier: str | None,
    save_path: str | Path,
) -> dict[str, Any]:
    """保留原调用入口，Word 导出与 Excel 共用排他发布逻辑。"""
    return export_to_docx(store, project_id, task_id, result_id, tier, save_path)
