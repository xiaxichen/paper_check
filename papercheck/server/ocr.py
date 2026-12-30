"""Local OCR for the current page. The helper receives a PNG on stdin only."""

from __future__ import annotations

from dataclasses import dataclass, field
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading

import numpy as np
import pymupdf

from . import ocr_process, ocr_rapid

MAX_PIXELS = 10_000_000
WINDOWS = sys.platform == "win32"
LEGACY_FINGERPRINT = "macOS Vision"
_compile_lock = threading.Lock()
_build_dir: tempfile.TemporaryDirectory | None = None
_document = ContextVar("papercheck_ocr_document",default=None)


@contextmanager
def document_session():
    """Reuse startup state inside a single draft and release it even on failure."""
    with ExitStack() as resources:
        token=_document.set((resources,{}))
        try:
            yield
        finally:
            _document.reset(token)


@contextmanager
def _helper_home():
    prefix = "papercheck-ocr-" if WINDOWS else "papercheck-vision-"
    scope=_document.get()
    if scope is None:
        with tempfile.TemporaryDirectory(prefix=prefix) as scratch:
            yield scratch
        return
    resources,session=scope
    if "home" not in session:
        session["home"]=resources.enter_context(tempfile.TemporaryDirectory(prefix=prefix))
    yield session["home"]


def engine_info() -> dict:
    return dict(ocr_rapid.ENGINE) if WINDOWS else {"engine": "macOS Vision"}


def cache_fingerprint() -> str:
    return ocr_rapid.FINGERPRINT if WINDOWS else LEGACY_FINGERPRINT


def cache_matches(index: dict) -> bool:
    # Indexes predating Windows were written with Vision. Historical loads
    # remain available regardless of the currently installed engine.
    if index.get("ocrFingerprint", LEGACY_FINGERPRINT) != cache_fingerprint():
        return False
    if WINDOWS:
        regions = (r for p in index.get("pages", []) for r in p.get("ocr", {}).get("regions", []))
        figures = [*index.get("figures", []),
                   *(f for p in index.get("pages", []) for f in p.get("figures", []))]
        if (any(r.get("status") == "unavailable" for r in regions)
                or any(f.get("visual", {}).get("ocr", {}).get("status") == "unavailable" for f in figures)):
            return False
    return True


class OCRUnavailable(Exception):
    """Only fixed error descriptions, never paths, OCR payloads or stderr."""


def _helper() -> Path:
    """The desktop app supplies its signed helper. Source checkouts can build it."""
    configured = os.environ.get("PAPERCHECK_OCR_HELPER")
    if configured:
        path = Path(configured)
        if path.is_absolute() and path.is_file() and os.access(path, os.X_OK):
            return path
        raise OCRUnavailable("本机 OCR 程序路径无效或缺少执行权限")
    if sys.platform != "darwin":
        raise OCRUnavailable("本机未提供离线 OCR 文字识别服务")
    here = Path(__file__).resolve()
    workspace = here.parents[2]
    for path in (here.with_name("PapercheckOCR"),
                 workspace / "文档自查.app/Contents/MacOS/PapercheckOCR"):
        if path.is_file() and os.access(path, os.X_OK):
            return path
    source = workspace / "scripts/ocr/VisionOCR.swift"
    if not source.is_file():
        raise OCRUnavailable("未找到本机 OCR 程序")
    # Never compile in a project cache or in the user's document directory.
    global _build_dir
    with _compile_lock:
        if _build_dir is None:
            _build_dir = tempfile.TemporaryDirectory(prefix="papercheck-vision-")
            dest = Path(_build_dir.name) / "PapercheckOCR"
            try:
                subprocess.run(
                    ["/usr/bin/swiftc", "-module-cache-path", str(dest.parent / "Modules"),
                     str(source), "-o", str(dest)],
                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, timeout=120, check=True,
                )
            except (OSError, subprocess.SubprocessError):
                raise OCRUnavailable("本机 OCR 程序构建失败") from None
        path = Path(_build_dir.name) / "PapercheckOCR"
        if not path.is_file():
            raise OCRUnavailable("未找到可用的本机 OCR 程序")
        return path


