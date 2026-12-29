"""I01: compare visible error-bar geometry on labeled, independent cohort plots.

Only the current read-only snapshot is opened. Common templates, unlabelled art,
a matching line silhouette, or common nominal sampling times are insufficient.
"""
from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from pathlib import Path
import re

from .findings import CheckResult, make_finding
from .units import DocumentText, TextUnit, KIND_FIGURE_CAPTION

_CAPTION = re.compile(r"^(?:图|Fig(?:ure)?\.?)\s*(\d+(?:[.\-–]\d+)*)", re.I)
_COHORT = re.compile(
    r"(?:队列|组别|cohort|group)\s*[-:：]?\s*([A-Za-z0-9]+|[甲乙丙丁戊己庚辛壬癸一二三四五六七八九十])"
    r"|([甲乙丙丁戊己庚辛壬癸一二三四五六七八九十A-Za-z0-9]+)\s*组", re.I)
_MEASURED = re.compile(r"实测|观测|观察值|药时曲线|血药浓度|observed|measured", re.I)
_OTHER = re.compile(r"仅预测|模拟曲线|仅模拟|预测曲线|模型预测|方案示意|示意图|预测值|仿真|predicted|simulated", re.I)
_SHARED = re.compile(
    r"共用|共享|沿用|引自|摘自|同一(?:批|组|数据|队列)|重绘|转载|复绘|引用自|重复展示|"
    r"shared (?:control|data)|reproduced|same (?:cohort|data)", re.I)
_MAX_FIGURES = 80


@dataclass(frozen=True)
class _Figure:
    unit: TextUnit
    label: str
    cohort: str
    paragraph: int


def _candidates(doc, index):
    figures = []
    seen = set()
    locations = {u.locationId: u for u in index.units}
    def confirms_shared(text):
        for m in _SHARED.finditer(text):
            local=re.split(r"[。；，;,\n]",text[:m.start()])[-1][-18:]
            if not re.search(r"未|没有|不曾|并非|不是|无共用|不共用|(?<!非)不$|\b(?:no|not|without)\b",local,re.I):
                return True
        return False

    stated = set()
    for u in doc.units:
        if u.unread or u.kind==KIND_FIGURE_CAPTION or re.search(r"参考文献|references",u.section or "",re.I):
            continue
        for sentence in re.split(r"[。；;\n]",u.text):
            labels=re.findall(r"(?:图|Fig(?:ure)?\.?)\s*(\d+(?:[-.]\d+)*)",sentence,re.I)
            if len(set(labels))>1 and confirms_shared(sentence):
                stated.update(labels)
    for n, unit in enumerate(doc.units):
        cap = _CAPTION.match(unit.text)
        cohort = _COHORT.search(unit.text)
        if not cap or not cohort or not _MEASURED.search(unit.text) or _OTHER.search(unit.text):
            continue
        label = cap[1]
        group = (cohort[1] or cohort[2]).strip().upper()
        if not group or (label, group) in seen:
            continue
        seen.add((label, group))
        nearby = [u.text for u in doc.units[max(0, n-2):n+3]
                  if u.page == unit.page and not _CAPTION.match(u.text)]
        if label in stated or confirms_shared(unit.text) or any(confirms_shared(t) and (
                re.search(r"图\s*" + re.escape(label) + r"(?!\d)", t)
                or re.search(r"^(?:注|图注|说明)|两图|两[组个]|队列|对照", t)) for t in nearby):
            continue
        loc = locations.get(unit.unit_id)
        if loc:
            figures.append(_Figure(unit, label, group, loc.paragraphNo))
    return figures


