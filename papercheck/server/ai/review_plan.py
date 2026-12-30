"""Build a stable, content-independent plan over every authorized fragment."""
from __future__ import annotations

import json
from dataclasses import dataclass

from .chapters import fingerprint
from .language import visible_terms
from .units import KIND_HEADING, TextUnit


def size(value):
    # Conservative token estimate for an unknown tokenizer, including JSON escapes.
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())


@dataclass
class Source:
    key: str
    unit: TextUnit
    location: str
    origin: str
    cells: dict
    header: str = ""
    title: str = ""
    # A location for the prompt, assigned before the review begins. This
    # carries no filename, system path, result id or model-provided text.
    marker: str = ""
    addresses: dict | None = None


def _physical_line(page, start, end):
    return (f"第 {page} 页第 {start} 行" if start == end else
            f"第 {page} 页第 {start}–{end} 行")


def _main_marker(pipe, unit, location):
    """Prefer actual coordinates. A visual block/OCR sequence is not a PDF line."""
    locator = pipe.query.index.get_unit(unit.unit_id)
    if not locator or pipe.query.index.format != "pdf":
        return location
    if unit.unit_id.startswith("loc-pdf-visual-"):
        return f"第 {unit.page} 页 · " + getattr(unit, "visual_position","页图转录")
    if unit.table_key:
        return location
    if (locator.lineNumberReliable and locator.source not in ("ocr","vision")
            and locator.zone != "figure" and locator.lineNo > 0 and unit.line_start==locator.lineNo):
        return _physical_line(unit.page,unit.line_start,unit.line_end)
    return f"第 {unit.page} 页 · 图内文字" if locator.zone == "figure" else f"第 {unit.page} 页"


@dataclass(frozen=True)
class Target:
    key: str
    group: str
    refs: tuple[str, ...]
    # Supplemental opinion targets share the existing synthesis wire schema.
    # Their corresponding priorFindings have the same order as targets.
    prior_id: str = ""
    prior_size: int = 0

    def wire(self):
        return {"id": self.key, "kind": self.group, "refs": list(self.refs)}


def _main_cells(unit):
    return {unit.cell_positions[key][1] + 1: (key, value)
            for key, value in unit.cells if key in unit.cell_positions}


def _cell_ranges(unit, cells, material=None):
    """Offsets in the delivered row, not in the independently indexed cell.

    The label before an attached workbook value can itself contain digits.
    Walk the serialized fields, never bind a value to that label.
    """
    if material:
        from ..material_read import rendered_cell_ranges
        headings=material.get("headers",{})
        titles={uid:(headings.get(col) or headings.get(str(col)) or "")
                for col,(uid,_) in cells.items()}
        return rendered_cell_ranges(unit.text,list(cells.values()),titles)
    spans = {}
    cursor = 0
    for _,(uid,value) in sorted(cells.items()):
        start=unit.text.find(value,cursor)
        if start<0:
            continue
        cursor=start+len(value)
        spans[uid]=(start,cursor)
    return spans


def _verified_row(unit, cells):
    """Authorize whole-row navigation only when every character is accounted for.

    Blank physical cells in Word/PDF contribute their normal two-space
    delimiter. A generated heading=value is never an original row quotation.
    """
    if not unit.table_key or len(cells)<2 or len(cells)!=len(unit.cells):
        return {}
    material=unit.kind=="material"
    cursor=0
    previous=0
    physical_row=None
    ordered={}
    for col,(uid,value) in sorted(cells.items()):
        address=unit.cell_positions.get(uid)
        if (not address or not value.strip() or col<=previous or address[1]!=col-1 or
                uid not in unit.cell_ranges or physical_row is not None and physical_row!=address[0]):
            return {}
        physical_row=address[0]
        left,right=unit.cell_ranges[uid]
        gap=(" | " if previous else "") if material else "  "*(col-previous if previous else col-1)
        if (unit.text[cursor:left]!=gap or unit.text[left:right]!=value or
                left<cursor or right-left!=len(value)):
            return {}
        cursor=right
        previous=col
        ordered[col]=(uid,value)
    tail=unit.text[cursor:]
    if tail and (material or tail.strip(" ") or len(tail)%2):
        return {}
    return ordered