@dataclass
class Observation:
    text: str
    bbox: pymupdf.Rect
    confidence: float
    source: str = "ocr"
    raw_text: str = ""
    uncertain: bool = False
    check: dict = field(default_factory=dict)

    @property
    def rereads(self) -> int:
        if WINDOWS:
            return len(self.check.get("reads", []))
        return 2 if self.uncertain else 0

    @property
    def ambiguous_code(self) -> bool:
        # Mixed-case identifiers can contain a letter visually indistinguishable
        # from a digit, even when the OCR engines agree. Leave the token intact.
        # An explicit identifier can look like an ordinary number after
        # recognition (e.g. a capital I between digits can become 1). The
        # recognition score measures readability, not identifier identity.
        for match in re.finditer(
            r"(?:\b(?:code|identifier|label|id|specimen\s+(?:no\.?|number)|batch(?:\s+ref)?)\b|"
            r"编号|批号|识别码|编码|标识码)\s*[:：#]?\s*([A-Za-z0-9]{3,20})(?![A-Za-z0-9_]|\.\d|[/-]\w)",self.text,re.I,
        ):
            identifier=match[1]
            if (re.search("[a-zA-Z]",identifier) and re.search("[0-9]",identifier)
                    and re.search("[0O1Il]",identifier)
                    and not re.fullmatch(r"\d+(?:mg|mL|ng|ug|min|kg|h)",identifier,re.I)):
                return True
        if self.confidence > .5 or not self.text.isascii():
            return False
        for token in re.findall(r"[a-zA-Z0-9]+", self.text):
            if (any(c.isdigit() for c in token) and any(c.islower() for c in token)
                    and any(c in "IO" for c in token)):
                return True
        return False


@dataclass
class Reading:
    lines: list[Observation] = field(default_factory=list)
    status: str = "ok"
    detail: str = ""
    attempts: int = 0
    revision: int = 0
    dpi: int = 0
    uncertain: list[Observation] = field(default_factory=list)

    def checked(self):
        yield from (line for line in self.lines if line.check)
        yield from (line for line in self.uncertain if line.check and line.uncertain)

    def record(self) -> dict:
        return {
            **engine_info(), "revision": self.revision,
            "attempts": self.attempts, "retried": max(0, self.attempts - 1),
            "status": self.status, "detail": self.detail, "dpi": self.dpi,
            "recognizedLineCount": len(self.lines),
            **({"localRereads": sum(l.rereads for l in self.checked())}
               if WINDOWS else
               {"verifiedEnglishChanges": sum(bool(line.raw_text) for line in self.lines)}),
            "uncertainLineCount": len(self.uncertain),
        }


def _rapid_result(png: bytes, home: str) -> bytes:
    if not 0 < len(png) <= ocr_rapid.MAX_PNG:
        raise OCRUnavailable("本机 OCR 输入图像过大或为空")
    scope = _document.get()
    if scope is None:
        return ocr_process.single(png, home)
    resources, session = scope
    worker = session.get("worker")
    if worker is not None and worker.child.returncode == ocr_rapid.INIT_FAILED:
        raise OCRUnavailable("本机离线 OCR 组件缺失或校验失败")
    if worker is None or worker.child.returncode is not None:
        worker = ocr_process.DraftWorker(home)
        resources.callback(worker.close)
        session["worker"] = worker
    try:
        return worker.read(png)
    except (OSError, subprocess.SubprocessError):
        # A timeout or corrupt frame affects this image only. Recreate the
        # worker for a later page, except after a failed model initialization.
        worker.close()
        if worker.child.returncode == ocr_rapid.INIT_FAILED:
            raise OCRUnavailable("本机离线 OCR 组件缺失或校验失败") from None
        raise


def _recognize(png: bytes, area: pymupdf.Rect) -> tuple[int, list[Observation]]:
    """Bounded local call. Only the current image and a minimal environment pass."""
    try:
        with _helper_home() as scratch:
            home = str(Path(scratch).resolve())
            if WINDOWS:
                payload = _rapid_result(png, home)
            else:
                # CoreFoundation may otherwise consult the logged-in user's
                # home even when HOME is unset.
                child_environment = {"PATH":"/usr/bin:/bin", "HOME":home,
                                     "CFFIXED_USER_HOME":home, "TMPDIR":home+"/"}
                result = subprocess.run(
                    [str(_helper())], input=png, stdout=subprocess.PIPE, cwd=home,
                    stderr=subprocess.DEVNULL, timeout=45, env=child_environment,
                )
                if result.returncode:
                    raise OCRUnavailable("本机 OCR 文字识别服务不可用")
                payload = result.stdout
    except subprocess.TimeoutExpired:
        raise OCRUnavailable("本机 OCR 识别超时") from None
    except (OSError, subprocess.SubprocessError):
        raise OCRUnavailable("本机离线 OCR 组件缺失或运行失败") from None
    if len(payload) > ocr_rapid.MAX_RESULT:
        raise OCRUnavailable("本机 OCR 识别结果过大")
    try:
        data = json.loads(payload.decode("utf-8"))
        if (type(data["revision"]) is not int or not isinstance(data["lines"], list)
                or WINDOWS and data["revision"] != ocr_rapid.REVISION):
            raise ValueError
        lines = []
        for item in data["lines"]:
            text = item["text"].strip()
            score = float(item["confidence"])
            raw = [float(v) for v in item["bbox"]]
            if not text or len(raw) != 4 or not all(map(math.isfinite, raw)) or not 0 <= score <= 1:
                continue
            x0, y0, x1, y1 = [min(1., max(0., x)) for x in raw]
            if x1 <= x0 or y1 <= y0:
                continue
            box = pymupdf.Rect(area.x0 + x0 * area.width, area.y0 + y0 * area.height,
                              area.x0 + x1 * area.width, area.y0 + y1 * area.height)
            check = item.get("check", {}) if WINDOWS else (
                {"fastFallback":True} if data.get("fastFallback") is True else {})
            if not isinstance(check, dict) or not isinstance(check.get("reads", []), list):
                raise ValueError
            lines.append(Observation(text, box, round(score, 3),
                                     raw_text=item.get("rawText", "").strip(),
                                     uncertain=item.get("uncertain") is True, check=check))
        return data["revision"], lines
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError, RecursionError):
        raise OCRUnavailable("本机 OCR 识别结果格式异常") from None


