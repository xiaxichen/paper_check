"""可见 Word 内容的共同范围。只在内存中剔除修订、隐藏文字及未授权的结构。"""
from __future__ import annotations

import re
from lxml import etree

from .material_read import _W, _xml

_M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
_BLIP = "{http://schemas.openxmlformats.org/drawingml/2006/main}blip"
_VML = "{urn:schemas-microsoft-com:vml}imagedata"
_SHAPE = "{urn:schemas-microsoft-com:vml}shape"
_OLE = "{urn:schemas-microsoft-com:office:office}OLEObject"
_CHART = "{http://schemas.openxmlformats.org/drawingml/2006/chart}chart"
_REVISIONS = {_W + key for key in ("ins", "del", "moveFrom", "moveTo")}
_WRAPPERS = {_W + key for key in ("sdt", "customXml", "smartTag", "fldSimple")}
_HIDDEN = {_W + key for key in ("vanish", "webHidden", "specVanish")}
_IMAGES = {_BLIP, _VML, _CHART}


def bookmark_anchor(node):
    """An empty Word range marker carries no review content. Never unwrap its descendants."""
    return (node.tag in (_W + "bookmarkStart", _W + "bookmarkEnd") and
            not len(node) and not (node.text or "").strip() and
            not (node.tail or "").strip() and
            set(node.attrib) <= {_W + key for key in ("id","name","colFirst","colLast","displacedByCustomXml")} and
            re.fullmatch(r"[0-9]+",node.get(_W + "id","")) is not None)


def _drawing_notes(block):
    """Group only an unambiguous preview with its own embedded OLE object.

    One paragraph may contain several equations, unrelated drawings, or both.
    Shape identifiers are compared locally and never become report text.
    """
    previews = set()
    objects = equations = 0
    for container in block.iter(_W+"object"):
        objects += 1
        elements = container.findall(_OLE)
        if len(elements) != 1 or elements[0].get("Type") != "Embed":
            continue
        embedded = elements[0]
        if embedded.get("ProgID","").split(".",1)[0].casefold() in ("equation","mathtype"):
            equations += 1
        shape_id = embedded.get("ShapeID")
        if not shape_id:
            continue
        matches = [s for s in container.iterchildren(_SHAPE) if s.get("id")==shape_id]
        if len(matches)==1 and len(images:=matches[0].findall(_VML))==1:
            previews.add(images[0])
    if any(image not in previews for image in block.iter(*_IMAGES)):
        yield "图片或图表未纳入文字送审，请核对原图及图内文字。"
    if objects:
        label = f"内嵌对象 {objects} 个"
        if equations:
            label += f"（含公式 {equations} 个）"
        reason = label + "未纳入文字送审，请核对原件。"
        if previews:
            reason += f"其中 {len(previews)} 张对象预览图已合并计数。"
        yield reason


def has_text(node):
    return any((t.text or "").strip() for t in node.iter(_W + "t", _W + "delText", _M + "t"))


def _hidden(node):
    return any(x.get(_W + "val", "true").lower() not in ("0", "false", "off")
               for x in node.iter(*_HIDDEN))


