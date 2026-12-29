"""Associate a caption with its actual plot and retain independent axis anchors."""

from __future__ import annotations

from pathlib import Path
import re

import numpy as np
import pymupdf

from . import ocr
from .ocr_layout import TABLE_CAPTION, caption_label, in_box, merge_overlays


MULTIPANEL = re.compile(r"多面板|[左右上下两双各]面板|面板\s*[A-Z0-9]|分图|分别|各子图", re.I)
_TICK = re.compile(r"^(?:[-+−]?\d[\d,.:\s/%‰年日月时分秒]*|[a-z])$", re.I)
_MAX_FIGURES = 80
_FLOW = re.compile(r"流程图?|流转|受试者处置|队列分流|\b(?:flow\s*(?:chart|diagram)|"
                   r"(?:patient|participant|subject)s? disposition|CONSORT|study design|"
                   r"schematic of (?:the )?study)\b", re.I)
_FOREST = re.compile(r"森林图|\bforest\s*(?:plot|chart)|\bratios?\b.{0,40}\d+[%％]\s*C\.?I", re.I)


def figure_type(caption: str, texts: list[str]) -> str:
    if _FOREST.search(caption) or any(_FOREST.search(t) for t in texts):
        return "forest"
    if _FLOW.search(caption) or (sum(bool(re.search(r"\bN\s*[＝=]\s*\d+", t, re.I)) for t in texts) >= 3
            and any(re.search(r"enrolled|randomi[sz]ed|discontinued|入组|脱落|退出", t, re.I)
                    for t in texts)):
        return "flow"
    return "chart"


def _box(rect: pymupdf.Rect) -> dict:
    return dict(zip(("x0", "y0", "x1", "y1"), map(float, rect)))


def distance(region: pymupdf.Rect, caption: pymupdf.Rect) -> float:
    """Distance from image to an adjacent caption, with a small preference below."""
    if (region.x0 >= caption.x1 or region.x1 <= caption.x0
            or region.width < 60 or region.height < 40):
        return float("inf")
    if region.y1 <= caption.y0 + 4:
        return abs(caption.y0 - region.y1)
    if region.y0 >= caption.y1 - 4:
        return abs(region.y0 - caption.y1) + 5
    return float("inf")


def _caption_box(line, lines) -> pymupdf.Rect:
    """A number at the left of a column may be detached from its title."""
    cap = line.bbox.rect()
    for other in lines:
        if (other.zone == "body" and abs(other.bbox.y0-cap.y0) < 3
                and 0 <= other.bbox.x0-cap.x1 < 22 and not caption_label(other.text)):
            cap.include_rect(other.bbox.rect())
    return cap


def _with_native_ticks(box: pymupdf.Rect, lines, bounds: pymupdf.Rect) -> pymupdf.Rect:
    """Include separately typeset tick marks outside a raster's clipping box."""
    vicinity = (box + (-22, -6, 12, 22)) & bounds
    near = [l for l in lines if l.source == "text" and l.zone == "body" and l.size <= 9
            and len(l.text) <= 12 and in_box(l, vicinity) and not in_box(l, box)
            and not caption_label(l.text) and not caption_label(l.text, TABLE_CAPTION)]
    if sum(bool(_TICK.fullmatch(l.text)) for l in near) < 3:
        return box
    expanded = pymupdf.Rect(box)
    for l in near:
        expanded.include_rect(l.bbox.rect())
    return expanded & bounds


def _runs(column: np.ndarray):
    return np.flatnonzero(np.diff(column, prepend=False, append=False)).reshape(-1, 2)