def render(page: pymupdf.Page, area: pymupdf.Rect, dpi: int) -> pymupdf.Pixmap:
    """Cap work for posters and accidentally huge page boxes."""
    scale = min(dpi / 72, math.sqrt(MAX_PIXELS / max(1, area.get_area())),
                5000 / max(1, area.width, area.height))
    return page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=area, annots=False,
                           colorspace=pymupdf.csRGB, alpha=False)


def gray_pixels(pix: pymupdf.Pixmap) -> np.ndarray:
    gray = pymupdf.Pixmap(pymupdf.csGRAY, pix)
    return np.frombuffer(gray.samples, dtype=np.uint8).reshape(gray.height, gray.width, gray.n)[:, :, 0]


def low_definition(pix: pymupdf.Pixmap) -> bool:
    """Detect near-blank / heavily defocused scans, including spurious OCR hits."""
    if min(pix.width, pix.height) < 20:
        return True
    gray = gray_pixels(pix)
    if int(gray.max()) - int(gray.min()) < 24:
        return True
    # Compare nearby pixels across strokes. A single page edge should not turn
    # an otherwise unreadable image into a high-quality page.
    crop = gray[4:-4, 4:-4]
    edge = np.abs(np.subtract(crop[:, 1:], crop[:, :-1], dtype=np.int16))
    return np.count_nonzero(edge > 26) < min(120, max(12, edge.size * 0.00012))


def read_image(pix: pymupdf.Pixmap, area: pymupdf.Rect, *, dpi: int = 0) -> Reading:
    """Read an already-rendered image and return only text supported by visible ink."""
    reading = Reading(attempts=1, dpi=dpi)
    if low_definition(pix):
        reading.status, reading.detail = "restricted", "图像模糊或缺少可分辨的笔画"
        return reading
    try:
        reading.revision, lines = _recognize(pix.tobytes("png"), area)
    except OCRUnavailable as exc:
        reading.status, reading.detail = "unavailable", str(exc)
        return reading
    # Vision's Chinese recognizer often scores exact short strings at 0.3.
    # Never promote isolated punctuation, random strokes or weak guesses.
    reading.uncertain = [line for line in lines if line.uncertain or line.ambiguous_code
                         or line.check.get("fastFallback")]
    minimum = ocr_rapid.MIN_CONFIDENCE if WINDOWS else .25
    reading.lines = [line for line in lines if not line.uncertain and not line.check.get("fastFallback")
                     and line.confidence >= minimum and re.search(r"[^\W_]", line.text)]
    if reading.uncertain:
        disagreement = ("局部文字或数字识别存疑，请对照原图核实" if WINDOWS
                        else "英文字符复读结果存在分歧，请对照原图核实")
        reading.detail = (disagreement
                          if any(l.uncertain for l in reading.uncertain)
                          else "英文短码包含形似的字母与数字，请对照原图核实")
    if any(line.check.get("fastFallback") for line in lines):
        reading.detail = "精准识别暂时不可用，已使用本机快速识别。请对照原图核实中文与数字。"
    if not reading.lines:
        reading.status = "restricted"
        reading.detail = reading.detail or "图像中未识别出可靠文字"
    return reading


def read_page(page: pymupdf.Page, area: pymupdf.Rect, first_dpi: int,
              retries: int = 2, source_dpi: int = 0) -> Reading:
    """Retry an unreadable region at alternate sampling densities, at most twice."""
    dpis = [first_dpi, first_dpi + 45, max(120, first_dpi - 30)]
    for attempt, dpi in enumerate(dpis[:1 + retries], start=1):
        try:
            pix = render(page, area, dpi)
            reading = read_image(pix, area, dpi=dpi)
            # Upsampling a very small thumbnail cannot restore missing strokes.
            # A few confidently guessed glyphs should not count as a legible page.
            if (reading.lines and 0 < source_dpi < 65
                    and max(l.bbox.height * source_dpi / 72 for l in reading.lines) < 9):
                reading.lines.clear()
                reading.status, reading.detail = "restricted", "扫描源图分辨率过低，文字模糊"
        except (RuntimeError, ValueError, MemoryError):
            reading = Reading(status="restricted", detail="图像区域渲染失败", dpi=dpi)
        reading.attempts = attempt
        if reading.status != "restricted":
            break
    return reading