class WordScope:
    def __init__(self, package, *, word_tables_version=2):
        self.word_tables_version = word_tables_version
        self.linearized = set()
        self.field_depth = 0
        self.hidden_styles = set()
        self.hidden_default = False
        if "word/styles.xml" not in package.NameToInfo:
            return
        descendants = {}
        defaults = set()
        for node in _xml(package, "word/styles.xml", (_W + "style", _W + "docDefaults")):
            if node.tag == _W + "docDefaults":
                self.hidden_default = _hidden(node)
                continue
            key = node.get(_W + "styleId")
            if key and node.get(_W + "default") in ("1", "true", "on"):
                defaults.add(key)
            if key and _hidden(node):
                self.hidden_styles.add(key)
            parent = node.find(_W + "basedOn")
            if key and parent is not None:
                descendants.setdefault(parent.get(_W + "val"), []).append(key)
        pending = list(self.hidden_styles)
        while pending:
            for key in descendants.get(pending.pop(), []):
                if key not in self.hidden_styles:
                    self.hidden_styles.add(key)
                    pending.append(key)
        self.hidden_default |= bool(defaults & self.hidden_styles)

    @staticmethod
    def columns(row):
        start = row.find(f"{_W}trPr/{_W}gridBefore")
        col = 1 + (int(start.get(_W + "val", 0)) if start is not None else 0)
        for cell in row.iterchildren(_W + "tc"):
            yield col, cell
            span = cell.find(f"{_W}tcPr/{_W}gridSpan")
            col += max(1, int(span.get(_W + "val", 1))) if span is not None else 1

    def filter(self, block):
        """Return only fixed explanations. Remove content before *any* parser sees its text."""
        gaps, excluded = {}, {}
        if block.tag == _W + "tr":
            table = block.getparent()
            props = block.find(_W + "trPr")
            style = table.find(f"{_W}tblPr/{_W}tblStyle")
            hidden = style is not None and style.get(_W + "val") in self.hidden_styles
            if props is not None:
                hidden |= any(n.get(_W + "val", "1") not in ("0", "false", "off")
                              for n in props.iter(_W + "hidden"))
                if any(True for _ in props.iter(*_REVISIONS)):
                    excluded["表格行带有修订标记，已排除。"] = None
            if hidden:
                excluded["隐藏表格行或样式已排除。"] = None
            if any(True for _ in block.iter(_W + "cellIns", _W + "cellDel", _W + "cellMerge")):
                excluded["表格单元格带有修订标记，已排除该行。"] = None
            if excluded:
                for text in block.iter(_W + "t", _W + "delText", _M + "t"):
                    text.text = ""
                return gaps.keys(), excluded.keys()
        from .word_inline import project
        self.linearized.update(project(block, self))
        # Preserve the drawing nodes for the existing local image checks.
        for reason in _drawing_notes(block):
            gaps[reason] = None
        math_count = 0
        for node in list(block.iter(*_REVISIONS, *_WRAPPERS, _W + "hyperlink", _W + "txbxContent",
                                    _W + "altChunk", _W + "tbl", _M + "oMath")):
            if node is block:
                continue
            if node.tag == _W + "hyperlink":
                excluded["超链接及链接文字已排除，未访问目标。"] = None
            elif node.tag == _W + "altChunk":
                gaps["外部导入内容未展开，请核对原文。"] = None
            elif has_text(node):
                if node.tag in _REVISIONS:
                    excluded["修订文字已排除，请确认定稿内容。"] = None
                elif node.tag == _W + "tbl":
                    gaps["嵌套表格的文字和行列未纳入核查。"] = None
                elif node.tag == _W + "txbxContent":
                    gaps["文本框未纳入核查，请核对框内文字。"] = None
                elif node.tag == _M + "oMath":
                    math_count += 1
                else:
                    gaps["内容控件或字段未按正文提取，请核对原文。"] = None
            node.getparent().remove(node)

        if math_count:
            gaps[f"数学公式 {math_count} 个未按正文提取，请核对公式。"] = None

        for paragraph in block.iter(_W + "p"):
            pstyle = paragraph.find(f"{_W}pPr/{_W}pStyle")
            hidden = self.hidden_default or (pstyle is not None and
                                              pstyle.get(_W + "val") in self.hidden_styles)
            for run in list(paragraph.iter(_W + "r")):
                field = bool(self.field_depth)
                for marker in run.iter(_W + "fldChar", _W + "instrText"):
                    field = True
                    mode = marker.get(_W + "fldCharType")
                    if mode == "begin":
                        self.field_depth += 1
                    elif mode == "end":
                        self.field_depth = max(0, self.field_depth - 1)
                if field:
                    excluded["域代码及动态字段已排除，未执行外部链接。"] = None
                elif hidden or _hidden(run) or any(s.get(_W + "val") in self.hidden_styles
                                                   for s in run.iter(_W + "rStyle")):
                    excluded["隐藏文字已排除。"] = None
                else:
                    continue
                run.getparent().remove(run)
        return gaps.keys(), excluded.keys()


def word_extras(package, *, material):
    """Only structural locations from non-body parts, without links or comments."""
    labels = {"header": "页眉", "footer": "页脚", "endnotes": "尾注", "comments": "批注"}
    if material:
        labels["footnotes"] = "脚注"
    for part in package.namelist():
        match = re.fullmatch(r"word/([a-z]+)([0-9]*)\.xml", part)
        if not match or match[1] not in labels:
            continue
        kind, suffix = match.groups()
        page_part = kind in ("header", "footer")
        tag = _W + ("p" if page_part else kind[:-1])
        label = labels[kind]
        for n, node in enumerate(_xml(package, part, tag), 1):
            if node.get(_W + "type") in ("separator", "continuationSeparator"):
                continue
            if has_text(node) or any(True for _ in node.iter(*_IMAGES)):
                where = f"{label} {suffix} 第 {n} 段" if page_part else f"{label} {n}"
                yield where, f"{label}未纳入正文送审。", kind in ("header", "footer", "comments")
