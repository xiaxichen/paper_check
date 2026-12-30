"""Visible inline Word figures. Never treat embedded bytes as rendered page pixels.

Only a plain, uncropped image with a unique physical placement can contribute text.
The original and the local PNG remain on the device. Each transcription is
bound to the original snapshot, the image, its placement and the review.
"""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re

from lxml import etree
import pymupdf

from .local_files import publish_file, reading
from .material_read import _W
from .ocr_figures import _MAX_FIGURES, _visual
from .ocr_layout import caption_label
from .word_scope import _BLIP, _IMAGES

_A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
_PIC = "{http://schemas.openxmlformats.org/drawingml/2006/picture}"
_WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_EMBED = "{" + _REL + "}embed"
_RELS = "word/_rels/document.xml.rels"
_MAX_BLOB = 24 * 1024**2
_MAX_PNG = 40 * 1024**2
_MAX_BLOCKS = 256
_MAX_DOCUMENT_BLOCKS = 4096


def _require(test):
    if not test:
        raise ValueError("图中文字与本轮图像、题注或识别记录不符。")


def _plain_extensions(node):
    # Modern Word commonly adds these two metadata nodes to plain images.
    # Reject effects, alternate artwork and extension-provided relationships.
    metadata = {"{http://schemas.microsoft.com/office/drawing/2010/main}useLocalDpi": "val",
                "{http://schemas.microsoft.com/office/drawing/2014/main}creationId": "id"}
    return node.tag == _A + "extLst" and all(
        ext.tag == _A + "ext" and len(ext) == 1 and set(ext.attrib) == {"uri"}
        and not len(ext[0]) and ext[0].tag in metadata and set(ext[0].attrib) == {metadata[ext[0].tag]}
        for ext in node)


def _inline(paragraph):
    """A hidden, cropped, rotated, linked or floating picture is not its blob."""
    drawing = paragraph.findall(f"{_W}r/{_W}drawing")
    if len(drawing) != 1 or len(drawing[0]) != 1:
        return ""
    inline = drawing[0][0]
    if inline.tag != _WP + "inline":
        return ""
    shape = inline.find(f"{_A}graphic/{_A}graphicData/{_PIC}pic")
    size = inline.find(_WP + "extent")
    if (shape is None or size is None or
            not all(re.fullmatch("[1-9][0-9]{0,9}", size.get(k, "")) for k in ("cx", "cy"))):
        return ""
    fill = shape.find(_PIC + "blipFill")
    mark = shape.find(f"{_PIC}blipFill/{_BLIP}")
    geom = shape.find(f"{_PIC}spPr/{_A}prstGeom")
    if (fill is None or mark is None or any(not _plain_extensions(c) for c in mark)
            or set(mark.attrib) - {_EMBED, "cstate"}
            or geom is None or geom.get("prst") != "rect"
            or fill.find(f"{_A}stretch/{_A}fillRect") is None):
        return ""
    unsafe = {_A + k for k in ("alphaModFix", "tile", "custGeom", "effectLst", "effectDag",
                                 "scene3d", "sp3d", "hlinkClick", "hlinkHover")}
    unsafe.update(_W + k for k in ("object", "pict", "fldChar", "instrText", "txbxContent"))
    for node in paragraph.iter():
        if node.tag == _A + "extLst" and not _plain_extensions(node):
            return ""
        if (node.tag in unsafe or node.get("hidden", "0") not in ("0", "false", "off")
                or node.tag == _W + "spacing" and node.get(_W + "lineRule") == "exact"):
            return ""
        if node.tag in (_A + "srcRect", _A + "fillRect") and any(v != "0" for v in node.attrib.values()):
            return ""
        if node.tag == _A + "xfrm" and any(node.get(k, "0") not in ("0", "false", "off")
                                           for k in ("rot", "flipH", "flipV")):
            return ""
    return mark.get(_EMBED, "")


