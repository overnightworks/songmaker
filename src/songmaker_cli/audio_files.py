"""Read facts from stored audio files."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO, Final

FILE_CHUNK_BYTES: Final = 1 << 20


def read_file_chunks(path: Path) -> Iterator[bytes]:
    """The file's bytes in chunks, so a take of any length is read in constant memory."""
    with path.open("rb") as stored:
        while chunk := stored.read(FILE_CHUNK_BYTES):
            yield chunk


def read_audio_duration(audio: Path | BinaryIO) -> float | None:
    """Read a file's real length in seconds, or None if it can't be read.

    Pure: no HTTP dependency, no request-boundary shape. Safe to call from
    any layer, including a background job or the DB query layer.
    """
    try:
        from mutagen import File as MutagenFile

        parsed = MutagenFile(audio)
        if parsed is None:
            return None
        length = float(parsed.info.length)
    except Exception:
        return None
    return length if length > 0 else None
