"""Validate the narrow PNG subset produced by the local PDF renderer."""

from __future__ import annotations

import struct
import zlib


MAX_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_SIDE = 8192
MAX_IMAGE_PIXELS = 16 * 1024 * 1024
_PNG = b"\x89PNG\r\n\x1a\n"


def _validate_pixels(pixels: bytearray, stride: int, height: int) -> None:
    """Bound memory even when a nearly blank, large page compresses to just a few KiB."""
    decoder = zlib.decompressobj()
    expected = stride * height
    count = 0
    for start in range(0, len(pixels), 65536):
        part = pixels[start : start + 65536]
        while part:
            raw = decoder.decompress(part, min(512 * 1024, expected - count + 1))
            # Each row starts with the PNG filter number, even across block boundaries.
            if decoder.unused_data or any(mode > 4 for mode in raw[(-count) % stride :: stride]):
                raise ValueError()
            count += len(raw)
            if count > expected:
                raise ValueError()
            part = decoder.unconsumed_tail
    if not decoder.eof or count != expected:
        raise ValueError()


def validate_pdf_png(image: bytes) -> None:
    """Accept one bounded, non-interlaced raster with no arbitrary metadata.

    The renderer emits 8-bit gray or RGB pixels and optional resolution.
    Checking the entire container also rejects truncated images, trailing data,
    additional compressed streams and animated frames before any network I/O.
    """
    if type(image) is not bytes or len(image) > MAX_IMAGE_BYTES or not image.startswith(_PNG):
        raise ValueError()
    offset = len(_PNG)
    pixels = bytearray()
    resolution = False
    while offset + 12 <= len(image):
        length, kind = struct.unpack_from(">I4s", image, offset)
        end = offset + 8 + length
        if (
            end + 4 > len(image)
            or zlib.crc32(image[offset + 4 : end]) != struct.unpack_from(">I", image, end)[0]
        ):
            raise ValueError()
        data = image[offset + 8 : end]
        if offset == len(_PNG):
            if kind != b"IHDR" or length != 13:
                raise ValueError()
            width, height, depth, color, compression, filtering, interlaced = struct.unpack(
                ">IIBBBBB", data
            )
            channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color)
            if (
                not 0 < width <= MAX_IMAGE_SIDE
                or not 0 < height <= MAX_IMAGE_SIDE
                or width * height > MAX_IMAGE_PIXELS
                or depth != 8
                or not channels
                or compression
                or filtering
                or interlaced
            ):
                raise ValueError()
            stride = 1 + width * channels
        elif kind == b"pHYs" and not resolution and not pixels and length == 9 and data[-1] in (0, 1):
            resolution = True
        elif kind == b"IDAT" and length:
            pixels.extend(data)
        elif kind == b"IEND" and length == 0 and end + 4 == len(image) and pixels:
            try:
                _validate_pixels(pixels, stride, height)
            except zlib.error:
                raise ValueError() from None
            return
        else:
            raise ValueError()
        offset = end + 4
    raise ValueError()
