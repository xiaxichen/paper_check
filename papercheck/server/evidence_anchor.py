"""Bind excerpts to verified coordinates, never to an arbitrary matching sentence."""
from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re
import unicodedata

from .office_snapshot import _verify_word_anchor


def require(ok):
    if not ok:
        raise ValueError("这处定位与本轮原文不符。")


def _intact(text, start, excerpt):
    if excerpt == text or not any(c.isdigit() for c in excerpt):
        return True
    from .ai.semantic import _intact_occurrence
    return _intact_occurrence(excerpt.strip(), text, start+len(excerpt)-len(excerpt.lstrip()))


def _legacy_issue_window(text,start,end,offset):
    """Recover a known 120-character punctuation window without citing a partial value.

    The old writer selected the first copy of a 20-character neighborhood
    around the issue, then moved 40 characters back. Require the exact same
    position and only expand to nearby word boundaries in this one paragraph.
    """
    if (type(offset) is not int or end-start!=120 or offset!=start+50
            or not unicodedata.category(text[offset]).startswith("P")
            or text.find(text[offset-10:offset+10])!=offset-10):
        return None
    def boundary(ch):
        return ch.isspace() or ch in "，。；：！？、（）【】《》"
    left,right = start,end
    while left and start-left<50 and not boundary(text[left-1]):
        left-=1
    while right<len(text) and right-end<50 and not boundary(text[right]):
        right+=1
    return (left,right) if _intact(text,left,text[left:right]) else None


def quote_span(text, ref, *, legacy):
    """Return an exact, unambiguous source slice. Legacy display dots are not source."""
    quote = ref.get("excerpt") or ref.get("content")
    if not isinstance(quote, str) or not quote.strip():
        return None
    offset = ref.get("offset")
    if quote in text:
        if type(offset) is int and offset >= 0 and text.startswith(quote, offset):
            start = offset
        else:
            start = text.index(quote)
            if text.find(quote, start + 1) >= 0:
                return None
            if offset is not None and (not legacy or type(offset) is not int or
                                       not start <= offset < start+len(quote)):
                return None
        if not _intact(text,start,quote):
            return None
        return start, start + len(quote)
    if not legacy or not (quote.startswith("…") or quote.endswith("…")):
        return None
    # Older language checks stored the issue offset, not the beginning of the
    # clipped excerpt. Only peel one actual display marker from either edge.
    snippet = quote.removeprefix("…").removesuffix("…")
    if not snippet.strip() or len(snippet) >= len(text):
        return None
    start = text.find(snippet)
    end = start + len(snippet)
    if start < 0 or text.find(snippet, start + 1) >= 0:
        return None
    if (not quote.startswith("…") and start) or (not quote.endswith("…") and end != len(text)):
        return None
    if offset is not None and (type(offset) is not int or not start <= offset < end):
        return None
    if _intact(text,start,snippet):
        return start,end
    if (quote.startswith("…") and quote.endswith("…") and
            str(ref.get("locationId","")).startswith("loc-docx-para-")):
        return _legacy_issue_window(text,start,end,offset)
    return None