def _measure(pix):
    """Find isolated capped vertical strokes and a visible marker between caps.

    Retain only relative x/top/centre/bottom positions. Axes, grid lines and
    empty frames fail the size, marker and non-flat sequence tests.
    """
    import numpy as np
    import pymupdf
    if not pix.colorspace or min(pix.width, pix.height) < 70:
        return ()
    if pix.colorspace.n != 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    while max(pix.width, pix.height) > 1100:
        pix.shrink(1)
    pixels = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    ink = (pixels[:, :, :3].min(axis=2) < 160)
    if pix.alpha:
        ink &= pixels[:, :, -1] > 100
    height, width = ink.shape
    if ink.mean() > .45:
        return ()
    half = max(2, round(width * .005))
    bars = []
    columns = np.where(ink.sum(axis=0) >= max(9, .045 * height))[0]
    for x in columns:
        if x < half+1 or x >= width-half-1:
            continue
        # First and last ink pixels in each connected run.
        changes = np.flatnonzero(np.diff(ink[:, x], prepend=False, append=False))
        for y1, after in changes.reshape(-1, 2):
            span = after-y1
            if span < max(10, .045*height) or span > .55*height:
                continue
            y2 = after-1
            strip = ink[y1:after, x-half:x+half+1]
            # Short caps on BOTH sides, excluding thick filled bars and letters.
            wide = strip.all(axis=1)
            if (not wide[:2].any() or not wide[-2:].any() or wide.mean() > .66):
                continue
            peaks = np.flatnonzero(wide[span//4:span-span//4])
            if not len(peaks):
                continue
            mid = y1 + span//4 + int(np.median(peaks))
            if bars and x-bars[-1][0] <= max(3, width*.015):
                continue
            bars.append((int(x), int(y1), int(mid), int(y2)))
    if len(bars) < 3 or max(b[2] for b in bars)-min(b[2] for b in bars) < height*.06:
        return ()
    return tuple((x/width, top/height, center/height, bottom/height)
                 for x, top, center, bottom in bars)


def _docx_measurements(path, figures, measure=_measure):
    import docx
    from docx.image.image import Image
    from docx.image.exceptions import UnrecognizedImageError
    import pymupdf
    document = docx.Document(str(path))
    paragraphs = document.paragraphs
    images = {}
    for pos, para in enumerate(paragraphs, 1):
        refs = para._p.xpath(".//a:blip/@r:embed")
        if len(refs) == 1 and refs[0] in document.part.related_parts:
            images[pos] = document.part.related_parts[refs[0]]
    used = set()
    for fig in figures:
        # Associate only same/adjacent paragraphs, preferring the usual image-above-caption.
        order = (fig.paragraph, fig.paragraph-1, fig.paragraph+1)
        pos = next((n for n in order if n in images and n not in used), None)
        if pos is None:
            continue
        used.add(pos)
        try:
            raw = images[pos].blob
            if len(raw) > 24*1024*1024:
                continue
            image = Image.from_blob(raw)
            if image.px_width * image.px_height > 24_000_000:
                continue
            yield fig, measure(pymupdf.Pixmap(raw))
        except (ValueError, RuntimeError, KeyError, UnrecognizedImageError):
            continue


def _pdf_measurements(path, figures, index, measure=_measure):
    import pymupdf
    used = set()
    with pymupdf.open(path) as pdf:
        for fig in figures:
            loc = index.get_unit(fig.unit.unit_id)
            if not loc or not loc.bbox or not loc.pageNo:
                continue
            page = pdf[loc.pageNo-1]
            box = pymupdf.Rect(*(loc.bbox[k] for k in ("x0", "y0", "x1", "y1")))
            # A full scan has just one image covering the caption as well.
            # Reuse the physical chart bounds established during indexing.
            indexed = getattr(loc, "figureBbox", None)
            boxes = ([pymupdf.Rect(*(indexed[k] for k in ("x0", "y0", "x1", "y1")))]
                     if indexed else [pymupdf.Rect(info["bbox"]) * page.rotation_matrix
                                      for info in page.get_image_info()])
            if not boxes and hasattr(page, "cluster_drawings"):
                boxes = [r * page.rotation_matrix for r in page.cluster_drawings()]
            def distance(rect):
                if rect.y1 <= box.y0+3:
                    return abs(rect.y1 - box.y0)
                if rect.y0 >= box.y1-3:
                    return abs(rect.y0 - box.y1)+5
                return float("inf")
            regions = [r for r in boxes if r.width >= 65 and r.height >= 45
                       and r.x0 < box.x1 and r.x1 > box.x0 and distance(r) < 95
                       and (loc.pageNo, tuple(r)) not in used]
            if not regions:
                continue
            region = min(regions, key=distance)
            used.add((loc.pageNo, tuple(region)))
            scale = min(3, 850/max(region.width, region.height))
            pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=region, alpha=False)
            yield fig, measure(pix)


def check_figure_reuse(doc: DocumentText, index, snapshot: Path) -> CheckResult:
    result = CheckResult("AI13")
    candidates = _candidates(doc, index)
    if len({c.cohort for c in candidates}) < 2:
        return result
    if len(candidates) > _MAX_FIGURES:
        result.restricted_gaps.append({"reason": "复用筛查仅覆盖前 80 幅符合条件的图。"})
        candidates = candidates[:_MAX_FIGURES]
    source = _pdf_measurements(snapshot, candidates, index) if index.format == "pdf" else _docx_measurements(snapshot, candidates)
    measured = []
    try:
        measured = [(f, b) for f, b in source if b]
    except (ValueError, RuntimeError, OSError, KeyError, IndexError):
        result.restricted_gaps.append({"reason": "部分图像读取受限，未完成误差棒核查。"})
    inspected = {f.unit.unit_id for f, _ in measured}
    skipped = [f.label for f in candidates if f.unit.unit_id not in inspected]
    if skipped:
        result.restricted_gaps.append({"reason": "图 " + "、".join(skipped) + " 缺少清晰可定位的实测点与误差棒，复用情况待核。"})
    result.notes.append(f"实测点和误差棒可核对的图形共 {len(measured)} 幅。")
    for (a, aa), (b, bb) in combinations(measured, 2):
        if a.cohort == b.cohort or a.label == b.label or len(aa) != len(bb):
            continue
        if not all(all(abs(l-r) <= .007 for l, r in zip(u, v)) for u, v in zip(aa, bb)):
            continue
        xlocs = "、".join(f"{x[0]*100:.1f}%" for x in aa[:5])
        result.findings.append(make_finding(
            direction="AI13", local_id=f"I01-{len(result.findings)+1}",
            rule_id="AI13-FIG-REUSE", severity="Warning", category="I01",
            min_tier="standard", source=a.unit.to_source(), related=[b.unit.to_source()],
            reason=(f"图 {a.label} 与图 {b.label} 标注为不同队列，图内 {len(aa)} 处实测点及误差棒的相对位置重合"
                    f"（距图像左缘约 {xlocs}）。请核对两图的数据来源和共用关系。"),
        ))
    return result


def _single_line_markers(pix):
    """Locate markers on one isolated trace, without estimating numerical values."""
    import numpy as np
    import pymupdf

    if not pix.colorspace or min(pix.width, pix.height) < 70:
        return ()
    if pix.colorspace.n != 3:
        pix = pymupdf.Pixmap(pymupdf.csRGB, pix)
    while max(pix.width, pix.height) > 1100:
        pix.shrink(1)
    pixels = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    chroma = np.ptp(pixels[:, :, :3], axis=2)
    if chroma.max() <= 8:
        # Monochrome scans lack a colour cue. Require one pair of visible
        # axes and markers stable under two different brightness thresholds.
        from ..ocr_figures import plot_frames
        frames = plot_frames(pix, pymupdf.Rect(0, 0, pix.width, pix.height))
        if len(frames) != 1:
            return ()
        x0, y0, x1, y1 = map(round, frames[0])
        pad = max(3, round((y1-y0) * .015))
        if x1-x0 <= 4*pad or y1-y0 <= 4*pad:
            return ()
        region = pixels[y0+pad:y1-pad, x0+pad:x1-pad]
        traces = []
        for cutoff in (150, 197):
            ink = region[:, :, 0] < cutoff
            if pix.alpha:
                ink &= region[:, :, -1] >= 120
            traces.append(_marker_geometry(ink))
        a, b = traces
        if not a or len(a) != len(b) or max(abs(x-y) for x,y in zip(a,b)) > .015:
            return ()
        return a
    mask = chroma >= 78
    if pix.alpha:
        mask &= pixels[:, :, -1] >= 120
    return _marker_geometry(mask)


def _marker_geometry(mask):
    import numpy as np

    h, w = mask.shape
    widths = mask.sum(axis=0)
    segments = np.flatnonzero(np.diff(widths > 0, prepend=False, append=False)).reshape(-1,2)
    spans = [(i, j) for i,j in segments if j-i >= .48*w]
    if len(spans) != 1:
        return ()
    left, right = spans[0]
    pixels_on_line = mask[:, left:right]
    # Multi-line and shaded area charts usually have several separated bands
    # in a column. Reject those rather than attributing a turn to one cohort.
    high = h - 1 - pixels_on_line[::-1].argmax(axis=0)
    low = pixels_on_line.argmax(axis=0)
    if (high-low).max() > .15*h:
        return ()
    mids = (high + low) / 2
    if np.abs(np.diff(mids)).max() > h*.035:
        return ()
    thickness = widths[left:right]
    normal = float(np.median(thickness))
    if not 1 <= normal <= h*.045:
        return ()
    peaks = np.flatnonzero(thickness >= max(normal*1.45, normal+2))
    if peaks.size < 3:
        return ()
    groups = np.split(peaks, np.flatnonzero(np.diff(peaks) > max(4, .028*w))+1)
    ranges = [(a[0],a[-1]) for a in groups if len(a) >= 2 and a[-1]-a[0] < w*.08]
    if not 3 <= len(ranges) <= 48:
        return ()
    centers = np.array([(x0+x1)//2 for x0,x1 in ranges])
    if centers[0] > .045*w or centers[-1] < right-left-.045*w:
        return ()
    # Straight segments between evenly spaced markers distinguish a monthly
    # series from a decorative zigzag, legends and points on a smooth spline.
    dx = np.diff(centers)
    if dx.max() > 1.18*dx.min():
        return ()
    line = np.interp(np.arange(len(mids)), centers, mids[centers])
    if np.abs(line - mids).max() > .035*h:
        return ()
    return tuple(float(mids[x])/h for x in centers)


def check_chart_turns(doc, index, snapshot, existing, chart_scales=None):
    """Supplement table-backed AI05 with conservative visual checks of embedded plots."""
    from .ai05_figure import _extract_trend_claims
    from .units import KIND_PARAGRAPH, KIND_FOOTNOTE

    known = {f["source"].get("unitId") for f in existing
             if f["ruleId"] == "AI05-TREND-CONFLICT"}
    claims = {}
    captions = {}
    result = CheckResult("AI05")
    for unit in doc.units:
        if unit.kind == KIND_FIGURE_CAPTION and (m := _CAPTION.match(unit.text)):
            loc = index.get_unit(unit.unit_id)
            if loc and unit.text not in captions.setdefault(m[1], {}):
                captions[m[1]][unit.text] = _Figure(unit, m[1], "", loc.paragraphNo)
        elif unit.kind in (KIND_PARAGRAPH, KIND_FOOTNOTE) and unit.unit_id not in known:
            for claim in _extract_trend_claims(unit):
                if not re.search(r"逐月|持续|一直", claim.match_text):
                    continue
                if re.search(r"并未|并非|并不|除外|例外|没有|部分|倒序|逆序|反向|逆向|倒置|趋势不|未见", unit.text):
                    continue
                claims.setdefault(str(claim.figure_ref), []).append(claim)

    figures = [next(iter(captions[k].values())) for k in claims if len(captions.get(k, {})) == 1]
    if not figures:
        return result
    if len(figures) > _MAX_FIGURES:
        result.restricted_gaps.append({"reason": "单调走势核对仅覆盖前 80 幅匹配图。"})
        figures = figures[:_MAX_FIGURES]
    source = (_pdf_measurements(snapshot, figures, index, _single_line_markers)
              if index.format == "pdf" else _docx_measurements(snapshot, figures, _single_line_markers))
    seen = set()
    try:
        for fig, series in source:
            seen.add(fig.label)
            if len(series) < 3:
                result.restricted_gaps.append({"reason": f"图 {fig.label} 未分离出可核实的单系列测点，未据图判断趋势。"})
                continue
            result.notes.append(f"图 {fig.label} 已定位单系列折线的 {len(series)} 个测点，仅核对相对走势。")
            for claim in claims[fig.label]:
                decreasing = claim.trend_type == "单调下降"
                if not decreasing and claim.trend_type != "单调上升":
                    continue
                # Screen coordinates grow downward. Require a clear and sustained
                # excursion relative to image height, plus a change of direction.
                steps = [a-b for a,b in zip(series,series[1:])]
                if max(steps) < .05 or min(steps) > -.05:
                    continue
                step = steps.index(max(steps) if decreasing else min(steps))
                interval = f"从左到右第 {step+1} 至第 {step+2} 个测点"
                months = [int(i) for i in re.findall(r"(\d{1,2})\s*月", claim.raw_text)]
                if months:
                    if len(months) != 2 or months[1]-months[0]+1 != len(series):
                        continue
                    interval += f"（按文中时段对应 {months[0]+step} 月至 {months[0]+step+1} 月）"
                turn = "回升" if decreasing else "回落"
                scale = (chart_scales or {}).get(fig.label) or {}
                labels = scale.get("months", [])
                levels = scale.get("yTicksTopToBottom", [])
                confirmed = bool(len(months)==2 and len(levels)>=3 and len(labels)==len(series)
                                 and labels==list(range(months[0],months[1]+1)))
                if confirmed:
                    interval = f"{labels[step]} 月至 {labels[step+1]} 月"
                    detail = (f"横轴从左至右为 {labels[0]} 月至 {labels[-1]} 月，"
                              f"纵轴刻度由下至上从 {levels[-1]:g} 增至 {levels[0]:g}。"
                              "按相邻测点的高低即可核实该段与逐月变化的表述相反。")
                else:
                    detail = "依据图像中测点的相对位置判断，请核对纵轴方向和该段走势。"
                result.findings.append(make_finding(
                    direction="AI05",local_id=f"AI05-V{len(result.findings)+1}",
                    rule_id="AI05-VISUAL-TREND", severity="Error" if confirmed else "Warning",category="图文趋势",
                    min_tier="relaxed", source=claim.unit.to_source(),
                    related=[fig.unit.to_source()],
                    reason=(f"正文称“{claim.match_text}”，图 {fig.label} 的单条折线在{interval}处有{turn}。"
                            + detail),
                ))
    except (ValueError, KeyError, RuntimeError, OSError, IndexError):
        result.restricted_gaps.append({"reason":"部分图像读取受限，未完成走势图核对。"})
    for fig in figures:
        if fig.label not in seen:
            result.notes.append(f"图 {fig.label} 未找到可用于单系列走势图核对的嵌入图。")
    return result