class ImagePairs:
    """Resolve adjacent body paragraphs, with tables and wrappers as barriers."""

    def __init__(self):
        self.pictures = {}
        self.captions = {}
        self.labels = Counter()
        self.pos = 0

    def barrier(self):
        self.pos += 1

    def paragraph(self, node, number):
        self.pos += 1
        text = "".join(n.text or "" for n in node.iter(_W + "t")).strip()
        if label := caption_label(text):
            self.captions[self.pos] = (number, label)
            self.labels[label] += 1
        images = list(node.iter(*_IMAGES))
        if images:
            self.pictures[self.pos] = (number, _inline(node) if len(images) == 1 else "")

    def targets(self, package):
        if not self.pictures or _RELS not in package.NameToInfo:
            return {}
        if package.getinfo(_RELS).file_size > 2 * 1024**2:
            return {}
        tree = etree.fromstring(package.read(_RELS), etree.XMLParser(
            resolve_entities=False, no_network=True, load_dtd=False))
        ids = Counter(r.get("Id") for r in tree)
        images = {r.get("Id"): "word/" + r.get("Target") for r in tree
                  if r.get("Type") == _REL + "/image" and r.get("TargetMode", "Internal") == "Internal"
                  and ids[r.get("Id")] == 1
                  and re.fullmatch(r"media/[^/\\:%?#]+\.(?:png|jpe?g)", r.get("Target", ""), re.I)}
        result = {}
        remaining = 120 * 1024**2
        for pos, (number, rid) in self.pictures.items():
            if len(result) >= _MAX_FIGURES:
                break
            captions = [p for p in (pos-1, pos, pos+1) if p in self.captions]
            if len(captions) > 1 or not rid or rid not in images:
                continue
            cap = 0
            if captions:
                at = captions[0]
                cap, label = self.captions[at]
                if (self.labels[label] != 1 or
                        sum(p in self.pictures for p in (at-1, at, at+1)) != 1):
                    continue
            key = images[rid]
            info = package.NameToInfo.get(key)
            if not info or not 0 < info.file_size <= min(_MAX_BLOB, remaining):
                continue
            remaining -= info.file_size
            # Without a fixed caption, keep the physical paragraph as its own
            # key. Never infer a printed figure number from the picture order.
            result[cap or -number] = {"paragraphNo": number, "captionParagraphNo": cap,
                           "imageSha256": sha256(package.read(key)).hexdigest(), "rid": rid}
        return result


def _pixels(data):
    from docx.image.image import Image
    from .ocr import MAX_PIXELS

    image = Image.from_blob(data)
    _require(image.content_type in ("image/png", "image/jpeg") and
             image.px_width * image.px_height <= MAX_PIXELS)
    pix = pymupdf.Pixmap(data)
    _require(pix.width == image.px_width and pix.height == image.px_height and pix.colorspace)
    if pix.alpha:
        # Do not give Vision any hidden colour channels behind transparency.
        _require(pix.samples[pix.n - 1::pix.n].count(255) == pix.width * pix.height)
        pix = pymupdf.Pixmap(pix, 0)
    return pix if pix.colorspace.n == 3 else pymupdf.Pixmap(pymupdf.csRGB, pix)


def _line_key(fig_no, block, axis, paragraph):
    if not fig_no:
        return f"loc-docx-image-{paragraph}-block-{block}"
    return (f"loc-docx-axis-{fig_no}-{axis}" if axis
            else f"loc-docx-figure-{fig_no}-block-{block}")


def _text(pix, fig, paragraph, limit):
    retained = []
    visual = _visual(pix, pymupdf.Rect(0, 0, 1, 1), fig.caption if fig else "", retained=retained)
    axis_labels = visual.get("axisLabels", []) if fig else []
    lines = []
    seen = set()
    dropped = bool(visual.get("ocr", {}).get("uncertainLineCount"))
    for line in sorted(retained, key=lambda item: (item.bbox.y0, item.bbox.x0)):
        box = line.bbox
        text = line.text.strip()
        if (line.source != "ocr" or line.uncertain or line.ambiguous_code or line.check.get("fastFallback")
                or not .5 <= line.confidence <= 1 or not 1 <= len(text) <= 512 or len(lines) >= limit
                or not (0 <= box.x0 < box.x1 <= 1 and 0 <= box.y0 < box.y1 <= 1)):
            dropped = True
            continue
        if (text, tuple(box)) in seen:
            continue
        seen.add((text, tuple(box)))
        bbox = dict(zip(("x0", "y0", "x1", "y1"), box))
        axes = [l["axis"] for l in axis_labels if l["bbox"] == bbox and l["text"] == line.text]
        axis = axes[0] if len(axes) == 1 and axes[0] in ("x", "y") else ""
        block = len(lines) + 1
        lines.append({"figureBlock": block, "text": text, "source": "ocr", "confidence": line.confidence,
                      "bbox": bbox, "axis": axis,
                      "locationId": _line_key(fig.figureNo if fig else 0, block, axis, paragraph)})
    visual.update(textLines=lines, axisLabels=[l for l in lines if l["axis"]])
    if not lines or dropped:
        detail = "部分图中文字识别存疑，已跳过。" if lines else "未取得可靠的图中文字。"
        visual.update(status="restricted", detail=detail + visual.get("detail", ""))
    return visual


