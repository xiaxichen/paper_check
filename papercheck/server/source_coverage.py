"""Snapshot inventory and reconciliation, independent of the review text extractors.

The inventory contains physical addresses and fixed explanations. No quotations,
formula bodies, revision text, linked resources or parser exceptions are stored.
"""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path, PurePosixPath
import posixpath
import re
import sys
from zipfile import ZipFile

from lxml import etree
from openpyxl.utils.cell import column_index_from_string, get_column_letter
import pymupdf

from .local_files import reading
from . import material_read as mr
from .material_read import _W, _S, _RID, _xml
from .pdfvision import _RENDER_LOCK
from .word_scope import WordScope, _BLIP, bookmark_anchor, has_text, word_extras

_EMBED = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}embed"
_DRAWING_SCOPE = "图片原图未纳入文字送审。可定位的图内文字随正文核对，原图仍需查阅。"


def source_id(path: str, location: str) -> str:
    """Address identity is stable even if a cell or a formula cache is later unreadable."""
    if path.lower().endswith(".pdf"):
        location = location.split("页", 1)[0] + "页"
    elif path.lower().endswith(".xlsx"):
        match = re.fullmatch(r"(.+)![A-Z]+(\d+)(?::[A-Z]+\d+)?", location)
        if match:
            location = f"{match[1]}!{match[2]}"
    return "S" + sha256(f"{path}\0{location}".encode()).hexdigest()[:20]