def plot_frames(pix: pymupdf.Pixmap, area: pymupdf.Rect) -> list[pymupdf.Rect]:
    """Locate L-shaped Cartesian axes inside a full scan or a bitmap.

    Borders extending to the left of the vertical line, solid colour fields
    and disconnected strokes are excluded. The detected rectangle encloses
    data, before allowing extra space for labels.
    """
    ink = ocr.gray_pixels(pix) < 206
    height, width = ink.shape
    if ink.mean() > .35:
        return []
    min_h = max(30, int(height * .075))
    min_w = max(65, int(width * .18))
    vertical = np.flatnonzero(ink.sum(axis=0) >= min_h)
    horizontal = np.flatnonzero(ink.sum(axis=1) >= min_w)
    if not vertical.size or not horizontal.size:
        return []
    # Only inspect the left edge of a thick bar or axis.
    boxes = []
    last = -10
    for x in vertical:
        if x - last < 5:
            continue
        for top, bottom in _runs(ink[:, x]):
            if bottom - top < min_h:
                continue
            base = horizontal[np.abs(horizontal - bottom) <= max(5, height * .007)]
            match = next(((y, right) for y in reversed(base) for left, right in _runs(ink[y])
                           if right-left >= min_w and abs(left-x) < .07*(right-left)), None)
            if not match:
                continue
            y, right = match
            frame = pymupdf.Rect(area.x0 + x * area.width / width,
                                 area.y0 + top * area.height / height,
                                 area.x0 + right * area.width / width,
                                 area.y0 + y * area.height / height)
            if not any((frame & other).get_area() > .8 * min(frame.get_area(), other.get_area())
                       for other in boxes):
                boxes.append(frame)
            last = x
            if len(boxes) > 24:
                return []
    return boxes


def _plot_margins(b: pymupdf.Rect, bounds: pymupdf.Rect) -> pymupdf.Rect:
    """Include room for tick labels and axis titles outside the drawn axes."""
    return pymupdf.Rect(
        b.x0 - min(80, b.width * .19), b.y0 - min(42, b.height * .26),
        b.x1 + min(32, b.width * .08), b.y1 + min(44, b.height * .27),
    ) & bounds


def _scan_boxes(page: pymupdf.Page) -> list[pymupdf.Rect]:
    frames = plot_frames(ocr.render(page, page.rect, 150), page.rect)
    return [_plot_margins(b, page.rect) for b in frames]


def _vector_plot_box(page: pymupdf.Page, drawing: pymupdf.Rect, cap: pymupdf.Rect) -> pymupdf.Rect:
    """A cluster of drawing paths can stop at the axes and omit every text object."""
    area = _plot_margins(drawing, page.rect)
    if drawing.y1 <= cap.y0 + 4:
        area.y1 = min(area.y1, max(drawing.y1, cap.y0))
    else:
        area.y0 = max(area.y0, min(drawing.y0, cap.y1))
    frames = plot_frames(ocr.render(page, area, 150), area)
    # Keep complete panels intact. Only extend a tight cluster around a
    # single independently detected Cartesian frame.
    if len(frames) == 1 and (frames[0] & drawing).get_area() >= .90 * drawing.get_area():
        return area
    return drawing


def _axis_candidates(lines: list[ocr.Observation], area: pymupdf.Rect,
                     frame: pymupdf.Rect | None) -> dict[str, list[ocr.Observation]]:
    """Use the plot's margins rather than text mentions elsewhere in the article."""
    labels = {"x": [], "y": []}
    for line in lines:
        text = line.text.strip()
        if (len(text) > 65 or _TICK.fullmatch(text) or caption_label(text)
                or not re.search(r"[A-Za-z\u4e00-\u9fff]", text)
                or re.search(r"[。！？；]", text)):
            continue
        cx = (line.bbox.x0 + line.bbox.x1) * .5
        cy = (line.bbox.y0 + line.bbox.y1) * .5
        x, y = (cx-area.x0)/area.width, (cy-area.y0)/area.height
        if frame:
            if (cy >= frame.y1 and frame.x0 + .12*frame.width < cx < frame.x1 - .12*frame.width):
                labels["x"].append(line)
            elif ((cy < frame.y0 + .08*frame.height and cx < frame.x0 + .22*frame.width)
                  or (cx < frame.x0 and cy < frame.y1)):
                labels["y"].append(line)
        elif .2 < x < .8 and y > .72:
            labels["x"].append(line)
        elif x < .3 and y < .21:
            labels["y"].append(line)
    return labels