def _record(data, fig):
    visual = fig["visual"]
    payload = [data["taskId"], data["documentVersion"], data["snapshotSha256"],
               fig.get("figureNo", 0), fig.get("figureLabel", ""), fig["paragraphNo"],
               fig["sectionNo"], fig.get("caption", ""), visual]
    digest = sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"),
                               allow_nan=False, ensure_ascii=False).encode()).hexdigest()
    return {"figureNo": fig.get("figureNo", 0), "paragraphNo": visual["paragraphNo"],
            "captionParagraphNo": fig["paragraphNo"] if fig.get("figureNo") else 0,
            "blocks": len(visual["textLines"]),
            "imageSha256": visual["imageSha256"], "recordHash": digest}


def _name(number, paragraph):
    return (f"figure-images/figure-{number:04d}.png" if number
            else f"figure-images/inline-{paragraph:04d}.png")


def index(doc, figures, paragraphs, targets, folder, identity):
    """OCR only verified original placements; all others keep their physical gap."""
    records, inline = [], []
    captions = {f.paragraphNo:f for f in figures if caption_label(f.caption)}
    remaining = _MAX_DOCUMENT_BLOCKS
    for target in targets.values():
        cap = target["captionParagraphNo"]
        fig = captions.get(cap)
        if (cap and not fig) or remaining <= 0:
            continue
        pos = target["paragraphNo"]
        try:
            part = doc.part.related_parts[target["rid"]]
            _require(len(part.blob) <= _MAX_BLOB and sha256(part.blob).hexdigest() == target["imageSha256"])
            pix = _pixels(part.blob)
            visual = _text(pix, fig, pos, min(remaining, _MAX_BLOCKS))
            png = pix.tobytes("png")
            _require(len(png) <= _MAX_PNG)
            name = _name(fig.figureNo if fig else 0, pos)
            dest = folder / name
            _require(dest.resolve() == dest)
            publish_file(dest, lambda stream: stream.write(png), replace=True)
            visual.update(paragraphNo=pos, width=pix.width, height=pix.height, imagePath=name,
                          imageSha256=target["imageSha256"], previewSha256=sha256(png).hexdigest())
            if fig:
                fig.visual = visual
                entry = fig.to_dict()
            else:
                entry = {"paragraphNo": pos, "sectionNo": paragraphs[pos-1].sectionNo, "visual": visual}
                inline.append(entry)
            records.append(_record(identity, entry))
            remaining -= len(visual["textLines"])
        except Exception:
            if fig:
                fig.visual = {"status": "restricted", "paragraphNo": pos,
                              "detail": "图像缺失、显示方式受限或识别失败，请核对原图。"}
    return records, inline


def placed_image(data, unit):
    from .locator import _normalize_label
    number = unit.figureNo
    _require(type(number) is int and 0 <= number <= len(data["figures"]))
    if number:
        fig = data["figures"][number - 1]
        _require(fig["figureNo"] == number and _normalize_label(fig["figureLabel"]) == unit.figureLabel)
    else:
        matches = [f for f in data.get("inlineImages", []) if f["paragraphNo"] == unit.paragraphNo]
        _require(len(matches) == 1 and not unit.figureLabel and not unit.axis and unit.figureBlock)
        fig = matches[0]
        _require(not fig.get("figureNo") and unit.paragraphNo == fig["visual"]["paragraphNo"])
    _require(fig["sectionNo"] == unit.sectionNo)
    return fig


def verified(data, fig, task=None):
    """Verify both the parsed transcription and the copy pinned to the task."""
    record = _record(data, fig)
    _require(data["coverage"].get("wordImageText") is True and
             record in data["coverage"].get("wordImageRecords", []))
    if task is not None:
        from .word_tables import bound_version
        _require(task.get("wordImageText") is True and bound_version(task) == 2
                 and task["coverage"].get("wordImageText") is True
                 and task["sourceSha256"] == data["snapshotSha256"]
                 and task["documentVersion"] == data["documentVersion"] and task["taskId"] == data["taskId"]
                 and record in task["coverage"].get("wordImageRecords", []))
    return fig["visual"]


def line_matches(visual, unit):
    block = unit.figureBlock
    if type(block) is not int or not 0 < block <= len(visual["textLines"]):
        return False
    line = visual["textLines"][block - 1]
    return (line["figureBlock"] == block and line["locationId"] == unit.locationId
            == _line_key(unit.figureNo, block, unit.axis, unit.paragraphNo)
            and line["axis"] == unit.axis and line["source"] == unit.source == "ocr"
            and line["confidence"] == unit.confidence and line["text"] == unit.excerpt
            and visual["paragraphNo"] == unit.paragraphNo and line["bbox"] == unit.bbox)


def read_preview(folder: Path, number, visual) -> bytes:
    file = folder / _name(number, visual["paragraphNo"])
    _require(file.resolve() == file and file.lstat().st_nlink == 1)
    with reading(file) as stream:
        png = stream.read(_MAX_PNG + 1)
    _require(len(png) <= _MAX_PNG and sha256(png).hexdigest() == visual["previewSha256"])
    return png
