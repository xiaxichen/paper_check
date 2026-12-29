"""Geometry shared by native text, existing OCR layers and fresh word boxes."""

from __future__ import annotations

from collections import Counter
import re
from typing import TYPE_CHECKING
import unicodedata

import numpy as np
import pymupdf

from . import ocr
from .caption_role import DISPLAY_CODE, prose_reference

if TYPE_CHECKING:
    from .pdfparse import TextLine


FIGURE_CAPTION = re.compile(r"^(?:附图|图|Fig(?:ure)?\.?)\s*("+DISPLAY_CODE+r")", re.I)
TABLE_CAPTION = re.compile(
    r"^(?:(?:附录|附|续)?\s*表|(?:Appendix\s+)?Table)\s*("+DISPLAY_CODE+r")", re.I
)
_PROSE = re.compile(r"^(?:所示|显示|中(?!心|国|位|央|期|药|度|性|间|等|老年|剂量)|给出|可见|列出|见|说明|表明|提示|与|和|及|以及|共用|共享|未共用)")


def caption_label(text: str, pattern=FIGURE_CAPTION) -> str:
    match = pattern.match(text)
    if match and not prose_reference(text) and not _PROSE.match(text[match.end():].strip()):
        return re.sub(r"\s+","",match[1]).upper()
    return ""


def page_furniture(box: pymupdf.Rect, height: float, data: list[list[str]]) -> bool:
    """Ignore sparse page-number strips and contact blocks drawn with cell borders."""
    if height <= 0 or (box.y0 < .83 * height and box.y1 > .09 * height):
        return False
    populated = [s for row in data if (s := " ".join(str(c) for c in row if c).strip())]
    text = " ".join(populated)
    if re.search(r"\bpage\s*\d+\s*(?:(?:of|/)\s*\d+)?\s*$|第\s*\d+\s*页", text, re.I):
        return True
    if "©" in text and re.search(r"www\.|https?://|@|tel(?:ephone)?\b", text, re.I):
        return True
    return len(populated) < 2 and box.height < height * .06


def clean_ocr_text(text: str) -> str:
    # A coloured vertical heading rule is often transcribed as a pipe.
    text = re.sub(r"^[｜|]\s*(\d{1,2})\s*(?=[\u4e00-\u9fff])", r"\1  ", text)
    if ocr.WINDOWS and re.fullmatch(r"[−+-]?\d+(?:\.\d+)?\s*±\s*\d+(?:\.\d+)?", text):
        return re.sub(r"\s*±\s*", "±", text)
    # Keep caption markers separate from the title for exact target lookup.
    for prefix in (FIGURE_CAPTION, TABLE_CAPTION):
        if caption_label(text, prefix):
            boundary = prefix.match(text).end()
            if text[boundary:] and not text[boundary].isspace():
                return text[:boundary] + " " + text[boundary:]
    return text


def _norm(text: str) -> str:
    return "".join(unicodedata.normalize("NFKC", text).split()).casefold()


def _cy(line: TextLine) -> float:
    return (line.bbox.y0 + line.bbox.y1) / 2


def _height(line: TextLine) -> float:
    return max(1., line.bbox.y1 - line.bbox.y0)


def _same_row(a: TextLine, b: TextLine) -> bool:
    return abs(_cy(a) - _cy(b)) <= .5 * max(_height(a), _height(b))


def merge_overlays(native: list[TextLine], fresh: list[TextLine]) -> list[TextLine]:
    """Prefer a usable text layer where the *same ink* was read twice.

    Repeated values in different cells and duplicate sentences on different
    rows are intentionally distinct. A short overlay should not swallow a
    whole recognized sentence.
    """
    kept: list[TextLine] = []
    for line in [*native, *fresh]:
        box = line.bbox
        w = max(.01, box.x1 - box.x0)
        key = _norm(line.text)
        replace = []
        for other in kept:
            if not _same_row(line, other):
                continue
            prev = other.bbox
            pw = max(.01, prev.x1 - prev.x0)
            overlap = min(prev.x1, box.x1) - max(prev.x0, box.x0)
            if overlap < .52 * min(w, pw):
                continue
            prior = _norm(other.text)
            if key == prior or key in prior or overlap >= .65 * w:
                break
            if prior in key and len(key) > len(prior) and overlap >= .7 * pw:
                replace.append(other)
        else:
            for old in replace:
                kept.remove(old)
            kept.append(line)
    return kept


def rows(lines: list[TextLine]) -> list[list[TextLine]]:
    grouped: list[list[TextLine]] = []
    for line in sorted(lines, key=_cy):
        if grouped and _same_row(grouped[-1][0], line):
            grouped[-1].append(line)
        else:
            grouped.append([line])
    for group in grouped:
        group.sort(key=lambda cell: cell.bbox.x0)
    return grouped