class Anchors:
    """Only rows independently confirmed by the parse or page record enter a group."""
    def __init__(self, task, data, folder: Path):
        self.task = task
        self.word = task["format"] == "docx"
        self.folder = folder
        self.data = data
        self.tables = {}
        self.raw_lines = {}
        self.lines = {}
        self.cells = defaultdict(dict)
        self.ordinal = {}
        self.visual = {}
        self.vision_blocks = {}
        self.word_visuals = {}
        self.vision_hashes = {d["page"]: d["recordHash"] for d in
                              (task.get("coverage",{}).get("pdfVision") or {}).get("details",[])
                              if d.get("page") and d.get("recordHash")}
        if self.word:
            self.tables = {(0, t["tableNo"]): t for t in data["tables"]}
        else:
            for p in data["pages"]:
                page = p["pageNo"]
                self.raw_lines.update({(page,r["lineNo"]): r for r in p.get("textLines",[])})
                self.tables.update({(page,t["tableNo"]): t for t in p.get("tables",[])})

    def verify(self, unit, loc):
        require(loc.found and unit.documentVersion == self.task["documentVersion"])
        if self.word:
            valid = self._word(unit,loc)
        else:
            valid = self._pdf(unit)
        if valid and unit.kind == "table_cell":
            self.cells[unit.pageNo,unit.tableNo,unit.row][unit.col] = unit.excerpt
        return valid

    def _word_visual(self, unit):
        from .word_images import line_matches, placed_image, verified
        fig = placed_image(self.data, unit)
        key = (unit.figureNo, unit.paragraphNo)
        if key not in self.word_visuals:
            self.word_visuals[key] = verified(self.data, fig, self.task)
        visual = self.word_visuals[key]
        require(line_matches(visual, unit))
        return visual

    def word_image(self, unit):
        from .word_images import read_preview
        return read_preview(self.folder, unit.figureNo, self._word_visual(unit))

    def _word(self, u, loc):
        if u.kind in ("section_para","table_cell"):
            if not _verify_word_anchor(self.data,loc):
                return False
            if u.kind == "section_para":
                para = loc.detail["paragraphNo"]
                require(self.data["paragraphs"][para-1]["sectionNo"] == u.sectionNo)
                if u.sectionHeading:
                    require(u.sectionNo>0 and u.sectionHeading==self.data["sections"][u.sectionNo-1]["heading"])
                self.ordinal[u.locationId] = para
            else:
                require(not u.pageNo)
            return True
        if u.kind == "table_region":
            table = self.tables[0,u.tableNo]
            require(u.locationId == f"loc-docx-tbl-{u.tableNo}" and u.tableNo > 0)
            if not table.get("caption"):
                return False
            require(table["caption"] == u.excerpt)
            if table.get("captionParagraphNo"):
                self.ordinal[u.locationId] = table["captionParagraphNo"]
            return True
        if u.kind == "footnote":
            ref = self.data["footnotes"][u.footnoteNo-1]
            require(u.footnoteNo > 0 and u.locationId == f"loc-docx-fn-{u.footnoteNo}" and
                    ref["footnoteNo"] == u.footnoteNo and ref["text"] == u.excerpt and
                    ref.get("paragraphRef",0)==u.paragraphNo)
            return True
        if u.kind == "appendix":
            ref = self.data["appendices"][u.appendixNo-1]
            require(u.appendixNo>0 and u.locationId == f"loc-docx-app-{u.appendixNo}" and
                    ref["appendixNo"] == u.appendixNo and ref["title"] == u.excerpt and
                    ref["paragraphRange"][0] == u.paragraphNo)
        elif u.kind == "figure":
            if u.zone == "figure" and (u.figureBlock or self.task.get("wordImageText")):
                self._word_visual(u)
                self.ordinal[u.locationId] = u.paragraphNo
                self.visual[u.locationId] = (u.paragraphNo, u.figureNo, u.figureBlock, "word")
                return True
            ref = self.data["figures"][u.figureNo-1]
            require(u.figureNo > 0 and ref["figureNo"] == u.figureNo)
            if u.zone == "figure":
                require("textLines" not in (ref.get("visual") or {}))
                return any(x.get("locationId")==u.locationId and x.get("text")==u.excerpt
                           for x in (ref.get("visual") or {}).get("axisLabels",[]))
            require(u.locationId==f"loc-docx-fig-{u.figureNo}" and ref["caption"]==u.excerpt
                    and ref["paragraphNo"]==u.paragraphNo)
        else:
            raise ValueError("没有对应的 Word 定位类型。")
        require(u.paragraphNo > 0 and self.data["paragraphs"][u.paragraphNo-1]["text"] == u.excerpt)
        self.ordinal[u.locationId] = u.paragraphNo
        return True

    def _pdf(self,u):
        page, table = u.pageNo, u.tableNo
        require(page > 0)
        if u.kind == "page_line":
            if u.source == "vision":
                return self._vision(u)
            raw = self.raw_lines[page,u.lineNo]
            prefix = "cap" if u.locationId.startswith("loc-pdf-cap-") else "line"
            require(u.locationId == f"loc-pdf-{prefix}-{page}-{u.lineNo}" and
                    u.excerpt==(raw["text"].strip() if prefix=="cap" else raw["text"]) and
                    u.zone==raw.get("zone","body"))
            self.lines[page,u.lineNo] = u
        elif u.kind == "table_cell":
            require(table>0 and u.row>=0 and u.col>=0 and
                    u.locationId==f"loc-pdf-cell-{page}-{table}-{u.row}-{u.col}" and
                    self.tables[page,table]["data"][u.row][u.col].strip()==u.excerpt)
        elif u.kind == "table_region":
            rows = self.tables[page,table]["data"]
            if not rows:
                return False
            require(u.locationId==f"loc-pdf-tbl-{page}-{table}" and
                    u.excerpt==f"表 {table} " + " | ".join(str(cell) for cell in rows[0]))
        else:
            raise ValueError("没有对应的 PDF 定位类型。")
        return True

    def _vision(self, u):
        from .ai.vision_records import page_record
        match = re.fullmatch(r"loc-pdf-visual-(\d+)-([1-9]\d*)-(title|\d+)",u.locationId)
        require(match and int(match[1])==u.pageNo)
        page, block, line = u.pageNo, int(match[2]), match[3]
        if page not in self.vision_blocks:
            self.vision_blocks[page] = ()
            record = page_record(self.folder,self.task,page,self.vision_hashes[page])
            require(record["status"]=="ok")
            self.vision_blocks[page] = record["blocks"]
        item = self.vision_blocks[page][block-1]
        ordinal = -1 if line=="title" else int(line)
        parts = ([item["label"]] if ordinal<0 else item["columns"]
                 if not ordinal else item["rows"][ordinal-1])
        require(" ｜ ".join(parts)==u.excerpt)
        self.visual[u.locationId] = (page,block,ordinal,item["kind"])
        return True

    def joined_text(self, unit, excerpt):
        """Accept the exact old row representation, never a nearby value or label."""
        if not isinstance(excerpt,str) or not excerpt.strip():
            return None
        if unit.kind=="table_cell":
            key = (unit.pageNo,unit.tableNo,unit.row)
            cells = self.cells[key]
            raw = self.tables[key[:2]]["data"][unit.row]
            # The selected physical cell and every nonempty cell in the old
            # collapsed row must have their own validated address.
            if len(cells)<2 or any((v or "").strip()!=cells.get(c,"") for c,v in enumerate(raw)):
                return None
            line = "  ".join(cells.get(c,"") for c in range(len(raw))).strip()
            if excerpt==line:
                return line
        elif (not self.word and unit.kind=="page_line" and unit.zone=="body"
              and unit.source!="vision" and unit.lineNo):
            # A wrapped PDF quote is anchored at its first line. No crossing a
            # page, a table, or an unverified gap to find a continuation.
            text = unit.excerpt
            for n in range(unit.lineNo+1,unit.lineNo+min(513,len(excerpt)+1)):
                nxt = self.lines.get((unit.pageNo,n))
                if not nxt or nxt.zone!="body" or not nxt.excerpt:
                    break
                text += " " + nxt.excerpt
                start = text.find(excerpt)
                if start>=0:
                    return text if start<len(unit.excerpt) else None
                if len(text)>len(unit.excerpt)+len(excerpt):
                    break
        return None
