"""Small encoded images for tests that upload or store a cover."""

from __future__ import annotations

from io import BytesIO

from PIL import Image


def jpeg_bytes(
    size: tuple[int, int] = (32, 24),
    color: tuple[int, int, int] = (200, 40, 40),
) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def png_bytes(
    size: tuple[int, int] = (32, 24),
    color: tuple[int, int, int] = (40, 80, 200),
) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()