def _aligned(a: TextLine, b: TextLine) -> bool:
    x, y = a.bbox, b.bbox
    return min(abs(x.x0 - y.x0), abs(x.x1 - y.x1),
               abs((x.x0 + x.x1) - (y.x0 + y.x1)) / 2) <= 1.45 * max(_height(a), _height(b))


def _grid_row(row: list[TextLine]) -> bool:
    return (2 <= len(row) <= 48
            and all(cell.zone == "body" and len(cell.text) <= 44 for cell in row)
            and all(b.bbox.x0 > a.bbox.x1 for a, b in zip(row, row[1:])))


def parallel_columns(lines: list[TextLine], width: float) -> bool:
    """Require actual prose on both sides of a common gutter, beyond aligned values."""
    mid = width / 2
    left, right = [], []
    for line in lines:
        b = line.bbox
        if (line.zone != "body" or b.x1-b.x0 < .26*width or len(line.text) < 14
                or len(re.findall(r"[a-zA-Z\u4e00-\u9fff]", line.text)) < 9):
            continue
        if b.x1 < mid:
            left.append(_cy(line))
        elif b.x0 > mid:
            right.append(_cy(line))
    return (len(left) >= 3 and len(right) >= 3 and
            max(min(left), min(right)) <= min(max(left), max(right)))


def table_grids(lines: list[TextLine], *, column_width: float = 0):
    """Find repeated aligned columns; reject prose, chart ticks and page furniture."""
    if column_width:
        # On a two-column page the left paragraph and the right numeric row
        # can share a baseline. They never form one row of a table.
        mid = column_width / 2
        yield from table_grids([l for l in lines if l.bbox.x1 < mid])
        yield from table_grids([l for l in lines if l.bbox.x0 > mid])
        return
    groups = rows(lines)
    start = 0
    while start < len(groups):
        header = groups[start]
        if not _grid_row(header):
            start += 1
            continue
        captioned = bool(start and len(groups[start-1]) == 1
                         and caption_label(groups[start-1][0].text, TABLE_CAPTION))
        end = start + 1
        while end < len(groups):
            prev, row = groups[end-1], groups[end]
            if (len(row) != len(header) or not _grid_row(row)
                    or _cy(row[0]) - _cy(prev[0]) > 3.4 * max(_height(row[0]), _height(prev[0]))
                    or not all(_aligned(x, y) for x, y in zip(prev, row))):
                break
            end += 1
        data = groups[start+1:end]
        numeric = sum(any(re.search(r"\d", c.text) for c in row[1:]) for row in data)
        if (data and (captioned or (len(data) >= 2 and numeric == len(data)))
                and not any(re.search(r"[。！？；]$", c.text) for row in data for c in row)):
            yield groups[start:end]
            start = end
        else:
            start += 1


def in_box(line: TextLine, area: pymupdf.Rect) -> bool:
    b = line.bbox
    return area.x0 <= (b.x0 + b.x1)/2 <= area.x1 and area.y0 <= _cy(line) <= area.y1


def _scan_rules(page: pymupdf.Page):
    """Locate long, thin horizontal rules in a raster, in display points.

    Reuse the native three-rule and aligned-column checks below. A stripe
    alone never establishes a table, and empty cells remain empty.
    """
    area = page.rect
    ink = ocr.gray_pixels(ocr.render(page, area, 180)) < 220
    height, width = ink.shape
    sx, sy = area.width / width, area.height / height
    possible = np.flatnonzero(ink.sum(axis=1) >= .24 * width)
    if len(possible) > height * .30:
        return
    bands = []
    for y in possible.tolist():
        runs = np.flatnonzero(np.diff(ink[y], prepend=False, append=False)).reshape(-1, 2)
        for left, right in runs.tolist():
            if right-left < .24 * width:
                continue
            # Adjacent rows often represent one antialiased rule. At most
            # four non-overlapping runs this wide can occur on one row.
            for band in reversed(bands[-8:]):
                if (y == band[1]+1 and abs(left-band[2])*sx < 2
                        and abs(right-band[3])*sx < 2):
                    band[1] = y
                    break
            else:
                bands.append([y, y, left, right])
    for top, bottom, left, right in bands:
        if (bottom-top+1)*sy <= 2:
            yield area.y0 + (top+bottom+1)*.5*sy, area.x0 + left*sx, area.x0 + right*sx


