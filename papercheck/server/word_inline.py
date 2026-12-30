"""Conservative linear projection of visible, native Word inline objects.

No relationships, external parts, fields, embedded programs or binary objects
are evaluated. Unsupported nodes stay in place for WordScope to report. This
only changes a temporary in-memory XML tree, never the original snapshot.
"""
from __future__ import annotations

import re

from lxml import etree

from .material_read import _W
from .word_scope import _hidden, _IMAGES, _M, _REVISIONS, _WRAPPERS

_V = "{urn:schemas-microsoft-com:vml}"
_WPS = "{http://schemas.microsoft.com/office/word/2010/wordprocessingShape}"
_MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
_DENIED = {*_REVISIONS, *_WRAPPERS, *(_W+s for s in (
    "object","altChunk","hyperlink","instrText","fldChar","delText","pPrChange",
    "rPrChange","commentRangeStart","commentRangeEnd","commentReference"))}
_MAX = 8192
_ZERO_OPACITY = re.compile(r"(?:^|;)opacity:(?:0+(?:\.0+)?|\.0+)%?(?:!important)?(?:;|$)")


def _visible(section, scope):
    if scope.hidden_default or scope.field_depth or _hidden(section):
        return False
    for node in section.iter():
        if node.tag in _DENIED:
            return False
        if node.tag in (_W+"rStyle",_W+"pStyle") and node.get(_W+"val") in scope.hidden_styles:
            return False
        style = "".join(node.get("style","").casefold().split())
        if _ZERO_OPACITY.search(style) or any(flag in style for flag in
                ("display:none", "visibility:hidden", "visibility:collapse", "mso-hide:all")):
            return False
        if node.get("hidden","").lower() in ("1","true","on"):
            return False
    return True


def _require(condition):
    if not condition:
        raise ValueError("Unsupported Word expression")


def _linear(node, depth=0):
    _require(depth<18 and isinstance(node.tag,str) and node.tag.startswith(_M))
    name=node.tag[len(_M):]
    parts=[p for p in node if p.tag not in (_M+name+"Pr",_M+"ctrlPr",_W+"rPr")]
    if name=="t":
        _require(not len(node))
        return node.text or ""
    if name in ("oMathPara","oMath","r","e","num","den","sub","sup","deg","fName"):
        if name=="r":
            _require(all(p.tag in (_M+"t",_M+"brk") for p in parts))
        if name=="oMathPara":
            _require(len(parts)==1 and parts[0].tag==_M+"oMath")
        text="".join(_linear(p,depth+1) for p in parts)
        _require(text.strip() and len(text)<=_MAX)
        return text
    def get(key):
        hits=[n for n in parts if n.tag==_M+key]
        _require(len(hits)==1)
        return _linear(hits[0],depth+1)
    if name=="func":
        # Preserve visible function names and argument grouping verbatim.
        # A Word math function is typeset text, never something to evaluate.
        _require(len(parts)==2)
        label, argument = get("fName"), get("e")
        _require(len(label)<=80)
        argument_nodes = node.find(_M+"e")
        if len(argument_nodes)==1 and argument_nodes[0].tag==_M+"d":
            return label + argument
        return label+"("+argument+")"
    if name=="f":
        flag=node.find(_M+"fPr/"+_M+"type")
        _require(len(parts)==2 and (flag is None or flag.get(_M+"val") in ("bar","skw","lin")))
        return "("+get("num")+")/("+get("den")+")"
    if name in ("sSub","sSup","sSubSup"):
        _require(len(parts)==(3 if name=="sSubSup" else 2))
        base=get("e")
        if len(base)>1:
            base="("+base+")"
        if name in ("sSub","sSubSup"):
            base+="_("+get("sub")+")"
        if name in ("sSup","sSubSup"):
            base+="^("+get("sup")+")"
        return base
    if name=="rad":
        degree=node.find(_M+"deg")
        _require(all(p.tag in (_M+"deg",_M+"e") for p in parts))
        # No implied degree if a nonempty degree was provided.
        _require(degree is None or not "".join(degree.itertext()).strip())
        return "√("+get("e")+")"
    if name=="d":
        _require(len(parts)==1)
        def mark(key,default):
            char=node.find(_M+"dPr/"+_M+key)
            value=char.get(_M+"val") if char is not None else default
            _require(value in ("[","]","(",")","{","}","|","‖",""))
            return value
        return mark("begChr","(")+get("e")+mark("endChr",")")
    raise ValueError("Unsupported Word expression")


