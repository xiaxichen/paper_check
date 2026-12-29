"""AI 审查规则模块。桌面入口在 pipeline.ReviewPipeline 中处理原件和证据。

- AI02 字词、标点与残句（TextChecker，G-TEXT，R06）
- AI03 编号、遗漏与重复（StructureChecker，G-STRUCT，R07、R08）
- AI04 统计口径归一与表内数值校验（NumericChecker，G-NUM，R09、R10）
- AI05 图形、题注及趋势核查（FigureChecker，G-FIG，R11）
- AI06 跨章逻辑与结论核对（LogicChecker，R09、R12）
- AI07 证据回查、分级与去重（主审汇总，aggregate_review，R06–R08、R10、
  R12、R14、R23–R26）
- AI10 自动选技能与 PPK 核对（PPKChecker，R09–R12、R23）
- AI11 PBPK 专项核对（PBPKChecker，R09–R12、R23）
- AI12 专业缺项与指导原则（GuidelineGapChecker，R07、R14、R24、R26）
- AI13 复用线索、AI14 统计、AI15 记录、AI16 论证、AI17 文字、AI18 报告、AI19 整图
- AI20 人群、AI21 药理复算、AI22 统计推断、AI23 主体与分组、AI24 时间线

模型调用统一走 server.adapters.ModelGateway 适配层；未接真实模型时
以规则 + 模板实现可运行版本，低置信候选经 ModelConsult 预留接口
降级（AI01 §2.3：脚本与凭据分离，不写密钥、不内置端点）。

输出为候选 findings（契约 0.2 第 3 节结构，无 id；id 由 BE07 合并
排序后统一分配）。severity/minTier 为建议值，最终分级由 AI07 裁定。

公开入口：
- load_plain_text(text) -> DocumentText     纯文本/提取文本装载
- build_units([...]) -> DocumentText        显式单元构造（测试/上游解析器）
- TextChecker().check(doc) -> CheckResult   AI02
- StructureChecker().check(doc) -> CheckResult  AI03
- NumericChecker().check(doc) -> CheckResult    AI04
- FigureChecker().check(doc) -> CheckResult     AI05
- LogicChecker().check(doc) -> CheckResult      AI06
- PPKChecker().check(doc) -> CheckResult        AI10
- PBPKChecker().check(doc) -> CheckResult       AI11
- GuidelineGapChecker().check(doc) -> CheckResult  AI12
- review_plain_text(text) -> dict           检查器一键运行
- parse_tables_from_text(doc) -> list       AI04 表格解析
- parse_tables_from_index(path) -> list     AI04 从 BE03 索引读表格
"""

from __future__ import annotations

from .ai02_text import TextChecker
from .ai03_structure import StructureChecker
from .ai04_numeric import (
    DIRECTION_AI04,
    NumericChecker,
    ParsedTable,
    parse_tables_from_index,
    parse_tables_from_text,
)
from .ai05_figure import (
    DIRECTION_AI05,
    FigureChecker,
)
from .ai06_logic import (
    DIRECTION_AI06,
    LogicChecker,
)
from .ai07_review import (
    DIRECTION_AI07,
    aggregate_review,
    candidates_to_finalize_findings,
    to_finalize_payload,
)
from .ai10_ppk import (
    DIRECTION_AI10,
    PPKChecker,
)
from .ai11_pbpk import (
    DIRECTION_AI11,
    PBPKChecker,
)
from .ai12_guideline import (
    DIRECTION_AI12,
    GUIDELINE_TABLE,
    PENDING_TL_REVIEW,
    GuidelineGapChecker,
    pending_review_items,
)
from .findings import (
    DIRECTION_AI02,
    DIRECTION_AI03,
    CheckResult,
    validate_candidate,
)
from .model_hook import ModelConsult, coerce_model
from .rules import normalize_for_dup, similarity
from .units import DocumentText, TextUnit, build_units, load_plain_text