def ruled_areas(page: pymupdf.Page, lines: list[TextLine]):
    """Return physical boundaries without assuming all cells are recoverable."""
    titles = [l for l in lines if l.zone not in ("figure", "footer")
              and caption_label(l.text, TABLE_CAPTION)]
    try:
        matrix, bounds = page.rotation_matrix, page.rect
        paths = page.get_cdrawings()
    except (AttributeError, ValueError, RuntimeError, MemoryError):
        return
    rules, pieces = [], []
    for path in paths:
        if "rect" not in path:
            continue
        b = pymupdf.Rect(path["rect"]) * matrix
        if b.height > 2 or b.width < 12:
            continue
        if path["type"] == "s" and b.width >= bounds.width * .24:
            rules.append((b.y0, b.x0, b.x1))
        elif path["type"] == "f" and b.y0 < bounds.height * .91:
            pieces.append((b.y0, b.x0, b.x1))

    if ocr.WINDOWS and not rules and any(t.source == "ocr" for t in titles):
        try:
            rules.extend(_scan_rules(page))
        except (RuntimeError, ValueError, MemoryError):
            pass
    rules.sort()
    for title in titles:
        cap = title.bbox
        top = next(((y, x0, x1) for y, x0, x1 in rules if -3 <= y-cap.y1 <= 90
                    and x0 < cap.x1 and x1 > cap.x0), None)
        if not top:
            continue
        y0, x0, x1 = top
        matched = [y for y, x, end in rules if y > y0+4 and abs(x-x0) < 2 and abs(end-x1) < 2]
        if len(matched) < 2 or matched[0]-y0 > 55 or matched[1]-matched[0] < 15:
            continue
        sep, y1 = matched[:2]
        yield pymupdf.Rect(x0, y0, x1, y1), sep, caption_label(title.text, TABLE_CAPTION)

    # Some PDF producers paint a separate short rectangle per cell border.
    # Repeated internal cuts on three different baselines indicate an
    # unnumbered or continued table, even when no closed grid is present.
    strokes = []
    for y, x0, x1 in sorted(pieces):
        if strokes and abs(strokes[-1][0]-y) < 1.5 and abs(strokes[-1][-1]-x0) < 3:
            strokes[-1].append(x1)
        else:
            strokes.append([y, x0, x1])
    group = []
    for stroke in [*strokes, None]:
        if stroke and (len(stroke) < 4 or stroke[-1]-stroke[1] < bounds.width * .5):
            continue
        if (group and stroke and abs(group[0][2]-stroke[1]) < 3
                and abs(group[0][-1]-stroke[-1]) < 3):
            continue
        if group and (not stroke or any(abs(stroke[i]-group[0][i]) > 3 for i in (1, 2, -1))):
            top, bottom = group[0], group[-1]
            if len(group) >= 3 and bottom[0]-top[0] >= 35:
                area = pymupdf.Rect(top[1], top[0], top[-1], bottom[0])
                if not any(area.y0-90 <= t.bbox.y1 <= area.y1 for t in titles):
                    # A table cut by the page break can have an open last row.
                    if area.y1 >= .8 * bounds.height:
                        for l in sorted(lines, key=_cy):
                            b = l.bbox
                            if _cy(l) <= area.y1 or l.zone != "body":
                                continue
                            if (b.y0 > area.y1+14 or b.x0 < area.x0 or b.x1 > area.x1
                                    or b.x1-b.x0 > area.width*.5):
                                break
                            area.y1 = b.y1
                    yield area, None, ""
            group = []
        if stroke:
            group.append(stroke)


def ruled_grids(areas, lines: list[TextLine]):
    """Recover captioned three-rule tables with ragged rows and section headings.

    A partial native grid often covers only the two-tier header. Require all
    three strokes to span the same column and the rows to agree geometrically.
    Leave complex merged tables to the native parser and the page image.
    """
    for area, sep, _ in areas:
        if sep is None:
            continue
        cells = [l for l in lines if l.zone == "body" and in_box(l, area)]
        header = rows([l for l in cells if _cy(l) < sep])
        body = rows([l for l in cells if _cy(l) >= sep])
        counts = Counter(len(row) for row in body if 2 <= len(row) <= 32)
        if not header or not counts:
            continue
        n, repeats = counts.most_common(1)[0]
        if ocr.WINDOWS and any(c.source == "ocr" for c in cells):
            # Missing/uncertain values can make the shorter rows as common
            # as complete rows. Prefer the wider repeated layout only when
            # the header independently confirms that column count.
            n = max([n, *(len(row) for row in header if counts[len(row)] == repeats)])
        if repeats < 2 or len(body) > 3 * repeats:
            continue
        reference = next(row for row in body if len(row) == n)
        centers = [(c.bbox.x0 + c.bbox.x1)/2 for c in reference]
        grid = []
        for group in header + body:
            if len(group) == n and all(_aligned(a,b) for a,b in zip(group, reference)):
                grid.append(group)
                continue
            # Preserve genuinely empty cells, including a missing final value.
            row = [None] * n
            for cell in group:
                cx = (cell.bbox.x0 + cell.bbox.x1)/2
                j = min(range(n), key=lambda k: abs(centers[k]-cx))
                if row[j] is not None or (_cy(cell) >= sep and not _aligned(cell, reference[j])):
                    break
                row[j] = cell
            else:
                grid.append(row)
                continue
            break
        else:
            yield area, grid, len(header)


