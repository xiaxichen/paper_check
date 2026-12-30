"""Local PDF visual-review planning and rendering, independent of any provider.

Plans contain physical page numbers, short printed identifiers and display
coordinates in PDF points. They carry no page text, file paths or image data.
"""

from __future__ import annotations

from collections import Counter
import math
from pathlib import Path
import re
from threading import Lock

import pymupdf

from .caption_role import DISPLAY_CODE
from .ocr_figures import figure_type
from .ocr_layout import TABLE_CAPTION, caption_label, page_furniture
from .pdf_png import MAX_IMAGE_BYTES, MAX_IMAGE_PIXELS, MAX_IMAGE_SIDE

_RENDER_LOCK = Lock()
_KEYS = ("x0", "y0", "x1", "y1")
_KINDS = ("table", "figure", "scan", "layout", "restricted")


def _rectangle(bbox: dict, bounds: pymupdf.Rect) -> pymupdf.Rect | None:
    try:
        coords = [float(bbox[k]) for k in _KEYS]
    except (KeyError, ValueError, TypeError, OverflowError):
        return None
    if not all(map(math.isfinite, coords)):
        return None
    rect = pymupdf.Rect(*coords) & bounds
    return None if rect.is_empty else rect


def render_png(snapshot: Path, page: int, bbox: dict | None = None) -> bytes:
    """Render a 1-based snapshot page or crop. A bad crop never expands to a page."""
    if type(page) is not int or page < 1:
        raise ValueError("PDF 页码无效")
    # PyMuPDF documents, pages and pixmaps must stay inside one critical section.
    with _RENDER_LOCK, pymupdf.open(snapshot) as doc:
        if not doc.is_pdf or doc.needs_pass or page > doc.page_count:
            raise ValueError("PDF 快照或页码无效")
        from .pdf_visible import content_page
        source = content_page(doc, page-1)
        # get_pixmap expects display coordinates, including /Rotate.
        area = source.rect if bbox is None else _rectangle(bbox, source.rect)
        if not area or area.is_empty or area.is_infinite:
            raise ValueError("PDF 图像区域无效")
        scale = min(
            (200 if bbox is None else 220) / 72,
            (MAX_IMAGE_SIDE - 2) / max(area.width, area.height),
            math.sqrt(MAX_IMAGE_PIXELS / area.get_area()) * 0.998,
        )
        for _ in range(8):
            pix = source.get_pixmap(
                matrix=pymupdf.Matrix(scale, scale), clip=area, colorspace=pymupdf.csRGB, alpha=False, annots=False
            )
            if min(pix.width, pix.height) < 1:
                break
            if max(pix.width, pix.height) > MAX_IMAGE_SIDE or pix.width * pix.height > MAX_IMAGE_PIXELS:
                scale *= 0.98
                continue
            dpi = max(1, round(scale * 72))
            pix.set_dpi(dpi, dpi)
            image = pix.tobytes("png")
            if len(image) <= MAX_IMAGE_BYTES:
                return image
            # Re-render from the source. Keep coloured legends and fine type
            # without applying lossy compression or enlarging the crop.
            scale *= min(0.91, 0.96 * math.sqrt(MAX_IMAGE_BYTES / len(image)))
        raise ValueError("PDF 图像超出可处理范围")


def _label(value) -> str:
    code = re.sub(r"\s+", "", str(value or ""))
    return code.upper() if len(code) <= 32 and re.fullmatch(DISPLAY_CODE, code) else ""


def _region(kind: str, box: pymupdf.Rect, label: str = "") -> dict:
    return {"kind": kind, "bbox": dict(zip(_KEYS, box)), "label": _label(label)}


def _nearby(box, captions, kind=None):
    matches = []
    for cap, name, label in captions:
        if kind and kind != name:
            continue
        overlap = min(cap.x1, box.x1) - max(cap.x0, box.x0)
        if overlap < 0.35 * min(cap.width, box.width):
            continue
        gap = box.y0 - cap.y1
        if name == "figure" and gap < -5:
            gap = cap.y0 - box.y1
        if -5 <= gap <= 90:
            matches.append((abs(gap), name, label))
    return min(matches)[1:] if matches else ("", "")


def _image_boxes(page, bounds):
    # Earlier caches recorded only crops passed through the scan reader.
    images = page.get("imageRegions") or (page.get("ocr") or {}).get("regions", [])
    boxes = {}
    for image in images:
        b = _rectangle(image.get("bbox"), bounds)
        if b and b.width >= 60 and b.height >= 15:
            boxes[tuple(b)] = b
    return sorted(boxes.values(), key=lambda b: (b.y0, b.x0))


def _margin_key(b: pymupdf.Rect, bounds: pymupdf.Rect):
    if b.y1 < 0.24 * bounds.height or b.y0 > 0.78 * bounds.height:
        return tuple(round(n / 3) for n in b)
    return None


