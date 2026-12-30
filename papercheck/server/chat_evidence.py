"""Read-only, round-local evidence tools shared by chat and its citation viewer.

The model gets small integer file and quotation handles. There is no file path,
URL, script, live workspace or recursive project search input to these tools.
"""
from __future__ import annotations

from base64 import b64encode
from dataclasses import dataclass, replace
from decimal import DecimalException
from hashlib import sha256
from pathlib import Path
import re

from .ai.review_lookup import Selector, _sheet, _text as checked_term
from .ai.verified_math import InvalidCalculation
from .chat_math import calculate
from .local_files import check_id, local_path
from .material_batches import _digest, _reference_name
from .material_read import read_material
from .materials import _path
from .models import ApiError
from .office_snapshot import _verify_file
from .evidence_anchor import Anchors, quote_span
from .round_evidence import physical_paths, stored_indexes
from .store import CACHE_DIR, SNAPSHOTS_DIR, read_json


class Unavailable(ValueError):
    """Controlled messages. Underlying provider and filesystem errors stay private."""


_DAMAGED = (OSError, ApiError, ValueError, TypeError, LookupError, AttributeError, RuntimeError)
_MISSING = "本轮快照或定位索引缺失、已变化，无法核实该位置。"
_BAD_ANCHOR = "该位置的定位记录与本轮原文不符，请保留摘录并回看原件。"
_BAD_QUOTE = "原引文与该位置的文字不一致，或有多个相同片段，请核对原件。"

WORD_SCOPE_NOTE = ("这轮 Word 记录无法确认已排除隐藏文字、修订和域内容，仅支持本机回看。"
                   "如需追问，请用原稿另开一轮 AI 审查并确认可见范围。")
PDF_SCOPE_NOTE = ("这轮 PDF 主稿或佐证含批注，或旧版批注范围无法核对，仅支持本机回看。"
                  "如需追问，请用原稿另开一轮 AI 审查并确认可见范围。")
_LIMIT = 20
_TEXT = 9_000


def _file_stamp(path):
    file = local_path(path)
    _check(file.resolve(strict=True) == file and file.is_file() and file.lstat().st_nlink == 1)
    s = file.stat()
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


def _check(ok):
    if not ok:
        raise Unavailable(_MISSING)


def _visible_word_scope(parse_coverage, locator_coverage):
    # The two independent indexes predate the introduction of text visibility
    # filtering. Neither a legacy local review nor an Excel opt-in proves that
    # hidden Word runs were removed before their index was built.
    return all(isinstance(c,dict) and c.get("visibleTextOnly") is True
               for c in (parse_coverage,locator_coverage))


def legacy_word_ready(store, task):
    """Local eligibility check only. Never reparse into an old round's cache."""
    if task.get("format") == "pdf":
        return True
    if task.get("format") != "docx":
        return False
    try:
        root = store.resolve_project_dir(task["projectId"])
        version = check_id(task["documentVersion"], "documentVersion")
        coverage = []
        for name in ("parse-index.json", "locator-index.json"):
            path = local_path(root / CACHE_DIR / version / name)
            before = _file_stamp(path)
            data = read_json(path)
            if (before != _file_stamp(path) or data.get("taskId") != task["taskId"] or
                    data.get("documentVersion") != version or data.get("snapshotSha256") != task["sourceSha256"]):
                return False
            coverage.append(data.get("coverage"))
        return _visible_word_scope(*coverage)
    except _DAMAGED:
        return False


def legacy_pdf_ready(store, task, files, *, stamps=None):
    """An older TextPage or OCR cache can contain text from a PDF annotation."""
    from .pdf_visible import has_annotations
    try:
        root = store.resolve_project_dir(task["projectId"])
        for entry in files:
            if not entry["path"].lower().endswith(".pdf"):
                continue
            if entry["file"] == 0:
                path = Path(task["snapshotPath"])
                _check(path.parent == root / SNAPSHOTS_DIR / check_id(task["documentVersion"],"documentVersion"))
            else:
                folder = root / SNAPSHOTS_DIR / check_id(task["materials"]["groupId"],"groupId")
                path = folder / _reference_name(entry)
            before = _file_stamp(path)
            _verify_file(path, entry, collect=False)
            if has_annotations(path) is not False or before != _file_stamp(path):
                return False
            if stamps is not None:
                _check(stamps.setdefault(path,before) == before)
        return True
    except _DAMAGED:
        return False