class _Inventory:
    def __init__(self, include_hidden, word_tables_version=2, material_ocr=False, word_image_text=False):
        self.word_tables_version = word_tables_version
        self.material_ocr = material_ocr is True
        self.word_image_text = word_image_text is True and word_tables_version == 2 and sys.platform == "darwin"
        self.scope = {"files": [], "gaps": [], "excluded": [], "warnings": [],
                      "known": True, "includeHidden": include_hidden is True}
        self.remaining = 96 * 1024**2
        self.position = "整份文件"

    def start(self, path):
        self.path = path
        self.position = "整份文件"
        self.file = {"path": path, "role": "material" if self.scope["files"] else "main",
                     "sha256": "", "rows": 0, "cells": 0, "sheets": [], "tables": [],
                     "known": True, "items": []}
        self.scope["files"].append(self.file)
        self.ids = set()

    def reserve(self, cost):
        self.remaining -= cost
        if self.remaining < 0:
            raise mr._Limit("清单达到本机内存保护上限，后续范围未知，请拆分材料后核查。")

    def add(self, where, cells=()):
        self.position = where
        self.reserve(700 + 4 * len(where) + sum(220 + 4 * len(c) for c in cells))
        key = source_id(self.path, where)
        if key in self.ids:
            self.unknown("原始位置重复，无法唯一定位。")
            return
        self.ids.add(key)
        self.file["items"].append({"id": key, "location": where, "cells": list(cells),
                                   "cellIds": ["C" + sha256(f"{self.path}\0{c}".encode()).hexdigest()[:20]
                                               for c in cells]})
        self.file["rows"] += 1
        self.file["cells"] += len(cells)

    def note(self, where, reason, group="gaps"):
        self.reserve(450 + 4 * (len(where) + len(reason)))
        self.scope[group].append({"path": self.path, "location": where, "reason": reason})

    def unknown(self, reason):
        self.scope["known"] = self.file["known"] = False
        self.scope["gaps"].append({"path": self.path, "location": self.position, "reason": reason})

    def word_block(self, visibility, block, where):
        self.position = where
        gaps, excluded = visibility.filter(block)
        # Only an embedded drawing left after filtering revisions, hidden runs,
        # fields and links can authorize OCR text. Preserve its physical paragraph,
        # never a relationship ID, path, formula, or the drawing bytes themselves.
        embedded = (self.file["role"] == "main" and block.tag == _W + "p" and
                    any(node.get(_EMBED) for node in block.iter(_BLIP)))
        if embedded:
            self.file.setdefault("figureParagraphs", []).append(where)
        for reason in gaps:
            if embedded and reason.startswith("图片或图表"):
                reason = _DRAWING_SCOPE
            self.note(where, reason)
        for reason in excluded:
            self.note(where, reason, "excluded")
        if block.tag == _W + "tr":
            cells = [f"{where} 第 {col} 列" for col, tc in visibility.columns(block) if has_text(tc)]
            if cells:
                self.add(where, cells)
                return
        elif has_text(block):
            self.add(where)
            return
        if not gaps and not excluded:
            self.note(where, "空白位置已排除。", "excluded")

    def word(self, package):
        from .word_tables import WordTables
        from .word_images import ImagePairs
        visibility = WordScope(package,word_tables_version=self.word_tables_version)
        nested = WordTables(visibility) if self.word_tables_version == 2 else None
        pictures = ImagePairs() if self.word_image_text and self.file["role"] == "main" else None
        para = table_no = 0
        self.position = "Word 正文"
        if package.getinfo("word/document.xml").file_size > mr.MAX_XML_BYTES:
            raise mr._Limit("Word 正文超过本机读取上限，范围未知。")
        # Traverse actual body children independently of python-docx's collections.
        with package.open("word/document.xml") as stream:
            body = False
            for _, node in etree.iterparse(stream, no_network=True, resolve_entities=False, load_dtd=False):
                if node.tag == _W + "body":
                    body = True
                parent = node.getparent()
                if parent is None or parent.tag != _W + "body":
                    continue
                if pictures and node.tag != _W + "p":
                    pictures.barrier()
                if node.tag == _W + "p":
                    para += 1
                    self.word_block(visibility, node, f"第 {para} 段")
                    if pictures:
                        pictures.paragraph(node, para)
                elif node.tag == _W + "tbl":
                    table_no += 1
                    title = f"表 {table_no}"
                    self.file["tables"].append(title)
                    row = 0
                    for child in node:
                        if child.tag == _W + "tr":
                            row += 1
                            if nested is None:
                                self.word_block(visibility, child, f"{title} 第 {row} 行")
                            else:
                                for entry in nested.rows(child,table_no,row):
                                    if entry.address.parent and entry.number == 1:
                                        self.file["tables"].append(entry.address.path)
                                    self.word_row(entry)
                        elif has_text(child):
                            self.note(title, "表内存在未展开的修订或内容控件，请人工核对。")
                elif node.tag != _W + "sectPr" and not bookmark_anchor(node):
                    self.note(f"第 {para} 段后", "正文中存在未展开的内容控件、修订或嵌入结构。")
                node.clear()
                while node.getprevious() is not None:
                    del parent[0]
            if not body:
                self.unknown("Word 正文结构缺失，范围未知。")
        if pictures:
            try:
                targets = list(pictures.targets(package).values())
            except Exception:
                self.note("Word 正文", "图像与题注的关联无法确认，本轮跳过图中文字。")
                targets = []
            if targets:
                self.file["imageTextParagraphs"] = [t["paragraphNo"] for t in targets]
                self.file["imageTextTargets"] = [{k:v for k,v in t.items() if k != "rid"} for t in targets]
                self.note("Word 正文", "将对位置明确的内嵌图片做本机文字识别。无固定图题时按段号标记。仅送审可靠文字，原图及图形关系请对照原件。", "warnings")
        if visibility.linearized:
            labels = sorted(visibility.linearized)
            self.file["linearized"] = labels
            self.note("Word 正文", "、".join(labels)+"已按可见内容线性转录。符号、排版和浮动位置请对照原件。", "warnings")
        material = self.file["role"] == "material"
        for location, reason, excluded in word_extras(package, material=material):
            self.note(location, reason, "excluded" if excluded else "gaps")
        if not material and "word/footnotes.xml" in package.NameToInfo:
            number = 0
            for note in _xml(package, "word/footnotes.xml", _W + "footnote"):
                if note.get(_W + "type") in ("separator", "continuationSeparator"):
                    continue
                self.word_block(visibility, note, f"脚注 {number + 1}")
                if has_text(note):
                    number += 1

    def word_row(self, entry):
        self.position = where = entry.location
        for reason in entry.gaps:
            self.note(where, reason)
        for reason in entry.excluded:
            self.note(where, reason, "excluded")
        cells = [f"{where} 第 {col} 列" for col, tc in entry.cells if has_text(tc)]
        if cells:
            self.add(where,cells)
        elif not entry.gaps and not entry.excluded:
            self.note(where, "空白位置已排除。", "excluded")

    def spreadsheet(self, package):
        self.position = "工作簿目录"
        links = {}
        for rel in _xml(package, "xl/_rels/workbook.xml.rels", "{*}Relationship"):
            if rel.get("TargetMode", "Internal") == "Internal":
                target = posixpath.normpath(posixpath.join("xl", rel.get("Target", ""))).lstrip("/")
                if target.startswith("xl/worksheets/") and target.endswith(".xml"):
                    links[rel.get("Id")] = target
        # Only a bitmap of nonempty shared strings is needed, never their values.
        strings = bytearray()
        if "xl/sharedStrings.xml" in package.NameToInfo:
            self.position = "共享文本"
            for item in _xml(package, "xl/sharedStrings.xml", _S + "si"):
                strings.append(bool(mr._rich_text(item).strip()))
        for sheet in _xml(package, "xl/workbook.xml", _S + "sheet"):
            name = sheet.get("name", "")
            self.position = "工作簿目录"
            if not name or len(name) > 255 or name in self.file["sheets"]:
                self.unknown("工作表名称缺失、过长或重复。")
                continue
            self.position = f"工作表“{name}”"
            if sheet.get("state", "visible") != "visible":
                if not self.scope["includeHidden"]:
                    self.note(self.position, "隐藏工作表已排除。", "excluded")
                    continue
                self.note(self.position, "本次选择包含隐藏工作表。", "warnings")
            self.file["sheets"].append(name)
            target = links.get(sheet.get(_RID))
            if not target or target not in package.NameToInfo:
                self.unknown("工作表的内部数据缺失，范围未知。")
                continue
            try:
                self.sheet(package, name, target, strings)
            except (etree.XMLSyntaxError, ValueError, KeyError, TypeError):
                self.unknown("工作表结构或坐标异常，后续范围未知。")
        if not self.file["sheets"] and not any(x["path"] == self.path for x in self.scope["excluded"]):
            self.unknown("未识别到工作表，范围未知。")
        for name in package.namelist():
            if re.search(r"^xl/(?:comments|threadedComments)", name, re.I):
                self.note("工作簿批注", "批注内容已排除。", "excluded")
                break

    def sheet(self, package, name, target, strings):
        include_hidden = self.scope["includeHidden"]

        def metadata(address, reason):
            where = f"{name}!{address}"
            if reason == "隐藏列":
                self.note(where, "本次包含隐藏列。" if include_hidden else "隐藏列已排除。",
                          "warnings" if include_hidden else "excluded")
            else:
                self.note(where, reason, "gaps" if address == "图形对象" else "excluded")

        hidden, default = mr._sheet_visibility(package, target, metadata)
        previous = 0
        for ordinal, row in enumerate(_xml(package, target, _S + "row"), 1):
            self.position = f"{name} 第 {ordinal} 条行记录"
            first = row.find(_S + "c")
            ref = mr._CELL_REF.fullmatch(first.get("r", "")) if first is not None else None
            number = int(row.get("r", ref[2] if ref else previous + 1))
            if not 1 <= number <= 1_048_576:
                self.unknown("行号超出工作表范围，待人工核对。")
                continue
            where = self.position = f"{name} 第 {number} 行"
            if number > previous + 1:
                self.note(f"{name} 第 {previous+1}–{number-1} 行", "空白行已排除。", "excluded")
            previous = number
            if mr._hidden(row, "ht", default):
                if not include_hidden:
                    self.note(where, "隐藏行已排除。", "excluded")
                    continue
                self.note(where, "本次包含隐藏行。", "warnings")
            cells = {}
            col = 0
            for cell in row.iterchildren(_S + "c"):
                coord = cell.get("r")
                if coord:
                    ref = mr._CELL_REF.fullmatch(coord)
                    if not ref or int(ref[2]) != number:
                        self.unknown("单元格地址与原始行号不符。")
                        continue
                    col = column_index_from_string(ref[1])
                else:
                    col += 1
                if not 1 <= col <= mr.MAX_COLUMNS or col in cells:
                    self.unknown("列号越界或单元格重复。")
                    continue
                if col in hidden and not include_hidden:
                    continue
                address = f"{name}!{get_column_letter(col)}{number}"
                value = cell.findtext(_S + "v", "").strip()
                kind = cell.get("t", "n")
                if cell.find(_S + "f") is not None:
                    if not value:
                        self.note(address, "公式缺少缓存值，已跳过。")
                    else:
                        self.note(address, "仅核对公式缓存值，未计算或发送公式。", "warnings")
                elif kind == "e":
                    self.note(address, "含 Excel 错误值，已跳过。")
                elif kind == "inlineStr":
                    if not mr._rich_text(cell).strip():
                        continue
                elif kind == "s":
                    if not re.fullmatch("[0-9]{1,9}", value) or int(value) >= len(strings):
                        self.note(address, "缺少共享文本，已跳过。")
                    elif not strings[int(value)]:
                        continue
                elif not value:
                    continue
                cells[col] = address
            if cells:
                loc = cells[min(cells)]
                if len(cells) > 1:
                    loc += f":{get_column_letter(max(cells))}{number}"
                self.add(loc, cells.values())
            else:
                self.note(where, "可见单元格均为空白，已排除。", "excluded")

    def pdf(self, source):
        from .material_ocr import eligible_image
        from .pdf_visible import annotated, content_page
        with _RENDER_LOCK, pymupdf.open(stream=source.read(), filetype="pdf") as doc:
            if not doc.is_pdf or doc.needs_pass or not doc.page_count:
                self.unknown("PDF 加密、空白或损坏，页数未知。")
                return
            material = self.file["role"] == "material"
            scans = material and self.material_ocr and self.word_tables_version == 2 and sys.platform == "darwin"
            for number in range(doc.page_count):
                location = f"第 {number + 1} 页"
                self.add(location)
                if annotated(doc, number):
                    self.note(location, "批注和链接目标已排除。", "excluded")
                page = content_page(doc, number) if scans else doc[number]
                visible = scans and eligible_image(page)
                if visible and not page.get_text("text").strip():
                    self.file.setdefault("ocrPages", []).append(number + 1)
                    self.note(location, "佐证扫描页将在本机识别，仅送审可辨文字。原图、曲线及文字存疑处请核对原页。",
                              "warnings")
                elif visible or page.get_images():
                    self.note(location, "佐证仅提取文本层，页内图片待核对。" if material else
                              "页面含图片，页图外发按本轮图文选项执行。", "gaps" if material else "warnings")