def _monthly_scale(lines: list[ocr.Observation], frame: pymupdf.Rect | None) -> dict:
    """Prove axis order from the plot's own ticks, independently of the caption."""
    if not frame or frame.is_empty:
        return {}
    months, levels = [], []
    for line in lines:
        label = re.sub(r"\s+", "", line.text)
        x = ((line.bbox.x0 + line.bbox.x1)/2 - frame.x0)/frame.width
        y = ((line.bbox.y0 + line.bbox.y1)/2 - frame.y0)/frame.height
        if -.025 < x < 1.025 and 1 <= y <= 1.26 and re.fullmatch(r"(?:0?[1-9]|1[0-2])月",label):
            months.append((x,int(label[:-1])))
        elif (-.32 <= x < 0 and -.035 < y < 1.035
              and re.fullmatch(r"[-−]?(?:\d{1,3}(?:,\d{3})+|\d{1,10})(?:\.\d+)?",label)):
            levels.append((y,float(label.replace(",","").replace("−","-"))))
    if len(months)<3 or len(levels)<3:
        return {}
    months.sort()
    levels.sort()
    x = np.diff([u[0] for u in months])
    ys = [u[1] for u in levels]
    if (np.min(x) <= 0 or np.max(x) > np.min(x)*1.24 or months[0][0]>.2 or months[-1][0]<.8
            or levels[0][0]>.18 or levels[-1][0]<.82
            or any(t[1]+1 != n[1] for t,n in zip(months,months[1:]))
            or not np.all(np.diff(ys)<0)):
        return {}
    return {"months":[m[1] for m in months],"yTicksTopToBottom":ys}


def _visual(pix: pymupdf.Pixmap, area: pymupdf.Rect, caption: str,
            existing: list[ocr.Observation] | None = None, *,
            retained: list[ocr.Observation] | None = None, raster: bool = False) -> dict:
    visual = {"bbox": _box(area), "axisLabels": [], "status": "ok", "detail": ""}
    frames = plot_frames(pix, area)
    multiple = MULTIPANEL.search(caption) or len(frames) > 1
    if multiple and retained is None:
        visual.update(status="restricted", detail="多面板图的坐标轴归属需逐面板确认")
        return visual
    frame = frames[0] if frames else None
    if frame:
        visual["plotBbox"] = _box(frame)
    observations = existing or []
    kind = figure_type(caption, [l.text for l in observations])
    primary = _axis_candidates(observations, area, frame)
    # A few searchable labels over a raster are not a complete reading of
    # its branches. Avoid OCR on fully typeset forest plots and re-reading scans.
    partial = raster and len(observations) < 4 and all(l.source == "text" for l in observations)
    native_diagram = retained is not None and observations and (multiple or kind != "chart")
    if partial or (not any(primary.values()) and not native_diagram):
        reading = ocr.read_image(pix, area)
        if reading.status == "restricted" and pix.width * pix.height < ocr.MAX_PIXELS / 2:
            enlarged = pymupdf.Pixmap(pix, pix.width * 1.35, pix.height * 1.35, None)
            reading = ocr.read_image(enlarged, area)
            reading.attempts = 2
        visual["ocr"] = reading.record()
        if reading.status != "ok" and not any(primary.values()):
            visual.update(status="restricted", detail=reading.detail)
            return visual
        if ocr.WINDOWS and (reading.status != "ok" or reading.uncertain):
            # Keep an independently located native axis, while reporting
            # the part of the underlying raster that still needs review.
            visual.update(status="restricted", detail=reading.detail)
        if retained is not None:
            retained.extend(reading.lines)
        if not any(primary.values()):
            observations = reading.lines
            primary = _axis_candidates(observations, area, frame)
    if retained is not None:
        kind = figure_type(caption, [l.text for l in (existing or []) + retained])
        visual["figureType"] = kind
        if kind == "flow":
            visual.update(status="restricted", detail="流程图按分支核对，需复核图内文字与分组关系")
            return visual
        if kind == "forest":
            visual.update(status="restricted", detail="森林图的分组、区间与参考线需结合原图核对")
            return visual
        if multiple:
            visual.update(status="restricted", detail="多面板图的坐标轴归属需逐面板确认")
            return visual
    if scale := _monthly_scale(observations, frame):
        visual["scale"] = scale
    for axis, matches in primary.items():
        # A single unambiguous label is required. A legend or a second panel
        # must not be silently treated as the same axis.
        if len(matches) == 1:
            line = matches[0]
            visual["axisLabels"].append({
                "axis": axis, "text": line.text, "confidence": line.confidence,
                "source": line.source, "bbox": _box(line.bbox),
            })
    if not visual["axisLabels"]:
        visual.update(status="restricted", detail="图中缺少可独立定位的清晰坐标轴标注")
    return visual


