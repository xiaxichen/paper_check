"""BE03 PDF 解析与局部重读（R03、R05、R13、R18、R20）。

消费 BE02 的只读快照（snapshotPath），对快照 PDF 做深度解析：
物理页序、每页可见文字（含行坐标）、页图渲染（PNG，写入项目 cache）、
表格区域提取、脚注/页眉页脚分离、不可读区域记录。

解析产物结构化为索引 JSON（页、行、区域、锚点），供 BE05 统一定位消费。

原件保护：全程只读打开快照，不写原件路径；产物写入 store.cache_dir(project_id)。

许可：PyMuPDF 2.3（AGPL/商业双许可），TL02 §3.2 裁决内部自用。
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import pymupdf

from . import ocr
from .models import ApiError, ErrorCode
from .ocr_figures import bind_pdf_anchors, distance, index_pdf_figures
from .ocr_layout import (
    TABLE_CAPTION, caption_label, clean_ocr_text, column_order, in_box, merge_overlays,
    page_furniture, parallel_columns, recheck_separators, ruled_areas, ruled_grids, table_grids,
)
from .store import Store, atomic_write_json, read_json, utc_now_iso

logger = logging.getLogger(__name__)

# ---- 常量与默认值 ----------------------------------------------------------

RENDER_DPI = 150                          # 页图渲染分辨率
HEADER_FOOTER_MARGIN = 50.0              # 页顶/页底 N pt 内视为页眉页脚区域
MAX_PAGE_RETRIES = 2                     # 单页解析失败后的最大重试次数（TL02 §3.1：初次+2次）

# 页图存储子目录名
PAGE_IMAGES_SUBDIR = "page-images"
PDF_INDEX_VERSION = 4


# ---- 数据类：索引结构 ------------------------------------------------------

@dataclass
class Bbox:
    """PDF 坐标矩形 (x0, y0, x1, y1)，单位 pt，原点在左上。"""
    x0: float
    y0: float
    x1: float
    y1: float

    def to_dict(self) -> dict[str, float]:
        return {"x0": self.x0, "y0": self.y0, "x1": self.x1, "y1": self.y1}

    def rect(self) -> pymupdf.Rect:
        return pymupdf.Rect(self.x0, self.y0, self.x1, self.y1)

    @classmethod
    def from_tuple(cls, t: tuple) -> "Bbox":
        return cls(x0=float(t[0]), y0=float(t[1]), x1=float(t[2]), y1=float(t[3]))


@dataclass
class TextLine:
    """一行可见文字及其坐标。lineNo 从 1 起算（契约 §3：页码和行号从 1 起算）。"""
    lineNo: int
    text: str
    bbox: Bbox
    font: str = ""
    size: float = 0.0
    zone: str = "body"  # body | header | footer | footnote | table | figure
    source: str = "text"
    confidence: float = 1.0
    # lineNo remains a stable internal key. Only bodyLineNo is for display.
    lineNumberReliable: bool = True
    bodyLineNo: int | None = None
    figureNo: int = 0
    figureLabel: str = ""
    axis: str = ""
    figureBbox: dict[str, float] | None = None
    rawText: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "lineNo": self.lineNo,
            "text": self.text,
            "bbox": self.bbox.to_dict(),
            "font": self.font,
            "size": self.size,
            "zone": self.zone,
            "source": self.source,
            "confidence": self.confidence,
            "lineNumberReliable": self.lineNumberReliable,
            "bodyLineNo": self.bodyLineNo,
            **({"figureNo": self.figureNo, "figureLabel": self.figureLabel}
               if self.figureNo else {}),
            **({"axis": self.axis} if self.axis else {}),
            **({"figureBbox": self.figureBbox} if self.figureBbox else {}),
            **({"rawText": self.rawText} if self.rawText else {}),
        }


@dataclass
class TableCell:
    """表格单元格。"""
    row: int
    col: int
    text: str
    bbox: Bbox | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {"row": self.row, "col": self.col, "text": self.text}
        if self.bbox is not None:
            d["bbox"] = self.bbox.to_dict()
        return d


@dataclass
class TableRegion:
    """一个表格区域。tableNo 从 1 起算。"""
    tableNo: int
    bbox: Bbox
    rows: int
    cols: int
    data: list[list[str]] = field(default_factory=list)
    cellBboxes: list[list[dict | None]] = field(default_factory=list)
    source: str = "text"
    caption: str = ""
    tableLabel: str = ""
    captionLineNo: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "tableNo": self.tableNo,
            "bbox": self.bbox.to_dict(),
            "rows": self.rows,
            "cols": self.cols,
            "data": self.data,
            "cellBboxes": self.cellBboxes,
            "source": self.source,
            "caption": self.caption,
            "tableLabel": self.tableLabel,
            "captionLineNo": self.captionLineNo,
        }


@dataclass
class RestrictedArea:
    """不可读/受限区域记录（R03：记录仍未核实的页码、区域及原因）。"""
    pageNo: int
    reason: str
    region: str = "full-page"  # full-page | region | table | ...
    bbox: Bbox | None = None
    detail: str = ""
    retried: int = 0

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "pageNo": self.pageNo,
            "reason": self.reason,
            "region": self.region,
            "retried": self.retried,
            "detail": self.detail,
        }
        if self.bbox is not None:
            d["bbox"] = self.bbox.to_dict()
        return d


@dataclass
class PageIndex:
    """单页解析产物。pageNo 从 1 起算。"""
    pageNo: int
    width: float
    height: float
    textLines: list[TextLine] = field(default_factory=list)
    tables: list[TableRegion] = field(default_factory=list)
    pageImagePath: str = ""  # 相对 cache 目录的路径
    status: str = "ok"  # ok | restricted | failed
    restrictedAreas: list[RestrictedArea] = field(default_factory=list)
    lineNumbersReliable: bool = True
    ocr: dict = field(default_factory=dict)
    figures: list[dict] = field(default_factory=list)
    imageRegions: list[dict] = field(default_factory=list)
    tableHints: list[dict] = field(default_factory=list)
    multiColumn: bool = False
    # Original OCR fragments and crop votes stay in the local page index,
    # outside the coverage summary reported with a task.
    ocrChecks: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pageNo": self.pageNo,
            "width": self.width,
            "height": self.height,
            "textLines": [tl.to_dict() for tl in self.textLines],
            "tables": [t.to_dict() for t in self.tables],
            "pageImagePath": self.pageImagePath,
            "status": self.status,
            "restrictedAreas": [ra.to_dict() for ra in self.restrictedAreas],
            "lineNumbersReliable": self.lineNumbersReliable,
            "ocr": self.ocr,
            **({"ocrChecks": self.ocrChecks} if self.ocrChecks else {}),
            "figures": self.figures,
            "imageRegions": self.imageRegions,
            "tableHints": self.tableHints,
            "multiColumn": self.multiColumn,
        }


@dataclass
class ParseIndex:
    """完整解析索引 JSON 的顶层结构。"""
    documentVersion: str
    taskId: str
    snapshotSha256: str
    pymupdfVersion: str
    pagePaths: list[str] = field(default_factory=list)
    pages: list[PageIndex] = field(default_factory=list)
    totalPageCount: int = 0
    indexedAt: str = ""
    coverage: dict[str, Any] = field(default_factory=dict)
    ocrFingerprint: str = field(default_factory=ocr.cache_fingerprint)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pdfIndexVersion": PDF_INDEX_VERSION,
            "ocrFingerprint": self.ocrFingerprint,
            "documentVersion": self.documentVersion,
            "taskId": self.taskId,
            "snapshotSha256": self.snapshotSha256,
            "pymupdfVersion": self.pymupdfVersion,
            "pagePaths": self.pagePaths,
            "pages": [p.to_dict() for p in self.pages],
            "totalPageCount": self.totalPageCount,
            "indexedAt": self.indexedAt,
            "coverage": self.coverage,
        }


# ---- 解析引擎 --------------------------------------------------------------

class PDFParseEngine:
    """BE03 核心：PDF 深度解析与局部重读。

    消费 BE02 的只读快照，产物写入 store.cache_dir(project_id)。
    """

    def __init__(self, store: Store):
        self.store = store

    # ---- 快照魔数校验 + 深度结构校验（BE02 接口说明：由 BE03 承担） --------

    def validate_snapshot(self, snapshot_path: str | Path) -> None:
        """校验快照 PDF：魔数 + PyMuPDF 可打开且至少一页。

        BE02 只做了魔数校验（%PDF-），深度结构校验（能否被 PDF 库打开）
        由 BE03 承担（BE02 交接说明）。
        """
        path = Path(snapshot_path)
        if not path.exists():
            raise ApiError(ErrorCode.NOT_FOUND, f"快照文件不存在：{snapshot_path}", 404)
        # 魔数校验（二次确认，BE02 已校验过一次）
        with open(path, "rb") as fh:
            head = fh.read(8)
        if not head.startswith(b"%PDF-"):
            raise ApiError(ErrorCode.CORRUPT_FILE, "快照文件头不是 PDF（%PDF-）")
        # 深度结构校验：PyMuPDF 能否打开
        try:
            doc = pymupdf.open(str(path))
        except Exception as exc:
            raise ApiError(
                ErrorCode.CORRUPT_FILE,
                f"PDF 无法被解析库打开：{exc}",
            )
        try:
            if doc.needs_pass:
                raise ApiError(ErrorCode.CORRUPT_FILE, "PDF 已加密，请先提供可直接读取的副本。")
            page_count = doc.page_count
        finally:
            doc.close()
        if page_count == 0:
            raise ApiError(ErrorCode.CORRUPT_FILE, "PDF 零页，无法解析")

    # ---- 快照 SHA-256 ------------------------------------------------------

    def _snapshot_sha256(self, snapshot_path: Path) -> str:
        digest = hashlib.sha256()
        with open(snapshot_path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    # ---- 页图渲染 ----------------------------------------------------------

    def _render_page_image(
        self, page: pymupdf.Page, cache_dir: Path, document_version: str, page_no: int
    ) -> str:
        """渲染页图为 PNG，写入 cache/<documentVersion>/page-images/。返回相对路径。"""
        img_dir = cache_dir / document_version / PAGE_IMAGES_SUBDIR
        img_dir.mkdir(parents=True, exist_ok=True)
        img_name = f"page-{page_no:04d}.png"
        img_path = img_dir / img_name
        pix = page.get_pixmap(dpi=RENDER_DPI, annots=False)
        pix.save(str(img_path))
        # 返回相对于 cache_dir 的路径
        return f"{document_version}/{PAGE_IMAGES_SUBDIR}/{img_name}"

    # ---- 页眉页脚分离（尽力而为） ------------------------------------------

    def _classify_zone(self, bbox: Bbox, page_height: float) -> str:
        """按 y 坐标判定文字区域：header / footer / body。"""
        if bbox.y0 < HEADER_FOOTER_MARGIN:
            return "header"
        if bbox.y1 > page_height - HEADER_FOOTER_MARGIN:
            return "footer"
        return "body"

    # ---- 表格区域提取（尽力而为） ------------------------------------------

    def _extract_tables(self, page: pymupdf.Page) -> list[TableRegion]:
        """用 PyMuPDF find_tables 提取表格。失败不中断，返回空列表。"""
        tables: list[TableRegion] = []
        try:
            tabs = page.find_tables(use_layout=False)
            for tab in tabs.tables:
                try:
                    data = tab.extract()
                    if data is None:
                        data = []
                    # In the bundled PyMuPDF, find_tables returns display
                    # coordinates for both tables and cells, including /Rotate.
                    box = pymupdf.Rect(tab.bbox)
                    if page_furniture(box, page.rect.height, data):
                        continue
                    tables.append(TableRegion(
                        tableNo=len(tables) + 1,
                        bbox=Bbox.from_tuple(box),
                        rows=tab.row_count,
                        cols=tab.col_count,
                        data=[[str(c) if c is not None else "" for c in row]
                              for row in data],
                        cellBboxes=[
                            [Bbox.from_tuple(cell).to_dict()
                             if cell else None for cell in row.cells]
                            for row in tab.rows
                        ],
                    ))
                except Exception:
                    # 单个表格提取失败，记录但继续
                    continue
        except Exception:
            # find_tables 整体失败，不中断解析
            pass
        return tables

    # ---- 单页文字提取 ------------------------------------------------------

    def _extract_page_text(
        self, page: pymupdf.Page, page_no: int
    ) -> list[TextLine]:
        """提取单页可见文字，按行返回，含坐标。页码和行号从 1 起算。"""
        lines: list[TextLine] = []
        page_height = page.rect.height
        # Do not decompress embedded image bytes while extracting text.
        flags = pymupdf.TEXTFLAGS_DICT & ~pymupdf.TEXT_PRESERVE_IMAGES
        blocks = page.get_text("dict", flags=flags)["blocks"]
        line_no = 0
        for block in blocks:
            if block.get("type") != 0:  # 只处理文字块（type 0 = text）
                continue
            for line in block.get("lines", []):
                # 合并同一行内所有 span 的文字
                span_texts: list[str] = []
                font = ""
                size = 0.0
                bbox_vals = line.get("bbox")
                for span in line.get("spans", []):
                    span_texts.append(span.get("text", ""))
                    if not font:
                        font = span.get("font", "")
                        size = span.get("size", 0.0)
                    if bbox_vals is None:
                        bbox_vals = span.get("bbox")
                text = "".join(span_texts).strip()
                if not text:
                    continue
                if bbox_vals is None:
                    bbox_vals = line.get("bbox", (0, 0, 0, 0))
                line_no += 1
                bbox = Bbox.from_tuple(pymupdf.Rect(bbox_vals) * page.rotation_matrix)
                zone = self._classify_zone(bbox, page_height)
                lines.append(TextLine(
                    lineNo=line_no,
                    text=text,
                    bbox=bbox,
                    font=font,
                    size=size,
                    zone=zone,
                ))
        return lines

    def _read_scans(self, page: pymupdf.Page, result: PageIndex) -> list[pymupdf.Rect]:
        """Read missing page regions locally, including a scan with a partial text layer."""
        usable = [l for l in result.textLines if "\ufffd" not in l.text]
        missing_glyphs = len(usable) != len(result.textLines)
        images = []
        try:
            for info in page.get_image_info():
                box = (pymupdf.Rect(info["bbox"]) * page.rotation_matrix) & page.rect
                if box.width < 32 or box.height < 15:
                    continue
                sx, sy = info["width"], info["height"]
                if page.rotation in (90, 270):
                    sx, sy = sy, sx
                dpi = max(1, round(min(sx * 72 / box.width, sy * 72 / box.height)))
                images.append((box, dpi))
        except (RuntimeError, ValueError, KeyError):
            pass
        boxes = [b for b, _ in images]
        result.imageRegions = [{"bbox": Bbox.from_tuple(b).to_dict(), "sourceDpi": dpi}
                               for b, dpi in images]
        area = max(1., page.rect.get_area())
        captions = [l.bbox.rect() for l in usable if caption_label(l.text)]
        # A full-page scan may also have a page number, a watermark or an
        # incomplete searchable layer. These should not suppress body OCR.
        large = [i for i in images if i[0].get_area() >= .60 * area]
        if large or missing_glyphs or (not usable and images):
            dpi = max(images, key=lambda pair: pair[0].get_area())[1] if images else 0
            regions = [(page.rect, dpi)]
        elif not usable:
            # Outlined text may have paths and no raster or text objects.
            # Keep blank pages and plain rectangles out of the expensive path.
            regions = [(page.rect, 0)] if len(page.get_drawings()) > 1 else []
        else:
            regions = [(box, dpi) for box, dpi in images
                       if box.get_area() >= .04 * area and box.width >= 90
                       and not any(distance(box, cap) < 95 for cap in captions)]
        if not regions:
            return boxes

        fresh: list[TextLine] = []
        records = []
        for region, source_dpi in regions[:16]:
            dpi = max(150, min(210, source_dpi or 180))
            reading = ocr.read_page(page, region, dpi, retries=MAX_PAGE_RETRIES, source_dpi=source_dpi)
            bbox = Bbox.from_tuple(region)
            records.append({**reading.record(), "bbox": bbox.to_dict(), "sourceDpi": source_dpi})
            for word in reading.checked():
                result.ocrChecks.append({
                    "region": bbox.to_dict(), "bbox": Bbox.from_tuple(word.bbox).to_dict(),
                    "text": word.text, "uncertain": word.uncertain, **word.check,
                })
            if reading.status != "ok":
                result.restrictedAreas.append(RestrictedArea(
                    result.pageNo,
                    reason="ocr_unavailable" if reading.status == "unavailable" else "ocr_unreadable",
                    region="full-page" if region == page.rect else "region",
                    bbox=bbox, detail=reading.detail, retried=max(0, reading.attempts-1),
                ))
                continue
            for unresolved in reading.uncertain:
                result.restrictedAreas.append(RestrictedArea(
                    result.pageNo, reason="ocr_uncertain_text", region="region",
                    bbox=Bbox.from_tuple(unresolved.bbox), detail=reading.detail,
                    retried=unresolved.rereads,
                ))
            for seen in reading.lines:
                b = Bbox.from_tuple(seen.bbox)
                clean = clean_ocr_text(seen.text)
                fresh.append(TextLine(
                    0, clean, b, size=seen.bbox.height,
                    zone=self._classify_zone(b, result.height), source="ocr",
                    confidence=seen.confidence, lineNumberReliable=False,
                    rawText=seen.raw_text or (seen.text if clean != seen.text else ""),
                ))
        if len(regions) > 16:
            result.restrictedAreas.append(RestrictedArea(
                result.pageNo, "ocr_region_limit", region="region",
                detail="本页扫描区域过多，部分图像文字尚未核实",
            ))
        result.textLines = merge_overlays(usable, fresh)
        used = sum(line.source == "ocr" for line in result.textLines)
        result.ocr = {
            **ocr.engine_info(), "mode": "mixed" if usable else "scan",
            "status": "restricted" if result.restrictedAreas else "ok",
            "attempts": sum(r["attempts"] for r in records),
            "retried": sum(r["retried"] for r in records),
            "recognizedLineCount": len(fresh), "usedLineCount": used,
            "droppedDuplicates": len(fresh) - used, "regions": records,
        }
        return boxes

    @staticmethod
    def _layout(page: pymupdf.Page, result: PageIndex) -> None:
        """Resolve table geometry before sorting OCR output into reading order."""
        parallel = parallel_columns(result.textLines, result.width)
        areas = list(ruled_areas(page, result.textLines))
        result.tableHints = [{"bbox": Bbox.from_tuple(rect).to_dict(), "tableLabel": label}
                             for rect, _, label in areas]
        for rect, grid, n_header in ruled_grids(areas, result.textLines):
            overlaps = [tab for tab in result.tables if (tab.bbox.rect() & rect).get_area() > 0]
            if any(tab.bbox.rect().get_area() >= .8 * rect.get_area() for tab in overlaps):
                continue
            data = [[l.text if l else "" for l in row] for row in grid]
            boxes = [[l.bbox.to_dict() if l else None for l in row] for row in grid]
            for tab in overlaps:
                # Retain native merged cells in an already readable header.
                if (tab.cols == len(grid[0]) and tab.rows <= n_header
                        and abs(tab.bbox.y0-rect.y0) <= 2 and len(tab.cellBboxes) == tab.rows
                        and all(not l or in_box(l, tab.bbox.rect()) for r in grid[:n_header] for l in r)
                        and not any(l and in_box(l, tab.bbox.rect()) for l in grid[n_header])):
                    data[:n_header], boxes[:n_header] = tab.data, tab.cellBboxes
                result.tables.remove(tab)
            result.tables.append(TableRegion(
                len(result.tables)+1, Bbox.from_tuple(rect), len(data), len(grid[0]),
                data=data, cellBboxes=boxes,
                source="ocr" if any(l and l.source == "ocr" for row in grid for l in row) else "text",
            ))
        for line in result.textLines:
            if line.zone != "figure" and any(in_box(line, tab.bbox.rect()) for tab in result.tables):
                line.zone = "table"
        # Repeated aligned text cells are also useful on a native PDF with
        # only horizontal rules. Never depend on a separately installed layout
        # model. Cells inside a previously detected table are already excluded.
        for grid in table_grids(result.textLines, column_width=result.width if parallel else 0):
            cells = [l for row in grid for l in row]
            rect = cells[0].bbox.rect()
            for cell in cells:
                rect.include_rect(cell.bbox.rect())
                cell.zone = "table"
            check = recheck_separators(page, grid, rect) if result.ocr else None
            if check:
                result.ocr.setdefault("tableChecks", []).append(check)
            result.tables.append(TableRegion(
                len(result.tables)+1, Bbox.from_tuple(rect), len(grid), len(grid[0]),
                data=[[l.text for l in row] for row in grid],
                cellBboxes=[[l.bbox.to_dict() for l in row] for row in grid],
                source="ocr" if any(l.source == "ocr" for l in cells) else "text",
            ))
        result.tables.sort(key=lambda table: (table.bbox.y0, table.bbox.x0))
        for n, table in enumerate(result.tables, 1):
            table.tableNo = n
        result.textLines, multi = column_order(result.textLines, result.width, parallel=parallel)
        result.multiColumn = parallel
        result.lineNumbersReliable = bool(result.textLines) and not (multi or result.ocr)
        body_no = 0
        for n, line in enumerate(result.textLines, 1):
            line.lineNo = n
            line.lineNumberReliable = bool(result.lineNumbersReliable and line.zone == "body"
                                           and not line.figureLabel
                                           and not caption_label(line.text, TABLE_CAPTION))
            if line.lineNumberReliable:
                body_no += 1
                line.bodyLineNo = body_no
        # Table ordinals stay local to the page. A printed "表 4" on the
        # following page must still display that label even if it is first.
        captions = [l for l in result.textLines if caption_label(l.text, TABLE_CAPTION)]
        for table in result.tables:
            candidates = [l for l in captions if -4 <= table.bbox.y0 - l.bbox.y1 <= 95
                          and l.bbox.x0 < table.bbox.x1 and l.bbox.x1 > table.bbox.x0]
            if candidates:
                cap = max(candidates, key=lambda l: l.bbox.y1)
                captions.remove(cap)
                table.caption = cap.text
                table.tableLabel = caption_label(cap.text, TABLE_CAPTION)
                table.captionLineNo = cap.lineNo
        bind_pdf_anchors(result)

    # ---- 局部重读：单页解析（含重试） --------------------------------------

    def parse_single_page(
        self,
        doc: pymupdf.Document,
        page_no: int,
        cache_dir: Path,
        document_version: str,
    ) -> PageIndex:
        """解析单页（含重试）。page_no 从 1 起算。

        整页解析失败时自动重试最多 MAX_PAGE_RETRIES 次；
        仍不可识别则在索引中标记受限（R03 验收条件）。
        """
        if page_no < 1 or page_no > doc.page_count:
            raise ApiError(
                ErrorCode.INVALID_REQUEST,
                f"页码 {page_no} 超出范围（1–{doc.page_count}）",
            )
        from .pdf_visible import content_page
        page = content_page(doc, page_no - 1)
        result = PageIndex(
            pageNo=page_no,
            width=page.rect.width,
            height=page.rect.height,
        )

        last_error: Exception | None = None
        for attempt in range(MAX_PAGE_RETRIES + 1):
            result.restrictedAreas.clear()
            result.figures.clear()
            result.ocr.clear()
            result.ocrChecks.clear()
            try:
                # 页图渲染
                try:
                    result.pageImagePath = self._render_page_image(
                        page, cache_dir, document_version, page_no
                    )
                except Exception as exc:
                    logger.warning("页图渲染失败 page=%d attempt=%d: %s", page_no, attempt, exc)
                    result.restrictedAreas.append(RestrictedArea(
                        page_no, "preview_error", detail="原页预览渲染失败", retried=attempt,
                    ))

                # 文字提取
                try:
                    result.textLines = self._extract_page_text(page, page_no)
                except Exception as exc:
                    last_error = exc
                    logger.warning("文字提取失败 page=%d attempt=%d: %s", page_no, attempt, exc)
                    continue

                # 表格提取（尽力而为，失败不中断）
                result.tables = self._extract_tables(page)

                boxes = self._read_scans(page, result)
                index_pdf_figures(page, result, boxes)
                self._layout(page, result)
                if not result.textLines and not result.restrictedAreas:
                    result.restrictedAreas.append(RestrictedArea(
                        pageNo=page_no,
                        reason="no_text" if result.tables else "no_text_no_table",
                        region="full-page",
                        detail="页面空白或缺少可识别的文字",
                        retried=attempt,
                    ))
                result.status = "restricted" if result.restrictedAreas else "ok"

                return result

            except Exception as exc:
                last_error = exc
                logger.warning(
                    "单页解析异常 page=%d attempt=%d: %s", page_no, attempt, exc
                )

        # 所有重试均失败
        result.status = "failed"
        result.restrictedAreas.append(RestrictedArea(
            pageNo=page_no,
            reason="parse_error",
            region="full-page",
            detail=f"解析失败（已重试 {MAX_PAGE_RETRIES} 次）：{last_error}",
            retried=MAX_PAGE_RETRIES,
        ))
        return result

    # ---- 整文档解析（主入口） ----------------------------------------------

    def parse_document(
        self,
        snapshot_path: str | Path,
        project_id: str,
        document_version: str,
        task_id: str,
        *,
        on_pages: Callable[[int, int, int], None] | None = None,
    ) -> ParseIndex:
        """对快照 PDF 做完整深度解析。

        1. 校验快照（魔数 + 深度结构）
        2. 逐页解析（含局部重读）
        3. 渲染页图到 cache
        4. 结构化索引 JSON 落盘到 cache
        5. 返回索引对象

        原件保护：只读打开快照，产物写入 store.cache_dir(project_id)。
        """
        snap = Path(snapshot_path)
        self.validate_snapshot(snap)
        snap_sha = self._snapshot_sha256(snap)

        cache_dir = self.store.cache_dir(project_id)
        index_path = cache_dir / document_version / "parse-index.json"

        # 若索引已存在且快照 SHA-256 一致，复用（避免重复解析）
        if index_path.exists():
            existing = read_json(index_path)
            if (isinstance(existing, dict) and existing.get("snapshotSha256") == snap_sha
                    and ocr.cache_matches(existing)
                    and existing.get("pdfIndexVersion") == PDF_INDEX_VERSION):
                logger.info("复用已有解析索引 %s", index_path)
                return self._index_from_dict(existing)

        doc = pymupdf.open(str(snap))
        try:
            total_pages = doc.page_count
            index = ParseIndex(
                documentVersion=document_version,
                taskId=task_id,
                snapshotSha256=snap_sha,
                pymupdfVersion=pymupdf.__version__,
                totalPageCount=total_pages,
                indexedAt=utc_now_iso(),
            )

            restricted = 0
            if on_pages:
                on_pages(0, total_pages, restricted)
            with ocr.document_session():
                for page_no in range(1, total_pages + 1):
                    page_index = self.parse_single_page(
                        doc, page_no, cache_dir, document_version
                    )
                    index.pages.append(page_index)
                    if page_index.pageImagePath:
                        index.pagePaths.append(page_index.pageImagePath)
                    if on_pages:
                        restricted += int(page_index.status in ("restricted", "failed"))
                        on_pages(page_no, total_pages, restricted)

            # 构建 coverage
            index.coverage = self._build_coverage(index)

            # 原子落盘
            atomic_write_json(index_path, index.to_dict())
            logger.info(
                "PDF 解析完成：pages=%d restricted=%d → %s",
                total_pages,
                len(index.coverage.get("restrictedPages", [])),
                index_path,
            )
            return index
        finally:
            doc.close()

    # ---- coverage 构建 -----------------------------------------------------

    def _build_coverage(self, index: ParseIndex) -> dict[str, Any]:
        """构建 coverage：总页数、已检查范围、受限位置及原因（契约 §3）。"""
        ok_pages = [p.pageNo for p in index.pages if p.status == "ok"]
        readable_pages = [
            p.pageNo for p in index.pages if p.status == "ok" or p.tables or any(
                line.zone == "body" and line.text.strip() for line in p.textLines
            )
        ]
        ocr_pages = [p.pageNo for p in index.pages if p.ocr]
        restricted_pages = [
            {"pageNo": p.pageNo, "reasons": [ra.to_dict() for ra in p.restrictedAreas]}
            for p in index.pages if p.status in ("restricted", "failed")
        ]
        return {
            "totalPageCount": index.totalPageCount,
            "okPages": ok_pages,
            "okPageCount": len(ok_pages),
            "readablePages": readable_pages,
            "readablePageCount": len(readable_pages),
            "ocrPages": ocr_pages,
            "ocrPageCount": len(ocr_pages),
            "ocrDetails": [{"pageNo": p.pageNo, **p.ocr} for p in index.pages if p.ocr],
            "lineNumberFallbackPages": [p.pageNo for p in index.pages if not p.lineNumbersReliable],
            "restrictedPages": restricted_pages,
            "restrictedPageCount": len(restricted_pages),
            "pageRange": [1, index.totalPageCount],
            "parseNote": (f"按原稿物理页解析。{len(ocr_pages)} 页包含扫描区域，"
                          "识别文字按原图坐标和摘录定位。"
                          if ocr_pages else "按原稿物理页和正文位置解析。"),
        }

    # ---- 局部重读接口：单页/单区域重试 ------------------------------------

    def retry_page(
        self,
        snapshot_path: str | Path,
        project_id: str,
        document_version: str,
        task_id: str,
        page_no: int,
    ) -> PageIndex:
        """局部重读：对单页重试解析。仍不可识别则标记受限。

        用于整页失败后的单页/单区域重试（R03 验收条件）。
        会更新已落盘的索引 JSON 中对应页的记录。
        """
        snap = Path(snapshot_path)
        self.validate_snapshot(snap)
        cache_dir = self.store.cache_dir(project_id)
        index_path = cache_dir / document_version / "parse-index.json"

        doc = pymupdf.open(str(snap))
        try:
            result = self.parse_single_page(doc, page_no, cache_dir, document_version)
        finally:
            doc.close()

        # 更新已落盘索引
        if index_path.exists():
            index_dict = read_json(index_path)
            if isinstance(index_dict, dict):
                for i, page_dict in enumerate(index_dict.get("pages", [])):
                    if page_dict.get("pageNo") == page_no:
                        index_dict["pages"][i] = result.to_dict()
                        break
                # 重建 coverage
                temp_index = self._index_from_dict(index_dict)
                index_dict["coverage"] = self._build_coverage(temp_index)
                atomic_write_json(index_path, index_dict)

        return result

    # ---- 索引查询接口（供 BE05 消费） --------------------------------------

    def load_index(
        self, project_id: str, document_version: str
    ) -> ParseIndex | None:
        """加载已落盘的解析索引。不存在则返回 None。"""
        cache_dir = self.store.cache_dir(project_id)
        index_path = cache_dir / document_version / "parse-index.json"
        if not index_path.exists():
            return None
        data = read_json(index_path)
        if not isinstance(data, dict):
            return None
        return self._index_from_dict(data)

    def get_page_index(
        self, project_id: str, document_version: str, page_no: int
    ) -> PageIndex | None:
        """获取单页索引。page_no 从 1 起算。"""
        index = self.load_index(project_id, document_version)
        if index is None:
            return None
        for page in index.pages:
            if page.pageNo == page_no:
                return page
        return None

    def get_restricted_areas(
        self, project_id: str, document_version: str
    ) -> list[dict[str, Any]]:
        """获取全部受限区域记录（R03：页码、区域及原因）。"""
        index = self.load_index(project_id, document_version)
        if index is None:
            return []
        areas: list[dict[str, Any]] = []
        for page in index.pages:
            for ra in page.restrictedAreas:
                areas.append(ra.to_dict())
        return areas

    # ---- 内部：从 dict 反序列化索引 ----------------------------------------

    def _index_from_dict(self, data: dict[str, Any]) -> ParseIndex:
        """从 JSON dict 反序列化为 ParseIndex 对象。"""
        pages = []
        for pd in data.get("pages", []):
            lines = []
            for ld in pd.get("textLines", []):
                bbox = Bbox(**ld["bbox"]) if "bbox" in ld else Bbox(0, 0, 0, 0)
                lines.append(TextLine(
                    lineNo=ld.get("lineNo", 0),
                    text=ld.get("text", ""),
                    bbox=bbox,
                    font=ld.get("font", ""),
                    size=ld.get("size", 0.0),
                    zone=ld.get("zone", "body"),
                    source=ld.get("source", "text"),
                    confidence=ld.get("confidence", 1.0),
                    lineNumberReliable=ld.get("lineNumberReliable", True),
                    bodyLineNo=ld.get("bodyLineNo"),
                    figureNo=ld.get("figureNo", 0),
                    figureLabel=ld.get("figureLabel", ""),
                    axis=ld.get("axis", ""),
                    figureBbox=ld.get("figureBbox"),
                    rawText=ld.get("rawText", ""),
                ))
            tables = []
            for td in pd.get("tables", []):
                bbox = Bbox(**td["bbox"]) if "bbox" in td else Bbox(0, 0, 0, 0)
                tables.append(TableRegion(
                    tableNo=td.get("tableNo", 0),
                    bbox=bbox,
                    rows=td.get("rows", 0),
                    cols=td.get("cols", 0),
                    data=td.get("data", []),
                    cellBboxes=td.get("cellBboxes", []),
                    source=td.get("source", "text"),
                    caption=td.get("caption", ""),
                    tableLabel=td.get("tableLabel", ""),
                    captionLineNo=td.get("captionLineNo", 0),
                ))
            ras = []
            for rd in pd.get("restrictedAreas", []):
                bbox = Bbox(**rd["bbox"]) if "bbox" in rd else None
                ras.append(RestrictedArea(
                    pageNo=rd.get("pageNo", 0),
                    reason=rd.get("reason", ""),
                    region=rd.get("region", "full-page"),
                    bbox=bbox,
                    detail=rd.get("detail", ""),
                    retried=rd.get("retried", 0),
                ))
            pages.append(PageIndex(
                pageNo=pd.get("pageNo", 0),
                width=pd.get("width", 0),
                height=pd.get("height", 0),
                textLines=lines,
                tables=tables,
                pageImagePath=pd.get("pageImagePath", ""),
                status=pd.get("status", "ok"),
                restrictedAreas=ras,
                lineNumbersReliable=pd.get("lineNumbersReliable", True),
                ocr=pd.get("ocr", {}),
                ocrChecks=pd.get("ocrChecks", []),
                figures=pd.get("figures", []),
                imageRegions=pd.get("imageRegions", []),
                tableHints=pd.get("tableHints", []),
                multiColumn=pd.get("multiColumn", False),
            ))
        return ParseIndex(
            documentVersion=data.get("documentVersion", ""),
            taskId=data.get("taskId", ""),
            snapshotSha256=data.get("snapshotSha256", ""),
            pymupdfVersion=data.get("pymupdfVersion", ""),
            pagePaths=data.get("pagePaths", []),
            pages=pages,
            totalPageCount=data.get("totalPageCount", 0),
            indexedAt=data.get("indexedAt", ""),
            coverage=data.get("coverage", {}),
            ocrFingerprint=data.get("ocrFingerprint", ocr.LEGACY_FINGERPRINT),
        )


# ---- 模块级便捷函数 --------------------------------------------------------

def index_pdf(
    store: Store,
    snapshot_path: str | Path,
    project_id: str,
    document_version: str,
    task_id: str,
) -> ParseIndex:
    """模块级入口：解析 PDF 并返回索引。等价于 PDFParseEngine(store).parse_document()。"""
    engine = PDFParseEngine(store)
    return engine.parse_document(snapshot_path, project_id, document_version, task_id)