def preflight(sources, *, include_hidden=False, word_tables_version=2, material_ocr=False, word_image_text=False):
    """Inspect only selected snapshots. The first pair is the main document."""
    inventory = _Inventory(include_hidden, word_tables_version, material_ocr, word_image_text)
    for file, path in sources:
        inventory.start(str(path))
        try:
            if inventory.remaining < 0:
                raise mr._Limit("清单已达内存保护上限，本文件范围未知。")
            if Path(file).lstat().st_size > mr.MAX_FILE_BYTES:
                raise mr._Limit("文件超过本机 200 MiB 保护上限，范围未知。")
            with reading(Path(file)) as source:
                digest = sha256()
                for chunk in iter(lambda: source.read(1024 * 1024), b""):
                    digest.update(chunk)
                inventory.file["sha256"] = digest.hexdigest()
                source.seek(0)
                suffix = PurePosixPath(path).suffix.lower()
                if suffix == ".pdf":
                    inventory.pdf(source)
                elif suffix in (".xlsx", ".docx"):
                    with ZipFile(source) as package:
                        parts = package.infolist()
                        if (len(parts) > mr.MAX_PARTS or
                                sum(p.file_size for p in parts) > mr.MAX_EXPANDED_BYTES):
                            raise mr._Limit("Office 包超过 3000 个部件或解压后超过 500 MiB，范围未知。")
                        if len(parts) != len(package.NameToInfo) or any(p.flag_bits & 1 for p in parts):
                            raise mr._Limit("Office 文件加密或含同名部件，范围未知。")
                        (inventory.word if suffix == ".docx" else inventory.spreadsheet)(package)
                else:
                    inventory.unknown("材料格式未支持，范围未知。")
        except mr._Limit as exc:
            inventory.unknown(str(exc))
        except Exception:
            inventory.unknown("无法完整清点，请核实文件是否损坏、加密或不可读。")
    if not inventory.scope["files"]:
        inventory.scope["known"] = False
        inventory.scope["gaps"].append(dict(path="", location="主稿", reason="缺少主稿，范围未知。"))
    return inventory.scope


