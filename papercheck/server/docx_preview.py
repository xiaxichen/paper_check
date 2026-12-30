"""Create a stable text preview of DOCX without starting Word or following links.

The review layout has its own numbered pages and lines. It never guesses the
page number in the author's word processor. Rows, notes, explicit page breaks
and repeated table header lines retain the same coordinates after reopening.
"""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
from unicodedata import east_asian_width
from zipfile import ZipFile

from lxml import etree

from .store import atomic_write_json, read_json

_COLS = 84
_LINES = 38
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _page_breaks(path: Path):
    """Return paragraph number and character offset for explicit breaks only."""
    with ZipFile(path) as pkg, pkg.open("word/document.xml") as xml:
        tree = etree.parse(xml, etree.XMLParser(resolve_entities=False, no_network=True))
    starts = defaultdict(set)
    body = tree.find(_W + "body")
    if body is None:
        return starts
    for number, para in enumerate(body.findall(_W+"p"),1):
        before = para.find(_W+"pPr/"+_W+"pageBreakBefore")
        if before is not None and before.get(_W+"val") not in ("false","0","off"):
            starts[number].add(0)
        pos = 0
        for node in para.iter():
            if node.tag == _W+"t":
                pos += len(node.text or "")
            elif node.tag == _W+"br" and node.get(_W+"type") == "page":
                starts[number].add(pos)
            elif node.tag in (_W+"br", _W+"tab"):
                pos += 1
    return starts


def _wrap(text):
    start = width = 0
    for i, char in enumerate(text):
        step = 2 if east_asian_width(char) in ("F","W") else 1
        if width + step > _COLS or char == "\n":
            if i > start:
                yield start, text[start:i]
            start, width = (i + 1 if char == "\n" else i), 0
        if char != "\n":
            width += step
    if start < len(text):
        yield start, text[start:]


class _Layout:
    def __init__(self):
        self.pages = [[]]

    def new_page(self):
        if self.pages[-1]:
            self.pages.append([])

    def add(self, content, anchors=(), kind="paragraph", header=None, row_no=None):
        for start, line in _wrap(content):
            if len(self.pages[-1]) >= _LINES:
                self.new_page()
                if header:
                    # Do not assign new coordinates or findings to repeated headings.
                    self.add(header, kind="continued-header")
            point = {"page": len(self.pages), "line": len(self.pages[-1])+1}
            self.pages[-1].append({"text": line, "kind": kind, "row": row_no})
            for anchor in anchors:
                if anchor.preview is None:
                    anchor.preview = dict(point)
                elif anchor.preview["page"] == point["page"]:
                    anchor.preview["endLine"] = point["line"]
                else:
                    anchor.preview.update(endPage=point["page"], endLine=point["line"])


def build_fixed_preview(cache_dir: Path, path: Path, data: dict, index):
    """Materialize once per snapshot. No document content leaves the project."""
    from .word_tables import reading_order
    table_version = data.get("coverage",{}).get("wordTablesVersion",1)
    target = cache_dir / "review-layout"
    target.mkdir(parents=True, exist_ok=True)
    marker = target / "index.json"
    if marker.is_file():
        layout = read_json(marker)
        if (layout.get("hash") == index.snapshotSha256 and
                layout.get("wordTablesVersion",1) == table_version and
                layout.get("version") == index.documentVersion and
                all((target / f"{i}.json").is_file() for i in range(1, layout["count"] + 1))):
            for loc in index.units:
                loc.preview = None if getattr(loc, "figureBlock", 0) else layout["anchors"].get(loc.locationId)
            return layout["count"]

    layout = _Layout()
    at = defaultdict(list)
    notes = defaultdict(list)
    rows = defaultdict(list)
    table_ids = defaultdict(list)
    tables = defaultdict(list)
    sections = {s["sectionNo"]:s["paragraphRange"][0] for s in data["sections"] if s["level"]}
    for u in index.units:
        if getattr(u, "figureBlock", 0):
            # Image text has its own verified bounding box. Its paragraph may
            # contain unrelated prose, which gets its own text anchor below.
            u.preview = None
            continue
        if u.kind == "table_cell":
            rows[u.tableNo, u.row].append(u)
        elif u.kind == "table_region":
            table_ids[u.tableNo].append(u)
        elif u.kind == "footnote":
            notes[u.paragraphNo].append(u)
        elif u.paragraphNo:
            at[u.paragraphNo].append(u)
        elif u.kind == "section_para" and u.sectionNo in sections:
            at[sections[u.sectionNo]].append(u)
    for table in data["tables"]:
        tables[table.get("afterParagraphNo",0)].append(table)
    starts = _page_breaks(path)
    for para in [{"paragraphNo":0,"text":""}, *data["paragraphs"]]:
        number = para["paragraphNo"]
        text = para["text"]
        cuts = sorted(starts.get(number,[]))
        prev = 0
        for end in cuts:
            layout.add(text[prev:end].strip(), at[number])
            layout.new_page()
            prev = end
        layout.add(text[prev:].strip(), at[number])
        headers = {}
        for table,row in reading_order(tables[number]):
            table_no = table["tableNo"]
            cells = table["data"][row]
            line = "  │  ".join(str(c or "") for c in cells)
            anchors = list(rows[table_no,row])
            if not row:
                if table.get("tablePath"):
                    layout.add(table["tablePath"],kind="table-path")
                anchors += table_ids[table_no]
            layout.add(line, anchors, "row" if row else "header", headers.get(table_no), row+1)
            if not row:
                headers[table_no] = line
        for u in notes[number]:
            layout.add(f"脚注 {u.footnoteNo}  {u.excerpt}", [u], "note")
    if not layout.pages[-1] and len(layout.pages)>1:
        layout.pages.pop()
    for number, lines in enumerate(layout.pages,1):
        atomic_write_json(target / f"{number}.json", {
            "version": index.documentVersion, "page": number,
            "count": len(layout.pages), "lines": lines,
        })
    atomic_write_json(marker, {
        "hash": index.snapshotSha256, "version": index.documentVersion,
        "wordTablesVersion":table_version,
        "count": len(layout.pages),
        "anchors": {u.locationId:u.preview for u in index.units if u.preview},
    })
    return len(layout.pages)