def index_pdf_figures(page: pymupdf.Page, result, image_boxes: list[pymupdf.Rect]) -> None:
    """Classify native or scanned chart labels separately from the running text."""
    from .pdfparse import Bbox, TextLine

    captions = [(line, label, _caption_box(line, result.textLines)) for line in result.textLines
                if line.zone == "body" and (label := caption_label(line.text))]
    boxes = [_with_native_ticks(box, result.textLines, page.rect) for box in image_boxes
             if captions and box.width >= 60 and box.get_area() < page.rect.get_area() * .80]
    raster_count = len(boxes)
    if any(not any(distance(b, cap) < 95 for b in boxes) for _, _, cap in captions):
        # A vector forest plot may look like a table to find_tables and may
        # have no Cartesian axes. Use its actual drawing bounds first.
        try:
            boxes.extend(b for r in page.cluster_drawings()
                         if (b := (r * page.rotation_matrix) & page.rect).width >= 60
                         and b.height >= 40 and b.get_area() < .80 * page.rect.get_area())
        except (AttributeError, RuntimeError, ValueError, MemoryError):
            pass
    vector_end = len(boxes)
    if captions and (result.ocr or not boxes):
        try:
            boxes.extend(_scan_boxes(page))
        except (RuntimeError, ValueError, MemoryError):
            pass
    used: set[tuple] = set()
    for ordinal, (caption, label, cap) in enumerate(captions, 1):
        caption.figureNo = int(label) if label.isdigit() and len(label) < 8 else ordinal
        caption.figureLabel = label
        info = {"figureNo": caption.figureNo, "figureLabel": label,
                "caption": caption.text, "visual": {}}
        result.figures.append(info)
        if ordinal > _MAX_FIGURES:
            info["visual"] = {"status": "restricted", "detail": "单页图形超出可处理数量"}
            continue
        choices = sorted((distance(b, cap), i) for i, b in enumerate(boxes)
                         if tuple(b) not in used and distance(b, cap) < 95)
        if not choices:
            # A narrative reference by itself does not establish a missing plot.
            if result.ocr:
                info["visual"] = {"status": "restricted", "detail": "扫描页未分离出题注对应的图形区域"}
            continue
        chosen = choices[0][1]
        region = boxes[chosen]
        used.add(tuple(region))
        if raster_count <= chosen < vector_end and figure_type(caption.text, []) == "chart":
            try:
                region = _vector_plot_box(page, region, cap)
            except (RuntimeError, ValueError, MemoryError):
                pass
        caption.figureBbox = _box(region)
        inside = [line for line in result.textLines if line is not caption and in_box(line, region)]
        retained: list[ocr.Observation] = []
        for line in inside:
            line.zone = "figure"
            line.figureNo, line.figureLabel = caption.figureNo, label
        try:
            existing = [ocr.Observation(l.text, l.bbox.rect(), l.confidence, l.source)
                        for l in inside]
            visual = _visual(ocr.render(page, region, 180), region, caption.text, existing,
                             retained=retained, raster=chosen < raster_count)
        except (RuntimeError, ValueError, MemoryError):
            visual = {"status": "restricted", "detail": "图形区域渲染或识别失败",
                      "bbox": _box(region), "axisLabels": []}
        visual.setdefault("figureType", figure_type(caption.text, [l.text for l in inside]))
        if visual["figureType"] == "forest":
            result.tables = [t for t in result.tables if (t.bbox.rect() & region).get_area()
                             < .9 * t.bbox.rect().get_area()]
        info["visual"] = visual
        # Keep individual observations even when axis assignment is ambiguous.
        # Never deduplicate repeated counts in separate branches by text alone.
        fresh = [TextLine(0, l.text, Bbox.from_tuple(l.bbox), size=l.bbox.height,
                          source=l.source, zone="figure", confidence=l.confidence,
                          figureNo=caption.figureNo, figureLabel=label, rawText=l.raw_text)
                 for l in retained if l.source == "ocr"]
        if fresh:
            fresh_ids = {id(l) for l in fresh}
            new_lines = [l for l in merge_overlays(inside, fresh) if id(l) in fresh_ids]
            result.textLines.extend(new_lines)
            inside.extend(new_lines)
        for axis in visual.get("axisLabels", []):
            box = Bbox(**axis["bbox"])
            line = next((l for l in inside if l.text == axis["text"] and l.bbox == box), None)
            if line is None:
                line = TextLine(0, axis["text"], box, source=axis["source"], zone="figure",
                                confidence=axis["confidence"], figureNo=caption.figureNo,
                                figureLabel=label)
                result.textLines.append(line)
            line.axis = axis["axis"]

    # An unnumbered plot can still have readable OCR. Exclude table images
    # and full-page scans. Never invent a printed number for these regions.
    table_caps = [l.bbox.rect() for l in result.textLines if caption_label(l.text, TABLE_CAPTION)]
    for region in image_boxes:
        if (tuple(region) in used or len(result.figures) >= _MAX_FIGURES
                or not .04 <= region.get_area() / max(1, page.rect.get_area()) < .60
                or any(distance(region, cap) < 95 for cap in table_caps)):
            continue
        inside = [l for l in result.textLines if l.zone == "body" and in_box(l, region)]
        kind = figure_type("", [l.text for l in inside])
        if kind == "chart":
            continue
        for line in inside:
            line.zone = "figure"
        result.figures.append({"figureNo": 0, "figureLabel": "", "caption": "",
                               "visual": {"bbox": _box(region), "figureType": kind, "axisLabels": [],
                                          "status": "restricted", "detail": "图形缺少题注，需结合原图核对"}})


