"""契约 0.2 第 3 节数据字典与第 2 节状态机（BE02 已用到的字段）。

命名沿用契约的驼峰标识（projectId、taskId、documentVersion、resultId、
status、sequence、coverage、findings、tier、minTier、references 等），
落盘 JSON 同样使用驼峰，减少一层翻译。
"""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass, field
from typing import Any

# 契约第 2 节状态机。BE02 受理后任务停在 queued，后续状态由 BE06 推进。
STATUS_QUEUED = "queued"
STATUS_INDEXING = "indexing"
STATUS_REVIEWING = "reviewing"
STATUS_AGGREGATING = "aggregating"
STATUS_INTERRUPTED = "interrupted"
STATUS_COMPLETED = "completed"
STATUS_PARTIAL = "partial"
STATUS_FAILED = "failed"

VALID_STATUSES = frozenset(
    {
        STATUS_QUEUED,
        STATUS_INDEXING,
        STATUS_REVIEWING,
        STATUS_AGGREGATING,
        STATUS_INTERRUPTED,
        STATUS_COMPLETED,
        STATUS_PARTIAL,
        STATUS_FAILED,
    }
)

# 契约第 3 节：档位按宽松、标准、严格递进包含；依据顺序而非字符串排序。
TIER_ORDER: tuple[str, ...] = ("relaxed", "standard", "strict")


def unique_json_fields(pairs: list[tuple]) -> dict:
    """Reject ambiguous objects, e.g. two conflicting values for pdfVision or units."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("重复字段")
    return result


def review_model_fields(record: dict) -> dict:
    """Public round metadata only. Never look up a live profile to label a past result."""
    fields = {}
    if record.get("comparisonId"):
        fields["comparisonId"] = record["comparisonId"]
    elif record.get("comparisonUnavailable"):
        fields["comparisonUnavailable"] = True
    materials = record.get("materials")
    if isinstance(materials, dict):
        # Relative display names and content identities only. Do not expose the
        # ephemeral preview token, the workspace directory or attachment paths.
        fields["materials"] = {k:materials[k] for k in
            ("kind", "groupId", "main", "index", "count", "files", "fingerprint") if k in materials}
    identifier = record.get("modelConfigId")
    if isinstance(identifier, str) and re.fullmatch(r"session-[a-f0-9]{32}|server-env|rules-only", identifier):
        fields["modelConfigId"] = identifier
    identity = record.get("modelIdentity")
    if (isinstance(identity, dict) and isinstance(identity.get("model"), str)
            and isinstance(identity.get("host"), str) and isinstance(identity.get("remote"), bool)):
        fields["modelIdentity"] = {k: identity[k] for k in ("model", "host", "remote")}
    if record.get("reviewMode") == "ai-only":
        fields["reviewMode"] = "ai-only"
    if record.get("thinkingMode") in ("enabled", "disabled", "service"):
        fields["thinkingMode"] = record["thinkingMode"]
    if record.get("pdfVision") is True:
        fields["pdfVision"] = True
    if record.get("wordTablesVersion") == 2:
        fields["wordTablesVersion"] = 2
    if record.get("wordImageText") is True:
        fields["wordImageText"] = True
    if record.get("materialOcr") is True:
        fields["materialOcr"] = True
    limit = record.get("modelCallLimit")
    if record.get("fullReview"):
        fields["fullReview"] = True
        fields["includeHidden"] = bool(record.get("includeHidden"))
        if record.get("repairOf"):
            fields["repairOf"] = record["repairOf"]
    if limit == "all" or type(limit) is int and limit in (24, 96, 240):
        fields["modelCallLimit"] = limit
    return fields

# 错误码（R01/R18 的明确错误状态）。BE03+ 会继续追加。
class ErrorCode:
    INVALID_JSON = "invalid_json"
    INVALID_REQUEST = "invalid_request"
    NOT_FOUND = "not_found"
    PROJECT_NOT_FOUND = "project_not_found"
    PROJECT_EXISTS = "project_exists"
    MULTIPLE_FILES = "multiple_files"
    DIRECTORY_INPUT = "directory_input"
    UNSUPPORTED_FORMAT = "unsupported_format"
    CORRUPT_FILE = "corrupt_file"
    TOO_LARGE = "too_large"
    REQUEST_CONFLICT = "request_conflict"
    IO_ERROR = "io_error"
    INTERNAL_ERROR = "internal_error"


@dataclass(frozen=True)
class ErrorInfo:
    code: str
    message: str

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message}


class ApiError(Exception):
    """业务错误：HTTP 层据此返回 4xx 与结构化错误体。"""

    def __init__(self, code: str, message: str, http_status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status

    def to_dict(self) -> dict[str, Any]:
        return ErrorInfo(self.code, self.message).to_dict()


@dataclass
class TaskRecord:
    """BE02 创建的审查任务记录。字段对齐契约第 3 节数据字典。

    coverage、findings、resultId 在 BE02 阶段为空占位，
    分别由 BE06、BE07 填充。
    """

    project_id: str
    task_id: str
    request_id: str
    document_version: str
    original_name: str
    source_path: str
    source_sha256: str
    snapshot_path: str
    size_bytes: int
    format: str  # pdf | docx
    status: str = STATUS_QUEUED
    sequence: int = 1
    created_at: str = ""
    model_config_id: str = ""
    coverage: dict[str, Any] = field(default_factory=dict)
    result_id: str | None = None
    findings: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "projectId": self.project_id,
            "taskId": self.task_id,
            "requestId": self.request_id,
            "documentVersion": self.document_version,
            "resultId": self.result_id,
            "status": self.status,
            "sequence": self.sequence,
            "format": self.format,
            "originalName": self.original_name,
            "sourcePath": self.source_path,
            "sourceSha256": self.source_sha256,
            "snapshotPath": self.snapshot_path,
            "sizeBytes": self.size_bytes,
            "createdAt": self.created_at,
            "modelConfigId": self.model_config_id,
            "coverage": self.coverage,
            "findings": self.findings,
        }


class Severity(enum.Enum):
    ERROR = "Error"
    WARNING = "Warning"


# 后续任务（BE07/BE13）按契约补全 findings 七列结构：
# 序号 id、等级 severity、问题类别 category、原文位置 source、原文摘录、
# 对照位置与内容 related/checkedScope、判断依据 reason + references[]。
