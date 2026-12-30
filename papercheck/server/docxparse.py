"""BE04 DOCX 深度解析与固定预览（R04、R05、R18、R20、R21）。

消费 BE02 的只读 DOCX 快照，做结构化深度解析：
章节结构、段落（含段落号定位）、表格（含续表识别）、脚注（读底层 XML）、
内嵌附录、图题提取。

TL02 §3.3 裁决：不引入排版渲染引擎。DOCX 固定预览采用
「结构化预览 + 段落定位」回退方案：
- 定位策略：优先用段落序号 + 章节层级定位；表格追至行列，图题追至图号；
  脚注追至脚注编号。
- 行号不可靠时（无固定分页），按契约 §3 回退条款用「章节与段落、
  图表编号和区域定位」替代页行号。
- coverage 中注明「DOCX 采用结构化定位，非页面级固定预览」。

固定预览语义：同一任务复用同一版面，重开任务沿用同一版面。
解析产物结构化为与 PDF 索引同构的索引 JSON，供 BE05 统一定位消费。

原件保护：全程只读打开快照，不写原件路径；产物写入 store.cache_dir(project_id)。
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import docx
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml import etree as ET

from . import ocr
from .caption_role import DISPLAY_CODE, prose_reference, styled_caption
from .models import ApiError, ErrorCode
from .store import Store, atomic_write_json, read_json, utc_now_iso

logger = logging.getLogger(__name__)

# ---- 常量 ------------------------------------------------------------------

DOCX_MAGIC = b"PK\x03\x04"  # OOXML 为 ZIP 容器

# OOXML 命名空间
NS_WPML = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
NS_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
NS_CT = "http://schemas.openxmlformats.org/package/2006/content-types"

# 图题/表题/脚注/附录的段落样式名匹配模式
FIGURE_PATTERN = re.compile(
    r"^\s*(?:附录|附|续)?(?:图|Figure|Fig\.?)\s*("+DISPLAY_CODE+r")"
    r"(?!\d)(?!\s*(?:中(?!心|国|位|央|期|药|度|性|间|等|老年|剂量)|显示|所示|列出|给出|表明|可见|提示|共用|共享|"
    r"(?:和|与|及|、|以及|至)\s*(?:图|Figure|Fig\.?)?\s*\d+))", re.IGNORECASE
)
TABLE_PATTERN = re.compile(
    r"^(?:附录|附|续)?\s*(?:表|Table)\s*("+DISPLAY_CODE+r")"
    r"(?!\d)(?!\s*(?:中(?!心|国|位|央|期|药|度|性|间|等|老年|剂量)|显示|所示|列出|给出|与表|和表|可见|表明))", re.IGNORECASE
)
_APPENDIX_TABLE = re.compile(r"^\s*(?:附录|附)\s*表\s*([甲乙丙丁戊己庚辛壬癸])(?=\s|$|[:：、])")
APPENDIX_PATTERN = re.compile(
    r"^\s*(?:附录|Appendix|附件|Annex)(?:\s*[A-Z一二三四五六七八九十\d]+(?=\s|[：:、.．-]|$)|\s*$)", re.IGNORECASE
)
CONTINUED_TABLE_PATTERN = re.compile(
    r"(?:续表|Continued|continued|接上表|表\s*\S+\s*续)", re.IGNORECASE
)


# ---- 数据类：与 PDF 索引同构的索引结构 ------------------------------------

@dataclass
class DocxSection:
    """DOCX 章节。sectionNo 从 1 起算。"""
    sectionNo: int
    heading: str
    level: int  # Heading 1=1, Heading 2=2, ...
    paragraphRange: tuple[int, int]  # (start_paraNo, end_paraNo) 含端点

    def to_dict(self) -> dict[str, Any]:
        return {
            "sectionNo": self.sectionNo,
            "heading": self.heading,
            "level": self.level,
            "paragraphRange": list(self.paragraphRange),
        }


@dataclass
class DocxParagraph:
    """DOCX 段落。paragraphNo 从 1 起算（段落序号，非行号）。"""
    paragraphNo: int
    text: str
    style: str  # 段落样式名（Heading 1, Normal, ...）
    sectionNo: int  # 所属章节
    charCount: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "paragraphNo": self.paragraphNo,
            "text": self.text,
            "style": self.style,
            "sectionNo": self.sectionNo,
            "charCount": self.charCount,
        }


def _grid_with_spans(block: Table):
    """Word expands a shared physical cell into multiple row/column slots."""
    data=[]
    merged=set()
    first={}
    for r, row in enumerate(block.rows):
        values = [""] * row.grid_cols_before
        for c,cell in enumerate(row.cells, len(values)):
            original=first.setdefault(cell._tc, (r,c))
            if original!=(r,c):
                merged.update((original,(r,c)))
            values.append(cell.text.strip())
        data.append(values)
    return data, [list(point) for point in sorted(merged)]


@dataclass
class DocxTable:
    """DOCX 表格。tableNo 从 1 起算。"""
    tableNo: int
    rows: int
    cols: int
    data: list[list[str]] = field(default_factory=list)
    isContinuation: bool = False  # 是否为续表
    continuationOf: int = 0  # 续表指向的原表序号
    caption: str = ""
    sectionNo: int = 0
    afterParagraphNo: int = 0  # 表格在正文 XML 中排在哪段之后，0 表示文首
    captionParagraphNo: int = 0
    tableLabel: str = ""  # 印刷表号，如 A1。tableNo 始终是文内表格的物理序号。
    mergedCells: list[list[int]] = field(default_factory=list)
    tablePath: str = ""
    parentCell: dict[str,int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tableNo": self.tableNo,
            "rows": self.rows,
            "cols": self.cols,
            "data": self.data,
            "isContinuation": self.isContinuation,
            "continuationOf": self.continuationOf,
            "sectionNo": self.sectionNo,
            "afterParagraphNo": self.afterParagraphNo,
            "captionParagraphNo": self.captionParagraphNo,
            "tableLabel": self.tableLabel,
            "mergedCells": self.mergedCells,
            **({"tablePath": self.tablePath, "parentCell": self.parentCell} if self.tablePath else {}),
            "caption": self.caption,
        }


@dataclass
class DocxFootnote:
    """DOCX 脚注。footnoteNo 从 1 起算。"""
    footnoteNo: int
    text: str
    paragraphRef: int  # 引用该脚注的段落号
    footnoteType: str = "normal"  # normal | separator | continuationSeparator
    xmlId: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "footnoteNo": self.footnoteNo,
            "text": self.text,
            "paragraphRef": self.paragraphRef,
            "footnoteType": self.footnoteType,
            "xmlId": self.xmlId,
        }


@dataclass
class DocxFigure:
    """DOCX 图题。figureNo 从 1 起算。"""
    figureNo: int
    caption: str
    figureLabel: str  # 提取到的图号，如 "1-1"、"2"
    paragraphNo: int  # 图题所在段落号
    sectionNo: int  # 所属章节
    visual: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "figureNo": self.figureNo,
            "caption": self.caption,
            "figureLabel": self.figureLabel,
            "paragraphNo": self.paragraphNo,
            "sectionNo": self.sectionNo,
            "visual": self.visual,
        }


@dataclass
class DocxAppendix:
    """DOCX 内嵌附录。appendixNo 从 1 起算。"""
    appendixNo: int
    title: str
    paragraphRange: tuple[int, int]  # (start_paraNo, end_paraNo)
    sectionNo: int  # 所属章节

    def to_dict(self) -> dict[str, Any]:
        return {
            "appendixNo": self.appendixNo,
            "title": self.title,
            "paragraphRange": list(self.paragraphRange),
            "sectionNo": self.sectionNo,
        }


@dataclass
class DocxPageIndex:
    """与 PDF PageIndex 同构的章节级索引。

    DOCX 采用结构化定位（TL02 §3.3），pageNo 实际为章节序号。
    textLines 为章节内段落列表（paragraphNo 替代 lineNo）。
    """
    pageNo: int  # 章节序号（从 1 起算）
    sectionHeading: str
    textLines: list[DocxParagraph] = field(default_factory=list)
    tables: list[DocxTable] = field(default_factory=list)
    figures: list[DocxFigure] = field(default_factory=list)
    footnotes: list[DocxFootnote] = field(default_factory=list)
    status: str = "ok"
    restrictedAreas: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pageNo": self.pageNo,
            "sectionHeading": self.sectionHeading,
            "textLines": [tl.to_dict() for tl in self.textLines],
            "tables": [t.to_dict() for t in self.tables],
            "figures": [f.to_dict() for f in self.figures],
            "footnotes": [fn.to_dict() for fn in self.footnotes],
            "status": self.status,
            "restrictedAreas": self.restrictedAreas,
        }


@dataclass
class DocxParseIndex:
    """DOCX 完整解析索引，与 PDF ParseIndex 同构。

    顶层字段对齐 PDF ParseIndex（documentVersion, taskId, snapshotSha256,
    totalPageCount, pages, coverage），另增 DOCX 特有的结构索引：
    sections、footnotes（全局）、appendices。
    """
    documentVersion: str
    taskId: str
    snapshotSha256: str
    pythonDocxVersion: str
    totalPageCount: int = 0  # 实际为章节总数
    pages: list[DocxPageIndex] = field(default_factory=list)
    indexedAt: str = ""
    coverage: dict[str, Any] = field(default_factory=dict)

    # DOCX 特有的全局结构索引
    sections: list[DocxSection] = field(default_factory=list)
    paragraphs: list[DocxParagraph] = field(default_factory=list)
    tables: list[DocxTable] = field(default_factory=list)
    footnotes: list[DocxFootnote] = field(default_factory=list)
    figures: list[DocxFigure] = field(default_factory=list)
    appendices: list[DocxAppendix] = field(default_factory=list)
    ocrFingerprint: str = field(default_factory=ocr.cache_fingerprint)
    inlineImages: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "documentVersion": self.documentVersion,
            "taskId": self.taskId,
            "snapshotSha256": self.snapshotSha256,
            "pythonDocxVersion": self.pythonDocxVersion,
            "ocrFingerprint": self.ocrFingerprint,
            "totalPageCount": self.totalPageCount,
            "pages": [p.to_dict() for p in self.pages],
            "indexedAt": self.indexedAt,
            "coverage": self.coverage,
            "sections": [s.to_dict() for s in self.sections],
            "paragraphs": [p.to_dict() for p in self.paragraphs],
            "tables": [t.to_dict() for t in self.tables],
            "footnotes": [fn.to_dict() for fn in self.footnotes],
            "figures": [f.to_dict() for f in self.figures],
            "appendices": [a.to_dict() for a in self.appendices],
            **({"inlineImages": self.inlineImages} if self.inlineImages else {}),
        }


# ---- 解析引擎 --------------------------------------------------------------

class DocxParseEngine:
    """BE04 核心：DOCX 结构化深度解析与固定预览。

    消费 BE02 的只读 DOCX 快照，产物写入 store.cache_dir(project_id)。
    """

    def __init__(self, store: Store):
        self.store = store

    # ---- 快照魔数校验 + 深度结构校验 ----------------------------------------

    def validate_snapshot(self, snapshot_path: str | Path) -> None:
        """校验快照 DOCX：魔数 + python-docx 可打开。"""
        path = Path(snapshot_path)
        if not path.exists():
            raise ApiError(ErrorCode.NOT_FOUND, f"快照文件不存在：{snapshot_path}", 404)
        with open(path, "rb") as fh:
            head = fh.read(8)
        if not head.startswith(DOCX_MAGIC):
            raise ApiError(ErrorCode.CORRUPT_FILE, "快照文件头不是 DOCX/OOXML（PK 容器）")
        try:
            # Inspect the directory before decompressing Office package parts.
            with ZipFile(path) as package:
                parts = package.infolist()
                if len(parts) > 20000 or sum(p.file_size for p in parts) > 1024**3:
                    raise ApiError(ErrorCode.TOO_LARGE, "Word 文档解压后的资源过多，请拆分后再试。")
                if any(p.flag_bits & 1 for p in parts):
                    raise ApiError(ErrorCode.CORRUPT_FILE, "Word 文档已加密，请先提供可直接读取的副本。")
                document = package.getinfo("word/document.xml")
                if document.file_size > 128 * 1024**2:
                    raise ApiError(ErrorCode.TOO_LARGE, "Word 正文超出本机解析上限，请拆分后重试。")
            doc = docx.Document(str(path))
            _ = doc.paragraphs
        except ApiError:
            raise
        except Exception as exc:
            raise ApiError(
                ErrorCode.CORRUPT_FILE,
                "Word 文件损坏、加密或缺少正文，无法解析。请提供可直接打开的 DOCX 文件。",
            ) from exc

    # ---- 快照 SHA-256 ------------------------------------------------------

    def _snapshot_sha256(self, snapshot_path: Path) -> str:
        digest = hashlib.sha256()
        with open(snapshot_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    # ---- 章节结构提取 ------------------------------------------------------

    def _extract_sections(self, doc: docx.Document) -> list[DocxSection]:
        """按 Heading 样式提取章节结构。"""
        sections: list[DocxSection] = []
        current_heading = ""
        current_level = 0
        current_start = 0
        para_no = 0

        for i, para in enumerate(doc.paragraphs):
            para_no += 1
            style_name = para.style.name if para.style else ""
            if style_name and style_name.startswith("Heading"):
                # 尝试提取级别
                level = 1
                digits = re.search(r"(\d+)", style_name)
                if digits:
                    level = int(digits.group(1))
                else:
                    level = 1

                # 保存上一个章节
                if current_heading or current_start > 0:
                    sections.append(DocxSection(
                        sectionNo=len(sections) + 1,
                        heading=current_heading or "(未命名)",
                        level=current_level,
                        paragraphRange=(current_start, para_no - 1),
                    ))

                # 开始新章节
                current_heading = para.text.strip()
                current_level = level
                current_start = para_no

        # 保存最后一个章节
        if current_heading or current_start > 0:
            sections.append(DocxSection(
                sectionNo=len(sections) + 1,
                heading=current_heading or "(未命名)",
                level=current_level,
                paragraphRange=(current_start, para_no),
            ))

        # 如果没有任何标题，创建一个默认章节
        if not sections:
            sections.append(DocxSection(
                sectionNo=1,
                heading="(正文)",
                level=0,
                paragraphRange=(1, max(para_no, 1)),
            ))

        return sections

    # ---- 段落提取 ----------------------------------------------------------

    def _extract_paragraphs(
        self, doc: docx.Document, sections: list[DocxSection]
    ) -> list[DocxParagraph]:
        """提取全部段落，含段落号和章节归属。"""
        paragraphs: list[DocxParagraph] = []
        para_no = 0

        # 构建段落号到章节的映射
        section_map: dict[int, int] = {}
        for sec in sections:
            start, end = sec.paragraphRange
            for p in range(start, end + 1):
                section_map[p] = sec.sectionNo

        for para in doc.paragraphs:
            para_no += 1
            style_name = para.style.name if para.style else "Normal"
            text = para.text.strip()
            paragraphs.append(DocxParagraph(
                paragraphNo=para_no,
                text=text,
                style=style_name,
                sectionNo=section_map.get(para_no, 1),
                charCount=len(text),
            ))

        return paragraphs

    # ---- 表格提取（含续表识别） --------------------------------------------

    def _extract_tables(
        self, doc: docx.Document, paragraphs: list[DocxParagraph],
        physical: dict[int, DocxTable] | None = None,
    ) -> list[DocxTable]:
        """按正文 XML 顺序归属章节。仅相邻的题注段落可作为表题，避免跨表、跨章借题。"""
        ordered: list[DocxParagraph | Table] = []
        para_iter = iter(paragraphs)
        for block in doc.iter_inner_content():
            if isinstance(block, Table):
                ordered.append(block)
            else:
                para = next(para_iter)
                if para.text:
                    ordered.append(para)

        tables = []
        previous = None
        last_table_number = 0
        for pos, block in enumerate(ordered):
            if isinstance(block, DocxParagraph):
                previous = block
                continue
            section_no = previous.sectionNo if previous else 1
            before = ordered[pos - 1] if pos else None
            after = ordered[pos + 1] if pos + 1 < len(ordered) else None
            # 两张表之间只有一个题注时，优先归给后面的表。
            if pos + 2 < len(ordered) and isinstance(ordered[pos + 2], Table):
                after = None
            caption = None
            label = ""
            neighbors = [p for p in (before,after) if isinstance(p,DocxParagraph)
                         and p.sectionNo==section_no and not (p is after and p.style.startswith("Heading"))]
            for candidate in neighbors:
                role = styled_caption(candidate.text,candidate.style)
                if role and role[0]=="table":
                    caption,label = candidate,role[1]
                    break
            for candidate in neighbors:
                if caption is not None:
                    break
                if styled_caption(candidate.text,candidate.style):
                    continue
                match = TABLE_PATTERN.match(candidate.text) or _APPENDIX_TABLE.match(candidate.text)
                if (match or candidate.style == "Caption" and not FIGURE_PATTERN.search(candidate.text)) and not prose_reference(candidate.text):
                    caption = candidate
                    label = re.sub(r"\s+", "", match[1]) if match else ""
                    break
            title = caption.text if caption else ""
            is_continuation = bool(CONTINUED_TABLE_PATTERN.search(title))
            table_no = len(tables) + 1
            if physical is None:
                data, merged = _grid_with_spans(block)
                grid = DocxTable(table_no,len(data),len(block.columns) if data else 0,
                                 data=data,mergedCells=merged)
            else:
                grid = physical[table_no]
            grid.caption, grid.tableLabel, grid.sectionNo = title, label, section_no
            grid.afterParagraphNo = previous.paragraphNo if previous else 0
            grid.captionParagraphNo = caption.paragraphNo if caption else 0
            grid.isContinuation = is_continuation
            grid.continuationOf = last_table_number if is_continuation else 0
            tables.append(grid)
            if not is_continuation:
                last_table_number = table_no
        if physical is not None:
            # Body table numbers are never shifted by an added or removed
            # inner table. Ancestors precede descendants in this second range.
            for number in range(len(tables)+1,len(physical)+1):
                grid = physical[number]
                parent = tables[grid.parentCell["tableNo"]-1]
                grid.sectionNo, grid.afterParagraphNo = parent.sectionNo,parent.afterParagraphNo
                tables.append(grid)
        return tables

    # ---- 脚注提取（读底层 XML） --------------------------------------------

    def _extract_footnotes(self, doc: docx.Document, visibility=None) -> list[DocxFootnote]:
        """从底层 XML 提取脚注。

        python-docx 不直接支持脚注语义（TL02 RK5），需读底层 XML。
        脚注存储在 word/footnotes.xml 中。
        """
        footnotes: list[DocxFootnote] = []

        # 通过 python-docx 的内部 API 访问 footnotes part
        try:
            doc_part = doc.part
            footnotes_part = doc_part.part_related_by(RT.FOOTNOTES)
        except KeyError:
            # 无脚注 part，正常情况（不是所有 DOCX 都有脚注）
            return footnotes

        if footnotes_part is None:
            return footnotes

        try:
            # 解析 footnotes XML
            xml_bytes = footnotes_part.blob
            root = ET.fromstring(xml_bytes, ET.XMLParser(resolve_entities=False, no_network=True, load_dtd=False))

            # 遍历 footnotes
            footnote_no = 0
            for fn_elem in root.findall(f".//{{{NS_WPML}}}footnote"):
                fn_id = fn_elem.get(f"{{{NS_WPML}}}id", "")
                fn_type = fn_elem.get(f"{{{NS_WPML}}}type", "normal")

                # 跳过分隔符和续行分隔符
                if fn_type in ("separator", "continuationSeparator"):
                    continue

                if visibility is not None:
                    visibility.filter(fn_elem)
                # 提取脚注文本
                text_parts = []
                for t_elem in fn_elem.iter(f"{{{NS_WPML}}}t"):
                    if t_elem.text:
                        text_parts.append(t_elem.text)
                fn_text = "".join(text_parts).strip()

                if not fn_text:
                    continue

                footnote_no += 1
                footnotes.append(DocxFootnote(
                    footnoteNo=footnote_no,
                    text=fn_text,
                    paragraphRef=0,  # 后面关联
                    footnoteType=fn_type,
                    xmlId=fn_id,
                ))

        except Exception:
            logger.debug("脚注部件解析失败")

        return footnotes

    def _link_footnotes_to_paragraphs(
        self,
        doc: docx.Document,
        paragraphs: list[DocxParagraph],
        footnotes: list[DocxFootnote],
    ) -> None:
        """将脚注关联到引用段落。"""
        if not footnotes:
            return

        # The footnote XML order may differ from occurrence in the manuscript.
        by_id = {fn.xmlId: fn for fn in footnotes if fn.xmlId}
        for para_no, para in enumerate(doc.paragraphs, 1):
            for fn_ref in para._element.iter(f"{{{NS_WPML}}}footnoteReference"):
                fn_id = fn_ref.get(f"{{{NS_WPML}}}id", "")
                target = by_id.get(fn_id)
                if target and not target.paragraphRef:
                    target.paragraphRef = para_no

    # ---- 图题提取 ----------------------------------------------------------

    def _extract_figures(
        self, paragraphs: list[DocxParagraph], sections: list[DocxSection]
    ) -> list[DocxFigure]:
        """从段落中提取图题。"""
        figures: list[DocxFigure] = []
        fig_no = 0

        # 构建段落号到章节的映射
        section_map: dict[int, int] = {}
        for sec in sections:
            start, end = sec.paragraphRange
            for p in range(start, end + 1):
                section_map[p] = sec.sectionNo

        for para in paragraphs:
            match = FIGURE_PATTERN.search(para.text)
            role = styled_caption(para.text,para.style)
            explicit = role and role[0]=="figure"
            if explicit or (match and not prose_reference(para.text)):
                fig_no += 1
                figures.append(DocxFigure(
                    figureNo=fig_no,
                    caption=para.text,
                    figureLabel=role[1] if explicit else match.group(1),
                    paragraphNo=para.paragraphNo,
                    sectionNo=section_map.get(para.paragraphNo, 1),
                ))

        return figures

    # ---- 附录提取 ----------------------------------------------------------

    def _extract_appendices(
        self,
        paragraphs: list[DocxParagraph],
        sections: list[DocxSection],
    ) -> list[DocxAppendix]:
        """提取内嵌附录。

        附录识别策略：
        1. 段落文本以"附录"/"Appendix"/"附件"开头
        2. 或段落样式包含 "Appendix"
        """
        appendices: list[DocxAppendix] = []
        app_no = 0
        current_app: DocxAppendix | None = None

        # 构建段落号到章节的映射
        section_map: dict[int, int] = {}
        for sec in sections:
            start, end = sec.paragraphRange
            for p in range(start, end + 1):
                section_map[p] = sec.sectionNo

        for para in paragraphs:
            is_appendix_start = bool(APPENDIX_PATTERN.match(para.text)) or \
                               (para.style and "Appendix" in para.style)

            if is_appendix_start:
                # 保存上一个附录
                if current_app:
                    appendices.append(current_app)

                # 开始新附录
                app_no += 1
                current_app = DocxAppendix(
                    appendixNo=app_no,
                    title=para.text,
                    paragraphRange=(para.paragraphNo, para.paragraphNo),
                    sectionNo=section_map.get(para.paragraphNo, 1),
                )
            elif current_app:
                # 扩展当前附录范围
                start, end = current_app.paragraphRange
                current_app.paragraphRange = (start, para.paragraphNo)

        # 保存最后一个附录
        if current_app:
            appendices.append(current_app)

        return appendices

    # ---- 整文档解析（主入口） ----------------------------------------------

    def parse_document(
        self,
        snapshot_path: str | Path,
        project_id: str,
        document_version: str,
        task_id: str,
        *, full_review: bool = False, word_tables_version: int = 2, word_image_text: bool = False,
    ) -> DocxParseIndex:
        """对快照 DOCX 做完整结构化解析。

        1. 校验快照（魔数 + 深度结构）
        2. 提取章节、段落、表格、脚注、图题、附录
        3. 构建与 PDF 同构的索引结构
        4. 结构化索引 JSON 落盘到 cache
        5. 返回索引对象

        固定预览语义：同一任务复用同一版面，重开任务沿用同一版面。
        原件保护：只读打开快照，产物写入 store.cache_dir(project_id)。
        """
        snap = Path(snapshot_path)
        self.validate_snapshot(snap)
        if not full_review:
            word_tables_version = 1
        word_image_text = bool(word_image_text is True and word_tables_version == 2 and sys.platform == "darwin")
        snap_sha = self._snapshot_sha256(snap)

        cache_dir = self.store.cache_dir(project_id)
        index_path = cache_dir / document_version / "parse-index.json"

        # 若索引已存在且快照 SHA-256 一致，复用（固定预览语义）
        if index_path.exists():
            existing = read_json(index_path)
            if (isinstance(existing, dict) and existing.get("snapshotSha256") == snap_sha
                    and ocr.cache_matches(existing)
                    and bool(existing.get("coverage", {}).get("visibleTextOnly")) == full_review
                    and existing.get("coverage", {}).get("wordTablesVersion",1) == word_tables_version
                    and bool(existing.get("coverage", {}).get("wordImageText")) == word_image_text
                    and all("visual" in fig for fig in existing.get("figures", []))
                    and all("afterParagraphNo" in table and "mergedCells" in table for table in existing.get("tables", []))):
                logger.info("复用已有 DOCX 解析索引 %s", index_path)
                return self._index_from_dict(existing)

        doc = docx.Document(str(snap))
        visibility = None
        physical = None
        pictures = None
        image_records = []
        inline_images = []
        if full_review:
            from .word_scope import WordScope
            from .word_tables import WordTables
            with ZipFile(snap) as package:
                visibility = WordScope(package,word_tables_version=word_tables_version)
            if word_tables_version == 2:
                walker = WordTables(visibility)
                body_count = len(doc.tables)
                outer = 0
                physical = {}
            if word_image_text:
                from .word_images import ImagePairs
                pictures = ImagePairs()
                paragraph_no = 0
            # Paragraph.text and Cell.text include hidden runs. Filter before deriving
            # captions, headings, locator excerpts and any model-visible content.
            for block in doc.element.body:
                if pictures and block.tag != f"{{{NS_WPML}}}p":
                    pictures.barrier()
                if block.tag == f"{{{NS_WPML}}}p":
                    visibility.filter(block)
                    if pictures:
                        paragraph_no += 1
                        pictures.paragraph(block, paragraph_no)
                elif block.tag == f"{{{NS_WPML}}}tbl":
                    if physical is None:
                        for row in block.iterchildren(f"{{{NS_WPML}}}tr"):
                            visibility.filter(row)
                        continue
                    outer += 1
                    physical[outer] = DocxTable(outer,0,0)
                    for r,row in enumerate(block.iterchildren(f"{{{NS_WPML}}}tr"),1):
                        for entry in walker.rows(row, outer, r):
                            number = entry.address.number(body_count)
                            if number not in physical:
                                physical[number] = DocxTable(number,0,0,
                                    **entry.address.provenance(body_count))
                            grid = physical[number]
                            values = [""] * entry.width
                            for col,tc in entry.cells:
                                # Only direct paragraphs belong to this cell. Keep
                                # paragraph boundaries for exact in-cell quotations.
                                values[col-1] = "\n".join(
                                    Paragraph(p,None).text for p in tc.iterchildren(f"{{{NS_WPML}}}p")
                                ).strip()
                            grid.rows += 1
                            grid.cols = max(grid.cols,entry.width)
                            grid.data.append(values)

        # 提取各结构
        sections = self._extract_sections(doc)
        paragraphs = self._extract_paragraphs(doc, sections)
        tables = self._extract_tables(doc, paragraphs, physical)
        footnotes = self._extract_footnotes(doc, visibility)
        self._link_footnotes_to_paragraphs(doc, paragraphs, footnotes)
        figures = self._extract_figures(paragraphs, sections)
        if figures or pictures and pictures.pictures:
            from .ocr_figures import index_docx_figures
            with ocr.document_session():
                if pictures:
                    from .word_images import index as index_word_images
                    try:
                        with ZipFile(snap) as package:
                            targets = pictures.targets(package)
                    except Exception:
                        targets = {}
                    image_records, inline_images = index_word_images(doc, figures, paragraphs, targets, cache_dir / document_version,
                        {"taskId": task_id, "documentVersion": document_version, "snapshotSha256": snap_sha})
                else:
                    index_docx_figures(doc, figures, cache_dir / document_version)
        appendices = self._extract_appendices(paragraphs, sections)

        # 构建章节级索引（与 PDF PageIndex 同构）
        page_indices = self._build_page_indices(sections, paragraphs, tables, footnotes, figures)

        index = DocxParseIndex(
            documentVersion=document_version,
            taskId=task_id,
            snapshotSha256=snap_sha,
            pythonDocxVersion=docx.__version__,
            totalPageCount=len(sections),
            pages=page_indices,
            indexedAt=utc_now_iso(),
            sections=sections,
            paragraphs=paragraphs,
            tables=tables,
            footnotes=footnotes,
            figures=figures,
            inlineImages=inline_images,
            appendices=appendices,
        )

        # 构建 coverage
        index.coverage = self._build_coverage(index)
        if full_review:
            index.coverage["visibleTextOnly"] = True
            if word_tables_version == 2:
                index.coverage["wordTablesVersion"] = 2
            if word_image_text:
                index.coverage.update(wordImageText=True, wordImageRecords=image_records)

        # 原子落盘
        atomic_write_json(index_path, index.to_dict())
        logger.info(
            "DOCX 解析完成：sections=%d tables=%d footnotes=%d figures=%d appendices=%d → %s",
            len(sections), len(tables), len(footnotes), len(figures), len(appendices),
            index_path,
        )
        return index

    # ---- 构建章节级索引 -----------------------------------------------------

    def _build_page_indices(
        self,
        sections: list[DocxSection],
        paragraphs: list[DocxParagraph],
        tables: list[DocxTable],
        footnotes: list[DocxFootnote],
        figures: list[DocxFigure],
    ) -> list[DocxPageIndex]:
        """构建与 PDF PageIndex 同构的章节级索引。"""
        page_indices: list[DocxPageIndex] = []

        # 构建段落号到章节的映射
        section_map: dict[int, int] = {}
        for sec in sections:
            start, end = sec.paragraphRange
            for p in range(start, end + 1):
                section_map[p] = sec.sectionNo

        # 构建章节号到表格/图题/脚注的映射
        section_tables: dict[int, list[DocxTable]] = {s.sectionNo: [] for s in sections}
        section_figures: dict[int, list[DocxFigure]] = {s.sectionNo: [] for s in sections}
        section_footnotes: dict[int, list[DocxFootnote]] = {s.sectionNo: [] for s in sections}

        for tbl in tables:
            section_tables.setdefault(tbl.sectionNo or 1, []).append(tbl)

        for fig in figures:
            section_figures.setdefault(fig.sectionNo, []).append(fig)

        for fn in footnotes:
            # 脚注归属到引用段落所在章节
            if fn.paragraphRef > 0:
                sec_no = section_map.get(fn.paragraphRef, 1)
                section_footnotes.setdefault(sec_no, []).append(fn)

        for sec in sections:
            start, end = sec.paragraphRange
            sec_paragraphs = [p for p in paragraphs if start <= p.paragraphNo <= end]

            page_idx = DocxPageIndex(
                pageNo=sec.sectionNo,
                sectionHeading=sec.heading,
                textLines=sec_paragraphs,
                tables=section_tables.get(sec.sectionNo, []),
                figures=section_figures.get(sec.sectionNo, []),
                footnotes=section_footnotes.get(sec.sectionNo, []),
            )
            page_indices.append(page_idx)

        return page_indices

    # ---- coverage 构建 -----------------------------------------------------

    def _build_coverage(self, index: DocxParseIndex) -> dict[str, Any]:
        """构建 coverage：注明 DOCX 采用结构化定位（TL02 §3.3）。"""
        return {
            "totalPageCount": index.totalPageCount,
            "okPages": [p.pageNo for p in index.pages if p.status == "ok"],
            "okPageCount": sum(1 for p in index.pages if p.status == "ok"),
            "restrictedPages": [],
            "restrictedPageCount": 0,
            "pageRange": [1, index.totalPageCount] if index.totalPageCount > 0 else [],
            "parseNote": (
                "DOCX 结构化深度解析（BE04）；TL02 §3.3 裁决：不引入排版渲染引擎，"
                "采用「结构化预览 + 段落定位」回退方案。"
                "行号不可靠时用章节与段落、图表编号和区域定位。"
                "段落序号与实际页行分开记录。"
            ),
            "locationMethod": "structural",  # structural | page-line
            "structuralIndex": {
                "sectionCount": len(index.sections),
                "paragraphCount": len(index.paragraphs),
                "tableCount": len(index.tables),
                "footnoteCount": len(index.footnotes),
                "figureCount": len(index.figures),
                "appendixCount": len(index.appendices),
            },
        }

    # ---- 索引查询接口（供 BE05 消费） --------------------------------------

    def load_index(
        self, project_id: str, document_version: str
    ) -> DocxParseIndex | None:
        """加载已落盘的解析索引。不存在则返回 None。"""
        cache_dir = self.store.cache_dir(project_id)
        index_path = cache_dir / document_version / "parse-index.json"
        if not index_path.exists():
            return None
        data = read_json(index_path)
        if not isinstance(data, dict):
            return None
        return self._index_from_dict(data)

    def get_section_index(
        self, project_id: str, document_version: str, section_no: int
    ) -> DocxPageIndex | None:
        """获取单章索引。section_no 从 1 起算。"""
        index = self.load_index(project_id, document_version)
        if index is None:
            return None
        for page in index.pages:
            if page.pageNo == section_no:
                return page
        return None

    def get_paragraph(
        self, project_id: str, document_version: str, paragraph_no: int
    ) -> DocxParagraph | None:
        """获取段落索引。paragraph_no 从 1 起算。"""
        index = self.load_index(project_id, document_version)
        if index is None:
            return None
        for para in index.paragraphs:
            if para.paragraphNo == paragraph_no:
                return para
        return None

    def get_table(
        self, project_id: str, document_version: str, table_no: int
    ) -> DocxTable | None:
        """获取表格索引。table_no 从 1 起算。"""
        index = self.load_index(project_id, document_version)
        if index is None:
            return None
        for tbl in index.tables:
            if tbl.tableNo == table_no:
                return tbl
        return None

    def get_footnote(
        self, project_id: str, document_version: str, footnote_no: int
    ) -> DocxFootnote | None:
        """获取脚注索引。footnote_no 从 1 起算。"""
        index = self.load_index(project_id, document_version)
        if index is None:
            return None
        for fn in index.footnotes:
            if fn.footnoteNo == footnote_no:
                return fn
        return None

    def get_figure(
        self, project_id: str, document_version: str, figure_no: int
    ) -> DocxFigure | None:
        """获取图题索引。figure_no 从 1 起算。"""
        index = self.load_index(project_id, document_version)
        if index is None:
            return None
        for fig in index.figures:
            if fig.figureNo == figure_no:
                return fig
        return None

    # ---- 内部：从 dict 反序列化索引 ----------------------------------------

    def _index_from_dict(self, data: dict[str, Any]) -> DocxParseIndex:
        """从 JSON dict 反序列化为 DocxParseIndex 对象。"""
        # 反序列化章节
        sections = []
        for sd in data.get("sections", []):
            pr = sd.get("paragraphRange", [1, 1])
            sections.append(DocxSection(
                sectionNo=sd.get("sectionNo", 0),
                heading=sd.get("heading", ""),
                level=sd.get("level", 0),
                paragraphRange=(pr[0], pr[1]),
            ))

        # 反序列化段落
        paragraphs = []
        for pd in data.get("paragraphs", []):
            paragraphs.append(DocxParagraph(
                paragraphNo=pd.get("paragraphNo", 0),
                text=pd.get("text", ""),
                style=pd.get("style", ""),
                sectionNo=pd.get("sectionNo", 0),
                charCount=pd.get("charCount", 0),
            ))

        # 反序列化表格
        tables = []
        for td in data.get("tables", []):
            tables.append(DocxTable(
                tableNo=td.get("tableNo", 0),
                rows=td.get("rows", 0),
                cols=td.get("cols", 0),
                data=td.get("data", []),
                isContinuation=td.get("isContinuation", False),
                continuationOf=td.get("continuationOf", 0),
                sectionNo=td.get("sectionNo", 0),
                afterParagraphNo=td.get("afterParagraphNo", 0),
                captionParagraphNo=td.get("captionParagraphNo", 0),
                tableLabel=td.get("tableLabel", ""),
                tablePath=td.get("tablePath",""),
                parentCell=td.get("parentCell",{}),
                mergedCells=td.get("mergedCells", []),
                caption=td.get("caption", ""),
            ))

        # 反序列化脚注
        footnotes = []
        for fd in data.get("footnotes", []):
            footnotes.append(DocxFootnote(
                footnoteNo=fd.get("footnoteNo", 0),
                text=fd.get("text", ""),
                paragraphRef=fd.get("paragraphRef", 0),
                footnoteType=fd.get("footnoteType", "normal"),
            ))

        # 反序列化图题
        figures = []
        for fgd in data.get("figures", []):
            figures.append(DocxFigure(
                figureNo=fgd.get("figureNo", 0),
                caption=fgd.get("caption", ""),
                figureLabel=fgd.get("figureLabel", ""),
                paragraphNo=fgd.get("paragraphNo", 0),
                sectionNo=fgd.get("sectionNo", 0),
                visual=fgd.get("visual", {}),
            ))

        # 反序列化附录
        appendices = []
        for ad in data.get("appendices", []):
            pr = ad.get("paragraphRange", [1, 1])
            appendices.append(DocxAppendix(
                appendixNo=ad.get("appendixNo", 0),
                title=ad.get("title", ""),
                paragraphRange=(pr[0], pr[1]),
                sectionNo=ad.get("sectionNo", 0),
            ))

        # 反序列化章节级索引
        pages = []
        for pd in data.get("pages", []):
            # 段落
            sec_paras = []
            for tld in pd.get("textLines", []):
                sec_paras.append(DocxParagraph(
                    paragraphNo=tld.get("paragraphNo", 0),
                    text=tld.get("text", ""),
                    style=tld.get("style", ""),
                    sectionNo=tld.get("sectionNo", 0),
                    charCount=tld.get("charCount", 0),
                ))

            # 表格（从全局表格中筛选）
            sec_tables = []
            for tld in pd.get("tables", []):
                sec_tables.append(DocxTable(
                    tableNo=tld.get("tableNo", 0),
                    rows=tld.get("rows", 0),
                    cols=tld.get("cols", 0),
                    data=tld.get("data", []),
                    isContinuation=tld.get("isContinuation", False),
                    continuationOf=tld.get("continuationOf", 0),
                    sectionNo=tld.get("sectionNo", 0),
                    afterParagraphNo=tld.get("afterParagraphNo", 0),
                    captionParagraphNo=tld.get("captionParagraphNo", 0),
                    tableLabel=tld.get("tableLabel", ""),
                    tablePath=tld.get("tablePath",""),
                    parentCell=tld.get("parentCell",{}),
                    mergedCells=tld.get("mergedCells", []),
                    caption=tld.get("caption", ""),
                ))

            # 图题
            sec_figs = []
            for fgd in pd.get("figures", []):
                sec_figs.append(DocxFigure(
                    figureNo=fgd.get("figureNo", 0),
                    caption=fgd.get("caption", ""),
                    figureLabel=fgd.get("figureLabel", ""),
                    paragraphNo=fgd.get("paragraphNo", 0),
                    sectionNo=fgd.get("sectionNo", 0),
                    visual=fgd.get("visual", {}),
                ))

            # 脚注
            sec_fns = []
            for fnd in pd.get("footnotes", []):
                sec_fns.append(DocxFootnote(
                    footnoteNo=fnd.get("footnoteNo", 0),
                    text=fnd.get("text", ""),
                    paragraphRef=fnd.get("paragraphRef", 0),
                    footnoteType=fnd.get("footnoteType", "normal"),
                ))

            pages.append(DocxPageIndex(
                pageNo=pd.get("pageNo", 0),
                sectionHeading=pd.get("sectionHeading", ""),
                textLines=sec_paras,
                tables=sec_tables,
                figures=sec_figs,
                footnotes=sec_fns,
                status=pd.get("status", "ok"),
                restrictedAreas=pd.get("restrictedAreas", []),
            ))

        return DocxParseIndex(
            documentVersion=data.get("documentVersion", ""),
            taskId=data.get("taskId", ""),
            snapshotSha256=data.get("snapshotSha256", ""),
            pythonDocxVersion=data.get("pythonDocxVersion", ""),
            totalPageCount=data.get("totalPageCount", 0),
            pages=pages,
            indexedAt=data.get("indexedAt", ""),
            coverage=data.get("coverage", {}),
            ocrFingerprint=data.get("ocrFingerprint", ocr.LEGACY_FINGERPRINT),
            sections=sections,
            paragraphs=paragraphs,
            tables=tables,
            footnotes=footnotes,
            figures=figures,
            inlineImages=data.get("inlineImages", []),
            appendices=appendices,
        )


# ---- 模块级便捷函数 --------------------------------------------------------

def index_docx(
    store: Store,
    snapshot_path: str | Path,
    project_id: str,
    document_version: str,
    task_id: str,
) -> DocxParseIndex:
    """模块级入口：解析 DOCX 并返回索引。

    等价于 DocxParseEngine(store).parse_document()。
    """
    engine = DocxParseEngine(store)
    return engine.parse_document(snapshot_path, project_id, document_version, task_id)