def _text_band(lines, start, bounds, *, continuation=False):
    """Estimate a borderless table from multiple cells sharing the same baseline.

    This supplies crop geometry only. Native values and cell indices stay intact.
    """
    groups = []
    for b, text, zone in sorted(lines, key=lambda v: v[0].y0):
        if zone != "body" or b.y0 < start - 2:
            continue
        if (
            caption_label(text, TABLE_CAPTION)
            or caption_label(text)
            or (groups and b.y0 - groups[-1][0].y1 > 19)
        ):
            break
        if b.width > bounds.width * 0.59:
            if continuation or b.y0 - start > 23:
                break
            continue
        if groups and abs(b.y0 - groups[-1][0].y0) < b.height * 0.55:
            groups[-1].append(b)
        else:
            groups.append([b])
    aligned = [i for i, row in enumerate(groups) if len(row) >= 2]
    if not aligned or (len(aligned) < 2 and len(groups[aligned[0]]) < 3):
        return None
    if groups[aligned[0]][0].y0 - start > (bounds.height * 0.17 if continuation else 90):
        return None
    area = pymupdf.Rect()
    for row in groups:
        for b in row:
            area.include_rect(b)
    return area if area.width > bounds.width * 0.24 else None


def _image_regions(page, bounds, lines, captions, repeated, kinds, regions):
    ocr = page.get("ocr") or {}
    images = []
    for box in _image_boxes(page, bounds):
        share = box.get_area() / bounds.get_area()
        kind, label = _nearby(box, captions)
        if share >= 0.60 and not kind:
            if ocr.get("usedLineCount") or ocr.get("status") == "restricted" or not lines:
                kinds.add("scan")
            continue
        if any(
            (box & _rectangle(r["bbox"], bounds)).get_area() > 0.85 * box.get_area() for r in regions
        ):
            continue
        # A table can be stored as several abutting raster strips.
        if images and images[-1][1] == "table" and (not kind or (kind, label) == images[-1][1:]):
            prev = images[-1][0]
            if abs(prev.y1 - box.y0) < 4 and abs(prev.x0 - box.x0) < 5 and abs(prev.x1 - box.x1) < 5:
                prev.include_rect(box)
                continue
        if not kind:
            if (
                share < 0.035
                or box.width < 85
                or box.height < 40
                or _margin_key(box, bounds) in repeated
            ):
                continue
            inside = [text for b, text, _ in lines if box.contains((b.tl + b.br) / 2)]
            if (
                page["pageNo"] == 1
                and box.y1 < bounds.height * 0.24
                and len(inside) <= 3
                and share < 0.1
            ):
                continue
            if any(
                (box & b).get_area() > 0.7 * b.get_area()
                for t in page.get("tables", [])
                if (b := _rectangle(t.get("bbox"), bounds))
            ):
                kind = "table"
            elif sum(len(t) >= 40 for t in inside) >= 2 and len(inside) <= 16:
                kind = "layout"  # prose or a footnote image, not a table continuation
            else:
                kind = "figure"
        images.append((box, kind, label))
    for box, kind, label in images:
        regions.append(_region(kind, box, label))


def _table_regions(page, bounds, captions, regions):
    # Some older indices classified a vector forest plot as a table.
    forests = {
        f.get("figureLabel")
        for f in page.get("figures", [])
        if figure_type(f.get("caption", ""), []) == "forest"
    }
    for table in page.get("tables", []):
        b = _rectangle(table.get("bbox"), bounds)
        if not b or (
            not table.get("tableLabel") and page_furniture(b, bounds.height, table.get("data") or [])
        ):
            continue
        if any((b & _rectangle(r["bbox"], bounds)).get_area() > 0.8 * b.get_area() for r in regions):
            continue
        kind, label = _nearby(b, captions)
        if not table.get("tableLabel") and kind == "figure" and label in forests:
            regions.append(_region("figure", b, label))
        else:
            regions.append(
                _region("table", b, table.get("tableLabel") or (label if kind == "table" else ""))
            )
    for hint in page.get("tableHints", []):
        b = _rectangle(hint.get("bbox"), bounds)
        if not b:
            continue
        # Prefer native geometry. An enclosing set of rules may consolidate
        # several unlabelled fragments, but never two independent tables.
        fragments = []
        for r in regions:
            other = _rectangle(r["bbox"], bounds)
            overlap = (b & other).get_area()
            if not overlap:
                continue
            if r["kind"] != "table" or r["label"] or overlap < 0.9 * other.get_area():
                break
            fragments.append(r)
        else:
            if len(fragments) != 1:
                regions[:] = [r for r in regions if r not in fragments]
                regions.append(_region("table", b, hint.get("tableLabel")))


def _link_continuation(prior, bounds, lines, parallel, regions):
    previous = next((r for r in reversed(prior["regions"]) if r["kind"] == "table"), None)
    if not previous or not previous["label"] or previous["bbox"]["y1"] < 0.76 * bounds.height:
        return
    top = min(
        (r for r in regions if r["kind"] == "table" and r["bbox"]["y0"] < 0.17 * bounds.height),
        key=lambda r: r["bbox"]["y0"],
        default=None,
    )
    if not top and not parallel and (band := _text_band(lines, 0, bounds, continuation=True)):
        top = _region("table", band)
        regions.append(top)
    if (
        top
        and top["label"] in ("", previous["label"])
        and all(
            abs(top["bbox"][k] - previous["bbox"][k]) <= min(30, 0.05 * bounds.width)
            for k in ("x0", "x1")
        )
    ):
        top.update(label=previous["label"], continuesFrom=prior["page"])