class Plan:
    def __init__(self, pipe, task, scope, capacity, output):
        from ..source_coverage import reconcile
        self.scope = scope
        mapped = reconcile(scope, pipe)
        locations = {entry["id"]: entry["location"] for f in scope["files"] for entry in f["items"]}
        self.sources = {}
        self.targets = []
        self.fragments = {}
        self.parts = {}
        self.neighbors = {}
        self.format = pipe.query.index.format
        self.offsets = {}
        self.extra_parts = {}
        self.capacity = capacity
        self.output = output
        headers = {}
        title = ""
        units = pipe.doc.units
        for u in units:
            if u.unread or not u.text.strip():
                continue
            key = f"U{len(self.sources)+1}"
            raw = mapped.get(u.unit_id, "")
            if raw not in locations:
                continue
            if u.kind == KIND_HEADING:
                title = key
            location = locations.get(raw) or f"第 {u.page} 页 · 第 {u.line_start} 行"
            anchor = pipe.query.index.get_unit(u.unit_id)
            u.source_section = getattr(anchor, "sectionNo", 0) or 0
            u.source_page = (u.page if self.format=="pdf" else
                             (getattr(anchor,"preview",None) or {}).get("page",0))
            if u.table_key and "内表" not in location:
                row = anchor.row
                location = (f"第 {u.page} 页 · " if u.table_key[0] else "") + f"表 {u.table_key[1]} 第 {row+1} 行"
            if getattr(u, "figure_source", ""):
                axis = {"x": "横轴", "y": "纵轴"}.get(getattr(u, "figure_axis", ""), "")
                label = getattr(u, "figure_label", "")
                if block := getattr(u,"figure_block",0):
                    location = location.partition(" · 图内文字")[0]
                    if label:
                        location += f" · 图 {label}{axis}"
                    location += f" · 图内文字块 {block}"
                else:
                    location += " · " + (f"图 {label}" if label else "图形") + axis
            if u.unit_id.startswith("loc-pdf-visual-"):
                location += " · " + getattr(u, "visual_position", "页图转录")
            head = headers.setdefault(u.table_key, key) if u.table_key else ""
            physical = _main_cells(u)
            u.cell_ranges = _cell_ranges(u,physical)
            addresses = {col: f"R{u.cell_positions[uid][0]+1}C{col}" for col,(uid,_) in physical.items()}
            self.sources[key] = Source(key, u, location, raw, physical, head, title,
                                       _main_marker(pipe,u,location), addresses)
        self.main = list(self.sources)
        sheets, by_location = {}, {}
        if pipe.materials:
            for rid, (path, row) in pipe.materials.row_map.items():
                key = f"M{rid[0]}R{rid[1]+1}"
                if row["sourceId"] not in locations:
                    continue
                cells = {c["column"]: (pipe.materials._anchor(rid, c["location"]), c["value"])
                         for c in row.get("cells", []) if c["value"]}
                sheet = (rid[0], row["location"].rpartition("!")[0] or row["location"].rpartition(" 第 ")[0])
                table = (-rid[0], sheets.setdefault(sheet, len(sheets)+1)) if cells else None
                by_location[rid[0], row["location"]] = key
                head = by_location.get((rid[0], row.get("headerLocation")))
                head = head or (headers.setdefault(table, key) if table else "")
                unit = TextUnit(pipe.materials._anchor(rid), 0, 0, 0, "material", row["text"],
                    cells=tuple(cells.values()), table_key=table,
                    cell_positions={v[0]: (0 if head == key else rid[1]+1, k-1) for k, v in cells.items()})
                unit.material_header_id = head
                if row.get("source")=="ocr":
                    unit.material_source="ocr"
                    unit.source_page=row.get("pageNo",0)
                    unit.ocr_confidence=row.get("confidence")
                unit.cell_ranges = _cell_ranges(unit,cells,row)
                if getattr(pipe.doc, "term_index", None):
                    unit.term_ranges = pipe.doc.term_index.ranges(unit.text)
                self.sources[key] = Source(key, unit, path + " · " + row["location"],
                                           row.get("sourceId", ""), cells, head,
                                           marker=row["location"], addresses={
                                               c["column"]:c["location"].rsplit("!",1)[-1]
                                               for c in row.get("cells",[]) if c["column"] in cells
                                               and "!" in c["location"]})
        # Prefer intact lines. Keep room for paired evidence and repeated structure.
        width = max(256, capacity // 4)
        keys = list(self.sources)
        for i, (key, source) in enumerate(self.sources.items()):
            self.neighbors[key] = [keys[j] for j in (i - 1, i + 1) if 0 <= j < len(keys)
                                   and keys[j].partition("R")[0] == key.partition("R")[0]] if key.startswith("M") else [
                                       keys[j] for j in (i - 1, i + 1) if 0 <= j < len(keys) and keys[j].startswith("U")]
            text = source.unit.text
            chunks = [text] if size(text) + 150 <= width else self._split(text, max(256, width-150))
            self.parts[key] = []
            if len(chunks)==1 and source.cells:
                source.unit.row_cells=_verified_row(source.unit,source.cells)
            source.unit.fragment_ranges = {}
            offset = 0
            for j, chunk in enumerate(chunks, 1):
                part = key if len(chunks) == 1 else f"{key}P{j}"
                self.parts[key].append(part)
                self.fragments[part] = (source.unit, chunk)
                source.unit.fragment_ranges[part] = (offset,offset+len(chunk))
                self.offsets[part] = offset
                offset += len(chunk)
                self.targets.append(Target(part, "main" if key.startswith("U") else "material", (part,)))
        self.main_parts = tuple(p for k in self.main for p in self.parts[k])
        self.material_parts = tuple(p for k in keys if k.startswith("M") for p in self.parts[k])
        # The model selects the counterpart in the manuscript, with access to its
        # prior receipts and lookup tool. The software pairs no fields or values.
        for part in self.material_parts:
            self.targets.append(Target("R" + part[1:].replace("R", "_"), "relation", (part,)))
        self._synthesis()

    @staticmethod
    def _split(text, width):
        chunks = []
        while text:
            hi, lo = min(width, len(text)), 1
            while lo < hi:
                mid = (hi + lo + 1)//2
                if size(text[:mid]) > width:
                    hi = mid - 1
                else:
                    lo = mid
            end = lo
            if end < len(text):
                stop = max(text.rfind(ch, end//2, end) for ch in ("。", "\n", "；", "  ", "，"))
                if stop >= 0:
                    end = stop + 1
            chunks.append(text[:end])
            text = text[end:]
        return chunks

    def _synthesis(self):
        """Schedule each fragment once for synthesis, with the two ends together.

        Fill from the end so the final, whole-report review can see the
        opening and closing passages. Every other window has its own sources.
        Cross-window context is selected by the model or requested by ID.
        """
        if not self.main_parts:
            return
        edges = list(dict.fromkeys((self.main_parts[0], self.main_parts[-1])))
        order = {p: i for i, p in enumerate(self.main_parts)}
        # Freeze logical groups for resume/repair of 3033 rounds. The actual
        # transport planner accounts for the full marked payload on each call.
        costs = {p: size(self.row(p, marked=False)) + 30 for p in self.main_parts}
        windows, current = [], edges
        used = sum(costs[k] for k in current)
        limit = min(12, max(3, int((self.output * .7-32) // 52)))
        for part in reversed(self.main_parts[1:-1]):
            if len(current) >= limit or current and used + costs[part] > self.capacity * .74:
                windows.append(current)
                current, used = [], 0
            current.append(part)
            used += costs[part]
        windows.append(current)
        for i, parts in enumerate(reversed(windows), 1):
            name = "S1" if len(windows) == 1 else f"S1P{10000 + i}"
            self.targets.append(Target(name, "synthesis", tuple(sorted(parts, key=order.get))))

    def marker(self, part):
        key = part.partition("P")[0]
        src = self.sources[key]
        label = src.marker
        if key != part:
            start = self.offsets[part]
            end = start + len(self.fragments[part][1])
            label += f" · 第 {start+1}–{end} 字符"
        return label

    def row(self, part, *, marked=True):
        key = part.partition("P")[0]
        source = self.sources[key]
        unit, text = self.fragments[part]
        row = {"id": part, "text": text, "kind": unit.kind}
        if terms := visible_terms(unit, text):
            row["terms"] = terms
        if key.startswith("M"):
            row["file"] = key.partition("R")[0]
            row["position"] = source.location.rsplit(" · ", 1)[-1]
            if getattr(unit,"material_source","")=="ocr":
                row.update(source="ocr",lineNumberReliable=False)
                if unit.source_page:
                    row["page"] = unit.source_page
                if getattr(unit, "ocr_confidence", None) is not None:
                    row["confidence"] = unit.ocr_confidence
        elif self.format == "pdf":
            row["page"] = unit.page
            if unit.unit_id.startswith("loc-pdf-visual-"):
                row.update(source="vision", position=getattr(unit, "visual_position", "页图转录"))
        else:
            row["position"] = source.location
        if getattr(unit, "figure_source", ""):
            row.update(source=unit.figure_source, figureLabel=getattr(unit, "figure_label", ""),
                       axis=getattr(unit, "figure_axis", ""))
            if block := getattr(unit,"figure_block",0):
                row.update(figureBlock=block, lineNumberReliable=False)
                if unit.figure_confidence is not None:
                    row["confidence"]=unit.figure_confidence
        if key != part:
            row.update(origin=key, offset=self.offsets[part], length=len(unit.text))
            if part in self.extra_parts:
                row.update(self.extra_parts[part])
            else:
                row.update(part=int(part.partition("P")[2]), parts=len(self.parts[key]))
        if unit.table_key:
            row.update(table=list(unit.table_key), columns=sorted(source.cells))
            if source.header:
                row["headerId"]=self.parts[source.header][0]
            if key==part:
                # Relabel only literal, already authorized cell text; never send hidden columns,
                # an adjacent fragment, an OS path or cached formulas as extra context.
                cells={str(col):value for col,(_,value) in source.cells.items()
                       if value and value in text and len(value)<=140}
                if cells:
                    row["cellQuotes"]=cells
            if key != part and source.cells:
                # Physical column and character position within a split cell.
                start = self.offsets[part]
                end = start + len(text)
                spans = []
                for col, (uid, value) in sorted(source.cells.items()):
                    if uid not in unit.cell_ranges:
                        continue
                    pos,cursor = unit.cell_ranges[uid]
                    if start < cursor and pos < end:
                        spans.append([col, max(0, start-pos), min(end, cursor)-pos])
                if spans or marked:
                    row["cellSpans"] = spans
                    row["columns"] = [s[0] for s in spans]
        if marked:
            row["position"] = self.marker(part)
            if source.addresses:
                addresses = {str(c):source.addresses[c] for c in row.get("columns",())
                             if c in source.addresses}
                if addresses:
                    row["cellAddresses"] = addresses
        return row

    def background(self, refs, *, adjacent=True):
        """Structural headers and neighbouring text only, without keyword scoring."""
        structural, nearby = [], []
        for part in refs:
            key = part.partition("P")[0]
            src = self.sources[key]
            structural.extend((src.header, src.title))
            if adjacent:
                nearby.extend(self.neighbors[key])
        yield from dict.fromkeys(self.parts[k][0] for k in structural if k)
        yield from dict.fromkeys(self.parts[k][0] for k in nearby)

    def subdivide(self, target):
        """Bisect a single rejected target without changing adjacent receipts."""
        children = [[], []]
        if not any(len(self.fragments[k][1]) > 256 for k in target.refs):
            return []
        for key in target.refs:
            unit, text = self.fragments[key]
            if len(text) <= 256:
                for refs in children:
                    refs.append(key)
                continue
            origin = key.partition("P")[0]
            mid = len(text)//2
            for index, fragment in enumerate((text[:mid], text[mid:])):
                part = f"{origin}P{len(self.fragments)+1}"
                self.fragments[part] = (unit, fragment)
                self.offsets[part] = self.offsets[key] + (mid if index else 0)
                unit.fragment_ranges[part] = (self.offsets[part], self.offsets[part]+len(fragment))
                self.extra_parts[part] = dict(parent=key, part=index+1, parts=2)
                children[index].append(part)
        prefix = target.key.partition("P")[0]
        if target.group in ("main", "material"):
            return [Target(refs[0], target.group, tuple(refs)) for refs in children]
        return [Target(f"{prefix}P{len(self.fragments)*2+i}", target.group, tuple(refs))
                for i, refs in enumerate(children)]

    def identity(self):
        return fingerprint([[k, s.origin, s.location, s.unit.text, sorted((n, v[1]) for n, v in s.cells.items())]
                            for k, s in self.sources.items()])