_NUMBER = re.compile(r"\d{1,3}([.,])\d{3}")


def _separator_glyph(page: pymupdf.Page, line: TextLine) -> str:
    """Corroborate the punctuation with its visible shape between isolated digits."""
    area = (line.bbox.rect() + (-2, -2, 2, 2)) & page.rect
    ink = ocr.gray_pixels(ocr.render(page, area, 420)) < 155
    runs = np.flatnonzero(np.diff(ink.any(axis=0), prepend=False, append=False)).reshape(-1, 2)
    if len(runs) != len(line.text):
        return ""
    heights = [np.ptp(np.nonzero(ink[:, x0:x1])[0]) + 1 for x0, x1 in runs]
    x0, x1 = runs[-4]
    h = heights[-4]
    digit_h = float(np.median(heights))
    if digit_h < 15 or h > digit_h * .55:
        return ""
    if h >= digit_h * .2 and h > (x1-x0) * 1.2:
        return ","
    if h < digit_h * .20 and h <= (x1-x0) * 1.15:
        return "."
    return ""


def recheck_separators(page: pymupdf.Page, grid: list[list[TextLine]], rect: pymupdf.Rect) -> dict:
    """Re-read visually ambiguous punctuation without using sums or expected values.

    A mixed-format column merely triggers a check. Only two matching local
    re-reads *and* the enlarged source glyph can change a separator. Numeric
    digits and the text layer are never replaced.
    """
    targets = []
    for column in zip(*grid[1:]):
        numeric = [c for c in column if c.source == "ocr" and _NUMBER.fullmatch(c.text)]
        if len({c.text[-4] for c in numeric}) == 2:
            targets.extend(numeric)
    if not targets:
        return {}
    crop = (rect + (-15, -10, 15, 10)) & page.rect
    changes = 0
    try:
        passes = [ocr.read_image(ocr.render(page, crop, dpi), crop, dpi=dpi)
                  for dpi in (320, 450)]
        for cell in targets:
            votes = []
            for reading in passes:
                matches = [word for word in reading.lines if in_box(cell, word.bbox)
                           and _NUMBER.fullmatch(word.text)]
                if len(matches) == 1:
                    votes.append(matches[0])
            if len(votes) != 2 or votes[0].text != votes[1].text:
                continue
            text = votes[0].text
            if (text != cell.text and text[:-4] == cell.text[:-4] and text[-3:] == cell.text[-3:]
                    and text[-4] == _separator_glyph(page, cell)):
                cell.rawText = cell.rawText or cell.text
                cell.text = text
                cell.confidence = min(word.confidence for word in votes)
                changes += 1
        return {"bbox": dict(zip(("x0", "y0", "x1", "y1"), crop)),
                "passes": [reading.record() for reading in passes],
                "checked": len(targets), "changed": changes}
    except (ValueError, RuntimeError, MemoryError):
        return {"status": "restricted", "detail": "表格数字分隔符局部重读失败"}


def column_order(lines: list[TextLine], width: float, *, parallel: bool = False) -> tuple[list[TextLine], bool]:
    """Read clear parallel columns independently, leave table rows intact."""
    vertical = [line for group in rows(lines) for line in group]
    # A spanning title, table, figure or footer starts a new layout block.
    mid = width / 2
    result: list[TextLine] = []
    left, right = [], []
    multi = False

    def flush():
        nonlocal multi
        if (len(left) >= 2 and len(right) >= 2
                and max(_cy(left[0]), _cy(right[0])) <= min(_cy(left[-1]), _cy(right[-1]))):
            result.extend(left)
            result.extend(right)
            multi = True
        else:
            result.extend(sorted(left + right, key=_cy))
        left.clear()
        right.clear()

    for line in vertical:
        local = line.zone == "body" or (parallel and line.zone in ("table", "figure"))
        if local and line.bbox.x1 < mid:
            left.append(line)
        elif local and line.bbox.x0 > mid:
            right.append(line)
        else:
            flush()
            result.append(line)
    flush()
    return result, multi