def _plan_page(page, prior, repeated):
    number = page["pageNo"]
    bounds = pymupdf.Rect(0, 0, page.get("width", 0), page.get("height", 0))
    if bounds.is_empty or bounds.is_infinite:
        return None
    regions, captions, lines = [], [], []
    kinds = set()
    for line in page.get("textLines", []):
        b = _rectangle(line.get("bbox"), bounds)
        if not b:
            continue
        text, zone = line.get("text", "").strip(), line.get("zone", "body")
        text = re.sub(r"^Tab\.\s*", "Table ", text, flags=re.I)
        lines.append((b, text, zone))
        if zone in ("footer", "figure", "table") or re.search(r"(?:\.{3,}|…{2,})\s*\d+$", text):
            continue
        if label := caption_label(text, TABLE_CAPTION):
            captions.append((b, "table", label))
        elif label := caption_label(text):
            captions.append((b, "figure", label))
    for fig in page.get("figures", []):
        visual = fig.get("visual") or {}
        box = _rectangle(visual.get("bbox") or fig.get("figureBbox"), bounds)
        if box:
            regions.append(_region("figure", box, fig.get("figureLabel")))
            if visual.get("status") == "restricted":
                kinds.add("restricted")
    # A scan may have a partial hidden text layer.
    ocr = page.get("ocr") or {}
    if ocr.get("mode") == "scan":
        kinds.add("scan")
    _image_regions(page, bounds, lines, captions, repeated, kinds, regions)
    _table_regions(page, bounds, captions, regions)
    parallel = page.get("multiColumn")
    if parallel is None:
        # Old indices lack the explicit column decision. OCR also sets
        # lineNumbersReliable=False, so it is not itself proof of columns.
        left = [
            b
            for b, t, z in lines
            if z == "body" and len(t) > 12 and b.x1 < bounds.width / 2 and b.width > 0.24 * bounds.width
        ]
        right = [
            b
            for b, t, z in lines
            if z == "body" and len(t) > 12 and b.x0 > bounds.width / 2 and b.width > 0.24 * bounds.width
        ]
        parallel = (
            len(left) >= 3
            and len(right) >= 3
            and max(min(b.y0 for b in part) for part in (left, right))
            < min(max(b.y1 for b in part) for part in (left, right))
        )
    if parallel:
        kinds.add("layout")
    for cap, kind, label in captions:
        if any(r["kind"] == kind and r["label"] == label for r in regions):
            continue
        kinds.add(kind)
        if kind == "table" and not parallel and (band := _text_band(lines, cap.y1, bounds)):
            band.x0 = min(cap.x0, band.x0)
            regions.append(_region(kind, band, label))
    if prior:
        _link_continuation(prior, bounds, lines, parallel, regions)
    restrictions = page.get("restrictedAreas") or []
    if (
        page.get("status") == "failed"
        or ocr.get("status") == "restricted"
        or any(a.get("reason") not in ("no_text_no_table", "preview_error") for a in restrictions)
        or (page.get("status") == "restricted" and not restrictions)
    ):
        kinds.add("restricted")
    if "scan" in kinds:
        regions.append(_region("scan", bounds))
    kinds.update(r["kind"] for r in regions)
    if not kinds:
        return None
    if not regions:
        regions.append(_region("layout", bounds))
        kinds.add("layout")
    regions.sort(key=lambda r: (r["bbox"]["y0"], r["bbox"]["x0"]))
    return {"page": number, "kinds": [k for k in _KINDS if k in kinds], "regions": regions}


def plan_pages(data: dict) -> list[dict]:
    """Return one candidate per physical PDF page in document order. No I/O."""
    pages = sorted(
        (p for p in data.get("pages", []) if type(p.get("pageNo")) is int and p["pageNo"] > 0),
        key=lambda p: p["pageNo"],
    )
    margins = Counter()
    for page in pages:
        bounds = pymupdf.Rect(0, 0, page.get("width", 0), page.get("height", 0))
        margins.update({k for box in _image_boxes(page, bounds) if (k := _margin_key(box, bounds))})
    repeated = {k for k, n in margins.items() if n >= 3}
    planned = []
    for i, page in enumerate(pages):
        if planned and planned[-1]["page"] == page["pageNo"]:
            continue
        prior = None
        if (
            planned
            and planned[-1]["page"] == page["pageNo"] - 1
            and all(abs(page.get(k, 0) - pages[i - 1].get(k, 0)) < 5 for k in ("width", "height"))
        ):
            prior = planned[-1]
        entry = _plan_page(page, prior, repeated)
        if entry:
            planned.append(entry)
    return planned