def reconcile(scope, pipe):
    """Append every missing source or cell, even if the parser skipped it silently."""
    observed = {}
    indices = {}
    main = scope["files"][0]["path"]
    inventory = {item["id"]: item for file in scope["files"] for item in file["items"]}
    gaps = scope["gaps"]
    # A per-image reading record is more precise than the preflight note about
    # the same embedded image. Keep unrelated gaps, even in that paragraph.
    visual_gaps = getattr(pipe, "visual_gaps", ())
    drawing_sites = {g["location"].partition(" · ")[0] for g in visual_gaps}
    if drawing_sites:
        gaps[:] = [g for g in gaps if not (g["path"] == main and g["location"] in drawing_sites
                                           and g["reason"] == _DRAWING_SCOPE)]
    # A drawing note in a paragraph does not cover missing text at that
    # paragraph. Keep the two readings independent even without OCR labels.
    recorded = {(g["path"], g["location"]) for g in gaps if g["reason"] != _DRAWING_SCOPE}

    def missing(path, location, reason):
        if (path, location) not in recorded:
            gaps.append({"path": path, "location": location, "reason": reason})
            recorded.add((path, location))

    def admitted(path, where, cells, header=""):
        key = source_id(path, where)
        if (key not in inventory or
                (header and source_id(path, header) not in inventory) or
                (not path.lower().endswith(".pdf") and cells.difference(inventory[key]["cells"]))):
            missing(path, where, "位置或表头与已清点范围不符，已暂停发送此处。")
            return ""
        observed[key] = cells
        return key

    for visual in visual_gaps:
        missing(main, visual["location"], visual["reason"])
    drawings = set(scope["files"][0].get("figureParagraphs", ()))
    pairs = {(item["paragraphNo"], item["captionParagraphNo"], item["imageSha256"])
             for item in scope["files"][0].get("imageTextTargets", ())}
    reviewed = {(item["figureNo"], item["paragraphNo"]): item
                for item in getattr(pipe.query.index, "coverage", {}).get("wordImageRecords", ())
                if (item["paragraphNo"], item["captionParagraphNo"], item["imageSha256"]) in pairs}
    for unit in pipe.doc.units:
        if unit.unread or not unit.text.strip():
            continue
        loc = pipe.query.index.get_unit(unit.unit_id)
        cells = set()
        if pipe.query.index.format == "pdf":
            where = f"第 {unit.page} 页"
        elif loc is not None and loc.zone == "figure":
            paragraph = f"第 {loc.paragraphNo} 段"
            where = paragraph + " · 图内文字"
            block = getattr(loc, "figureBlock", 0)
            allowed = bool(loc.axis)
            if block:
                record = reviewed.get((loc.figureNo, loc.paragraphNo))
                allowed = bool(record and record["paragraphNo"] == loc.paragraphNo and 0 < block <= record["blocks"])
                where = f"{where}块 {block}"
            if paragraph not in drawings or not allowed:
                missing(main, where, "图内文字与已选可见段落未匹配，已暂停发送此处。")
                continue
            # Model labels need a source separate from body text in the same
            # paragraph. A label must never satisfy a missing paragraph receipt.
            key = source_id(main, where)
            if key not in inventory:
                item = {"id":key, "location":where, "cells":[], "cellIds":[]}
                scope["files"][0]["items"].append(item)
                scope["files"][0]["rows"] += 1
                inventory[key] = item
        elif unit.table_key and loc is not None and loc.row is not None:
            title = getattr(loc, "tablePath", "") or f"表 {unit.table_key[1]}"
            where = f"{title} 第 {loc.row+1} 行"
            for key, value in unit.cells:
                cell = pipe.query.index.get_unit(key)
                if cell is not None and cell.col is not None and value.strip():
                    address = f"{where} 第 {cell.col+1} 列"
                    # python-docx repeats the primary value in each merged slot.
                    if key in unit.cell_positions or address in inventory.get(source_id(main, where), {}).get("cells", ()):
                        cells.add(address)
        elif loc is not None and loc.kind == "footnote":
            where = f"脚注 {loc.footnoteNo}"
        else:
            where = f"第 {unit.line_start} 段"
        if key := admitted(main, where, cells):
            indices[unit.unit_id] = key
    if pipe.materials is not None:
        scan_pages = {f["path"]: set(f.get("ocrPages", ())) for f in scope["files"][1:]}
        for path, row in pipe.materials.row_map.values():
            if row.get("source") == "ocr" and row.get("pageNo") not in scan_pages.get(path, ()):
                row["sourceId"] = ""
                missing(path, row["location"], "本页扫描文字未列入清点范围，已暂停发送。")
                continue
            cells = {c["location"] for c in row["cells"]}
            row["sourceId"] = admitted(path, row["location"], cells, row.get("headerLocation"))
        for issue in pipe.materials.stats.get("issues", []):
            missing(issue["file"], issue["position"], issue["reason"])
    for file in scope["files"]:
        path = file["path"]
        for item in file["items"]:
            if item["id"] not in observed:
                if not item["cells"] or any((path, c) not in recorded for c in item["cells"]):
                    missing(path, item["location"], "清点到此位置，尚未取得可核对的原文。")
                continue
            for address in item["cells"]:
                if address not in observed[item["id"]]:
                    missing(path, address, "清点到此单元格，解析结果缺少对应位置。")
    return indices