def bind_pdf_anchors(result) -> None:
    """Bind visual evidence after the final page layout and line ordering."""
    for fig in result.figures:
        visual = fig["visual"]
        lines = [l for l in result.textLines if l.figureLabel == fig["figureLabel"]]
        cap = next((l for l in lines if l.text == fig["caption"]), None)
        if cap:
            fig["captionLineNo"] = cap.lineNo
        if visual.get("bbox"):
            area = pymupdf.Rect(*(visual["bbox"][k] for k in ("x0", "y0", "x1", "y1")))
            lines = [l for l in lines if l.zone == "figure" and in_box(l, area)]
            visual["textLines"] = [
                {"text": l.text, "bbox": l.bbox.to_dict(), "source": l.source,
                 "confidence": l.confidence, "lineNo": l.lineNo,
                 "locationId": f"loc-pdf-line-{result.pageNo}-{l.lineNo}"} for l in lines
            ]
            visual["axisStatus"] = ("located" if visual.get("axisLabels") else
                                    "not_applicable" if visual.get("figureType") == "flow" else "unverified")
        for label in fig["visual"].get("axisLabels", []):
            line = next((l for l in lines if l.axis == label["axis"]
                         and l.bbox.to_dict() == label["bbox"]), None)
            if line:
                label["locationId"] = f"loc-pdf-line-{result.pageNo}-{line.lineNo}"


def index_docx_figures(doc, figures, version_dir: Path) -> None:
    """Read embedded image relationships only. External links are never followed."""
    from docx.image.image import Image
    from docx.image.exceptions import UnrecognizedImageError

    if not figures:
        return
    images = {n: para._p.xpath(".//a:blip/@r:embed") for n, para in enumerate(doc.paragraphs, 1)}
    used = set()
    for fig in figures:
        if not caption_label(fig.caption):
            continue
        pos = next((n for n in (fig.paragraphNo, fig.paragraphNo-1, fig.paragraphNo+1)
                    if images.get(n) and n not in used), None)
        if not pos:
            continue
        used.add(pos)
        if len(images[pos]) != 1 or len(used) > _MAX_FIGURES:
            fig.visual = {"status": "restricted", "detail": "多个图像与同一题注的对应关系需核对"}
            continue
        part = doc.part.related_parts.get(images[pos][0])
        try:
            if not part or len(part.blob) > 24 * 1024 * 1024:
                raise ValueError
            image = Image.from_blob(part.blob)
            if image.px_width * image.px_height > 24_000_000:
                raise ValueError
            pix = pymupdf.Pixmap(part.blob)
            if pix.colorspace and pix.colorspace.n != 3:
                pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
            rel = f"figure-images/figure-{fig.figureNo:04d}.png"
            dest = version_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            pix.save(str(dest))
            visual = _visual(pix, pymupdf.Rect(0, 0, 1, 1), fig.caption)
            visual.update(paragraphNo=pos, width=pix.width, height=pix.height, imagePath=rel)
            for label in visual["axisLabels"]:
                label["locationId"] = f"loc-docx-axis-{fig.figureNo}-{label['axis']}"
            fig.visual = visual
        except (OSError, ValueError, RuntimeError, KeyError, UnrecognizedImageError, MemoryError):
            fig.visual = {"status": "restricted", "detail": "图像缺失、过大或格式无法识别"}
