"""Connect the immutable parse index to document-wide rules and evidence review."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
import re

from ..locator import (
    LOCATOR_FIGURE, LOCATOR_FOOTNOTE, LOCATOR_PAGE_LINE,
    LOCATOR_SECTION_PARA, LOCATOR_TABLE_CELL, LOCATOR_TABLE_REGION,
    LocatorQuery, build_locator_from_docx, build_locator_from_pdf, save_locator_index,
)
from ..store import read_json
from ..caption_role import DISPLAY_CODE, styled_caption
from ..position import format_location
from .ai10_ppk import identify_report_type
from .ai11_pbpk import _ratio_columns
from .ai12_guideline import GAP_DEFINITIONS
from .review_skills import expand_receipts, extend_receipt, summarize
from . import (
    CheckResult, FigureChecker, GuidelineGapChecker, LogicChecker, NumericChecker,
    PBPKChecker, PPKChecker, ParsedTable, StructureChecker, TextChecker, aggregate_review,
)
from .units import (
    DocumentText, KIND_FIGURE_CAPTION, KIND_FOOTNOTE, KIND_HEADING, KIND_PARAGRAPH, KIND_TABLE_CAPTION,
    KIND_TABLE_ROW, PAUSE_PUNCT, TextUnit, _assign_sections, _classify_block,
)

# Each direction runs once on the same ordered units, including cross-page context.
DIRECTIONS = ("AI02", "AI03", "AI04", "AI05", "AI06", "AI10", "AI11", "AI12", "AI13")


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
        if loc.kind == LOCATOR_PAGE_LINE and loc.zone != "figure" and loc.excerpt.strip():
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
    units = []
    for loc in index.units:
        if loc.kind not in (LOCATOR_SECTION_PARA, LOCATOR_FIGURE, LOCATOR_FOOTNOTE):
            continue
        if loc.zone == "figure" or not loc.excerpt.strip():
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
            kind = KIND_HEADING
        units.append(_unit(loc, loc.sectionNo or 1, line or 1, kind=kind))
    return units


def _add_tables(data, index, units, positions):
    """Run sums on structured cells and retain rows for logical/clinical checks."""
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
    if index.format == "docx":
        tables = ((0, t) for t in data["tables"])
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
            caption=caption.text if caption else tab.get("caption") or f"表 {number}",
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
                units.append(unit)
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
        figures = [f for p in data.get("pages",[]) for f in p.get("figures",[])]
        if index.format == "docx":
            figures = data.get("figures",[])
        self.chart_scales = {
            str(f.get("figureLabel") or f.get("figureNo")):f["visual"]["scale"]
            for f in figures if (f.get("visual") or {}).get("scale")
        }
        self.tables = _add_tables(data, index, units, positions)
        self.table_positions = positions
        self.row_cells = defaultdict(list)
        self.ratio_columns = {}
        for table in self.tables:
            if columns := _ratio_columns(table.header):
                self.ratio_columns[table.page, table.source_table_no] = columns["ratio"]
        for loc in index.units:
            if loc.kind == LOCATOR_TABLE_CELL:
                self.row_cells[loc.pageNo, loc.tableNo, loc.row].append(loc)
        # A native footnote on a caption follows the table it qualifies.
        units.sort(key=lambda u: (u.page, u.line_start, u.kind == KIND_FOOTNOTE))
        self.doc = DocumentText(units=units, page_count=data["totalPageCount"])
        self.input_limited = any(cov.get("restrictedPages") or cov.get("restrictedUnits") or
                                 cov.get("restricted") or cov.get("restrictedPageCount")
                                 for cov in (index.coverage, task.get("coverage", {})))
        _assign_sections(self.doc)
        if task["format"] == "pdf":
            uncertain = {u.text for u in units if u.kind == KIND_HEADING
                         and re.match(r"^\d{3}\s+",u.text)
                         and (anchor := index.get_unit(u.unit_id)) and anchor.source=="ocr"}
            for u in units:
                if u.section in uncertain:
                    u.section = re.sub(r"^\d+\s+", "", u.section)
        self.prose = {u.unit_id: u for u in units if u.kind == KIND_PARAGRAPH}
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
        self.discipline = identify_report_type(self.doc)
        kind = self.discipline.report_types[0] if self.discipline.report_types else "general"
        label = {"mixed":"PPK 与 PBPK 联合审查","ppk":"群体药代动力学（PPK）",
                 "pbpk":"生理药代动力学（PBPK）","clinical":"临床试验与临床药理",
                 "general":"通用报告"}[kind]
        task["coverage"]["discipline"] = {
            "kind":kind,"label":label,
            "assignments":[{"section":s.section, "page":s.page, "locationId":s.unit_id,
                            "skills":s.skills,"evidence":s.evidence}
                           for s in self.discipline.skill_assignments],
        }
        if task["format"] == "pdf" and task.get("pdfVision") is True:
            from .pdf_review import PDFReview
            self.vision = PDFReview(self, task, data)
        save_locator_index(store, project, index)

    def run(self, direction, previous):
        return extend_receipt(self, direction, self._base_check(direction, previous))

    def _base_check(self, direction, previous):
        if direction == "AI02" and self.dispatcher is not None:
            from .chapters import run_text_chapters
            return run_text_chapters(self.doc, self.dispatcher).to_dict()
        if direction == "AI12":
            return GuidelineGapChecker(report_types=tuple(self.discipline.report_types)).check(self.doc).to_dict()
        if direction == "AI10":
            return PPKChecker(tables=self.tables).check(self.doc).to_dict()
        if direction == "AI13":
            from .table_reuse import check_table_reuse
            from .figure_reuse import check_figure_reuse
            table = check_table_reuse(self.doc, self.tables)
            figures = check_figure_reuse(self.doc, self.query.index, self.snapshot)
            table.findings.extend(figures.findings)
            table.restricted_gaps.extend(figures.restricted_gaps)
            table.notes.extend(figures.notes)
            return table.to_dict()
        if direction == "AI06":
            previous_num = previous.get("AI04", {})
            numeric = CheckResult("AI04", findings=previous_num.get("findings", []))
            checker = LogicChecker(upstream_ai04_findings=numeric, tables=self.tables or None,
                                   upstream_ai05_notes=previous.get("AI05", {}).get("notes", []))
        elif direction == "AI04":
            checker = NumericChecker(tables=self.tables or None)
        elif direction == "AI05":
            from .figure_reuse import check_chart_turns
            checked = FigureChecker(index_json_path=str(self.path)).check(self.doc)
            visual = check_chart_turns(self.doc, self.query.index, self.snapshot, checked.findings,
                                       self.chart_scales)
            for note in visual.notes:
                if "已定位单系列" in note:
                    label = note.split(" 已定位", 1)[0]
                    checked.notes = [x for x in checked.notes if not x.startswith(f"图形核查受限：{label}（")]
            checked.notes.extend(visual.notes)
            checked.findings.extend(visual.findings)
            checked.restricted_gaps.extend(visual.restricted_gaps)
            return checked.to_dict()
        else:
            checker = {"AI02": TextChecker, "AI03": StructureChecker,
                       "AI11": PBPKChecker}[direction]()
        return checker.check(self.doc).to_dict()

    def _attach_location(self, source):
        original = source.get("unitId") or source.get("locationId", "")
        loc = self.query.index.get_unit(original)
        if loc and loc.kind == "material":
            for key in ("page","line","section","pageNo","lineNo"):
                source.pop(key,None)
            source.update(locationId=loc.locationId, materialPath=loc.materialPath,
                          materialPosition=loc.materialPosition, locator="material")
            source["positionText"] = format_location(source)
            return
        paragraph = self.prose.get(original)
        if paragraph and original in self.line_spans:
            # Numeric and spelling rules provide offsets within the entire
            # joined paragraph. Highlight the line containing the cited token.
            offset = source.get("offset")
            quote = source.get("excerpt", "")
            if offset is None and (value := re.search(r"=\s*(-?\d[\d,]*(?:\.\d+)?)",source.get("note",""))):
                # A wrapped paragraph can contain several numbers. The
                # checker names the specific value being disputed in note.
                matches = [number.start() for number in re.finditer(
                    r"(?<![\d.])-?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?(?![\d.])",paragraph.text)
                    if number.group().replace(",","") == value[1].replace(",","")]
                if len(matches) == 1:
                    offset = matches[0]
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
        # AI06 describes a table counterexample as a series. Locate its unique
        # matching source row, rather than assigning the page of the conclusion.
        if not loc and source.get("note", "").startswith("反例系列="):
            series = source["note"].split("=", 1)[1]
            values = re.findall(r"\d+(?:\.\d+)?", source["excerpt"].replace(",", ""))
            matches = [unit for unit in self.doc.units if unit.kind == KIND_TABLE_ROW
                       and unit.text.split("  ")[0] == series
                       and all(v in unit.text.replace(",", "") for v in values[1::2])]
            if len(matches) == 1:
                loc = self.query.index.get_unit(matches[0].unit_id)
                source.update(unitId=loc.locationId, excerpt=matches[0].text)
        if not loc:
            return
        if loc.kind == LOCATOR_TABLE_CELL and source.get("locator") != "table_cell":
            loc = self._evidence_cell(loc, source)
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
            if loc.tableLabel:
                source["tableLabel"] = loc.tableLabel
            if loc.kind == LOCATOR_TABLE_CELL:
                source.update(row=loc.row, col=loc.col)
                source.update(self.query.cell_labels(loc))
            if loc.pageNo and (pos := self.table_positions.get((loc.pageNo,loc.tableNo))):
                source["indexLineNo"] = pos
        if loc.figureNo:
            source["figureNo"] = loc.figureNo
            if loc.figureLabel:
                source["figureLabel"] = loc.figureLabel
        if loc.footnoteNo:
            source["footnoteNo"] = loc.footnoteNo
        source["positionText"] = format_location(source)

    def _evidence_cell(self, loc, source):
        """Resolve a row-based finding to its value cell where unambiguous."""
        cells = self.row_cells[loc.pageNo, loc.tableNo, loc.row]
        note = source.get("note", "")
        if loc.col == 0 and re.search(r"(?:场景|情景)\s*S\d+|^正文[：:]",note,re.I):
            statuses = [cell for cell in cells if cell.col and
                        re.fullmatch(r"(?:已)?(?:未执行|完成|执行|未通过|不通过|通过|failed|passed)",
                                     cell.excerpt.strip(),re.I)]
            if len(statuses)==1:
                return statuses[0]
        if note.startswith("反例系列="):
            return cells[-1]
        if note == "比值定义" or note.startswith("比值="):
            # 比值可能恰好等于区间下限或预测值，须按同表表头选列。
            ratio_col = self.ratio_columns.get((loc.pageNo or loc.sectionNo, loc.tableNo))
            if ratio_col is not None:
                return next((cell for cell in cells if cell.col == ratio_col), loc)
        if note.startswith("触发原文："):
            definition = next((gap for gap in GAP_DEFINITIONS
                               if note == f"触发原文：{gap.name}"), None)
            if definition:
                triggers = [c for c in cells if definition.trigger_re.search(c.excerpt)]
                if len(triggers) == 1 and triggers[0] != loc:
                    return triggers[0]
        # Numeric and clinical checkers put the quoted value in the note.
        value = re.search(r"=\s*(-?\d[\d,]*(?:\.\d+)?)", note)
        if value:
            target = float(value.group(1).replace(",", ""))
            matches = []
            for cell in cells:
                number = re.match(r"-?\d+(?:\.\d+)?(?![.\d]|\s*[-—–~～至])", cell.excerpt.replace(",", ""))
                if number and float(number.group()) == target:
                    matches.append(cell)
            if len(matches) == 1:
                return matches[0]
        if re.search(r"\bBLO?Q\b|低于定量下限", loc.excerpt, re.I):
            counts = [c for c in cells if re.fullmatch(r"\d[\d,]*\s*条?", c.excerpt)]
            if len(counts) == 1:
                return counts[0]
        return loc

    def aggregate(self, results, coverage):
        results = expand_receipts(results)
        if self.materials:
            results.append(self.materials.local.to_dict())
            from .material_gaps import reconcile
            results = reconcile(self.materials, results)
            self.materials.restore_anchors(results)
            coverage["materials"] = self.materials.stats
        if self.vision:
            self.vision.reconcile_local_gaps(results)
        for result in results:
            for finding in result.get("findings", []):
                if self.query.index.format == "docx":
                    # Rules use page as the logical section for structural DOCX.
                    def section_label(match):
                        title = self.section_titles.get(int(match[1]))
                        return f"「{title}」" if title else "本稿"
                    finding["reason"] = re.sub(r"第 (\d+) 页",section_label,finding["reason"])
                for source in [finding["source"], *finding.get("related", [])]:
                    self._attach_location(source)
        summary = aggregate_review(results, coverage=coverage, locator_query=self.query)
        summary["coverage"]["reviewSkills"] = summarize(results, summary["coverage"])
        return summary
