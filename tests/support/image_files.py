"""Small encoded images for tests that upload or store a cover."""

from __future__ import annotations

import struct
import zlib
from io import BytesIO

from PIL import Image


def encoded_image(image: Image.Image, image_format: str, **save_options: object) -> bytes:
    buf = BytesIO()
    image.save(buf, format=image_format, **save_options)
    return buf.getvalue()


def image_bytes(
    image_format: str,
    size: tuple[int, int] = (32, 24),
    color: tuple[int, int, int] = (40, 80, 200),
    **save_options: object,
) -> bytes:
    return encoded_image(Image.new("RGB", size, color), image_format, **save_options)


def jpeg_bytes(
    size: tuple[int, int] = (32, 24),
    color: tuple[int, int, int] = (200, 40, 40),
) -> bytes:
    return image_bytes("JPEG", size, color, quality=90)


def png_bytes(
    size: tuple[int, int] = (32, 24),
    color: tuple[int, int, int] = (40, 80, 200),
) -> bytes:
    return image_bytes("PNG", size, color)


def png_header(width: int, height: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IEND", b"")
