"""Connect the immutable parse index to model input and exact evidence locations."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
import re

from ..locator import (
    LOCATOR_APPENDIX, LOCATOR_FIGURE, LOCATOR_FOOTNOTE, LOCATOR_PAGE_LINE,
    LOCATOR_SECTION_PARA, LOCATOR_TABLE_CELL, LOCATOR_TABLE_REGION,
    LocatorQuery, build_locator_from_docx, build_locator_from_pdf, save_locator_index,
)
from ..store import read_json
from ..caption_role import DISPLAY_CODE, styled_caption
from ..position import format_location
from .ai07_review import aggregate_review
from dataclasses import dataclass, field
from .units import (
    DocumentText, KIND_FIGURE_CAPTION, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION,
    KIND_TABLE_ROW, PAUSE_PUNCT, TextUnit, _assign_sections, _classify_block,
)

@dataclass
class ParsedTable:
    caption: str
    page: int
    unit_id: str
    header: list[str]
    rows: list[list[str]]
    source_table_no: int
    merged_cells: set[tuple[int, int]]
    scope_title: str
    printed_label: str
    cell_ids: dict[tuple[int, int], str] = field(default_factory=dict)


def _unit(anchor, page, line, *, text=None, kind=None):
    text = (anchor.excerpt if text is None else text).strip()
    if not kind:
        kind = _classify_block([text], is_header=False, is_footer=False)
        # The text-only loader guesses "table" from a number and a space.
        # Our inputs already have cell geometry. Preserve wrapped prose here.
        if kind == KIND_TABLE_ROW and not re.search(r"\t|\s{2,}", text):
            kind = KIND_PARAGRAPH
        if (anchor.source == "ocr" and kind in (KIND_PARAGRAPH, KIND_TABLE_ROW)
                and re.fullmatch(r"\d{2,3}\s+[\u3400-\u9fff]{2,14}",text)):
            # An OCR'd heading can include a decorative rule misread as a
            # leading digit. Keep the raw image/excerpt and skip that number
            # when attributing subsequent paragraphs to a section.
            kind = KIND_HEADING
    return TextUnit(anchor.locationId, page, line, line, kind, text, (text,))


def _figure_text(loc, page, line):
    """Keep each physical label distinct from its caption and neighbouring prose."""
    unit = _unit(loc, page, line, kind=KIND_PARAGRAPH)
    unit.figure_label = loc.figureLabel or (str(loc.figureNo) if loc.figureNo else "")
    unit.figure_axis = loc.axis or ""
    unit.figure_block = getattr(loc,"figureBlock",0)
    unit.figure_confidence = getattr(loc,"confidence",None)
    unit.figure_source = loc.source or "text"
    return unit


def _visual_gaps(data, fmt, send_images):
    """State the reading limitation only. An attached PDF is tracked by its own page receipts."""
    if send_images:
        return []
    gaps, seen, occurrences = [], set(), Counter()
    if fmt == "pdf":
        from ..pdfvision import plan_pages
        # Reuse only physical regions. Plans also contain layout-only hints
        # for captions, directories, repeated furniture and table continuations.
        # None of those labels alone establishes a separate figure.
        pages = {p["pageNo"]:p for p in data.get("pages", ())}
        groups = []
        for part in plan_pages(data):
            page = part["page"]
            observed = list(pages[page].get("figures", ()))
            for region in part["regions"]:
                if region["kind"] == "figure":
                    observed.append({"figureLabel":region["label"],"visual":{"bbox":region["bbox"]}})
            groups.append((page, observed))
    else:
        groups = [(None, data.get("figures", ()))]
    for page, figures in groups:
        for figure in figures:
            visual = figure.get("visual") or {}
            box = visual.get("bbox")
            # A caption or a list of figures alone does not prove that a chart is present.
            if not box and not (fmt == "docx" and visual.get("status") == "restricted"):
                continue
            para = visual.get("paragraphNo") or figure.get("paragraphNo")
            label = figure.get("figureLabel") or ""
            physical = (page, para, tuple(round(box[k], 2) for k in ("x0","y0","x1","y1")) if box else label)
            if physical in seen:
                continue
            seen.add(physical)
            location = f"第 {page} 页" if page else f"第 {para} 段"
            location += f" · 图 {label}" if label else " · 图形区域"
            occurrences[location] += 1
            if occurrences[location] > 1:
                location += f" · 第 {occurrences[location]} 处"
            reason = visual.get("detail") if visual.get("status") == "restricted" else ""
            reason = ((reason + "。") if reason else "") + "本轮仅送审可读文字，原图线条和空间关系尚待核对。"
            gaps.append({"location":location, "reason":reason})
    return gaps


def _inside(line, table):
    box, area = line.bbox, table.get("bbox")
    return bool(box and area and
                area["x0"] <= (box["x0"] + box["x1"]) / 2 <= area["x1"] and
                area["y0"] <= (box["y0"] + box["y1"]) / 2 <= area["y1"])


_CAPTION_MARKER = re.compile(r"(?:附录|附|续)?(图|表|Fig(?:ure)?\.?|Tab(?:le)?\.?)\s*"+DISPLAY_CODE,re.I)


def _caption_run(prev, loc):
    """A caption identifier and the title can be separate PDF text objects on one baseline."""
    if not prev or not prev.bbox or not loc.bbox or loc.zone!=prev.zone:
        return None
    match=_CAPTION_MARKER.fullmatch(prev.excerpt.strip())
    if not match or _CAPTION_MARKER.fullmatch(loc.excerpt.strip()):
        return None
    left,right=prev.bbox,loc.bbox
    if abs(left["y0"]-right["y0"])>3 or not -1<=right["x0"]-left["x1"]<=22:
        return None
    return KIND_FIGURE_CAPTION if match[1].lower().startswith(("图","fig")) else KIND_TABLE_CAPTION


def _pdf_lines(data, index, spans=None):
    """Keep the original physical line numbers. Replace table fragments with rows."""
    by_page = defaultdict(list)
    for loc in index.units:
        if loc.kind == LOCATOR_PAGE_LINE and loc.excerpt.strip():
            by_page[loc.pageNo].append(loc)
    edges = Counter((u.zone, u.excerpt) for u in index.units
                    if u.kind == LOCATOR_PAGE_LINE and u.zone in ("header", "footer"))
    units = []
    positions = {}
    for page in data["pages"]:
        num = page["pageNo"]
        # Content order can differ from page coordinates, especially with tables.
        lines = sorted(by_page[num], key=lambda loc: loc.lineNo)
        prev = None
        for loc in lines:
            if loc.zone == "figure":
                units.append(_figure_text(loc, num, loc.lineNo))
                prev = None
                continue
            if loc.zone in ("header", "footer") and (
                edges[loc.zone, loc.excerpt] > 1 or
                re.fullmatch(r"\s*(?:第\s*)?\d+\s*(?:页|/\s*\d+)?\s*", loc.excerpt)
            ):
                continue
            table = next((t for t in page["tables"] if _inside(loc, t)), None)
            if table:
                positions.setdefault((num, table["tableNo"]), loc.lineNo)
                prev = None
                continue
            unit = _unit(loc, num, loc.lineNo)
            if cap_kind := _caption_run(prev,loc):
                last=units[-1]
                if spans is not None:
                    spans.setdefault(last.unit_id,[(0,last.unit_id)]).append((len(last.text)+1,loc.locationId))
                last.text+=" "+unit.text
                last.line_end=loc.lineNo
                last.kind=cap_kind
                last.sub_lines+=(unit.text,)
                prev=loc
                continue
            # Join wrapped prose, e.g. a number and its denominator split at a line break.
            if (prev and units[-1].kind == unit.kind == KIND_PARAGRAPH
                    and units[-1].text[-1] not in "。！？!?；;."
                    and prev.bbox and loc.bbox
                    and 0 < loc.bbox["y0"] - prev.bbox["y0"] <= 2 * (
                        prev.bbox["y1"] - prev.bbox["y0"])
                    and abs(loc.bbox["x0"] - prev.bbox["x0"]) <= 30):
                last = units[-1]
                if spans is not None:
                    spans.setdefault(last.unit_id, [(0, last.unit_id)]).append(
                        (len(last.text) + 1, loc.locationId)
                    )
                last.line_end = loc.lineNo
                last.sub_lines += (unit.text,)
                last.text += " " + unit.text
            else:
                units.append(unit)
            prev = loc
        if page["status"] in ("failed", "restricted"):
            units.append(TextUnit(f"unread-{num}", num, 1, 1, KIND_PARAGRAPH, "",
                                  unread=True, unread_note=f"第 {num} 页未完整读取"))
    return units, positions


def _docx_paragraphs(data, index):
    # Only a style tied to its actual table takes precedence over a possible
    # sentence-initial reference. Generic paragraphs keep the prose check.
    styled = {p["paragraphNo"]:styled_caption(p.get("text",""),p.get("style",""))
              for p in data.get("paragraphs",[]) if p.get("paragraphNo")}
    caption_rows = {t.get("captionParagraphNo") for t in data.get("tables",[])
                    if t.get("captionParagraphNo") and t.get("caption")}
    positions = {s["sectionNo"]: s["paragraphRange"][0] for s in data["sections"]}
    full = data.get("coverage", {}).get("visibleTextOnly") is True
    nonblank = {p["paragraphNo"] for p in data.get("paragraphs", []) if p.get("text", "").strip()}
    covered = {positions[sec["sectionNo"]] for sec in data["sections"] if sec["level"]}
    covered.update(loc.paragraphNo for loc in index.units
                   if loc.kind in (LOCATOR_SECTION_PARA, LOCATOR_FIGURE)
                   and loc.zone != "figure" and loc.paragraphNo and loc.excerpt.strip())
    units = []
    for loc in index.units:
        if loc.kind == LOCATOR_APPENDIX:
            if not full or loc.paragraphNo in covered:
                continue
            covered.add(loc.paragraphNo)
        elif loc.kind not in (LOCATOR_SECTION_PARA, LOCATOR_FIGURE, LOCATOR_FOOTNOTE):
            continue
        if not loc.excerpt.strip():
            continue
        if loc.zone == "figure":
            if full and loc.kind == LOCATOR_FIGURE and loc.paragraphNo:
                units.append(_figure_text(loc, loc.sectionNo or 1, loc.paragraphNo))
            continue
        kind = KIND_FOOTNOTE if loc.kind == LOCATOR_FOOTNOTE else None
        line = loc.paragraphNo
        role = styled.get(line)
        if role and loc.kind==LOCATOR_SECTION_PARA and line in caption_rows and role[0]=="table":
            kind = KIND_TABLE_CAPTION
        elif role and loc.kind==LOCATOR_FIGURE and role[0]=="figure":
            kind = KIND_FIGURE_CAPTION
        if loc.kind == LOCATOR_SECTION_PARA and not line:
            section = data["sections"][loc.sectionNo - 1]
            if not section["level"]:
                continue
            line = positions[loc.sectionNo]
            if full and line not in nonblank:
                continue  # A blank or hidden heading can have a synthetic display label.
            kind = KIND_HEADING
        unit = _unit(loc, loc.sectionNo or 1, line or 1, kind=kind)
        # DOCX has a real heading map. A short paragraph (e.g. a variable
        # name) must not become the section label for subsequent citations.
        if unit.kind == KIND_HEADING and kind != KIND_HEADING:
            unit.kind = KIND_PARAGRAPH
        units.append(unit)
    return units


def _add_tables(data, index, units, positions):
    """Index every readable row and its physical cells, without interpreting values."""
    parsed = []
    by_cell = defaultdict(list)
    regions = {}
    scopes, ancestors = {}, {}
    for section in data.get("sections",[]):
        level = section.get("level",0)
        ancestors = {n:t for n,t in ancestors.items() if n<level}
        if level and section.get("heading"):
            ancestors[level]=section["heading"]
        scopes[section["sectionNo"]] = " / ".join(ancestors.values())
    for anchor in index.units:
        if anchor.kind == LOCATOR_TABLE_CELL:
            by_cell[anchor.pageNo, anchor.tableNo, anchor.row].append(anchor)
        elif anchor.kind == LOCATOR_TABLE_REGION:
            regions[anchor.pageNo, anchor.tableNo] = anchor
    tables = ((p["pageNo"], t) for p in data["pages"] for t in p.get("tables", []))
    interleaved = None
    if index.format == "docx":
        tables = ((0, t) for t in data["tables"])
        if any(t.get("parentCell") for t in data["tables"]):
            interleaved = {}
    for physical, tab in tables:
        number = tab["tableNo"]
        region = regions.get((physical, number))
        rows = [[str(c or "").strip() for c in row] for row in tab["data"]]
        if not rows:
            continue
        page = physical or (region and region.sectionNo) or 1
        line = positions.get((physical, number)) if physical else tab.get("afterParagraphNo")
        caption = next((u for u in reversed(units)
                        if u.page == page and (line is None or u.line_start <= line)
                        and (u.kind == KIND_TABLE_CAPTION or u.text == tab.get("caption"))
                        and (u.text == tab.get("caption") or (physical and not tab.get("caption")))), None)
        first = next((a for r in range(len(rows)) for a in by_cell[physical, number, r]), None)
        if not first:
            continue
        if line is None:
            line = caption.line_start if caption else first.paragraphNo or 1
        table = ParsedTable(
            caption=caption.text if caption else tab.get("caption") or tab.get("tablePath") or f"表 {number}",
            unit_id=caption.unit_id if caption else (region or first).locationId,
            page=page, source_table_no=number, header=rows[0], rows=rows[1:],
            merged_cells={tuple(cell) for cell in tab.get("mergedCells",())},
            scope_title=scopes.get(tab.get("sectionNo"),""),
            printed_label=str(tab.get("tableLabel") or ""),
        )
        parsed.append(table)
        for r, row in enumerate(rows):
            cells = by_cell[physical, number, r]
            if cells:
                table.cell_ids.update({(r, cell.col): cell.locationId for cell in cells})
                unit=_unit(cells[0], page, line, text="  ".join(row), kind=KIND_TABLE_ROW)
                unit.cells=tuple((cell.locationId, row[cell.col]) for cell in cells
                                 if cell.col is not None and 0<=cell.col<len(row) and row[cell.col])
                unit.table_key = (physical, number)
                if (caption and not caption.unread
                        and (caption.kind==KIND_TABLE_CAPTION or re.match(r"^附表\s*[甲乙丙丁戊己庚辛壬癸]",caption.text))
                        and caption.text==tab.get("caption")):
                    unit.table_caption_id = caption.unit_id
                unit.cell_positions = {
                    cell.locationId: (r, cell.col) for cell in cells
                    if cell.col is not None and 0 <= cell.col < len(row)
                    and (r, cell.col) not in table.merged_cells
                }
                if interleaved is None:
                    units.append(unit)
                else:
                    interleaved[number,r] = unit
    if interleaved is not None:
        from ..word_tables import reading_order
        for table,row in reading_order(data["tables"]):
            if item := interleaved.pop((table["tableNo"],row),None):
                units.append(item)
        if interleaved:
            raise ValueError("内表无法归属到主表。")
    return parsed


class ReviewPipeline:
    """A per-review view; neither paths nor data are shared across task instances."""

    def __init__(self, store, task):
        self.dispatcher = None
        self.materials = None
        self.store = store
        self.vision = None
        project, version = task["projectId"], task["documentVersion"]
        self.path = store.cache_dir(project) / version / "parse-index.json"
        data = read_json(self.path)
        if (not data or data.get("documentVersion") != version
                or data.get("snapshotSha256") != task["sourceSha256"]):
            raise ValueError("解析索引与本轮快照不一致")
        if (task["format"] == "docx" and task.get("fullReview") is True
                and data.get("coverage", {}).get("visibleTextOnly") is not True):
            raise ValueError("本轮需要按确认范围重新建立正文索引")
        if task["format"] == "docx" and task.get("fullReview") is True:
            index_scope = data["coverage"]
            requested = task.get("wordImageText") is True
            if (index_scope.get("wordTablesVersion",1) != task.get("wordTablesVersion",1)
                    or (index_scope.get("wordImageText") is True) != requested
                    or requested and (not isinstance(index_scope.get("wordImageRecords"), list)
                        or index_scope["wordImageRecords"] != task.get("coverage",{}).get("wordImageRecords"))):
                raise ValueError("本轮 Word 图表的索引与确认范围不一致，请重新核对材料。")
        if task["format"] == "docx" and any("mergedCells" not in t for t in data["tables"]):
            # An unfinished older review can lack physical cell information.
            # Fill it in memory from the same immutable document only.
            import docx
            from ..docxparse import _grid_with_spans
            originals = docx.Document(task["snapshotPath"]).tables
            for table in data["tables"]:
                if "mergedCells" in table:
                    continue
                n=table["tableNo"]-1
                rows,spans=_grid_with_spans(originals[n]) if 0<=n<len(originals) else ([],[])
                table["mergedCells"] = spans if rows==table["data"] else [
                    [i,j] for i,row in enumerate(table["data"]) for j in range(len(row))]
        self.line_spans = {}
        if task["format"] == "pdf":
            index = build_locator_from_pdf(data)
            units, positions = _pdf_lines(data, index, self.line_spans)
        else:
            index = build_locator_from_docx(data)
            from ..docx_preview import build_fixed_preview
            pages = build_fixed_preview(self.path.parent, Path(task["snapshotPath"]), data, index)
            task["coverage"]["fixedPreviewPageCount"] = pages
            index.coverage["fixedPreviewPageCount"] = pages
            units, positions = _docx_paragraphs(data, index), {}
        self.snapshot = Path(task["snapshotPath"])
        self.visual_gaps = _visual_gaps(data, index.format, task.get("pdfVision") is True)
        self.tables = _add_tables(data, index, units, positions)
        self.table_positions = positions
        # A native footnote on a caption follows the table it qualifies.
        units.sort(key=lambda u: (u.page, u.line_start, u.kind == KIND_FOOTNOTE))
        self.doc = DocumentText(units=units, page_count=data["totalPageCount"])
        self.input_limited = any(cov.get("restrictedPages") or cov.get("restrictedUnits") or
                                 cov.get("restricted") or cov.get("restrictedPageCount")
                                 for cov in (index.coverage, task.get("coverage", {})))
        from ..review_terms import review_vocabulary
        from .language import prepare_language
        styles = {p["paragraphNo"]:p.get("style","") for p in data.get("paragraphs",()) if p.get("paragraphNo")}
        prepare_language(self.doc, review_vocabulary(store, task), styles)
        _assign_sections(self.doc)
        phrases = {u.text[a:b] for u in units for a,b in u.term_ranges}
        task["coverage"]["languageReview"] = {
            "matchedTerms":len(phrases), "configuredTerms":task.get("termCount",0),
        }
        if task["format"] == "pdf":
            uncertain = {u.text for u in units if u.kind == KIND_HEADING
                         and re.match(r"^\d{3}\s+",u.text)
                         and (anchor := index.get_unit(u.unit_id)) and anchor.source=="ocr"}
            for u in units:
                if u.section in uncertain:
                    u.section = re.sub(r"^\d+\s+", "", u.section)
        self.prose = {u.unit_id: u for u in units if u.kind == KIND_PARAGRAPH and not hasattr(u, "figure_source")}
        self.page_paragraphs = {}
        counts = Counter()
        for u in self.prose.values():
            counts[u.page] += 1
            self.page_paragraphs[u.unit_id] = counts[u.page]
        for prev, unit in zip(units, units[1:]):
            if prev.page != unit.page and prev.text and prev.text[-1] in PAUSE_PUNCT:
                unit.continues_prev = True
        self.query = LocatorQuery(index)
        self.section_titles = {section["sectionNo"]:section.get("heading","").strip()
                               for section in data.get("sections",[]) if section.get("level")}
        if task["format"] == "pdf" and task.get("pdfVision") is True:
            from .pdf_review import PDFReview
            self.vision = PDFReview(self, task, data)
        save_locator_index(store, project, index)

    def _attach_location(self, source):
        original = source.get("unitId") or source.get("locationId", "")
        loc = self.query.index.get_unit(original)
        if loc and loc.kind == "material":
            for key in ("page","line","section","pageNo","lineNo"):
                source.pop(key,None)
            source.update(locationId=loc.locationId, materialPath=loc.materialPath,
                          materialPosition=loc.materialPosition, locator="material")
            if loc.source == "ocr":
                source.update(source="ocr", confidence=loc.confidence, pageNo=loc.pageNo, lineNumberReliable=False)
            source["positionText"] = format_location(source)
            return
        paragraph = self.prose.get(original)
        if paragraph and original in self.line_spans:
            # Map an exact quote in a joined paragraph back to its physical line.
            offset = source.get("offset")
            quote = source.get("excerpt", "")
            if offset is None and quote and paragraph.text.count(quote) == 1:
                offset = paragraph.text.index(quote)
            if isinstance(offset, int) and 0 <= offset < len(paragraph.text):
                start, line_id = next((s for s in reversed(self.line_spans[original]) if s[0] <= offset))
                loc = self.query.index.get_unit(line_id)
                if start:
                    source["unitId"] = line_id
                    source["paragraphUnitId"] = original
                    if "offset" in source:
                        source["offset"] -= start
        if not loc:
            return
        source["locationId"] = loc.locationId
        if loc.preview:
            source["preview"] = dict(loc.preview)
        if loc.source:
            source["extractedBy"] = loc.source
            if loc.source=="vision":
                if loc.figureLabel:
                    source["visualLabel"]=f"图{loc.figureLabel}"
                elif loc.tableLabel:
                    source["visualLabel"]=f"表{loc.tableLabel}"
        if loc.axis:
            source["axis"] = loc.axis
        if loc.lineNumberReliable is False:
            source.pop("line", None)
            source.pop("lineNo", None)
            source["lineNumberReliable"] = False
            if paragraph:
                source["readingParagraph"] = self.page_paragraphs[original]
                if paragraph.section:
                    source["section"] = paragraph.section
        if loc.pageNo:
            source["pageNo"] = source["page"] = loc.pageNo
            if loc.lineNo and loc.lineNumberReliable:
                source["line"] = source["lineNo"] = loc.bodyLineNo or loc.lineNo
            if loc.lineNo:
                source["indexLineNo"] = loc.lineNo
        if loc.sectionNo:
            source["sectionNo"] = source["page"] = loc.sectionNo
            if title := self.section_titles.get(loc.sectionNo):
                source["section"] = title
            if loc.paragraphNo:
                source["paragraphNo"] = loc.paragraphNo
        if loc.tableNo:
            source["tableNo"] = loc.tableNo
            if loc.tablePath:
                source["tablePath"] = loc.tablePath
            if loc.tableLabel:
                source["tableLabel"] = loc.tableLabel
            if loc.kind == LOCATOR_TABLE_CELL:
                source.update(row=loc.row, col=loc.col)
                source.update(self.query.cell_labels(loc))
            if loc.pageNo and (pos := self.table_positions.get((loc.pageNo,loc.tableNo))):
                source["indexLineNo"] = pos
        if getattr(loc,"figureBlock",0):
            source["figureBlock"] = loc.figureBlock
        if loc.figureNo:
            source["figureNo"] = loc.figureNo
            if loc.figureLabel:
                source["figureLabel"] = loc.figureLabel
        if loc.footnoteNo:
            source["footnoteNo"] = loc.footnoteNo
        source["positionText"] = format_location(source)

    def aggregate(self, results, coverage):
        """Project the AI's actual references; never alter its meaning or severity."""
        from .review_decisions import rebind_calculation_anchors
        if any(item.get("direction") != "semantic" for item in results):
            raise ValueError("检测到不同版本的审查记录，请保留原轮并重新审查。")
        if self.materials:
            self.materials.restore_anchors(results)
            coverage["materials"] = self.materials.stats
        for result in results:
            for finding in result.get("findings", []):
                with rebind_calculation_anchors(finding):
                    for source in [finding["source"], *finding.get("related", [])]:
                        self._attach_location(source)
        return aggregate_review(results, coverage=coverage, locator_query=self.query)
