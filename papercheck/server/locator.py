"""BE05 统一定位索引与文内引用索引（R03–R14、R23–R25）。

将 BE03（PDF）与 BE04（DOCX）两种解析产物归一为统一定位结构，并提供：
- 可定位单元（LocateUnit）：唯一且确定的 locationId、定位方式、摘录、coverage 归属
- 文内引用索引：解析"如图 1 所示""见表 2"等引用，建立引用边（RefEdge）
- 回查接口（LocatorQuery）：locationId → 定位详情；主位置与对照位置均可回查；
  行号不可靠时回退到段落/图表号+摘录（契约 §3 回退条款）
- 定位歧义记录：重复句、页眉页脚、同文多处命中时保留歧义（BE05 完成标准）
- 与 BE07 衔接：findings 的 source/related 用 locationId 表达，
  validate_anchors() 校验锚点有效

locationId 规则：由 (documentVersion, 定位坐标) 确定性生成，格式
``loc-<格式前缀>-<类型缩写>-<定位坐标>``（如 ``loc-pdf-line-2-8``、
``loc-docx-cell-1-0-2``）。同一 documentVersion 下重复构建索引得到相同
locationId，findings 中保存的锚点在重开任务后仍可回查；不同稿件版本
因前缀不同不会串用。

定位方式枚举（LOCATOR_KIND）：
- page_line      PDF：pageNo + lineNo + bbox（主定位）
- section_para   DOCX：sectionNo + paragraphNo（主定位）
- table_cell     表格单元格：tableNo + row + col（+ 所在页/章）
- table_region   表格整体：tableNo（+ 所在页/章）
- figure         图题/图号：figureNo / figureLabel（+ 所在页/章）
- footnote       脚注：footnoteNo（+ 所在页/章）
- appendix       附录：appendixNo（+ 所在页/章）
- restricted     受限区域：pageNo/sectionNo + reason

引用类型（REFERENCE_KIND）：
- figure  引用图（如图 1 所示、见图 2）
- table   引用表（见表 1、对照表 2）
- section 引用章节（如第 3 章）
- appendix 引用附录（见附录 A）
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .caption_role import DISPLAY_CODE, prose_reference, styled_caption

# ---- 定位方式常量 ----------------------------------------------------------

LOCATOR_PAGE_LINE = "page_line"
LOCATOR_SECTION_PARA = "section_para"
LOCATOR_TABLE_CELL = "table_cell"
LOCATOR_TABLE_REGION = "table_region"
LOCATOR_FIGURE = "figure"
LOCATOR_FOOTNOTE = "footnote"
LOCATOR_APPENDIX = "appendix"
LOCATOR_RESTRICTED = "restricted"
LOCATOR_MATERIAL = "material"

VALID_LOCATOR_KINDS = frozenset({
    LOCATOR_PAGE_LINE,
    LOCATOR_SECTION_PARA,
    LOCATOR_TABLE_CELL,
    LOCATOR_TABLE_REGION,
    LOCATOR_FIGURE,
    LOCATOR_FOOTNOTE,
    LOCATOR_APPENDIX,
    LOCATOR_RESTRICTED,
    LOCATOR_MATERIAL,
})

# ---- 引用类型常量 ----------------------------------------------------------

REF_FIGURE = "figure"
REF_TABLE = "table"
REF_SECTION = "section"
REF_APPENDIX = "appendix"

VALID_REF_KINDS = frozenset({REF_FIGURE, REF_TABLE, REF_SECTION, REF_APPENDIX})

# 定位方式 → locationId 类型缩写
_KIND_ABBR = {
    LOCATOR_PAGE_LINE: "line",
    LOCATOR_SECTION_PARA: "para",
    LOCATOR_TABLE_CELL: "cell",
    LOCATOR_TABLE_REGION: "tbl",
    LOCATOR_FIGURE: "fig",
    LOCATOR_FOOTNOTE: "fn",
    LOCATOR_APPENDIX: "app",
    LOCATOR_RESTRICTED: "restr",
}

_FORMAT_PREFIX = {"pdf": "pdf", "docx": "docx"}

# ---- 文内引用正则 ----------------------------------------------------------

# 图引用：如图 1 所示 / 见图 2 / 对照图 3 / 图 2 中 / Figure 1 / Fig. 2
# 前缀为强制触发词：单独出现的"图 N"多为题注/图内标签，不算引用（见 _RE_CAPTION_START）
_RE_FIGURE_REF = re.compile(
    r"(?:如|见|参见|详见|对照|如下图|下图)\s*(?:附录|附)?(?:图|Figure|Fig\.?)\s*("+DISPLAY_CODE+r")",
    re.IGNORECASE,
)
# 表引用：见表 1 / 对照表 2 / 表 2 与 / Table 1
_RE_TABLE_REF = re.compile(
    r"(?:如|见|参见|详见|对照)\s*(?:附录|附)?(?:表|Table)\s*("+DISPLAY_CODE+r")|"
    r"(?:表|Table)\s*("+DISPLAY_CODE+r")\s*(?:与|和|及|中(?!心|国|位|央|期|药|度|性|间|等|老年|剂量)|所示|所列|均|分别)",
    re.IGNORECASE,
)
# 章节引用：第 N 章 / 第 N 节 / 见第 N 章 / Section N / Chapter N
_RE_SECTION_REF = re.compile(
    r"(?:第|见第|参见第)\s*(\d+)\s*(?:章|节|部分)|(?:Section|Chapter)\s*(\d+)",
    re.IGNORECASE,
)
# 附录引用：见附录 A / 附录 B / Appendix A
_RE_APPENDIX_REF = re.compile(
    r"(?:见|参见|详见)?\s*(?:附录|附件|Annex)\s*([A-Z\d]+)|Appendix\s+([A-Z\d]+)",
    re.IGNORECASE,
)

# 题注行识别：行首为"图 N"/"表 N"（N 为 1–2 位数字，可带 -M 子号）。
# 标签后必须直接跟空白或行尾（不允许"表1与表2"式粘连），
# 避免把"表 1 与表 2 均按…"这类叙述行误判为题注。
_RE_CAPTION_START = re.compile(
    r"^(?:附录|附)?(?:图|表|Figure|Table|Fig\.?)\s*("+DISPLAY_CODE+r")(?=\s|$)",
    re.IGNORECASE,
)


# 续表表头识别（与 BE04 CONTINUED_TABLE_PATTERN 同口径）
_RE_CONTINUED_TABLE = re.compile(
    r"^(?:续表|Continued|continued|接上表)", re.IGNORECASE
)

# Normalize typographical variants only. Keep the printed dot in C.4 and
# distinguish display identifiers 3.2 and 3-2 in evidence and exports.
_LABEL_DASHES = str.maketrans("–—．～~", "--...")


def _normalize_label(label: str) -> str:
    return re.sub(r"\s+", "", label or "").translate(_LABEL_DASHES)


# ---- 数据类 ----------------------------------------------------------------

def _pdf_details(row: dict) -> dict:
    """Keep an immutable physical ID even where a precise line number is unavailable."""
    return {
        "bodyLineNo": row.get("bodyLineNo") or 0,
        "lineNumberReliable": bool(row.get("lineNumberReliable", True)),
        "figureBbox": row.get("figureBbox"),
        "figureNo": row.get("figureNo") or 0,
        "figureLabel": row.get("figureLabel") or "",
        "axis": row.get("axis", ""),
        "source": row.get("source", ""),
        "confidence": row.get("confidence"),
    }


@dataclass
class LocateUnit:
    """统一定位单元：每个可定位位置的唯一表示。

    locationId 由 (documentVersion, 定位坐标) 确定性生成，同一版本的
    findings 锚点在重开任务后仍可回查。
    """
    locationId: str
    kind: str                          # LOCATOR_* 之一
    excerpt: str                       # 摘录文本（原句、题注或单元格文字）
    documentVersion: str               # 所属稿件版本
    # PDF 定位字段
    pageNo: int = 0                    # 物理页码（从 1 起算），DOCX 时为章节序号
    lineNo: int = 0                    # 页内行号（从 1 起算），DOCX 时为 0
    bbox: dict[str, float] | None = None  # {x0,y0,x1,y1}，仅 PDF 有
    bodyLineNo: int = 0                # 排除页眉、页脚和图表后的正文行号
    lineNumberReliable: bool = True
    source: str = ""
    axis: str = ""
    confidence: float | None = None
    figureBbox: dict[str, float] | None = None
    preview: dict[str, Any] | None = None
    # DOCX 定位字段
    sectionNo: int = 0                 # 章节序号（从 1 起算）
    sectionHeading: str = ""           # 章节标题
    paragraphNo: int = 0               # 段落号（从 1 起算）
    # 表格定位字段
    tableNo: int = 0
    tableLabel: str = ""               # 文内题注编号（含附录编号），物理序号仍由 tableNo 表示
    row: int = 0
    col: int = 0
    # 图/脚注/附录定位字段
    figureNo: int = 0
    figureLabel: str = ""
    figureBlock: int = 0
    footnoteNo: int = 0
    appendixNo: int = 0
    appendixTitle: str = ""
    # coverage 归属
    zone: str = "body"                 # body | header | footer | restricted
    restrictedReason: str = ""         # 受限原因（仅 restricted 类型）
    # 检索文本映射（保留原句与检索文本的映射）
    searchText: str = ""                # 用于全文检索的归一化文本
    materialPath: str = ""
    materialPosition: str = ""
    tablePath: str = ""              # 内表按外层表格及父单元格逐级定位

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "locationId": self.locationId,
            "kind": self.kind,
            "excerpt": self.excerpt,
            "documentVersion": self.documentVersion,
            "zone": self.zone,
        }
        if self.kind == LOCATOR_MATERIAL:
            d.update(materialPath=self.materialPath, materialPosition=self.materialPosition)
            if self.source == "ocr" and self.pageNo:
                d["pageNo"] = self.pageNo
        elif self.kind == LOCATOR_PAGE_LINE:
            d.update({
                "pageNo": self.pageNo,
                "lineNo": self.lineNo,
                "bbox": self.bbox,
            })
        elif self.kind == LOCATOR_SECTION_PARA:
            d.update({
                "sectionNo": self.sectionNo,
                "sectionHeading": self.sectionHeading,
                "paragraphNo": self.paragraphNo,
            })
        elif self.kind == LOCATOR_TABLE_CELL:
            d.update({
                "tableNo": self.tableNo,
                "row": self.row,
                "col": self.col,
                "pageNo": self.pageNo,
                "sectionNo": self.sectionNo,
            })
        elif self.kind == LOCATOR_TABLE_REGION:
            d.update({
                "tableNo": self.tableNo,
                "pageNo": self.pageNo,
                "sectionNo": self.sectionNo,
            })
        elif self.kind == LOCATOR_FIGURE:
            d.update({
                "figureNo": self.figureNo,
                "figureLabel": self.figureLabel,
                "pageNo": self.pageNo,
                "sectionNo": self.sectionNo,
                "paragraphNo": self.paragraphNo,
            })
        elif self.kind == LOCATOR_FOOTNOTE:
            d.update({
                "footnoteNo": self.footnoteNo,
                "pageNo": self.pageNo,
                "sectionNo": self.sectionNo,
                "paragraphNo": self.paragraphNo,
            })
        elif self.kind == LOCATOR_APPENDIX:
            d.update({
                "appendixNo": self.appendixNo,
                "appendixTitle": self.appendixTitle,
                "pageNo": self.pageNo,
                "sectionNo": self.sectionNo,
                "paragraphNo": self.paragraphNo,
            })
        elif self.kind == LOCATOR_RESTRICTED:
            d.update({
                "pageNo": self.pageNo,
                "restrictedReason": self.restrictedReason,
            })
        if self.searchText:
            d["searchText"] = self.searchText
        if self.tableLabel:
            d["tableLabel"] = self.tableLabel
        if self.tablePath:
            d["tablePath"] = self.tablePath
        for key in ("bodyLineNo", "source", "axis", "confidence", "figureBbox", "preview",
                    "figureNo", "figureLabel", "figureBlock", "bbox"):
            if getattr(self, key):
                d[key] = getattr(self, key)
        if not self.lineNumberReliable:
            d["lineNumberReliable"] = False
        return d


@dataclass
class RefTarget:
    """引用目标：文内引用指向的图/表/章节/附录。"""
    kind: str                          # REF_FIGURE | REF_TABLE | REF_SECTION | REF_APPENDIX
    label: str                         # 引用标签，如 "1"、"1-1"、"A"
    locationId: str = ""               # 解析到的目标 locationId（可能为空=漏引）

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "label": self.label,
            "locationId": self.locationId,
        }


@dataclass
class RefEdge:
    """引用边：一条文内引用关系。

    sourceLocationId：引用发出位置（含"如图 1 所示"文字的位置）。
    target：引用目标；resolved=False 表示漏引（目标不存在）。
    """
    edgeId: str
    sourceLocationId: str              # 引用发出位置的 locationId
    sourceExcerpt: str                 # 引用发出位置的摘录（便于直接展示）
    target: RefTarget
    resolved: bool = False             # 是否成功解析到目标位置

    def to_dict(self) -> dict[str, Any]:
        return {
            "edgeId": self.edgeId,
            "sourceLocationId": self.sourceLocationId,
            "sourceExcerpt": self.sourceExcerpt,
            "target": self.target.to_dict(),
            "resolved": self.resolved,
        }


@dataclass
class LocatorIndex:
    """统一定位索引：一个 documentVersion 的完整定位结构。

    locationId、引用边与歧义记录均为确定性生成：同一份解析产物重复构建
    得到逐字节相同的结果（indexedAt 除外），便于回归核对。
    """
    documentVersion: str
    taskId: str
    snapshotSha256: str
    format: str                        # pdf | docx
    locationMethod: str                # page-line | structural
    units: list[LocateUnit] = field(default_factory=list)
    refEdges: list[RefEdge] = field(default_factory=list)
    coverage: dict[str, Any] = field(default_factory=dict)
    # 定位歧义记录（BE05 完成标准：定位歧义保留在核查记录中）
    ambiguities: list[dict[str, Any]] = field(default_factory=list)
    indexedAt: str = ""

    # 内部索引：locationId → LocateUnit
    _unit_map: dict[str, LocateUnit] = field(default_factory=dict, repr=False)
    # 内部索引：(kind, label) → locationId，用于引用解析
    _target_map: dict[tuple[str, str], str] = field(default_factory=dict, repr=False)
    # 内部索引：归一化文本 → [locationId, ...]，用于重复句歧义检测
    _text_map: dict[str, list[str]] = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "documentVersion": self.documentVersion,
            "taskId": self.taskId,
            "snapshotSha256": self.snapshotSha256,
            "format": self.format,
            "locationMethod": self.locationMethod,
            "unitCount": len(self.units),
            "refEdgeCount": len(self.refEdges),
            "ambiguityCount": len(self.ambiguities),
            "coverage": self.coverage,
            "indexedAt": self.indexedAt,
        }

    def get_unit(self, location_id: str) -> LocateUnit | None:
        return self._unit_map.get(location_id)

    def find_by_figure_label(self, label: str) -> str | None:
        return self._target_map.get((REF_FIGURE, label))

    def find_by_table_label(self, label: str) -> str | None:
        return self._target_map.get((REF_TABLE, label))

    def find_by_section(self, label: str) -> str | None:
        return self._target_map.get((REF_SECTION, label))

    def find_by_appendix(self, label: str) -> str | None:
        return self._target_map.get((REF_APPENDIX, label))


# ---- 统一定位索引构建 ------------------------------------------------------

class LocatorBuilder:
    """将 BE03/BE04 解析产物归一为统一定位索引。

    用法：
        builder = LocatorBuilder()
        index = builder.from_pdf_index(parse_index)
        index = builder.from_docx_index(docx_index)
    """

    # ---- 公共：确定性 locationId -------------------------------------------

    @staticmethod
    def _location_id(fmt: str, suffix: str) -> str:
        prefix = _FORMAT_PREFIX.get(fmt, fmt or "loc")
        return f"loc-{prefix}-{suffix}"

    @staticmethod
    def _normalize_text(text: str) -> str:
        return re.sub(r"\s+", "", text)

    # ---- PDF → 统一定位 ----------------------------------------------------

    def from_pdf_index(self, parse_index: Any) -> LocatorIndex:
        """消费 BE03 的 ParseIndex，构建统一定位索引。

        parse_index 可以是 ParseIndex 对象或其 to_dict() 产物。
        """
        if isinstance(parse_index, dict):
            data = parse_index
        else:
            data = parse_index.to_dict()

        fmt = "pdf"
        idx = LocatorIndex(
            documentVersion=data.get("documentVersion", ""),
            taskId=data.get("taskId", ""),
            snapshotSha256=data.get("snapshotSha256", ""),
            format=fmt,
            locationMethod="page-line",
            coverage=data.get("coverage", {}),
            indexedAt=data.get("indexedAt", ""),
        )

        # 先扫描全文，建立图/表题注与表格区域的目标映射（用于引用解析）
        self._scan_pdf_targets(data, idx)

        # 逐页建立定位单元
        for page_data in data.get("pages", []):
            self._build_pdf_page_units(page_data, idx)

        # 建立引用边与歧义记录
        self._build_ref_edges(idx)
        self._record_ambiguities(idx)
        return idx

    def _scan_pdf_targets(self, data: dict, idx: LocatorIndex) -> None:
        """扫描 PDF 全文，识别图/表题注与表格区域，建立 (kind, label) → locationId 映射。

        题注行：行首为"图 N"/"表 N"格式的文字行（_RE_CAPTION_START）。
        题注位置注册为 figure/table 引用目标，回查时给出题注原句、页码与坐标。
        """
        for page_data in data.get("pages", []):
            page_no = page_data.get("pageNo", 0)
            for line_data in page_data.get("textLines", []):
                if line_data.get("zone") == "figure":
                    continue
                text = (line_data.get("text") or "").strip()
                line_no = line_data.get("lineNo", 0)
                m = _RE_CAPTION_START.match(text)
                if not m or prose_reference(text):
                    continue
                label = _normalize_label(m.group(1))
                is_figure = bool(re.match(r"(?:附录|附)?(?:图|Figure|Fig\.?)", m.group(0), re.IGNORECASE))
                loc_id = self._location_id(idx.format, f"cap-{page_no}-{line_no}")
                if loc_id in idx._unit_map:
                    continue
                unit = LocateUnit(
                    locationId=loc_id,
                    kind=LOCATOR_PAGE_LINE,
                    excerpt=text,
                    documentVersion=idx.documentVersion,
                    pageNo=page_no,
                    lineNo=line_no,
                    **_pdf_details(line_data),
                    bbox=line_data.get("bbox"),
                    zone=line_data.get("zone", "body"),
                    searchText=text,
                )
                idx.units.append(unit)
                idx._unit_map[loc_id] = unit
                # 注册引用目标：题注位置
                if is_figure:
                    idx._target_map.setdefault((REF_FIGURE, label), loc_id)
                else:
                    idx._target_map.setdefault((REF_TABLE, label), loc_id)

        # 表格区域注册到目标映射（tableNo 作为标签）
        for page_data in data.get("pages", []):
            page_no = page_data.get("pageNo", 0)
            for table_data in page_data.get("tables", []):
                table_no = table_data.get("tableNo", 0)
                key = (REF_TABLE, str(table_no))
                if key in idx._target_map:
                    continue
                loc_id = self._location_id(idx.format, f"tbl-{page_no}-{table_no}")
                rows = table_data.get("data") or []
                header_text = " | ".join(str(c) for c in rows[0]) if rows else ""
                unit = LocateUnit(
                    locationId=loc_id,
                    kind=LOCATOR_TABLE_REGION,
                    excerpt=f"表 {table_no}" + (f" {header_text}" if header_text else ""),
                    documentVersion=idx.documentVersion,
                    pageNo=page_no,
                    tableNo=table_no,
                    zone="body",
                    searchText=header_text,
                )
                idx.units.append(unit)
                idx._unit_map[loc_id] = unit
                idx._target_map.setdefault(key, loc_id)

    @staticmethod
    def _is_caption_line(text: str) -> bool:
        """题注行判定：行首为"图 N"/"表 N"，或"续表 N"（续表表头线索）。"""
        stripped = text.strip()
        if prose_reference(stripped):
            return False
        if _RE_CAPTION_START.match(stripped):
            return True
        return bool(_RE_CONTINUED_TABLE.match(stripped))

    def _build_pdf_page_units(self, page_data: dict, idx: LocatorIndex) -> None:
        """为 PDF 单页的文字行、表格单元格与受限区域建立定位单元。"""
        page_no = page_data.get("pageNo", 0)
        # 题注行已建单元，跳过避免重复
        caption_line_ids = {
            unit.lineNo
            for unit in idx.units
            if unit.kind == LOCATOR_PAGE_LINE
            and unit.pageNo == page_no
            and self._is_caption_line(unit.excerpt)
        }

        for line_data in page_data.get("textLines", []):
            line_no = line_data.get("lineNo", 0)
            if line_no in caption_line_ids:
                continue
            text = line_data.get("text") or ""
            loc_id = self._location_id(idx.format, f"line-{page_no}-{line_no}")
            if loc_id in idx._unit_map:
                continue
            unit = LocateUnit(
                locationId=loc_id,
                kind=LOCATOR_PAGE_LINE,
                excerpt=text,
                documentVersion=idx.documentVersion,
                pageNo=page_no,
                lineNo=line_no,
                **_pdf_details(line_data),
                bbox=line_data.get("bbox"),
                zone=line_data.get("zone", "body"),
                searchText=text,
            )
            idx.units.append(unit)
            idx._unit_map[loc_id] = unit

        # 表格单元格定位单元（表格可追至行列，BE05 完成标准）
        for table_data in page_data.get("tables", []):
            table_no = table_data.get("tableNo", 0)
            caption = table_data.get("caption") or ""
            match = re.match(r"^(?:附录)?(?:续)?(?:表|Table)\s*([A-Z]?\d+(?:[.\-]\d+)*)", caption, re.I)
            label = table_data.get("tableLabel") or (match[1] if match else "")
            boxes = table_data.get("cellBboxes") or []
            for r, row in enumerate(table_data.get("data", [])):
                for c, cell_text in enumerate(row):
                    if not (cell_text or "").strip():
                        continue
                    loc_id = self._location_id(
                        idx.format, f"cell-{page_no}-{table_no}-{r}-{c}"
                    )
                    if loc_id in idx._unit_map:
                        continue
                    unit = LocateUnit(
                        locationId=loc_id,
                        kind=LOCATOR_TABLE_CELL,
                        excerpt=cell_text.strip(),
                        documentVersion=idx.documentVersion,
                        pageNo=page_no,
                        tableNo=table_no,
                        tableLabel=label,
                        bbox=boxes[r][c] if r < len(boxes) and c < len(boxes[r]) else None,
                        row=r,
                        col=c,
                        zone="body",
                        searchText=cell_text.strip(),
                    )
                    idx.units.append(unit)
                    idx._unit_map[loc_id] = unit

        # 受限区域（coverage 归属见 get_coverage_for_unit）
        for ra in page_data.get("restrictedAreas", []):
            ra_page = ra.get("pageNo", page_no)
            loc_id = self._location_id(idx.format, f"restr-{ra_page}-{ra.get('reason', '')}")
            if loc_id in idx._unit_map:
                continue
            unit = LocateUnit(
                locationId=loc_id,
                kind=LOCATOR_RESTRICTED,
                excerpt=f"[受限区域] {ra.get('reason', '')}",
                documentVersion=idx.documentVersion,
                pageNo=ra_page,
                zone="restricted",
                restrictedReason=ra.get("reason", ""),
                searchText="",
            )
            idx.units.append(unit)
            idx._unit_map[loc_id] = unit

    # ---- DOCX → 统一定位 ----------------------------------------------------

    def from_docx_index(self, docx_index: Any) -> LocatorIndex:
        """消费 BE04 的 DocxParseIndex，构建统一定位索引。

        docx_index 可以是 DocxParseIndex 对象或其 to_dict() 产物。
        """
        if isinstance(docx_index, dict):
            data = docx_index
        else:
            data = docx_index.to_dict()

        fmt = "docx"
        idx = LocatorIndex(
            documentVersion=data.get("documentVersion", ""),
            taskId=data.get("taskId", ""),
            snapshotSha256=data.get("snapshotSha256", ""),
            format=fmt,
            locationMethod="structural",
            coverage=data.get("coverage", {}),
            indexedAt=data.get("indexedAt", ""),
        )

        # 先建立图/表/章节/附录/脚注目标映射与专属单元
        self._scan_docx_targets(data, idx)

        # 逐段落建立定位单元
        self._build_docx_units(data, idx)

        # 建立引用边与歧义记录
        self._build_ref_edges(idx)
        self._record_ambiguities(idx)
        return idx

    def _scan_docx_targets(self, data: dict, idx: LocatorIndex) -> None:
        """扫描 DOCX 结构索引，建立图/表/章节/附录/脚注的目标映射。"""
        # 章节（标题单元：paragraphNo=0 标记，避免与普通段落单元混淆）
        for sec in data.get("sections", []):
            sec_no = sec.get("sectionNo", 0)
            heading = sec.get("heading", "")
            loc_id = self._location_id(idx.format, f"sec-{sec_no}")
            if loc_id in idx._unit_map:
                continue
            unit = LocateUnit(
                locationId=loc_id,
                kind=LOCATOR_SECTION_PARA,
                excerpt=heading,
                documentVersion=idx.documentVersion,
                sectionNo=sec_no,
                sectionHeading=heading,
                paragraphNo=0,
                zone="body",
                searchText=heading,
            )
            idx.units.append(unit)
            idx._unit_map[loc_id] = unit
            idx._target_map.setdefault((REF_SECTION, str(sec_no)), loc_id)

        # 图题（仅题注式段落登记为图目标；叙述行"见图 1-1"不算图题，
        # BE04 FIGURE_PATTERN 为 search 式，此处按题注口径复核）
        styled = {p["paragraphNo"]:styled_caption(p.get("text",""),p.get("style",""))
                  for p in data.get("paragraphs",[]) if p.get("paragraphNo")}
        def image_text(fig, fig_no, label):
            image = fig.get("visual") or {}
            if "textLines" in image or data.get("coverage", {}).get("wordImageText"):
                if not image.get("textLines"):
                    return
                from .word_images import verified
                try:
                    lines = verified(data, fig)["textLines"]
                except (ValueError, KeyError, TypeError):
                    return
            else:
                lines = image.get("axisLabels", []) if fig_no else []
            for line in lines:
                key = line.get("locationId")
                if not key or key in idx._unit_map or not line.get("text"):
                    continue
                marker = LocateUnit(
                    locationId=key, kind=LOCATOR_FIGURE, excerpt=line["text"],
                    documentVersion=idx.documentVersion, figureNo=fig_no, figureLabel=label,
                    paragraphNo=image.get("paragraphNo", fig.get("paragraphNo", 0)),
                    sectionNo=fig.get("sectionNo", 0), figureBlock=line.get("figureBlock", 0),
                    axis=line.get("axis", ""), source=line.get("source", "ocr"),
                    confidence=line.get("confidence"), bbox=line.get("bbox"),
                    lineNumberReliable=False, zone="figure", searchText=line["text"],
                )
                idx.units.append(marker)
                idx._unit_map[key] = marker

        for fig in data.get("figures", []):
            fig_no = fig.get("figureNo", 0)
            label = _normalize_label(fig.get("figureLabel", ""))
            caption = fig.get("caption", "")
            if (not self._is_caption_line(caption)
                    and styled.get(fig.get("paragraphNo"))!=("figure",label.upper())):
                continue
            loc_id = self._location_id(idx.format, f"fig-{fig_no}")
            if loc_id in idx._unit_map:
                continue
            unit = LocateUnit(
                locationId=loc_id,
                kind=LOCATOR_FIGURE,
                excerpt=caption,
                documentVersion=idx.documentVersion,
                figureNo=fig_no,
                figureLabel=label,
                sectionNo=fig.get("sectionNo", 0),
                paragraphNo=fig.get("paragraphNo", 0),
                zone="body",
                searchText=caption,
            )
            idx.units.append(unit)
            idx._unit_map[loc_id] = unit
            # 注册图号标签（支持 "1-1" 和 "1" 两种引用形式）
            if label:
                idx._target_map.setdefault((REF_FIGURE, label), loc_id)
                parts = re.split(r"[-–—.]", label)
                if len(parts) >= 2:
                    idx._target_map.setdefault((REF_FIGURE, parts[0]), loc_id)
            image_text(fig, fig_no, label)
        # No printed label or reference target is created for an inline image.
        for image in data.get("inlineImages", []):
            image_text(image, 0, "")

        # 表格（题注按题注行口径匹配：caption 须为"表 N"/"续表 N"题注行，
        # 避免把普通段落误认作表题；续表不注册为新表标签，归入原表关联）
        for tbl in data.get("tables", []):
            tbl_no = tbl.get("tableNo", 0)
            caption = tbl.get("caption", "")
            sec_no = self._find_table_section(tbl, data)
            label = _normalize_label(tbl.get("tableLabel", "")).upper()
            loc_id = self._location_id(idx.format, f"tbl-{tbl_no}")
            if loc_id in idx._unit_map:
                continue
            unit = LocateUnit(
                locationId=loc_id,
                kind=LOCATOR_TABLE_REGION,
                excerpt=caption or tbl.get("tablePath") or f"表 {tbl_no}",
                documentVersion=idx.documentVersion,
                tableNo=tbl_no,
                tableLabel=label,
                tablePath=tbl.get("tablePath",""),
                sectionNo=sec_no,
                zone="body",
                searchText=caption,
            )
            idx.units.append(unit)
            idx._unit_map[loc_id] = unit
            if not tbl.get("isContinuation") and not unit.tablePath:
                idx._target_map.setdefault((REF_TABLE, str(tbl_no)), loc_id)
                if label:
                    idx._target_map.setdefault((REF_TABLE, label), loc_id)
            # 续表与原表通过 continuationOf 相连（跨页/续表表头线索）
            if tbl.get("isContinuation") and tbl.get("continuationOf"):
                cont_of = tbl.get("continuationOf", 0)
                idx._target_map.setdefault((REF_TABLE, str(cont_of)), loc_id)

        # 附录
        for app in data.get("appendices", []):
            app_no = app.get("appendixNo", 0)
            title = app.get("title", "")
            para_range = app.get("paragraphRange", [0, 0])
            loc_id = self._location_id(idx.format, f"app-{app_no}")
            if loc_id in idx._unit_map:
                continue
            unit = LocateUnit(
                locationId=loc_id,
                kind=LOCATOR_APPENDIX,
                excerpt=title,
                documentVersion=idx.documentVersion,
                appendixNo=app_no,
                appendixTitle=title,
                sectionNo=app.get("sectionNo", 0),
                paragraphNo=para_range[0] if para_range else 0,
                zone="body",
                searchText=title,
            )
            idx.units.append(unit)
            idx._unit_map[loc_id] = unit
            label = self._extract_appendix_label(title)
            if label:
                idx._target_map.setdefault((REF_APPENDIX, label), loc_id)

        # 脚注（footnoteNo 为 BE04 解析顺序号；paragraphRef 为引用段落号，
        # 该段落已有正文单元，脚注只建专属单元，不占段落号）
        for fn in data.get("footnotes", []):
            fn_no = fn.get("footnoteNo", 0)
            loc_id = self._location_id(idx.format, f"fn-{fn_no}")
            if loc_id in idx._unit_map:
                continue
            unit = LocateUnit(
                locationId=loc_id,
                kind=LOCATOR_FOOTNOTE,
                excerpt=fn.get("text", ""),
                documentVersion=idx.documentVersion,
                footnoteNo=fn_no,
                sectionNo=self._find_footnote_section(fn, data),
                paragraphNo=fn.get("paragraphRef", 0),
                zone="body",
                searchText=fn.get("text", ""),
            )
            idx.units.append(unit)
            idx._unit_map[loc_id] = unit

    def _find_table_section(self, tbl: dict, data: dict) -> int:
        """优先采用 XML 中的章节，旧索引回退到章节表和唯一题注。"""
        if tbl.get("sectionNo"):
            return tbl["sectionNo"]
        for page in data.get("pages", []):
            if any(t.get("tableNo") == tbl.get("tableNo") for t in page.get("tables", [])):
                return page.get("pageNo", 0)
        caption = tbl.get("caption", "")
        if caption:
            for para in data.get("paragraphs", []):
                if (para.get("text") or "").strip() == caption.strip():
                    return para.get("sectionNo", 0)
        return 0

    def _find_footnote_section(self, fn: dict, data: dict) -> int:
        """查找脚注引用段落所属章节号。"""
        para_ref = fn.get("paragraphRef", 0)
        if para_ref > 0:
            for para in data.get("paragraphs", []):
                if para.get("paragraphNo", 0) == para_ref:
                    return para.get("sectionNo", 0)
        return 0

    @staticmethod
    def _extract_appendix_label(title: str) -> str:
        """从附录标题提取标签（A、B 等）。"""
        m = re.search(r"(?:附录|附件|Annex)\s*([A-Z\d]+)", title, re.IGNORECASE)
        if m:
            return m.group(1).upper()
        m = re.search(r"Appendix\s+([A-Z\d]+)", title, re.IGNORECASE)
        if m:
            return m.group(1).upper()
        return ""

    def _build_docx_units(self, data: dict, idx: LocatorIndex) -> None:
        """为 DOCX 段落与表格单元格建立定位单元。

        DOCX 采用结构化定位（TL02 §3.3），行号不可靠，回退到
        sectionNo + paragraphNo（契约 §3 回退条款）。
        章节标题段落、图题段落、表题/续表段落已由专属单元承载
        （loc-docx-sec-* / loc-docx-fig-* / loc-docx-tbl-*），
        按段落号跳过，避免同一段落重复建单元。
        """
        # 已有专属单元（章节标题、图题、表格、脚注、附录）覆盖的段落号
        existing_para_ids: set[int] = set()
        for unit in idx.units:
            # 脚注的 paragraphNo 指向引用正文，脚注内容另有独立锚点。
            if unit.zone != "figure" and unit.kind in (LOCATOR_SECTION_PARA, LOCATOR_FIGURE,
                             LOCATOR_TABLE_REGION, LOCATOR_APPENDIX):
                if unit.paragraphNo > 0:
                    existing_para_ids.add(unit.paragraphNo)
        # 章节标题段落（Heading 段落号即章节起始段）
        for sec in data.get("sections", []):
            para_range = sec.get("paragraphRange") or [0, 0]
            # 无标题稿由解析器生成 level=0 的虚拟章节，首段仍是正文。
            if para_range[0] and sec.get("level", 0) > 0:
                existing_para_ids.add(para_range[0])

        for para in data.get("paragraphs", []):
            para_no = para.get("paragraphNo", 0)
            if para_no in existing_para_ids:
                continue  # 已有专门单元
            text = para.get("text") or ""
            if not text.strip():
                continue
            loc_id = self._location_id(idx.format, f"para-{para_no}")
            if loc_id in idx._unit_map:
                continue
            unit = LocateUnit(
                locationId=loc_id,
                kind=LOCATOR_SECTION_PARA,
                excerpt=text,
                documentVersion=idx.documentVersion,
                sectionNo=para.get("sectionNo", 0),
                sectionHeading=self._get_heading(para.get("sectionNo", 0), data),
                paragraphNo=para_no,
                zone="body",
                searchText=text,
            )
            idx.units.append(unit)
            idx._unit_map[loc_id] = unit

        # 表格单元格（追至行列）
        for tbl in data.get("tables", []):
            tbl_no = tbl.get("tableNo", 0)
            sec_no = self._find_table_section(tbl, data)
            for r, row in enumerate(tbl.get("data", [])):
                for c, cell_text in enumerate(row):
                    if not (cell_text or "").strip():
                        continue
                    loc_id = self._location_id(idx.format, f"cell-{tbl_no}-{r}-{c}")
                    if loc_id in idx._unit_map:
                        continue
                    unit = LocateUnit(
                        locationId=loc_id,
                        kind=LOCATOR_TABLE_CELL,
                        excerpt=cell_text.strip(),
                        documentVersion=idx.documentVersion,
                        sectionNo=sec_no,
                        tableNo=tbl_no,
                        tableLabel=_normalize_label(tbl.get("tableLabel", "")).upper(),
                        tablePath=tbl.get("tablePath",""),
                        row=r,
                        col=c,
                        zone="body",
                        searchText=cell_text.strip(),
                    )
                    idx.units.append(unit)
                    idx._unit_map[loc_id] = unit

    def _get_heading(self, section_no: int, data: dict) -> str:
        for sec in data.get("sections", []):
            if sec.get("sectionNo", 0) == section_no:
                return sec.get("heading", "")
        return ""

    # ---- 引用边与歧义（PDF/DOCX 公共逻辑） ----------------------------------

    def _build_ref_edges(self, idx: LocatorIndex) -> None:
        """扫描可引用文本（正文行/段落/表格单元格），建立文内引用边。"""
        for unit in idx.units:
            if unit.kind not in (LOCATOR_PAGE_LINE, LOCATOR_SECTION_PARA,
                                 LOCATOR_TABLE_CELL):
                continue
            text = unit.excerpt
            # 题注行本身是引用目标，不作为引用发出位置
            if self._is_caption_line(text):
                continue
            refs = self._extract_refs(text)
            for ref in refs:
                target_loc_id = self._resolve_ref(ref, idx)
                edge = RefEdge(
                    edgeId=self._location_id(
                        idx.format,
                        f"edge-{unit.locationId.split('-', 2)[-1]}-{ref.kind}-{ref.label}",
                    ),
                    sourceLocationId=unit.locationId,
                    sourceExcerpt=unit.excerpt,
                    target=RefTarget(
                        kind=ref.kind,
                        label=ref.label,
                        locationId=target_loc_id or "",
                    ),
                    resolved=target_loc_id is not None,
                )
                idx.refEdges.append(edge)

    def _record_ambiguities(self, idx: LocatorIndex) -> None:
        """记录定位歧义：同一非空归一化文本出现在多个可定位位置。

        重复句、页眉页脚和分栏会产生同文多处命中（BE05 依赖与风险栏）。
        歧义保留在核查记录中，由主审结合页区、结构和上下文复核。
        """
        text_map: dict[str, list[str]] = {}
        for unit in idx.units:
            if unit.kind in (LOCATOR_RESTRICTED,):
                continue
            key = self._normalize_text(unit.searchText or unit.excerpt)
            if not key:
                continue
            text_map.setdefault(key, []).append(unit.locationId)
        idx._text_map = text_map

        for text, loc_ids in text_map.items():
            if len(loc_ids) < 2:
                continue
            units = [idx._unit_map[lid] for lid in loc_ids]
            zones = sorted({u.zone for u in units})
            if len(zones) == 1 and zones[0] == "header":
                reason = "header_duplicate"
            elif len(zones) == 1 and zones[0] == "footer":
                reason = "footer_duplicate"
            else:
                reason = "duplicate_text"
            idx.ambiguities.append({
                "text": text[:100],
                "kind": reason,
                "locationIds": loc_ids,
                "pageNos": sorted({u.pageNo for u in units if u.pageNo}),
            })
        idx.ambiguities.sort(key=lambda a: a["locationIds"])

    def _extract_refs(self, text: str) -> list[RefTarget]:
        """从文字中提取所有引用目标。"""
        refs: list[RefTarget] = []
        seen: set[tuple[str, str]] = set()

        for m in _RE_FIGURE_REF.finditer(text):
            self._add_ref(refs, seen, REF_FIGURE, _normalize_label(m.group(1)))

        for m in _RE_TABLE_REF.finditer(text):
            label = m.group(1) or m.group(2)
            self._add_ref(refs, seen, REF_TABLE, _normalize_label(label).upper())

        for m in _RE_SECTION_REF.finditer(text):
            label = m.group(1) or m.group(2)
            self._add_ref(refs, seen, REF_SECTION, label)

        for m in _RE_APPENDIX_REF.finditer(text):
            label = (m.group(1) or m.group(2) or "").upper()
            if label:
                self._add_ref(refs, seen, REF_APPENDIX, label)

        return refs

    @staticmethod
    def _add_ref(
        refs: list[RefTarget], seen: set[tuple[str, str]], kind: str, label: str
    ) -> None:
        key = (kind, label)
        if label and key not in seen:
            seen.add(key)
            refs.append(RefTarget(kind=kind, label=label))

    def _resolve_ref(self, ref: RefTarget, idx: LocatorIndex) -> str | None:
        """将引用目标解析到具体 locationId。"""
        if ref.kind == REF_FIGURE:
            return idx.find_by_figure_label(ref.label)
        if ref.kind == REF_TABLE:
            return idx.find_by_table_label(ref.label)
        if ref.kind == REF_SECTION:
            return idx.find_by_section(ref.label)
        if ref.kind == REF_APPENDIX:
            return idx.find_by_appendix(ref.label)
        return None


# ---- 落盘与加载 ------------------------------------------------------------

_LOCATOR_INDEX_FILE = "locator-index.json"


def save_locator_index(store: Any, project_id: str, index: LocatorIndex) -> Path:
    """将统一定位索引写入 cache/<documentVersion>/locator-index.json。"""
    path = store.cache_dir(project_id) / index.documentVersion / _LOCATOR_INDEX_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "documentVersion": index.documentVersion,
        "taskId": index.taskId,
        "snapshotSha256": index.snapshotSha256,
        "format": index.format,
        "locationMethod": index.locationMethod,
        "coverage": index.coverage,
        "indexedAt": index.indexedAt or _now_iso(),
        "units": [u.to_dict() for u in index.units],
        "refEdges": [e.to_dict() for e in index.refEdges],
        "ambiguities": index.ambiguities,
    }
    from .store import atomic_write_json
    atomic_write_json(path, payload)
    return path


def load_locator_index(store: Any, project_id: str, document_version: str) -> LocatorIndex | None:
    """读取已落盘的统一定位索引；不存在时返回 None。"""
    path = store.cache_dir(project_id) / document_version / _LOCATOR_INDEX_FILE
    if not path.exists():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    idx = LocatorIndex(
        documentVersion=payload.get("documentVersion", ""),
        taskId=payload.get("taskId", ""),
        snapshotSha256=payload.get("snapshotSha256", ""),
        format=payload.get("format", ""),
        locationMethod=payload.get("locationMethod", ""),
        coverage=payload.get("coverage", {}),
        indexedAt=payload.get("indexedAt", ""),
    )
    for unit_data in payload.get("units", []):
        unit = _unit_from_dict(unit_data)
        idx.units.append(unit)
        idx._unit_map[unit.locationId] = unit
    for edge_data in payload.get("refEdges", []):
        target = edge_data.get("target", {})
        idx.refEdges.append(RefEdge(
            edgeId=edge_data.get("edgeId", ""),
            sourceLocationId=edge_data.get("sourceLocationId", ""),
            sourceExcerpt=edge_data.get("sourceExcerpt", ""),
            target=RefTarget(
                kind=target.get("kind", ""),
                label=target.get("label", ""),
                locationId=target.get("locationId", ""),
            ),
            resolved=bool(edge_data.get("resolved", False)),
        ))
    idx.ambiguities = payload.get("ambiguities", [])
    # 重建目标映射：引用目标即各题注/图/表/章节/附录专属单元
    _rebuild_target_map(idx)
    return idx


def _rebuild_target_map(idx: LocatorIndex) -> None:
    """从落盘单元重建 (kind, label) → locationId 映射。"""
    for unit in idx.units:
        if unit.kind == LOCATOR_PAGE_LINE:
            m = _RE_CAPTION_START.match(unit.excerpt.strip())
            if m:
                label = _normalize_label(m.group(1))
                if re.match(r"(?:图|Figure|Fig\.?)", m.group(0), re.IGNORECASE):
                    idx._target_map.setdefault((REF_FIGURE, label), unit.locationId)
                else:
                    idx._target_map.setdefault((REF_TABLE, label), unit.locationId)
        elif unit.kind == LOCATOR_TABLE_REGION and unit.tableNo and not unit.tablePath:
            idx._target_map.setdefault((REF_TABLE, str(unit.tableNo)), unit.locationId)
            if unit.tableLabel:
                idx._target_map.setdefault((REF_TABLE, unit.tableLabel), unit.locationId)
        elif unit.kind == LOCATOR_FIGURE and unit.figureLabel:
            label = _normalize_label(unit.figureLabel)
            idx._target_map.setdefault((REF_FIGURE, label), unit.locationId)
            parts = re.split(r"[-–—.]", label)
            if len(parts) >= 2:
                idx._target_map.setdefault((REF_FIGURE, parts[0]), unit.locationId)
        elif unit.kind == LOCATOR_SECTION_PARA and unit.paragraphNo == 0:
            idx._target_map.setdefault((REF_SECTION, str(unit.sectionNo)), unit.locationId)
        elif unit.kind == LOCATOR_APPENDIX:
            label = LocatorBuilder._extract_appendix_label(unit.appendixTitle)
            if label:
                idx._target_map.setdefault((REF_APPENDIX, label), unit.locationId)


def _unit_from_dict(d: dict[str, Any]) -> LocateUnit:
    kind = d.get("kind", "")
    kwargs: dict[str, Any] = {
        "locationId": d.get("locationId", ""),
        "kind": kind,
        "excerpt": d.get("excerpt", ""),
        "documentVersion": d.get("documentVersion", ""),
        "zone": d.get("zone", "body"),
        "searchText": d.get("searchText", ""),
    }
    for key in ("pageNo", "lineNo", "sectionNo", "paragraphNo", "tableNo",
                "row", "col", "figureNo", "figureBlock", "footnoteNo", "appendixNo"):
        if key in d:
            kwargs[key] = d[key]
    for key in ("bbox", "bodyLineNo", "lineNumberReliable", "source", "axis", "confidence",
                "figureBbox", "preview"):
        if key in d:
            kwargs[key] = d[key]
    for key in ("sectionHeading", "tableLabel", "figureLabel", "appendixTitle", "restrictedReason",
                "materialPath", "materialPosition", "tablePath"):
        if key in d:
            kwargs[key] = d[key]
    return LocateUnit(**kwargs)


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---- 回查接口 ----------------------------------------------------------------

@dataclass
class LocatedRef:
    """回查结果：一个定位引用的完整信息。"""
    locationId: str
    kind: str
    excerpt: str
    documentVersion: str
    # 定位详情（按 kind 填充）
    detail: dict[str, Any] = field(default_factory=dict)
    # 人类可读的定位描述
    displayText: str = ""
    # 是否为回退定位（行号不可靠时使用段落/图表号+摘录）
    isFallback: bool = False
    # 是否找到（False 表示 locationId 无效）
    found: bool = True
    # 未找到的原因
    notFoundReason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "locationId": self.locationId,
            "kind": self.kind,
            "excerpt": self.excerpt,
            "documentVersion": self.documentVersion,
            "detail": self.detail,
            "displayText": self.displayText,
            "isFallback": self.isFallback,
            "found": self.found,
            "notFoundReason": self.notFoundReason,
        }


class LocatorQuery:
    """回查接口：给定 locationId 返回定位详情。

    主位置（source）与对照位置（related）均可回查，使用同一接口。
    行号不可靠时（DOCX 结构化定位、PDF 受限区域）回退到段落/图表号+摘录，
    LocatedRef.isFallback=True（契约 §3 回退条款，R05 验收条件）。
    """

    def __init__(self, index: LocatorIndex):
        self.index = index
        self._section_titles = {u.sectionNo:u.sectionHeading for u in index.units
                                if u.kind==LOCATOR_SECTION_PARA and u.sectionHeading}
        self._labels = {
            (u.pageNo, u.tableNo, u.row, u.col): u.excerpt.strip()
            for u in index.units
            if u.kind == LOCATOR_TABLE_CELL and (u.row == 0 or u.col == 0)
            and 0 < len(u.excerpt.strip()) <= 60
        }

    def cell_labels(self, unit: LocateUnit) -> dict[str, str]:
        if unit.kind != LOCATOR_TABLE_CELL:
            return {}
        result = {}
        if unit.row and unit.col:
            row = self._labels.get((unit.pageNo, unit.tableNo, unit.row, 0))
            first = self._labels.get((unit.pageNo, unit.tableNo, 0, 0), "")
            # A person's name or contact field is not a useful display label for
            # an unrelated result value. Keep row/column and the column title.
            if row and not re.search(r"姓名|身份证|证件号|住址|电话|病历号|手机号|邮箱|name\b|e-?mail|passport|phone\b",first,re.I):
                result["rowLabel"] = row
        if unit.row:
            column = self._labels.get((unit.pageNo, unit.tableNo, 0, unit.col))
            if column and self.index.coverage.get("visibleTextOnly"):
                # In a headerless table, a first measurement under another
                # instance of the same row identifier is not a column label.
                first = self._labels.get((unit.pageNo, unit.tableNo, 0, 0), "")
                label = result.get("rowLabel", "")
                if (re.fullmatch(r"[+−-]?[\d.,]+%?", column) and re.search(r"\d", first)
                        and re.sub(r"\d+", "#", first) == re.sub(r"\d+", "#", label)):
                    column = ""
            if column:
                result["columnLabel"] = column
        return result

    def _display_position(self, unit: LocateUnit) -> str:
        if unit.kind == LOCATOR_MATERIAL:
            return f"{unit.materialPath} · {unit.materialPosition}"
        title = self._build_display(unit)
        labels = self.cell_labels(unit)
        if name := labels.get("rowLabel"):
            title += f" · “{name}”行"
        if name := labels.get("columnLabel"):
            title += f" · “{name}”列"
        if p := unit.preview:
            title += f" · 固定预览第 {p['page']} 页第 {p['line']} 行"
            if p.get("endPage") and p.get("endLine"):
                title += f"至第 {p['endPage']} 页第 {p['endLine']} 行"
        return title

    def locate(self, location_id: str) -> LocatedRef:
        """回查单个 locationId，返回定位详情。"""
        unit = self.index.get_unit(location_id)
        if unit is None:
            return LocatedRef(
                locationId=location_id,
                kind="",
                excerpt="",
                documentVersion=self.index.documentVersion,
                found=False,
                notFoundReason=f"locationId 不存在：{location_id}",
            )

        return LocatedRef(
            locationId=unit.locationId,
            kind=unit.kind,
            excerpt=unit.excerpt,
            documentVersion=unit.documentVersion,
            detail=self._build_detail(unit) | self._extra_detail(unit) | self.cell_labels(unit),
            displayText=self._display_position(unit),
            isFallback=self._is_fallback(unit),
            found=True,
        )

    def locate_source(self, source: dict[str, Any]) -> LocatedRef:
        """回查 findings[].source。

        source 结构（契约 §3）：
        - locationId：统一定位锚点（BE05 扩展，推荐）
        - 兼容旧格式：page + line / excerpt
        """
        loc_id = source.get("locationId", "")
        if loc_id:
            return self.locate(loc_id)
        return self._locate_legacy(source)

    def locate_related(self, related: list[dict[str, Any]]) -> list[LocatedRef]:
        """回查 findings[].related 中的所有对照位置（与 source 结构一致）。"""
        return [self.locate_source(rel) for rel in related]

    def _locate_legacy(self, source: dict[str, Any]) -> LocatedRef:
        """兼容旧格式 source 的回查（无 locationId 时按摘录+页码匹配）。"""
        page = source.get("page", 0)
        line = source.get("line", 0)
        excerpt = source.get("excerpt", "")

        for unit in self.index.units:
            if unit.excerpt == excerpt:
                if page and unit.pageNo != page:
                    continue
                if line and unit.lineNo != line:
                    continue
                return LocatedRef(
                    locationId=unit.locationId,
                    kind=unit.kind,
                    excerpt=unit.excerpt,
                    documentVersion=unit.documentVersion,
                    detail=self._build_detail(unit) | self._extra_detail(unit) | self.cell_labels(unit),
                    displayText=self._display_position(unit),
                    isFallback=self._is_fallback(unit),
                    found=True,
                )

        return LocatedRef(
            locationId=source.get("locationId", ""),
            kind=source.get("kind", ""),
            excerpt=excerpt,
            documentVersion=self.index.documentVersion,
            found=False,
            notFoundReason="无法匹配到统一定位单元（旧格式且无 locationId）",
        )

    @staticmethod
    def _extra_detail(unit: LocateUnit) -> dict[str, Any]:
        extra = {k: getattr(unit, k) for k in ("preview", "source", "confidence", "axis",
                 "figureLabel", "figureNo", "figureBlock", "bbox", "tableLabel", "tablePath") if getattr(unit,k)}
        if unit.figureBlock:
            extra["lineNumberReliable"] = False
        if unit.kind == LOCATOR_PAGE_LINE:
            extra["lineNumberReliable"] = unit.lineNumberReliable
            if unit.bodyLineNo:
                extra["bodyLineNo"] = unit.bodyLineNo
            if not unit.lineNumberReliable:
                extra["lineNo"] = 0
        return extra

    def _build_detail(self, unit: LocateUnit) -> dict[str, Any]:
        """构建定位详情。"""
        if unit.kind == LOCATOR_MATERIAL:
            extra = {"materialPath":unit.materialPath, "materialPosition":unit.materialPosition}
            if unit.source == "ocr":
                extra.update(source="ocr", confidence=unit.confidence, pageNo=unit.pageNo, lineNumberReliable=False)
            return extra
        if unit.kind == LOCATOR_PAGE_LINE:
            return {
                "pageNo": unit.pageNo,
                "lineNo": unit.lineNo,
                "bbox": unit.bbox,
                "zone": unit.zone,
            }
        if unit.kind == LOCATOR_SECTION_PARA:
            return {
                "sectionNo": unit.sectionNo,
                "sectionHeading": unit.sectionHeading,
                "paragraphNo": unit.paragraphNo,
            }
        if unit.kind == LOCATOR_TABLE_CELL:
            return {
                "tableNo": unit.tableNo,
                "row": unit.row,
                "col": unit.col,
                "pageNo": unit.pageNo,
                "sectionNo": unit.sectionNo,
            }
        if unit.kind == LOCATOR_TABLE_REGION:
            return {
                "tableNo": unit.tableNo,
                "pageNo": unit.pageNo,
                "sectionNo": unit.sectionNo,
            }
        if unit.kind == LOCATOR_FIGURE:
            return {
                "figureNo": unit.figureNo,
                "figureLabel": unit.figureLabel,
                "pageNo": unit.pageNo,
                "sectionNo": unit.sectionNo,
                "paragraphNo": unit.paragraphNo,
            }
        if unit.kind == LOCATOR_FOOTNOTE:
            return {
                "footnoteNo": unit.footnoteNo,
                "pageNo": unit.pageNo,
                "sectionNo": unit.sectionNo,
                "paragraphNo": unit.paragraphNo,
            }
        if unit.kind == LOCATOR_APPENDIX:
            return {
                "appendixNo": unit.appendixNo,
                "appendixTitle": unit.appendixTitle,
                "pageNo": unit.pageNo,
                "sectionNo": unit.sectionNo,
                "paragraphNo": unit.paragraphNo,
            }
        if unit.kind == LOCATOR_RESTRICTED:
            return {
                "pageNo": unit.pageNo,
                "reason": unit.restrictedReason,
            }
        return {}

    def _build_display(self, unit: LocateUnit) -> str:
        """构建人类可读的定位描述（FE05 展示用）。"""
        if unit.source == "vision":
            return f"第 {unit.pageNo} 页 · AI 读图（请对照原页）"
        if unit.figureBlock:
            text = {"x": "横轴", "y": "纵轴"}.get(unit.axis, f"图内文字块 {unit.figureBlock}")
            if not unit.figureNo:
                return f"第 {unit.paragraphNo} 段 · {text}"
            return f"第 {unit.paragraphNo} 段 · 图 {unit.figureLabel or unit.figureNo} · {text}"
        if unit.axis:
            page = f"第 {unit.pageNo} 页 " if unit.pageNo else ""
            return page + f"图 {unit.figureLabel or unit.figureNo} " + ("横轴" if unit.axis=="x" else "纵轴")
        if unit.kind == LOCATOR_PAGE_LINE:
            if not unit.lineNumberReliable:
                tag = "题注" if LocatorBuilder._is_caption_line(unit.excerpt) else "按摘录定位"
                return f"第 {unit.pageNo} 页（{tag}）"
            if unit.bodyLineNo:
                return f"第 {unit.pageNo} 页正文第 {unit.bodyLineNo} 行"
            if _RE_CAPTION_START.match(unit.excerpt.strip()):
                return f"第 {unit.pageNo} 页第 {unit.lineNo} 行（题注）"
            if unit.lineNo > 0:
                return f"第 {unit.pageNo} 页第 {unit.lineNo} 行"
            return f"第 {unit.pageNo} 页"
        if unit.kind == LOCATOR_SECTION_PARA:
            if unit.sectionHeading:
                name = unit.sectionHeading
                prefix = "章节"
                if actual := re.match(r"^第\s*([一二三四五六七八九十]|\d+)\s*章",name):
                    no = int(actual[1]) if actual[1].isdigit() else "零一二三四五六七八九十".index(actual[1])
                    prefix = f"第 {no} 章"
                return prefix + f"「{name}」" + (f"第 {unit.paragraphNo} 段" if unit.paragraphNo else "")
            if unit.paragraphNo > 0:
                return f"第 {unit.sectionNo} 章第 {unit.paragraphNo} 段"
            return f"第 {unit.sectionNo} 章"
        if unit.kind == LOCATOR_TABLE_CELL:
            if unit.sectionNo > 0:
                title = self._section_titles.get(unit.sectionNo,"")
                table = unit.tablePath or f"表 {unit.tableLabel or unit.tableNo}"
                return f"{table} 第 {unit.row + 1} 行第 {unit.col + 1} 列" + (f"（{title}）" if title else "")
            return f"表 {unit.tableLabel or unit.tableNo} 第 {unit.row + 1} 行第 {unit.col + 1} 列（第 {unit.pageNo} 页）"
        if unit.kind == LOCATOR_TABLE_REGION:
            if unit.sectionNo > 0:
                title = self._section_titles.get(unit.sectionNo,"")
                return (unit.tablePath or f"表 {unit.tableLabel or unit.tableNo}") + (f"（{title}）" if title else "")
            return f"表 {unit.tableNo}（第 {unit.pageNo} 页）"
        if unit.kind == LOCATOR_FIGURE:
            if unit.figureLabel:
                return f"图 {unit.figureLabel}"
            return f"图 {unit.figureNo}"
        if unit.kind == LOCATOR_FOOTNOTE:
            return f"脚注 {unit.footnoteNo}"
        if unit.kind == LOCATOR_APPENDIX:
            if unit.appendixTitle:
                return unit.appendixTitle
            return f"附录 {unit.appendixNo}"
        if unit.kind == LOCATOR_RESTRICTED:
            return f"[受限] 第 {unit.pageNo} 页：{unit.restrictedReason}"
        return unit.excerpt[:50]

    def _is_fallback(self, unit: LocateUnit) -> bool:
        """判断是否为回退定位。

        DOCX 一律为回退定位（行号不可靠，TL02 §3.3）。
        PDF 中受限区域或无 bbox 的行也按回退处理。
        """
        if unit.kind == LOCATOR_MATERIAL:
            return False
        if self.index.format == "docx":
            return True
        if self.index.format == "pdf":
            if unit.kind == LOCATOR_RESTRICTED:
                return True
            if unit.kind == LOCATOR_PAGE_LINE and (unit.bbox is None or not unit.lineNumberReliable):
                return True
        return False

    # ---- 引用边查询（FE05 跳转、AI 漏引核对） --------------------------------

    def get_ref_edges(self, location_id: str) -> list[RefEdge]:
        """获取从某个位置发出的所有引用边。"""
        return [e for e in self.index.refEdges if e.sourceLocationId == location_id]

    def get_incoming_edges(self, location_id: str) -> list[RefEdge]:
        """获取指向某个位置的所有引用边（被引用）。"""
        return [e for e in self.index.refEdges if e.target.locationId == location_id]

    def get_unresolved_refs(self) -> list[RefEdge]:
        """获取所有未解析的引用边（疑似漏引）。

        AI03/AI07 可用此接口核对漏引。
        """
        return [e for e in self.index.refEdges if not e.resolved]

    # ---- coverage 归属 ------------------------------------------------------

    def get_coverage_for_unit(self, location_id: str) -> dict[str, Any]:
        """获取某个定位单元的 coverage 归属信息（BE05 完成标准）。"""
        unit = self.index.get_unit(location_id)
        if unit is None:
            return {"found": False}
        cov = self.index.coverage
        result: dict[str, Any] = {
            "found": True,
            "locationId": location_id,
            "kind": unit.kind,
            "zone": unit.zone,
            "locationMethod": self.index.locationMethod,
        }
        if self.index.format == "pdf":
            ok_pages = cov.get("okPages", [])
            result["pageStatus"] = "ok" if unit.pageNo in ok_pages else "restricted"
            result["totalPageCount"] = cov.get("totalPageCount", 0)
            if unit.zone == "restricted":
                result["restrictedReason"] = unit.restrictedReason
        elif self.index.format == "docx":
            # DOCX coverage 为章节级（totalPageCount 实际为章节总数）
            result["sectionNo"] = unit.sectionNo
            result["totalSections"] = cov.get("totalPageCount", 0)
            ok_sections = [
                p.get("pageNo") for p in cov.get("pages", [])
            ] or cov.get("okPages", [])
            result["sectionStatus"] = (
                "ok" if unit.sectionNo in ok_sections
                else ("unscoped" if unit.sectionNo == 0 else "restricted")
            )
        return result


# ---- BE07 锚点校验 ----------------------------------------------------------

def validate_anchors(
    findings: list[dict[str, Any]],
    query: LocatorQuery,
) -> list[dict[str, Any]]:
    """校验 findings 的 source/related 锚点有效性（BE07 固化时调用）。

    返回校验结果列表，每项对应一条 finding：
    {
        "index": 在 findings 中的序号,
        "sourceValid": bool,
        "sourceLocationId": str,
        "relatedValid": bool,
        "relatedLocationIds": list[str],
        "problems": list[str]
    }

    BE07 固化时，若锚点无效则向主审发起回查。
    """
    results = []
    for i, f in enumerate(findings):
        problems: list[str] = []
        source = f.get("source", {})
        source_loc_id = source.get("locationId", "")

        if source_loc_id:
            ref = query.locate(source_loc_id)
            source_valid = ref.found
            if not ref.found:
                problems.append(f"source.locationId 无效：{source_loc_id}")
        else:
            ref = query.locate_source(source)
            source_valid = ref.found
            if not ref.found:
                problems.append("source 无法匹配到统一定位单元")

        related = f.get("related", [])
        related_valid = True
        related_loc_ids: list[str] = []
        for j, rel in enumerate(related):
            rel_loc_id = rel.get("locationId", "")
            related_loc_ids.append(rel_loc_id)
            if rel_loc_id:
                ref = query.locate(rel_loc_id)
                if not ref.found:
                    related_valid = False
                    problems.append(f"related[{j}].locationId 无效：{rel_loc_id}")
            else:
                ref = query.locate_source(rel)
                if not ref.found:
                    related_valid = False
                    problems.append(f"related[{j}] 无法匹配到统一定位单元")

        results.append({
            "index": i,
            "sourceValid": source_valid,
            "sourceLocationId": source_loc_id,
            "relatedValid": related_valid,
            "relatedLocationIds": related_loc_ids,
            "problems": problems,
        })
    return results


# ---- 模块级便捷函数 --------------------------------------------------------

def build_locator_from_pdf(parse_index: Any) -> LocatorIndex:
    """便捷函数：从 BE03 ParseIndex 构建统一定位索引。"""
    return LocatorBuilder().from_pdf_index(parse_index)


def build_locator_from_docx(docx_index: Any) -> LocatorIndex:
    """便捷函数：从 BE04 DocxParseIndex 构建统一定位索引。"""
    return LocatorBuilder().from_docx_index(docx_index)


def build_locator_index(
    store: Any,
    project_id: str,
    task_id: str,
) -> LocatorIndex | None:
    """便捷函数：从 SnapshotService 的任务记录构建统一定位索引。

    自动按任务格式分派 PDF/DOCX 解析产物；无解析索引时返回 None。
    """
    from .snapshot import SnapshotService

    service = SnapshotService(store)
    tasks = service.load_tasks(project_id)
    task = next((t for t in tasks if t["taskId"] == task_id), None)
    if task is None:
        return None

    fmt = task.get("format", "")
    dv = task.get("documentVersion", "")

    if fmt == "pdf":
        from .pdfparse import PDFParseEngine
        engine = PDFParseEngine(store)
        parse_index = engine.load_index(project_id, dv)
        if parse_index is None:
            return None
        return build_locator_from_pdf(parse_index)
    elif fmt == "docx":
        from .docxparse import DocxParseEngine
        engine = DocxParseEngine(store)
        docx_index = engine.load_index(project_id, dv)
        if docx_index is None:
            return None
        return build_locator_from_docx(docx_index)
    return None