__all__ = [
    "TextChecker",
    "StructureChecker",
    "NumericChecker",
    "FigureChecker",
    "LogicChecker",
    "PPKChecker",
    "PBPKChecker",
    "GuidelineGapChecker",
    "GUIDELINE_TABLE",
    "PENDING_TL_REVIEW",
    "pending_review_items",
    "CheckResult",
    "ModelConsult",
    "coerce_model",
    "DocumentText",
    "TextUnit",
    "build_units",
    "load_plain_text",
    "review_plain_text",
    "validate_candidate",
    "normalize_for_dup",
    "similarity",
    "DIRECTION_AI02",
    "DIRECTION_AI03",
    "DIRECTION_AI04",
    "DIRECTION_AI05",
    "DIRECTION_AI06",
    "DIRECTION_AI07",
    "DIRECTION_AI10",
    "DIRECTION_AI11",
    "DIRECTION_AI12",
    "ParsedTable",
    "parse_tables_from_text",
    "parse_tables_from_index",
    "aggregate_review",
    "candidates_to_finalize_findings",
    "to_finalize_payload",
]


def review_plain_text(
    text: str,
    *,
    source_name: str = "",
    extra_suspicious=(),
    model=None,
    tables: list[ParsedTable] | None = None,
    index_json_path: str | None = None,
    include_ai05: bool = True,
    include_ai06: bool = True,
    include_ai10: bool = True,
    include_ai11: bool = True,
    include_ai12: bool = True,
    include_audits: bool = True,
    ai04_result: CheckResult | None = None,
    ai05_result: CheckResult | None = None,
    region_hint: str | None = None,
    ai12_report_types: tuple[str, ...] | None = None,
) -> dict:
    """对纯文本一键运行 AI02 + AI03 + AI04 + AI05 + AI06 + AI10 + AI11 + AI12，返回各方向结果。

    供固定样例自测、A 稿试跑脚本与 AI14 真实核验前的联调用。
    model 可传 ModelConsult 或 adapters 的 ModelGateway 实现（None 为纯规则）。
    tables 可传入外部表格数据（如从 BE03 索引读取），None 时从文本自动解析。
    index_json_path 为 BE03 parse-index.json 路径（AI05 可选）。
    include_ai05 为 False 时跳过 AI05（兼容旧调用方）。
    include_ai06 为 False 时跳过 AI06（兼容旧调用方）。
    include_ai10 为 False 时跳过 AI10（兼容旧调用方）。
    include_ai11 为 False 时跳过 AI11（兼容旧调用方）。
    include_ai12 为 False 时跳过 AI12（兼容旧调用方）。
    include_audits 控制新增的文本、统计和记录检查。像素检查仅在收到原稿时启用。
    ai04_result / ai05_result 可传入已执行的 AI04/AI05 结果供 AI06 复用。
    region_hint 为 AI12 申报地区线索（None 时按正文扫描，未注明则国内优先）。
    ai12_report_types 可传入 AI10 分派结果（如 ("ppk","pbpk")）供 AI12 适配。
    """
    doc = load_plain_text(text, source_name=source_name)
    ai02 = TextChecker(extra_suspicious=extra_suspicious, model=model).check(doc)
    ai03 = StructureChecker(model=model).check(doc)
    ai04 = NumericChecker(tables=tables, model=model).check(doc)
    result = {"AI02": ai02.to_dict(), "AI03": ai03.to_dict(), "AI04": ai04.to_dict()}
    if include_ai05:
        ai05 = FigureChecker(
            index_json_path=index_json_path, model=model
        ).check(doc)
        result["AI05"] = ai05.to_dict()
    if include_ai06:
        # AI06 复用 AI04/AI05 的结果
        effective_ai04 = ai04_result if ai04_result is not None else ai04
        effective_ai05_notes = (
            ai05_result.notes if ai05_result is not None
            else (result.get("AI05", {}).get("notes", []) if include_ai05 else [])
        )
        ai06 = LogicChecker(
            upstream_ai04_findings=effective_ai04,
            upstream_ai05_notes=effective_ai05_notes,
            model=model,
        ).check(doc)
        result["AI06"] = ai06.to_dict()
    if include_ai10:
        ai10 = PPKChecker(model=model).check(doc)
        result["AI10"] = ai10.to_dict()
    if include_ai11:
        ai11 = PBPKChecker(model=model).check(doc)
        result["AI11"] = ai11.to_dict()
    if include_ai12:
        ai12 = GuidelineGapChecker(
            model=model,
            region_hint=region_hint,
            report_types=ai12_report_types,
        ).check(doc)
        result["AI12"] = ai12.to_dict()
    if include_audits:
        from .review_skills import EXTRA_CHECKS, execute
        parsed = tables if tables is not None else parse_tables_from_text(doc)
        for direction in EXTRA_CHECKS:
            if direction=="AI19":
                continue  # Comparing actual images requires the original file.
            result[direction] = execute(direction,doc,parsed).to_dict()
    return result