def manifest(task):
    """Validate membership separately from file availability for offline history."""
    meta = task.get("materials")
    if meta:
        files = meta["files"]
        _check(files and _digest(files) == meta.get("fingerprint") and files[0]["path"] == meta["main"]
               and files[0]["sha256"] == task["sourceSha256"] and files[0]["size"] == task["sizeBytes"])
        check_id(meta["groupId"], "groupId")
    else:
        files = [dict(path=task["originalName"], size=task["sizeBytes"], sha256=task["sourceSha256"])]
    names = physical_paths(task)
    result = []
    for i, entry in enumerate(files):
        logical = _path(entry["path"])
        name = _path(names.get(logical, logical))
        _check(Path(logical).suffix.lower() == Path(name).suffix.lower())
        _reference_name(entry)
        result.append({**entry, "name": name, "file": i})
    _check(len({f["path"] for f in result}) == len(result))
    return result


@dataclass(frozen=True, slots=True)
class Row:
    file: int
    position: str
    text: str
    location: str = ""
    page: int = 0
    section: int = 0
    cells: tuple = ()
    headers: tuple = ()

    def digest(self):
        return _digest([self.file, self.position, self.text, self.location, self.page, self.section])


def _positive(x, *, zero=False):
    return type(x) is int and (0 if zero else 1) <= x <= 10_000_000


def _raw_cell(row, position):
    """Preserve a raw cell address even when the row has exactly this address."""
    if row.file and row.cells and position==row.position:
        text = next((v for cell,v in row.cells if cell==position), None)
        if text is not None:
            return Row(row.file, position, text, page=row.page)
    return row


