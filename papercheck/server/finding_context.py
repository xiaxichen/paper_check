"""Short, verified local context for saved findings, shared by lists and exports.

No new inference, regeneration, filesystem search or cache write. One main
catalogue per query and at most one visible-only read per referenced attachment.
"""
from __future__ import annotations

from collections import Counter, defaultdict

from .chat_evidence import Evidence, Unavailable, _DAMAGED, legacy_pdf_ready
from .context_view import unavailable


_WIDTH = 130
_MAX = 240


def _clip(value, *, tail=False, width=_WIDTH):
    value = value.strip()
    if len(value)<=width:
        return value
    return "…" + value[1-width:] if tail else value[:width-1] + "…"


def _focus(text, offset):
    if len(text)<=_MAX:
        return text
    if type(offset) is int and 0 < offset < len(text):
        start = max(0,min(len(text)-(_MAX-2),offset-100))
        end = start+_MAX-2
        return ("…" if start else "")+text[start:end]+("…" if end<len(text) else "")
    return text[:140]+"…"+text[-99:]


def _part(*values):
    return _clip(" · ".join(v for v in values if v),width=_MAX)


def _nearby(left, right, earlier="", later=""):
    # Keep the end/start nearest the selected quotation. Reach outside a short
    # sentence only in the same section, PDF page or attachment fragment.
    before, after = left.strip(),right.strip()
    if len(before)<36 and earlier:
        before = (earlier.strip()+"\n"+before).strip()
    if len(after)<36 and later:
        after = (after+"\n"+later.strip()).strip()
    return _clip(before,tail=True),_clip(after)


def _cells(values, selected=None):
    """Keep the lookup label and nearby fields even in very wide tables."""
    if not values:
        return ""
    available = list(values)
    if len(available)>4:
        around = sorted(available,key=lambda n:abs(n-selected))[:3] if selected is not None else available[:3]
        available = sorted({available[0],*around})
    return _clip(" ｜ ".join(_clip(str(values[n]),width=56) for n in available),width=140)