def _box_text(box):
    # WPS and VML keep text in a real textbox. Never adopt an arbitrary
    # txbxContent buried in markup or an embedded object's fallback.
    _require(box.getparent().tag in (_V+"textbox",_WPS+"txbx"))
    parts=[]
    for p in box:
        _require(p.tag==_W+"p")
        runs=[]
        for r in p:
            if r.tag==_W+"pPr":
                continue
            _require(r.tag==_W+"r")
            for t in r:
                if t.tag==_W+"t":
                    runs.append(t.text or "")
                elif t.tag in (_W+"br",_W+"tab",_W+"cr"):
                    runs.append(" ")
                else:
                    _require(t.tag==_W+"rPr")
        text="".join(runs).strip()
        if text:
            parts.append(text)
    return " / ".join(parts)


def _text_run(value):
    run=etree.Element(_W+"r")
    node=etree.SubElement(run,_W+"t")
    node.set("{http://www.w3.org/XML/1998/namespace}space","preserve")
    node.text=value
    return run


def project(block,scope):
    """Return the kinds that were actually projected, with no raw text."""
    if (scope.word_tables_version!=2 or scope.field_depth or
            next(block.iter(_W+"fldChar",_W+"instrText"),None) is not None or
            next(block.iter(_M+"oMath",_W+"txbxContent"),None) is None):
        return set()
    observed=set()
    # Only body paragraphs or direct cell paragraphs, never a paragraph
    # under a field, revision wrapper or inside a different text container.
    if block.tag==_W+"p":
        paragraphs=[block]
    elif block.tag==_W+"tr":
        paragraphs=[p for cell in block.iterchildren(_W+"tc") for p in cell.iterchildren(_W+"p")]
    else:
        return observed
    for paragraph in paragraphs:
        if not _visible(paragraph,scope):
            continue
        for child in list(paragraph):
            try:
                if child.tag in (_M+"oMath",_M+"oMathPara"):
                    _require(sum(1 for _ in child.iter())<=2048)
                    text=_linear(child)
                    _require(len(text)<=_MAX)
                    paragraph.replace(child,_text_run("〔公式 "+text+"〕"))
                    observed.add("公式")
                elif child.tag in (_W+"r",_MC+"AlternateContent"):
                    boxes=list(child.iter(_W+"txbxContent"))
                    if not boxes:
                        continue
                    _require(len(boxes)<=2 and not any(True for _ in child.iter(
                        *_IMAGES, _W+"object",_W+"tbl",_M+"oMath")))
                    # An outer run may contain plain text alongside a drawing.
                    # Preserve such runs unless they contain the drawing alone.
                    _require(all(t.tag in (_W+"rPr",_W+"pict",_W+"drawing",_MC+"AlternateContent",
                                            _MC+"Choice",_MC+"Fallback") for t in child))
                    alternate=child if child.tag==_MC+"AlternateContent" else child.find(_MC+"AlternateContent")
                    if alternate is not None or len(boxes)>1:
                        _require(alternate is not None and len(alternate)==2
                                 and [b.tag for b in alternate]==[_MC+"Choice",_MC+"Fallback"]
                                 and all(len(list(b.iter(_W+"txbxContent")))==1 for b in alternate))
                    _require(len(list(child.iter(_W+"drawing",_W+"pict")))==len(boxes))
                    _require(all(any(a.tag in (_W+"pict",_W+"drawing") for a in box.iterancestors())
                                 for box in boxes))
                    texts=[_box_text(t) for t in boxes]
                    _require(texts[0] and len(texts[0])<=_MAX and len(set(texts))==1)
                    _require(set(child.iter(_W+"t"))=={n for b in boxes for n in b.iter(_W+"t")})
                    paragraph.replace(child,_text_run("〔文本框 "+texts[0]+"〕"))
                    observed.add("文本框")
            except (ValueError,TypeError,OverflowError):
                # Original, unsupported markup is handled by the normal
                # scope exclusions/gap reporting, never labelled as read.
                continue
    return observed
