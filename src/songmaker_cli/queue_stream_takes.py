"""Where a queue stream finds a take's audio: the bucket first, the claim when it holds none.

A take in the bucket is unreadable exactly when its row has no measured duration: the writers
measure the file they upload and store the result with the row, and objects never change. A take
on the claim is probed by reading it. An unreachable bucket raises `ObjectStoreUnavailableError`
and is never answered from the claim. Calls block, so every caller runs them off the event loop.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from fastapi import HTTPException

from songmaker_cli.api_models.queue_streams import QueueStreamSkipResponse
from songmaker_cli.audio_paths import (
    AudioFileNotFoundError,
    AudioPathRejectedError,
    canonical_audio_path,
    resolve_audio_path,
)
from songmaker_cli.object_store import ObjectMissingError
from songmaker_cli.stored_files import stored_file_key

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from songmaker_cli.app_context import AppContext
    from songmaker_cli.db.models import Generation
    from songmaker_cli.object_store import ObjectStore, StoredObject

UNREADABLE_DURATION_DETAIL: Final = "Could not read audio duration"
_MISSING_AUDIO_DETAIL: Final = "Queue contains a generation without audio"
_NANOSECONDS_PER_SECOND: Final = 1_000_000_000


@dataclass(frozen=True)
class PreparedTake:
    """A take's audio as admission measured it; `claim_path` is None for a take in the bucket."""

    claim_path: Path | None
    duration: float
    size: int
    mtime_ns: int


def _stored_take(ctx: AppContext, stored_path: str) -> StoredObject | None:
    key = stored_file_key(stored_path)
    return next((found for found in ctx.object_store.list(key) if found.key == key), None)


def prepare_take(
    ctx: AppContext, generation: Generation, probe: Callable[[Path], float],
) -> PreparedTake:
    """Measure a take for a stream; raises `HTTPException` for a take without audio or duration
    and `AudioFileNotFoundError` for one held nowhere."""
    if not generation.mp3_path:
        raise HTTPException(422, _MISSING_AUDIO_DETAIL)  # unread: share
    stored = _stored_take(ctx, generation.mp3_path)
    if stored is not None:
        if generation.audio_duration_sec is None:
            raise HTTPException(422, UNREADABLE_DURATION_DETAIL)  # unread: share
        return PreparedTake(
            claim_path=None,
            duration=generation.audio_duration_sec,
            size=stored.size,
            mtime_ns=int(stored.last_modified.timestamp() * _NANOSECONDS_PER_SECOND),
        )
    claim_path = canonical_audio_path(ctx.audio_dir, generation.mp3_path)
    try:
        stat = claim_path.stat()
    except FileNotFoundError as exc:
        raise AudioFileNotFoundError(generation.mp3_path) from exc
    return PreparedTake(
        claim_path=claim_path,
        duration=probe(claim_path),
        size=stat.st_size,
        mtime_ns=stat.st_mtime_ns,
    )


def take_skip(
    ctx: AppContext, generation: Generation, probe: Callable[[Path], float],
) -> QueueStreamSkipResponse | None:
    """Why a library pool leaves the take out, or None when it is playable."""
    if not generation.mp3_path:
        return _skip(generation, "missing_path")
    try:
        if _stored_take(ctx, generation.mp3_path) is not None:
            return None if generation.audio_duration_sec is not None else _skip(
                generation, "unreadable_file",
            )
        claim_path = resolve_audio_path(ctx.audio_dir, generation.mp3_path)
    except (AudioPathRejectedError, OSError):
        return _skip(generation, "missing_file")
    try:
        with claim_path.open("rb") as audio_file:
            audio_file.read(1)
        probe(claim_path)
    except (HTTPException, OSError):
        return _skip(generation, "unreadable_file")
    return None


def _skip(generation: Generation, reason: str) -> QueueStreamSkipResponse:
    return QueueStreamSkipResponse(
        song_id=generation.song_id, generation_id=generation.id, reason=reason,
    )


def local_take_file(
    store: ObjectStore, stored_path: str, prepared: PreparedTake, destination: Path,
) -> Path:
    """The take's claim file, or the object fetched to `destination` for ffmpeg to read."""
    if prepared.claim_path is not None:
        return prepared.claim_path
    try:
        body = store.open(stored_file_key(stored_path))
    except ObjectMissingError as exc:
        raise AudioFileNotFoundError(stored_path) from exc
    with destination.open("wb") as local_file:
        for chunk in body.chunks():
            local_file.write(chunk)
    return destination