class _Context:
    def __init__(self, store, task):
        self.ev = Evidence(store,task,visible_cells_only=True)
        self.task = task
        self.index = self.ev.anchors
        self.sections = {}
        self.neighbors = {}
        self.row_groups = {}
        self.files = {item["name"]:item["file"] for item in self.ev.files[1:]}
        if not self.ev.visible:
            raise Unavailable("该旧轮缺少可见文字范围记录，仅保留已存引文。")
        if (task.get("format")=="pdf" and task.get("reviewMode")!="ai-only" and
                not legacy_pdf_ready(store,task,self.ev.files[:1])):
            raise Unavailable("该旧轮缺少可核验的页图范围，仅保留已存引文。")
        groups = defaultdict(dict)
        for row in self.ev.rows[0]:
            unit = self.ev.query.index.get_unit(row.location)
            if unit.kind=="table_cell":
                k = (unit.pageNo,unit.tableNo)
                self.row_groups.setdefault(k,{})[unit.row] = self.index.cells[*k,unit.row]
            elif row.location in self.index.visual:
                page,block,ordinal,_ = self.index.visual[row.location]
                groups["visual",page,block][ordinal] = row
            elif self.index.word and row.location in self.index.ordinal:
                n = self.index.ordinal[row.location]
                if unit.kind=="section_para" and not unit.paragraphNo:
                    self.sections[row.section] = row.text
                groups["text",row.section].setdefault(n,row)
            elif not self.index.word and unit.kind=="page_line" and unit.zone=="body":
                groups["pdf",row.page][unit.lineNo] = row
        for group, positions in groups.items():
            ordered = sorted(positions)
            for n, key in enumerate(ordered):
                current = positions[key]
                prev = positions[ordered[n-1]] if n else None
                following = positions[ordered[n+1]] if n+1<len(ordered) else None
                if group[0]=="text" and current.text==self.sections.get(current.section) and not (
                        self.ev.query.index.get_unit(current.location).paragraphNo):
                    # A preface before the first Heading may share section 1.
                    if prev:
                        self.neighbors[prev.location] = self.neighbors[prev.location][0],None
                    prev = None
                self.neighbors[current.location] = (prev,following)

    def _table(self, unit, joined, left, right):
        table = self.row_groups[unit.pageNo,unit.tableNo]
        cells = table[unit.row]
        header = _cells(table.get(0),unit.col) if unit.row else ""
        related = "" if joined else _cells({c:v for c,v in cells.items() if c!=unit.col},unit.col)
        before = _part("首行 " + header if header else "",
                       "本格前文 " + _clip(left,tail=True,width=85) if left.strip() else "")
        after = _part("同行 " + related if related else "",
                      "本格后文 " + _clip(right,width=85) if right.strip() else "")
        if not after:
            nxt = _cells(table.get(unit.row+1),unit.col)
            if nxt:
                after = "下一行 " + nxt
        if not before and unit.row>0:
            prev = _cells(table.get(unit.row-1),unit.col)
            if prev:
                before = "上一行 " + prev
        return before,after

    def _attachment(self,n,row,left,right):
        rows = self.ev.rows[row.file]
        owner = rows[n]
        if owner.cells:
            fields = dict(owner.cells)
            selected = row.position
            address = list(fields).index(selected) if selected in fields else None
            same = (_cells({i:v for i,(k,v) in enumerate(owner.cells) if k!=selected},address)
                    if selected in fields else "")
            titles = dict(owner.headers)
            headers = _cells({i:titles[p] for i,(p,_) in enumerate(owner.cells)
                              if p in titles and titles[p]!=fields[p]},address)
            before = _part("表头 " + headers if headers else "",
                           "本格前文 " + _clip(left,tail=True,width=85) if left.strip() and selected in fields else "")
            after = _part("同行 " + same if same else "",
                          "本格后文 " + _clip(right,width=85) if right.strip() and selected in fields else "")
            return "table",before,after
        def adjacent(i):
            if not 0<=i<len(rows):
                return ""
            other = rows[i]
            if other.file!=row.file or other.cells or other.page!=owner.page:
                return ""
            return other.text
        before,after = _nearby(left,right,adjacent(n-1),adjacent(n+1))
        return "pdf" if row.page else "text",before,after

    def render(self,ref):
        n,row,start,end = self.ev.excerpt(ref)
        unit = self.ev.query.index.get_unit(row.location)
        if ref.get("anchorText",unit.excerpt)!=unit.excerpt:
            raise Unavailable("该处原文与已保存的定位依据不一致。")
        before,after = row.text[:start],row.text[end:]
        quote = row.text[start:end]
        original = ref.get("excerpt") or ref.get("content")
        note = ""
        if row.file:
            kind,before,after = self._attachment(n,row,before,after)
        elif unit.kind=="table_cell":
            kind="table"
            joined = row.text!=unit.excerpt
            before,after = self._table(unit,joined,before,after)
            if joined:
                note="原引文覆盖同一行的多个单元格，已按各格核对。"
        else:
            kind="text" if self.index.word else "pdf"
            prev,nxt = self.neighbors.get(row.location,(None,None))
            if kind=="pdf" and row.text!=unit.excerpt:
                # A physical wrap can be part of the focus itself. Locate the
                # trailing neighbor after the final included line.
                used = len(unit.excerpt)
                while nxt and used<len(row.text):
                    used+=1+len(nxt.text)
                    nxt = self.neighbors[nxt.location][1]
            before,after = _nearby(before,after,prev.text if prev else "",nxt.text if nxt else "")
            if row.location in self.index.visual:
                note=("图中文字由本机识别，请对照原图。" if self.index.word else "页图转录内容，请对照原页。")
        if quote!=original:
            note="已按本轮原文核对截取片段，省略号为旧版显示标记。"
        if not before and not after and not note:
            note="该位置没有可核实的相邻文字。"
        offset=ref.get("offset")
        local_offset=offset-start if type(offset) is int else None
        return {"found":True,"kind":kind,"position":_clip(row.position,width=_MAX),
                "focus":_focus(quote,local_offset),"before":before,"after":after,"note":note}


def contexts_for(store, task, findings):
    """Preserve ordinal slots, even when a single source is no longer verifiable."""
    if not findings:
        return {}
    counts=Counter(item["id"] for item in findings)
    output={item["id"]:[unavailable() for _ in range(1+len(item.get("related") or []))]
            for item in findings}
    try:
        ctx=_Context(store,task)
    except _DAMAGED as exc:
        if isinstance(exc,Unavailable):
            return {key:[unavailable(str(exc)) for _ in slots] for key,slots in output.items()}
        return output
    pending=defaultdict(list)
    for finding in findings:
        key=finding["id"]
        if counts[key]!=1:
            continue
        for i,ref in enumerate((finding.get("source"),*(finding.get("related") or []))):
            if not isinstance(ref,dict) or not isinstance(ref.get("locationId"),str):
                continue
            unit=ctx.ev.query.index.get_unit(ref["locationId"])
            if not unit:
                continue
            number=ctx.files.get(unit.materialPath) if unit.kind=="material" else 0
            if number is not None:
                pending[number].append((key,i,ref))
    for number,entries in pending.items():
        try:
            if number:
                ctx.ev._material(number)
            for key,i,ref in entries:
                try:
                    output[key][i]=ctx.render(ref)
                except Unavailable as exc:
                    output[key][i]=unavailable(str(exc))
                except _DAMAGED:
                    continue
        except _DAMAGED:
            for key,i,_ in entries:
                output[key][i]=unavailable("该佐证副本或格址当前无法核实，已保留原引文。")
    try:
        ctx.ev.guard()
    except Unavailable:
        return {k:[unavailable("材料在核对期间有变化，请重新打开本轮清单。") for _ in v]
                for k,v in output.items()}
    return output
