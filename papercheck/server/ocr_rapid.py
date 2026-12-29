"""Offline PP-OCRv6 worker for the Windows distribution.

Run with the bundled python.exe -IB -m server.ocr_rapid. By default stdin
is a single PNG and stdout is one UTF-8 JSON object. Within a document the
parent uses --stream and a four-byte, big-endian length before each payload.
Importing this module in the parent never imports an inference library.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys


REVISION = 1
INIT_FAILED = 3
MAX_PNG = 96 * 1024 * 1024
MAX_RESULT = 8 * 1024 * 1024
MAX_PIXELS = 24_000_000
VERSIONS = {
    "rapidocr": "3.10.1",
    "onnxruntime": "1.32.0",
    "opencv-python-headless": "5.1.0.95",
    "numpy": "2.5.5",
}
# Pinned resources from rapidocr-3.10.1-py3-none-any.whl. The recognition
# alphabet is in the ONNX metadata. No external character file is needed.
ASSETS = {
    "config.yaml": "9254b799ce02f41f4f1825fae9b800ccd5c49281ab6b3af57cded4d9d0d021ae",
    "default_models.yaml": "90e0159dead16c21adbf000014a46043c981ae097f041d92d8b19a52c2f2ed9a",
    "models/PP-OCRv6_det_small.onnx": "090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f",
    "models/PP-OCRv6_rec_small.onnx": "6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884",
    "models/ch_ppocr_mobile_v2.0_cls_mobile.onnx": "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c",
}
ALPHABET_SHA256 = "f7aa897ca828a4c7c9e2739c30f9161a33306d532f020bcdb91dcfb664a5507e"
PARAMS = {
    "Global.use_cls": False,
    "Global.log_level": "error",
    "Global.text_score": 0.30,  # Keep weak numeric candidates for a local check.
    "EngineConfig.onnxruntime.intra_op_num_threads": 2,
    "EngineConfig.onnxruntime.inter_op_num_threads": 1,
}
MIN_CONFIDENCE = 0.5
_NUMBER = re.compile(r"[−+\-]?\d+(?:[.,]\d+)*(?:±\d+(?:\.\d+)?)?[%％]?")
FINGERPRINT = hashlib.sha256(json.dumps(
    [REVISION, VERSIONS, ASSETS, ALPHABET_SHA256, PARAMS, MIN_CONFIDENCE],
    sort_keys=True, separators=(",", ":"),
).encode()).hexdigest()
ENGINE = {
    "engine": "RapidOCR", "engineVersion": VERSIONS["rapidocr"],
    "model": "PP-OCRv6 small", "runtime": "ONNX Runtime 1.32.0 CPU",
    "ocrFingerprint": FINGERPRINT,
}


def _offline(event, args):
    # This hook belongs only to the child. Block requests (including DNS),
    # attempts to launch another application and any fallback download tool.
    if event.startswith("socket.") or event in (
            "subprocess.Popen", "os.system", "os.posix_spawn", "os.exec", "os.startfile"):
        raise PermissionError("offline OCR")


def _no_download(*args, **kwargs):
    raise PermissionError("offline OCR")


def _check_assets(root: Path) -> None:
    for name, expected in ASSETS.items():
        path = root / name
        if sys.platform == "win32":
            # Check every component before opening it. A junction or cloud
            # placeholder in models/ must not trigger remote resolution.
            from .local_files import local_path
            local_path(path, fixed=True)
        if not path.is_file() or path.resolve() != path:
            raise ValueError("missing OCR asset")
        with path.open("rb") as data:
            if hashlib.file_digest(data, "sha256").hexdigest() != expected:
                raise ValueError("OCR asset integrity")


def _load_model():
    from importlib.metadata import version
    from importlib.util import find_spec

    root = Path(find_spec("rapidocr").origin).parent
    if sys.platform == "win32":
        site = Path(sys.executable).resolve().parent / "Lib" / "site-packages"
        if root != site / "rapidocr":
            raise ValueError("unexpected OCR location")
    if any(version(name) != expected for name, expected in VERSIONS.items()):
        raise ValueError("OCR runtime version")
    _check_assets(root)

    import onnxruntime as ort
    ort.disable_telemetry_events()
    import cv2
    cv2.setNumThreads(1)
    from rapidocr import RapidOCR
    from rapidocr.utils.download_file import DownloadFile

    # RapidOCR has separate fallback download paths for models, dictionaries
    # and fonts. Fail closed even if a resource disappears after validation.
    DownloadFile.run = staticmethod(_no_download)
    models = root / "models"
    model = RapidOCR(config_path=str(root / "config.yaml"), params={
        **PARAMS, "Global.model_root_dir": str(models),
        "Det.model_path": str(models / "PP-OCRv6_det_small.onnx"),
        "Rec.model_path": str(models / "PP-OCRv6_rec_small.onnx"),
        "Cls.model_path": str(models / "ch_ppocr_mobile_v2.0_cls_mobile.onnx"),
    })
    # Load once per draft. The pinned library otherwise initializes lazily.
    det, rec = model._load_det_model(), model._load_rec_model()
    for stage in (det, rec):
        if stage.session.session.get_providers() != ["CPUExecutionProvider"]:
            raise ValueError("OCR provider")
    alphabet = "\n".join(rec.session.get_character_list()).encode("utf-8")
    if hashlib.sha256(alphabet).hexdigest() != ALPHABET_SHA256:
        raise ValueError("OCR character list")
    return model


@dataclass
class Block:
    text: str
    score: float
    box: tuple[int, int, int, int]
    uncertain: bool = False
    check: dict | None = None

    def record(self, width, height):
        x0, y0, x1, y1 = self.box
        return {
            "text": self.text, "confidence": self.score,
            "bbox": [x0 / width, y0 / height, x1 / width, y1 / height],
            **({"uncertain": True} if self.uncertain else {}),
            **({"check": self.check} if self.check else {}),
        }


def _blocks(result, width: int, height: int) -> list[Block]:
    # RapidOCR already maps detection vertices back to the original image.
    if not result.txts:
        return []
    blocks = []
    for text, confidence, quad in zip(result.txts, result.scores, result.boxes, strict=True):
        score = float(confidence)
        if not text.strip() or not 0 <= score <= 1:
            continue
        if len(quad) != 4 or not all(math.isfinite(v) for point in quad for v in point):
            continue
        xs, ys = zip(*quad, strict=True)
        a, b = max(0, math.floor(min(xs))), max(0, math.floor(min(ys)))
        c, d = min(width, math.ceil(max(xs))), min(height, math.ceil(max(ys)))
        if a < c and b < d:
            blocks.append(Block(text.strip(), score, (a, b, c, d)))
    return blocks


def _reread(model, crop):
    answer = model.recognize_txt([crop])
    score = float(answer.scores[0])
    if not 0 <= score <= 1:
        raise ValueError("OCR confidence")
    return answer.txts[0].strip(), score


def _compact(text):
    return "".join(text.split())


def _supported(left, right, combined):
    """The crop may remove a duplicated boundary, never invent a character."""
    a, b, whole = map(_compact, (left, right, combined))
    k = len(a) + len(b) - len(whole)
    return (0 <= k <= min(len(a), len(b))
            and whole.startswith(a) and whole.endswith(b))


def _overlap(left, right):
    x, y, end, bottom = left.box
    a, b, c, d = right.box
    h = min(bottom - y, d - b)
    if not (x < a < end < c and min(bottom, d) - max(y, b) >= .7 * h
            and abs((y + bottom) - (b + d)) <= .65 * h):
        return False
    # Distinct numeric columns and axis ticks must retain their own boxes.
    return bool(re.search(r"[A-Za-z]{2,}", left.text + " " + right.text)
                or (left.text[-1].isdigit() and right.text[0].isdigit()))


def _check_overlap(model, image, left, right):
    x, y, _, bottom = left.box
    _, b, c, d = right.box
    union = (x, min(y, b), c, max(bottom, d))
    crop = image[union[1]:union[3], x:c]
    trim = max(1, crop.shape[0] // 16)
    if re.search(r"[\u4e00-\u9fff]", left.text + right.text):
        import cv2
        second = cv2.resize(crop, None, fx=.7, fy=1)
    else:
        second = crop[trim:-trim]
    votes = [_reread(model, crop), _reread(model, second)]
    (text, s1), (other, s2) = votes
    height, width = image.shape[:2]
    check = {"kind": "overlap", "parts": [p.record(width, height) for p in (left, right)],
             "reads": votes}
    if text == other and min(s1, s2) >= .85 and re.search(r"[A-Za-z]{2,}", text):
        if _supported(left.text, right.text, text):
            return [Block(text, min(s1, s2), union, check=check)]
        # A cropped-off first letter of a unit can appear as a stray letter
        # in the left block. Check the non-overlapping pixels independently.
        if (re.search(r"\d[A-Za-z]$", _compact(left.text)) and right.text[0].isalpha()
                and _compact(text) == _compact(left.text[:-1] + right.text)):
            prefix = _reread(model, image[y:bottom, x:right.box[0]])
            votes.append(prefix)
            if prefix[1] >= .9 and _compact(prefix[0]) == _compact(left.text[:-1]):
                return [Block(text, min(s1, s2, prefix[1]), union, check=check)]
    # Keep both original observations for inspection, exclude both from
    # usable text. In particular the caller must never concatenate 83 + 3.
    left.uncertain = right.uncertain = True
    left.check = check
    return [left, right]


def _check_spacing(model, image, block):
    # Some CJK fonts use full-width Latin glyphs. Only change spacing when
    # two independent crops preserve every character, including punctuation.
    import cv2
    a, b, c, d = block.box
    crop = image[b:d, a:c]
    votes = [_reread(model, cv2.resize(crop, None, fx=k, fy=1)) for k in (.6, .55)]
    (text, s1), (other, s2) = votes
    text, other = (re.sub(r"\s+(?=[。！？；，、：])", "", s) for s in (text, other))
    if (text == other and text != block.text and min(s1, s2) >= .85
            and _compact(text) == _compact(block.text)):
        height, width = image.shape[:2]
        block.check = {"kind": "spacing", "parts": [block.record(width, height)], "reads": votes}
        block.text, block.score = text, min(s1, s2)


def _caption(model, image, label, title):
    """Check the ink in a gap between a detached caption prefix and title."""
    x, y, end, bottom = label.box
    a, b, c, d = title.box
    height = bottom - y
    if not (height >= 8 and .2 * height < a-end < 2.5 * height
            and abs(b-y) < .35 * height and abs(d-bottom) < .35 * height
            and c-x < height * 40 and len(title.text) > 2):
        return None
    top, base = min(y, b), max(bottom, d)
    gap = image[top:base, end:a]
    if gap.max() - gap.min() < 24:
        return None
    # A number is accepted only if read from the isolated gap and present
    # in the full caption, with the original prefix and title unchanged.
    number, s1 = _reread(model, gap)
    text, s2 = _reread(model, image[top:base, x:c])
    if (min(s1, s2) < .90 or not re.fullmatch(r"[0-9]{1,3}", number)
            or _compact(text) != label.text + number + _compact(title.text)):
        return None
    h, w = image.shape[:2]
    check = {"kind": "caption", "parts": [p.record(w, h) for p in (label, title)],
             "reads": [(number, s1), (text, s2)]}
    return Block(text, min(s1, s2), (x, top, c, base), check=check)


def _check_number(model, image, block):
    # Avoid substituting digits for visually similar letters (e.g. III).
    # Stronger evidence can confirm a weak reading, never change the value.
    a, b, c, d = block.box
    crops = [image[b:d, max(0, a-k):c+k] for k in (1, 4)]
    if crops[0].shape == crops[1].shape:
        # A cell already cropped all the way to the image edges has no
        # horizontal margin. Do not count identical padding as confirmation.
        if d-b < 8:
            block.uncertain = True
            return
        crops[1] = crops[1][1:-1]
    votes = [_reread(model, crop) for crop in crops]
    block.check = {"kind": "number", "reads": votes}
    if (_NUMBER.fullmatch(block.text) and
            all(text == block.text and score >= MIN_CONFIDENCE for text, score in votes)):
        block.score = min(score for text, score in votes)
    else:
        block.uncertain = True


def _verify(model, image, blocks):
    output = []
    # The pinned detector returns row order. Recheck only adjacent fragments
    # on the same baseline. Limit the number of expensive re-reads.
    remaining = 32
    for index, block in enumerate(blocks):
        a, b, c, d = block.box
        if remaining and output and output[-1].text in ("图", "表", "附图", "附表"):
            remaining -= 1
            caption = _caption(model, image, output[-1], block)
            if caption:
                output[-1] = caption
                continue
        if output and _overlap(output[-1], block):
            left = output[-1]
            if (remaining and not left.uncertain and not left.check and d-b >= 8
                    and c-left.box[0] <= 40 * (d-b)):
                remaining -= 1
                output[-1:] = _check_overlap(model, image, left, block)
            else:
                left.uncertain = block.uncertain = True
                output.append(block)
            continue
        if (remaining and c-a >= 8 and re.search(r"[\u4e00-\u9fff]", block.text)
                and re.search(r"(?<!\d)\d\s+\d(?!\d)|(?:编号|编码|批号)\s*[:：]?\s*[A-Za-z0-9]\s+[A-Za-z0-9]", block.text)
                and (index+1 == len(blocks) or not _overlap(block, blocks[index+1]))):
            remaining -= 1
            _check_spacing(model, image, block)
        if (re.fullmatch(r"[IlⅠⅡⅢ]{1,8}", block.text) and block.score < .9
                or _NUMBER.fullmatch(block.text) and block.score < MIN_CONFIDENCE):
            if remaining:
                remaining -= 1
                _check_number(model, image, block)
            else:
                block.uncertain = True
        if block.score >= MIN_CONFIDENCE or block.uncertain:
            output.append(block)
    return output


def recognize(model, png: bytes) -> dict:
    if not png.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR") or len(png) < 33:
        raise ValueError("PNG required")
    w, h = int.from_bytes(png[16:20]), int.from_bytes(png[20:24])
    if not w or not h or w * h > MAX_PIXELS or len(png) > MAX_PNG:
        raise ValueError("PNG dimensions")
    if max(w, h) > 64 * min(w, h) or h > 8 * w:
        return {"revision": REVISION, "lines": []}
    image = model.load_img(png)
    if image.shape[:2] != (h, w):
        raise ValueError("PNG orientation")
    # A tiny single-cell cutout contains no neighbouring line to detect.
    direct = h <= 40 and w <= 128
    answer = model(image, use_det=not direct, use_cls=False)
    if direct:
        blocks = [Block(t.strip(), float(s), (0, 0, w, h))
                  for t, s in zip(answer.txts or (), answer.scores or (), strict=True)
                  if t.strip() and 0 <= s <= 1]
    else:
        blocks = _blocks(answer, w, h)
    checked = _verify(model, image, blocks)
    return {"revision": REVISION, "lines": [line.record(w, h) for line in checked]}


class _InitializationFailed(Exception):
    pass


def _serve(source, output, stream: bool):
    model = None
    while True:
        if stream:
            header = source.read(4)
            if not header:
                return
            size = int.from_bytes(header)
            if len(header) != 4 or not 0 < size <= MAX_PNG:
                raise ValueError("PNG length")
            png = source.read(size)
            if len(png) != size:
                raise ValueError("truncated PNG")
        else:
            png = source.read(MAX_PNG + 1)
        if model is None:
            try:
                model = _load_model()
            except Exception:
                raise _InitializationFailed from None
        payload = json.dumps(recognize(model, png), ensure_ascii=False,
                             allow_nan=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > MAX_RESULT:
            raise ValueError("result length")
        if stream:
            output.write(len(payload).to_bytes(4))
        output.write(payload)
        output.flush()
        del png, payload
        if not stream:
            return


def main():
    if sys.argv[1:] not in ([], ["--stream"]):
        return 2
    os.environ["ORT_DISABLE_TELEMETRY"] = "1"
    os.environ["OPENCV_OPENCL_RUNTIME"] = "disabled"
    sys.addaudithook(_offline)
    try:
        # Reserve the original pipe for the protocol, suppressing even
        # native library messages written directly to stdout.
        with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as output:
            os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
            _serve(sys.stdin.buffer, output, bool(sys.argv[1:]))
    except _InitializationFailed:
        return INIT_FAILED
    except Exception:
        # stderr and exception text may contain library paths or page data.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