def _window(text, limit, begin=None, end=None):
    """Bound local display around the exact quote, preserving Unicode offsets.

    Never select a similar earlier phrase. Full excerpts remain available
    above the window, even for an exceptionally long single quotation.
    """
    if begin is None or end is None or not 0 <= begin < end <= len(text):
        return text if len(text)<=limit else text[:limit-1]+"…", {}
    width = min(limit, max(640, end-begin+240))
    if len(text)<=width:
        return text, {"focusStart":begin, "focusEnd":end}
    width -= 2
    start = max(0, min(len(text)-width, begin-max(0,min(120,(width-(end-begin))//2))))
    stop = min(len(text),start+width)
    prefix = "…" if start else ""
    view = prefix+text[start:stop]+("…" if stop<len(text) else "")
    return view, {"focusStart":begin-start+len(prefix),
                  "focusEnd":min(stop,end)-start+len(prefix)}


class Evidence:
    """One question's private catalogue. Open attachments lazily, by selection index."""

    def __init__(self, store, task, stopped=lambda: False, *, visible_cells_only=False):
        self.visible_cells_only = visible_cells_only
        self.invalid = set()
        self.material_positions = {}
        self.task = task
        self.store = store
        self.stopped = stopped
        self.rows = {}
        self.notes = {}
        self.sources = {}
        self.keys = {}
        self.catalogue = {}
        self.stamps = {}
        self.pdf_checked = task.get("reviewMode")=="ai-only"
        try:
            self.files = manifest(task)
            self.root = store.resolve_project_dir(task["projectId"])
            _check(self.root)
            self._main()
        except _DAMAGED:
            raise Unavailable(_MISSING) from None

    def guard(self):
        try:
            _check(all(_file_stamp(path)==stamp for path,stamp in self.stamps.items()))
        except _DAMAGED:
            raise Unavailable("本轮已读材料在查证期间发生变化，已停止后续发送。") from None

    def check_model_scope(self):
        """Gate first send and all follow-ups separately from saved local views."""
        if not self.visible:
            raise Unavailable(WORD_SCOPE_NOTE)
        if not self.pdf_checked:
            self.pdf_checked = legacy_pdf_ready(self.store,self.task,self.files,stamps=self.stamps)
            if not self.pdf_checked:
                raise Unavailable(PDF_SCOPE_NOTE)
        self.guard()

    def _main(self):
        task = self.task
        version = task["documentVersion"]
        main = Path(task["snapshotPath"])
        _check(main.parent == self.root / SNAPSHOTS_DIR / version and
               main.suffix.lower() == "." + task["format"] == Path(self.files[0]["path"]).suffix.lower())
        self.stamps[main] = _file_stamp(main)
        _verify_file(main, self.files[0], collect=False)
        for name in ("parse-index.json", "locator-index.json"):
            path = local_path(self.root / CACHE_DIR / version / name)
            self.stamps[path] = _file_stamp(path)
        data, self.query = stored_indexes(self.store, task, verify_snapshot=False)
        idx = self.query.index
        self.visible = idx.format=="pdf" or (
            idx.format=="docx" and _visible_word_scope(data.get("coverage"),idx.coverage))
        _check(data["taskId"] == task["taskId"] == idx.taskId and
               idx.snapshotSha256 == task["sourceSha256"] and len(idx._unit_map) == len(idx.units))
        self.anchors = Anchors(task,data,self.root/CACHE_DIR/version)
        rows = []
        for unit in idx.units:
            if unit.kind in ("material", "restricted"):
                continue
            try:
                if not unit.excerpt.strip():
                    continue
                loc = self.query.locate(unit.locationId)
                if not self.anchors.verify(unit,loc):
                    continue
                page = unit.pageNo if task["format"] == "pdf" else (unit.preview or {}).get("page", 0)
                rows.append(Row(0, loc.displayText, unit.excerpt, unit.locationId, page, unit.sectionNo))
            except _DAMAGED:
                # Global identity checks above still fail closed. An unrelated,
                # malformed address must not block valid quotes in this file.
                self.invalid.add(unit.locationId)
        if self.invalid:
            # LocatorQuery normally precomputes labels from the entire frozen
            # index. Discard labels derived from a rejected heading or cell
            # before constructing positions for the other, valid references.
            self.query._labels = {(page,table,r,c): value for (page,table,r,c),value
                                  in self.query._labels.items()
                                  if self.anchors.cells.get((page,table,r),{}).get(c)==value}
            self.query._section_titles = {u.sectionNo:u.excerpt for u in idx.units
                                          if u.kind=="section_para" and not u.paragraphNo
                                          and u.locationId in self.anchors.ordinal}
            rows = [replace(row,position=self.query.locate(row.location).displayText) for row in rows]
        # The persisted index groups anchors by kind. Put adjacent prose back
        # into reading order so "near" works even when headings have their own IDs.
        def order(item):
            unit = idx.get_unit(item.location)
            if task["format"] == "pdf":
                return unit.pageNo, unit.lineNo or 10**7, unit.tableNo, unit.row, unit.col
            return unit.sectionNo, self.anchors.ordinal.get(unit.locationId,unit.paragraphNo) or 10**7, unit.tableNo, unit.row, unit.col
        self.rows[0] = sorted(rows, key=order)
        self.main_locations = {r.location: (n, r) for n, r in enumerate(self.rows[0])}
        self.notes[0] = ([f"有 {len(self.invalid)} 处定位与本轮原文不符，已跳过。"] if self.invalid else [])
        self.guard()

    def _material(self, number):
        if not _positive(number, zero=True) or number >= len(self.files):
            raise Unavailable("指定文件未列入本轮材料，请在清单内选择。")
        if number in self.rows:
            return self.rows[number]
        entry = self.files[number]
        folder = self.root / SNAPSHOTS_DIR / self.task["materials"]["groupId"]
        try:
            file = folder / _reference_name(entry)
            before = _file_stamp(file)
            _verify_file(file, entry, collect=False)
            # DOCX evidence always goes through the current WordScope reader.
            # includeHidden is an Excel-only selection, even in a legacy round.
            from .material_ocr import frozen_ocr
            from .word_tables import bound_version
            doc = read_material(file, entry["path"], word_tables_version=bound_version(self.task),
                pdf_ocr=frozen_ocr(self.store, self.task, entry, self.stamps, _file_stamp), include_hidden=(
                not self.visible_cells_only and entry["path"].lower().endswith(".xlsx") and self.task.get("fullReview") is True
                and self.task.get("includeHidden") is True))
            _check(before == _file_stamp(file))
            self.stamps[file] = before
            rows, positions = [], {}
            for raw in doc["rows"]:
                pos = raw["location"]
                page = re.match(r"第 (\d+) 页", pos)
                cells = tuple((cell["location"], cell["value"]) for cell in raw.get("cells", []))
                positions[pos] = (len(rows),None)
                for address,value in cells:
                    # A single populated cell can also be the row address.
                    if address!=pos:
                        positions[address] = (len(rows),value)
                headers = tuple((cell["location"], raw["headers"][cell["column"]])
                                for cell in raw.get("cells", []) if cell["column"] in raw.get("headers",{}))
                rows.append(Row(number, pos, raw["text"], page=int(page[1]) if page else 0,
                                cells=cells,headers=headers))
            self.material_positions = {number:positions}
            self.notes[number] = [str(s)[:300] for s in doc["limited"][:6]]
            # Bound memory by the main index and one attachment. Selected
            # quotations survive subsequent, independently verified lookups.
            self.rows = {0:self.rows[0],number:rows}
            return rows
        except _DAMAGED:
            raise Unavailable(entry["name"] + " 的本轮快照缺失或校验失败，未取得这份佐证。") from None

    def _match(self, file, position):
        rows = self._material(file)
        positions = self.material_positions.get(file,{})
        if file and position in positions:
            n, value = positions[position]
            return n, rows[n] if value is None else Row(file,position,value,page=rows[n].page)
        for n, row in enumerate(rows if not file else ()):
            if row.position == position:
                return n, row
            for cell, value in row.cells:
                if cell == position:
                    return n, Row(file, cell, value, page=row.page)
        raise Unavailable("本轮已读材料中未找到这一位置。")

    def original(self, source):
        uid = source.get("locationId")
        if not uid or not isinstance(uid, str):
            raise Unavailable("原意见未留存精确位置，请对照本轮摘录。")
        if uid in self.invalid:
            raise Unavailable(_BAD_ANCHOR)
        if any(source.get(k,self.task.get(k))!=self.task.get(k) for k in
               ("projectId","taskId","documentVersion","sourceSha256","resultId")):
            raise Unavailable(_BAD_ANCHOR)
        different = source.get("unitId",uid) != uid
        if uid in self.main_locations:
            n, row = self.main_locations[uid]
            unit = self.query.index.get_unit(uid)
            if (source.get("materialPath") or source.get("locator")=="material" or
                    any(k in source and source[k]!=getattr(unit,k)
                        for k in ("pageNo","paragraphNo","sectionNo","tableNo","row","col"))):
                raise Unavailable(_BAD_ANCHOR)
            excerpt = source.get("excerpt") or source.get("content")
            if different:
                # Legacy table-row findings stored the row's first cell as
                # unitId and the chosen value cell as locationId. Accept this
                # pair only with independently verified physical coordinates
                # and the exact, complete row quoted by that old review.
                if (self.task.get("reviewMode")=="ai-only" or source.get("locator")!="table_row"
                        or unit.kind!="table_cell" or not {"tableNo","row","col"}<=source.keys()
                        or not isinstance(source["unitId"],str)
                        or source["unitId"] not in self.main_locations):
                    raise Unavailable(_BAD_ANCHOR)
                first = self.query.index.get_unit(source["unitId"])
                if (first.kind!="table_cell" or first.col!=0 or
                        (first.pageNo,first.tableNo,first.row)!=(unit.pageNo,unit.tableNo,unit.row)
                        or self.anchors.joined_text(unit,excerpt) is None):
                    raise Unavailable(_BAD_ANCHOR)
                return n, replace(row,text=excerpt)
            if isinstance(excerpt,str) and excerpt not in row.text:
                joined = (None if unit.kind=="table_cell" and self.task.get("reviewMode")=="ai-only"
                          else self.anchors.joined_text(unit,excerpt))
                if joined is not None:
                    row = replace(row,text=joined)
            return n, row
        unit = self.query.index.get_unit(uid)
        if not unit or unit.kind != "material":
            raise Unavailable("本轮索引中未找到这处原文。")
        if (different or unit.documentVersion!=self.task["documentVersion"] or
                source.get("materialPosition",unit.materialPosition)!=unit.materialPosition or
                source.get("materialPath",unit.materialPath)!=unit.materialPath):
            raise Unavailable(_BAD_ANCHOR)
        for file in self.files[1:]:
            if file["name"] != unit.materialPath:
                continue
            identity = "\0".join((self.task["documentVersion"], self.task["materials"]["fingerprint"],
                                  file["path"], unit.materialPosition, unit.excerpt))
            if uid == "mat-" + sha256(identity.encode()).hexdigest()[:32]:
                if source.get("logicalPath",file["path"])!=file["path"]:
                    raise Unavailable(_BAD_ANCHOR)
                n, row = self._match(file["file"], unit.materialPosition)
                if row.text!=unit.excerpt and row.position==unit.materialPosition:
                    # One populated column shares the row address. Distinguish
                    # the archived labelled row from the exact physical cell.
                    value = next((v for p,v in row.cells if p==unit.materialPosition),None)
                    if value==unit.excerpt:
                        row = Row(row.file,row.position,value,page=row.page)
                if row.text != unit.excerpt and self.task.get("reviewMode")!="ai-only":
                    # Earlier releases retained the entire row at a cell position.
                    row = self.rows[file["file"]][n]
                _check(row.text == unit.excerpt)
                return n, replace(row,location=unit.locationId)
        raise Unavailable("这份佐证未列入本轮材料，或原位置已变化。")

    def excerpt(self, ref):
        """Resolve one saved quotation without consulting another position."""
        n, row = self.original(ref)
        span = quote_span(row.text,ref,legacy=self.task.get("reviewMode")!="ai-only")
        if span is None:
            raise Unavailable(_BAD_QUOTE)
        return n, row, *span

    def quote(self, n, row, *, offset=0, size=1200):
        """Only rows actually returned to the model get a citation handle."""
        digest = row.digest()
        key = (digest, offset, min(size,len(row.text) - offset))
        if key not in self.keys:
            citation = len(self.keys) + 1
            self.keys[key] = citation
            self.catalogue[citation] = (n, row)
            self.sources[citation] = dict(citationId=citation, file=row.file,
                fileName=self.files[row.file]["name"], position=row.position, locationId=row.location,
                digest=digest, excerpt=row.text[offset:offset + size], offset=offset)
        source = self.sources[self.keys[key]]
        info = {k:source[k] for k in ("citationId", "file", "position", "excerpt", "offset")}
        if row.page:
            info["page"] = row.page
        if row.section:
            info["section"] = row.section
        if offset + len(info["excerpt"]) < len(row.text):
            info["nextCharacter"] = offset + len(info["excerpt"])
        if row.cells:
            info["cells"] = [p for p, _ in row.cells[:24]]
        return info

    def initial(self, finding):
        self.check_model_scope()
        sources, issues = [], []
        refs = [finding["source"], *(finding.get("related") or [])]
        for ref in refs[:12]:
            if self.stopped():
                break
            if ref.get("locationId") in self.invalid:
                raise Unavailable(_BAD_ANCHOR)
            try:
                n, row, start, end = self.excerpt(ref)
                sources.append(self.quote(n,row,offset=start,size=end-start))
            except Unavailable as exc:
                issues.append(str(exc))
        if refs and not sources and not self.stopped():
            raise Unavailable(issues[0] if issues else _BAD_QUOTE)
        if len(refs) > 12:
            issues.append("首批已附 12 处原文，其余请按需回查。")
        return {"sources": sources, "gaps": issues}

    def _unique_paragraphs(self, pairs, focus=None):
        """A Word appendix heading may have both chapter and appendix anchors.

        Count a verified physical paragraph once, preferring a focused alias.
        Identical strings at distinct paragraphs remain independently readable.
        """
        def key(row):
            if not row.file and self.anchors.word and row.location not in self.anchors.visual:
                paragraph = self.anchors.ordinal.get(row.location)
                if paragraph:
                    return paragraph, row.text
            return None
        seen = {key(self.rows[0][focus])} if focus is not None else set()
        for i, row in pairs:
            physical = key(row)
            if physical is not None:
                if i != focus and physical in seen:
                    continue
                seen.add(physical)
            yield i, row

    def _read(self, cmd):
        op = cmd["op"]
        mode = {"read":"读取","search":"检索","near":"回查相邻内容"}
        if (op not in mode or cmd.keys() - {"op","file","query","page","section","offset","limit",
                "citationId","position","sheet","character","radius"} or
                op!="near" and ("citationId" in cmd or "radius" in cmd) or
                op=="near" and "position" in cmd):
            raise Unavailable("只支持在所选文件、页、章节、工作表和引文附近查找。")
        selector = Selector.parse(cmd)
        target = selector.file if selector.file is not None else 0
        wanted = checked_term(cmd["query"],256) if "query" in cmd else ""
        page,section,sheet,pos = selector.page,selector.section,selector.sheet,selector.position
        offset,char = cmd.get("offset",0),cmd.get("character",0)
        radius,limit = cmd.get("radius",6),cmd.get("limit",_LIMIT)
        if (not _positive(offset,zero=True) or not _positive(char,zero=True) or
                not _positive(radius) or radius>6 or not _positive(limit) or limit>_LIMIT or
                op=="search" and not wanted.strip()):
            raise Unavailable("请核对页码、章节、位置、翻页起点或检索文字。")
        center = None
        if op=="near":
            cid=cmd.get("citationId")
            if not _positive(cid) or cid not in self.catalogue:
                raise Unavailable("请从本次已返回的引文选择相邻位置。")
            center, anchor = self.catalogue[cid]
            if selector.file is not None and selector.file!=anchor.file:
                raise Unavailable("请核对引文所属文件。")
            target=anchor.file
            if _sheet(anchor.position) and target:
                if sheet and sheet!=_sheet(anchor.position):
                    raise Unavailable("请在引文所属工作表查找相邻内容。")
                sheet=_sheet(anchor.position)
        rows=self._material(target)
        if pos:
            if not target and sum(row.position==pos for row in rows)>1:
                raise Unavailable("该位置有多处内容，请先检索原文或指定引文编号。")
            if sheet and "!" not in pos:
                pos=sheet+"!"+pos.upper()
            n,row=self._match(target,pos)
            pairs=[(n,_raw_cell(row,pos))]
        elif center is not None:
            start=max(0,center-radius)
            pairs=enumerate(rows[start:center+radius+1],start)
        else:
            pairs=enumerate(rows)
        if not target and self.anchors.word:
            pairs=self._unique_paragraphs(pairs,center)
        # Count matches, rather than rows, to distinguish repeated mentions
        # inside a long paragraph. Keep exact Unicode offsets in returned text.
        pattern=re.compile(re.escape(wanted),re.I) if wanted else None
        found,matches=[],[]
        size=total=emitted=0
        for n,row in pairs:
            if self.stopped():
                break
            if (page and page!=row.page or section and section!=row.section or
                    sheet and (not target or _sheet(row.position)!=sheet)):
                continue
            locations=pattern.finditer(row.text,char) if pattern else (None,)
            for match in locations:
                if (match is None and char>=len(row.text)) or self.stopped():
                    break
                total+=1
                if total<=offset or emitted>=limit:
                    continue
                begin=char
                if match is not None and match.end()>begin+1200:
                    begin=max(char,match.start()-160)
                width=min(1200,len(row.text)-begin)
                if size+width>_TEXT:
                    # End this page at its first omitted occurrence. Later
                    # hits must be available at the next exact offset.
                    limit=emitted
                    continue
                quote=self.quote(n,row,offset=begin,size=width)
                if not found or quote["citationId"]!=found[-1]["citationId"]:
                    size+=len(quote["excerpt"])
                    found.append(quote)
                if match is not None:
                    matches.append({"citationId":quote["citationId"],"offset":match.start()-begin,
                                    "length":match.end()-match.start()})
                emitted+=1
        response={"sources":found,"gaps":list(self.notes[target]),"offset":offset,
                  "total":total,"more":offset+emitted<total}
        if matches:
            response["matches"]=matches
        if not found:
            if page and not any(r.page==page for r in rows):
                response["gaps"].append("本轮索引缺少所选页的可读文字。可改按章节、相邻原文或关键字回查。")
            else:
                response["gaps"].append("本轮可读范围未找到对应片段，或已到查询末尾。")
        if response["more"]:
            response["nextOffset"]=offset+emitted
        label=self.files[target]["name"]
        qualifier=(" · 第 " + str(page) + " 页" if page else "") + (" · 第 " + str(section) + " 章" if section else "")
        if sheet:
            qualifier += " · " + sheet
        if wanted:
            qualifier += f" · “{wanted[:60]}”"
        if pos:
            qualifier += " · " + pos
        return response, f"已{mode[op]} · {label}{qualifier} · 返回 {emitted} 处"

    def tool(self, command):
        self.check_model_scope()
        try:
            if isinstance(command,dict):
                if command.get("op")=="calculate":
                    return calculate(self,command)
                if command.get("op")=="clinical" and set(command)=={"op","skills"}:
                    from .ai.clinical_review import selected_skills, skill_cards
                    ids=command["skills"]
                    cards=skill_cards(ids,budget=6000) if isinstance(ids,list) and 1<=len(ids)<=4 else []
                    if not cards:
                        raise Unavailable("请指定有效的专业审查方法。")
                    prior=selected_skills(self.task.get("coverage",{}).get("clinicalSkills"))
                    selected=[row["id"] for row in cards if row["id"] in prior]
                    extra=[row["id"] for row in cards if row["id"] not in prior]
                    return {"cards":cards,"usedInReview":selected,"supplementarySkills":extra,
                            "note":"本次调阅供查证参考。补充卡片仅用于本次讨论，原审查记录保持原样。"}, (
                            f"已调阅 {len(cards)} 份专业审查说明。" if not extra else
                            f"已调阅 {len(cards)} 份专业审查说明，其中 {len(extra)} 份为本次补充。")
                return self._read(command)
        except (Unavailable,InvalidCalculation) as exc:
            return {"gap":str(exc)}, "回查受限 · " + str(exc)
        except (DecimalException, ValueError, TypeError, KeyError, OverflowError):
            pass
        warning="工具参数无效，请按已公布的格式选择操作。"
        return {"gap":warning},"回查受限 · "+warning

    def _page_image(self, row):
        """Local evidence display only. Model requests use quote(), never view()."""
        if not row.file and self.task.get("wordImageText") and row.location:
            unit = self.query.index.get_unit(row.location)
            if getattr(unit, "figureBlock", 0):
                return b64encode(self.anchors.word_image(unit)).decode("ascii")
        import pymupdf
        from .material_read import _RENDER_LOCK
        entry = self.files[row.file]
        if not row.page or Path(entry["path"]).suffix.lower() != ".pdf":
            return ""
        path = (self.root / SNAPSHOTS_DIR / self.task["materials"]["groupId"] / _reference_name(entry)
                if row.file else Path(self.task["snapshotPath"]))
        raw = _verify_file(path, entry)
        with _RENDER_LOCK, pymupdf.open(stream=raw, filetype="pdf") as pdf:
            page = pdf[row.page - 1]
            scale = min(1.75, 1536 / max(page.rect.width, page.rect.height))
            pixels = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False, annots=False)
            return b64encode(pixels.tobytes("png")).decode("ascii")

    def _context_area(self, row):
        """Group the original owner rows, including cells reached by a short address."""
        if row.file:
            if row.cells:
                sheet = _sheet(row.position)
                if sheet:
                    return "sheet", sheet
                # The final row marker follows the complete Word nested table
                # path, or the PDF page and table number.
                return "material_table", row.position.rpartition(" 第 ")[0]
            return "material_text", row.page
        unit = self.query.index.get_unit(row.location)
        if unit.kind == "table_cell":
            return "table", unit.pageNo, unit.tableNo
        if row.location in self.anchors.visual:
            return "visual", *self.anchors.visual[row.location][:2]
        if self.anchors.word:
            return "text", row.section
        return "pdf", row.page, unit.zone

    def view(self, *, source=None, original=None):
        if original is not None:
            n, row, begin, end = self.excerpt(original)
            excerpt = row.text[begin:end]
            loc = original["locationId"]
        else:
            if source.get("locationId"):
                n, row = self.original(source)
            else:
                n, row = self._match(source["file"], source["position"])
                if row.digest()!=source.get("digest"):
                    row=_raw_cell(row,source["position"])
            _check(row.digest() == source.get("digest"))
            excerpt = source.get("excerpt")
            _check(isinstance(excerpt,str) and excerpt and type(source.get("offset",0)) is int
                   and source.get("offset",0)>=0 and row.text.startswith(excerpt,source.get("offset",0)))
            begin = source.get("offset",0)
            end = begin+len(excerpt)
            loc = row.location
        entry = self.files[row.file]
        rows = self.rows[row.file]
        area = self._context_area(rows[n])
        nearby = []
        start = max(0, n - 3)
        pairs = enumerate(rows[start:n + 4], start)
        if not row.file and self.anchors.word:
            pairs = self._unique_paragraphs(pairs, n)
        for i, r in pairs:
            if self._context_area(r) != area:
                continue
            cells = r.cells
            if cells:
                at = next((idx for idx, cell in enumerate(cells) if cell[0] == row.position), 0)
                cells = cells[max(0, at - 4):at + 5]
            focused = i == n
            # Main text and whole-row citations use the row coordinate.
            # Cell citations refer to raw cell text, not a formatted row
            # with the column name prepended.
            inside = focused and r.text == row.text
            view, marks = _window(r.text,3600,begin if inside else None,end)
            rendered=[]
            for position, text in cells:
                chosen = focused and position == row.position
                span = begin if chosen and text == row.text else None
                shown, hit = _window(text,700,span,end)
                rendered.append({"position":position,"text":shown,"focused":chosen,**hit})
                if chosen and hit and not inside:
                    view,marks = shown,hit
            nearby.append({"position":r.position,"excerpt":view,"focused":focused,
                           "cells":rendered,**marks})
        self.guard()
        result = {"found": True, "fileName": entry["name"], "file": row.file, "position": row.position,
                  "locationId": loc, "excerpt": excerpt, "context": nearby}
        try:
            image = self._page_image(row)
            if image:
                result["image"] = image
        except _DAMAGED:
            result["note"] = "本页无法生成页图，已定位到本轮文字索引。"
        return result
