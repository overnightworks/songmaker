"""Build and serve cached continuous queue streams.

This module owns queue-stream duration and ffmpeg timeout limits. A host
measurement on 2026-09-03 concatenated 900.049 seconds of synthetic MP3 audio
in 5.394 seconds (166.8 audio seconds per wall second). The 100x minimum rate
and 120-second reserve keep the six-hour product cap within a measured,
conservative ffmpeg budget.
"""

from __future__ import annotations

import hashlib
import logging
import shutil
import subprocess
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from math import ceil
from pathlib import Path
from typing import Final, Literal

from fastapi import HTTPException
from pydantic import BaseModel, ValidationError

import songmaker_cli.constants as _consts
from songmaker_acestep_engine.processes import run_process
from songmaker_cli.acestep_state import decode_redis_text
from songmaker_cli.api_models.queue_streams import (
    QueueStreamManifestResponse,
    QueueStreamTrackResponse,
)
from songmaker_cli.api_models.songs import generation_version_lyrics
from songmaker_cli.app_context import AppContext
from songmaker_cli.db.models import Generation
from songmaker_cli.library_pool import LIBRARY_POOL_MAX_TRACKS as QUEUE_STREAM_MAX_TRACKS
from songmaker_cli.library_pool import probe_audio_duration
from songmaker_cli.object_store import ObjectMissingError, StoredObject
from songmaker_cli.queue_stream_build_lock import build_lock as _build_lock
from songmaker_cli.queue_stream_takes import (
    PreparedTake,
    local_take_file,
    prepare_take,
)
from songmaker_cli.timestamps import utcnow

log = logging.getLogger(__name__)

QUEUE_STREAM_KEY_PREFIX = "queue-streams/"
QUEUE_STREAM_TTL = timedelta(hours=8)
QUEUE_STREAM_ORPHAN_MAX_AGE = timedelta(hours=24)
QUEUE_STREAM_FFMPEG_MIN_AUDIO_SECONDS_PER_WALL_SECOND = 100
QUEUE_STREAM_FFMPEG_TIMEOUT_RESERVE_SECONDS = 120
QUEUE_STREAM_MAX_DURATION_SECONDS = 60 * 60 * 6
QUEUE_STREAM_MAX_CACHE_BYTES = 1024 * 1024 * 1024


def queue_stream_ffmpeg_timeout_seconds(duration_seconds: float) -> int:
    return (
        ceil(duration_seconds / QUEUE_STREAM_FFMPEG_MIN_AUDIO_SECONDS_PER_WALL_SECOND)
        + QUEUE_STREAM_FFMPEG_TIMEOUT_RESERVE_SECONDS
    )


FFMPEG_TIMEOUT_SECONDS = queue_stream_ffmpeg_timeout_seconds(QUEUE_STREAM_MAX_DURATION_SECONDS)
QUEUE_STREAM_DURATION_LIMIT_DETAIL = "Queue duration exceeds the maximum stream duration"
QUEUE_STREAM_REDIS_PREFIX: Final = f"{_consts.REDIS_KEY_PREFIX}:queue-stream"
QUEUE_STREAM_MANIFEST_SUFFIX: Final = ".json"
QUEUE_STREAM_AUDIO_SUFFIX: Final = ".mp3"
QUEUE_STREAM_AUDIO_CONTENT_TYPE: Final = "audio/mpeg"
QUEUE_STREAM_MANIFEST_CONTENT_TYPE: Final = "application/json"
QUEUE_STREAM_NOT_FOUND_DETAIL: Final = "Queue stream not found"
QUEUE_STREAM_AUDIO_NOT_FOUND_DETAIL: Final = "Queue stream audio not found"


SnapshotScope = Literal["auth", "shared-playlist", "shared-album"]


class QueueStreamManifest(BaseModel):
    """The record of one queue-stream snapshot, stored beside its audio in the bucket.

    ``parse`` is the only deserializer, so a truncated or field-missing object fails
    validation once, in one place, instead of raising a raw ``KeyError`` deep in a caller.
    """

    snapshot_id: str
    scope: SnapshotScope
    scope_id: str
    content_hash: str
    expires_at: datetime
    total_duration: float
    tracks: list[QueueStreamTrackResponse]
    windowed: bool = False

    @classmethod
    def parse(cls, snapshot_id: str, raw: bytes) -> QueueStreamManifest | None:
        try:
            return cls.model_validate_json(raw)
        except ValidationError as exc:
            log.warning(
                "queue_stream_manifest.invalid",
                extra={"snapshot_id": snapshot_id, "error_type": type(exc).__name__},
            )
            return None

    def response(self, stream_url: str) -> QueueStreamManifestResponse:
        return QueueStreamManifestResponse(
            snapshot_id=self.snapshot_id,
            stream_url=stream_url,
            expires_at=self.expires_at.isoformat(),
            total_duration=self.total_duration,
            windowed=self.windowed,
            tracks=self.tracks,
        )


@dataclass(frozen=True)
class QueueStreamSource:
    key: str
    index: int
    entry_id: str | None
    generation: Generation
    audio_url: str


@dataclass(frozen=True)
class QueueStreamPreparedSource:
    source: QueueStreamSource
    take: PreparedTake


@dataclass(frozen=True)
class QueueStreamAdmission:
    prepared_sources: list[QueueStreamPreparedSource]
    windowed_by_count: bool


def track_source_from_generation(
    gen: Generation,
    *,
    key: str,
    index: int,
    entry_id: str | None,
    audio_url: str,
) -> QueueStreamSource:
    return QueueStreamSource(
        key=key,
        index=index,
        entry_id=entry_id,
        generation=gen,
        audio_url=audio_url,
    )


def ensure_sources_detachable(sources: list[QueueStreamSource]) -> None:
    """Force-load the ORM relations a build touches after the caller's DB
    session closes: ``generation.song``, ``song.album``, and
    ``generation.version``.

    Call this while the request's session is still open, right before
    closing it. Sources whose query already eager-loaded these relations
    are unaffected -- accessing an already-loaded attribute never touches
    the session.
    """
    for source in sources:
        gen = source.generation
        _ = gen.song.album
        _ = gen.version


def build_queue_stream_snapshot(
    ctx: AppContext,
    sources: list[QueueStreamSource],
    *,
    scope: SnapshotScope,
    scope_id: str,
    stream_url: str,
) -> QueueStreamManifestResponse:
    admission = prepare_queue_stream_admission(ctx, sources)
    windowed_by_count = admission.windowed_by_count
    prepared_sources = admission.prepared_sources
    content_hash = _content_hash(scope, scope_id, prepared_sources, windowed=windowed_by_count)
    with _build_lock(ctx, content_hash):
        reusable = _find_reusable_snapshot(ctx, content_hash, stream_url)
        if reusable:
            return reusable
        return _build_queue_stream_snapshot(
            ctx,
            prepared_sources,
            scope=scope,
            scope_id=scope_id,
            stream_url=stream_url,
            content_hash=content_hash,
            windowed_by_count=windowed_by_count,
        )


def _build_queue_stream_snapshot(
    ctx: AppContext,
    prepared_sources: list[QueueStreamPreparedSource],
    *,
    scope: SnapshotScope,
    scope_id: str,
    stream_url: str,
    content_hash: str,
    windowed_by_count: bool = False,
) -> QueueStreamManifestResponse:
    snapshot_id = uuid.uuid4().hex
    tracks: list[QueueStreamTrackResponse] = []
    offset = 0.0
    for prepared in prepared_sources:
        source = prepared.source
        duration = prepared.take.duration
        end = offset + duration
        tracks.append(_track_response(source, source.generation, duration, offset, end))
        offset = end
    _render_and_store_snapshot_audio(ctx, snapshot_id, prepared_sources)
    manifest = QueueStreamManifest(
        snapshot_id=snapshot_id,
        scope=scope,
        scope_id=scope_id,
        content_hash=content_hash,
        expires_at=utcnow() + QUEUE_STREAM_TTL,
        total_duration=round(offset, 3),
        windowed=windowed_by_count,
        tracks=tracks,
    )
    ctx.object_store.put_bytes(
        queue_stream_manifest_object_key(snapshot_id),
        manifest.model_dump_json().encode("utf-8"),
        content_type=QUEUE_STREAM_MANIFEST_CONTENT_TYPE,
    )
    _publish_content_hash(ctx, manifest)
    _enforce_cache_quota(ctx, protected_snapshot_ids={snapshot_id})

    return manifest.response(stream_url)


def prepare_queue_stream_admission(
    ctx: AppContext,
    sources: list[QueueStreamSource],
) -> QueueStreamAdmission:
    if not sources:
        raise HTTPException(422, "Queue has no playable tracks")  # unread: share
    windowed_by_count = len(sources) > QUEUE_STREAM_MAX_TRACKS
    sources = sources[:QUEUE_STREAM_MAX_TRACKS]
    prepared: list[QueueStreamPreparedSource] = []
    total_duration = 0.0
    for source in sources:
        take = prepare_take(ctx, source.generation, probe_audio_duration)
        total_duration += take.duration
        if total_duration > QUEUE_STREAM_MAX_DURATION_SECONDS:
            raise HTTPException(422, QUEUE_STREAM_DURATION_LIMIT_DETAIL)  # unread: share
        prepared.append(
            QueueStreamPreparedSource(source=source, take=take)
        )
    return QueueStreamAdmission(
        prepared_sources=prepared,
        windowed_by_count=windowed_by_count,
    )


def _content_hash(
    scope: SnapshotScope,
    scope_id: str,
    prepared_sources: list[QueueStreamPreparedSource],
    *,
    windowed: bool,
) -> str:
    hasher = hashlib.sha256()
    hasher.update(scope.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(scope_id.encode("utf-8"))
    hasher.update(b"\0")
    hasher.update(str(windowed).encode("ascii"))
    for prepared in prepared_sources:
        source = prepared.source
        gen = source.generation
        parts = [
            str(source.index),
            source.key,
            source.entry_id or "",
            gen.id,
            gen.version_id or "",
            gen.mp3_path or "",
            source.audio_url,
            str(prepared.take.size),
            str(prepared.take.mtime_ns),
            f"{prepared.take.duration:.3f}",
        ]
        hasher.update(b"\0")
        hasher.update("\x1f".join(parts).encode("utf-8"))
    return hasher.hexdigest()


def _render_and_store_snapshot_audio(
    ctx: AppContext, snapshot_id: str, prepared_sources: list[QueueStreamPreparedSource],
) -> None:
    """Concatenate the takes in a temporary directory, which also holds the takes fetched from
    the bucket, and put the result in the bucket."""
    with tempfile.TemporaryDirectory(prefix="queue-stream-") as work_dir:
        concat_path = Path(work_dir) / "concat.txt"
        output_path = Path(work_dir) / "stream.mp3"
        audio_paths = [
            local_take_file(
                ctx.object_store,
                prepared.source.generation.mp3_path or "",
                prepared.take,
                Path(work_dir) / f"take-{number}.mp3",
            )
            for number, prepared in enumerate(prepared_sources)
        ]
        write_concat_file(concat_path, audio_paths)
        run_ffmpeg_concat(concat_path, output_path)
        ctx.object_store.put_file(
            queue_stream_audio_object_key(snapshot_id), output_path,
            content_type=QUEUE_STREAM_AUDIO_CONTENT_TYPE,
        )


def queue_stream_audio_object_key(snapshot_id: str) -> str:
    return f"{QUEUE_STREAM_KEY_PREFIX}{snapshot_id}{QUEUE_STREAM_AUDIO_SUFFIX}"


def queue_stream_manifest_object_key(snapshot_id: str) -> str:
    return f"{QUEUE_STREAM_KEY_PREFIX}{snapshot_id}{QUEUE_STREAM_MANIFEST_SUFFIX}"


def _content_hash_key(content_hash: str) -> str:
    return f"{QUEUE_STREAM_REDIS_PREFIX}:content:{content_hash}"


def _publish_content_hash(ctx: AppContext, manifest: QueueStreamManifest) -> None:
    ctx.redis.set(
        _content_hash_key(manifest.content_hash), manifest.snapshot_id, ex=QUEUE_STREAM_TTL,
    )


def _stored_manifest(ctx: AppContext, snapshot_id: str) -> QueueStreamManifest | None:
    """The snapshot's record in the bucket; None when it is absent or unreadable."""
    try:
        raw = ctx.object_store.get_bytes(queue_stream_manifest_object_key(snapshot_id))
    except ObjectMissingError:
        return None
    return QueueStreamManifest.parse(snapshot_id, raw)


def _find_reusable_snapshot(
    ctx: AppContext, content_hash: str, stream_url: str,
) -> QueueStreamManifestResponse | None:
    snapshot_id = decode_redis_text(ctx.redis.get(_content_hash_key(content_hash)))
    manifest = None if snapshot_id is None else _stored_manifest(ctx, snapshot_id)
    if manifest is None or manifest.expires_at < utcnow():
        return None
    return manifest.response(stream_url)


def load_queue_stream_manifest(ctx: AppContext, snapshot_id: str) -> QueueStreamManifest:
    if not _valid_snapshot_id(snapshot_id):
        raise HTTPException(404, QUEUE_STREAM_NOT_FOUND_DETAIL)  # unread: share
    manifest = _stored_manifest(ctx, snapshot_id)
    if manifest is None:
        raise HTTPException(404, QUEUE_STREAM_NOT_FOUND_DETAIL)  # unread: share
    if manifest.expires_at < utcnow():
        delete_snapshot_files(ctx, snapshot_id)
        raise HTTPException(404, "Queue stream expired")  # unread: share
    return manifest


def cleanup_expired_queue_streams(ctx: AppContext) -> None:
    now = utcnow()
    stored = list(ctx.object_store.list(QUEUE_STREAM_KEY_PREFIX))
    live_snapshot_ids = _remove_expired_queue_stream_snapshots(ctx, stored, now)
    _remove_expired_queue_stream_orphans(ctx, stored, live_snapshot_ids, now)
    _enforce_cache_quota(ctx)


def _remove_expired_queue_stream_snapshots(
    ctx: AppContext, stored: list[StoredObject], now: datetime,
) -> set[str]:
    live_snapshot_ids: set[str] = set()
    for entry in stored:
        snapshot_id = _snapshot_id_of_object(entry.key, QUEUE_STREAM_MANIFEST_SUFFIX)
        if snapshot_id is None:
            continue
        manifest = _stored_manifest(ctx, snapshot_id)
        if manifest is not None and manifest.expires_at >= now:
            live_snapshot_ids.add(snapshot_id)
        else:
            delete_snapshot_files(ctx, snapshot_id)
    return live_snapshot_ids


def _remove_expired_queue_stream_orphans(
    ctx: AppContext, stored: list[StoredObject], live_snapshot_ids: set[str], now: datetime,
) -> None:
    """Delete objects no live snapshot owns, once too old for a build to still be writing them."""
    orphan_cutoff = now - QUEUE_STREAM_ORPHAN_MAX_AGE
    ctx.object_store.delete([
        entry.key for entry in stored
        if entry.last_modified < orphan_cutoff
        and _owner_snapshot_id(entry.key) not in live_snapshot_ids
    ])


def delete_snapshot_files(ctx: AppContext, snapshot_id: str) -> None:
    """Delete the record before the audio, so a record never outlives the audio it names."""
    ctx.object_store.delete([queue_stream_manifest_object_key(snapshot_id)])
    ctx.object_store.delete([queue_stream_audio_object_key(snapshot_id)])


def write_concat_file(concat_path: Path, audio_paths: list[Path]) -> None:
    lines = [f"file '{_escape_concat_path(path)}'" for path in audio_paths]
    concat_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def run_ffmpeg_concat(concat_path: Path, output_path: Path) -> None:
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise HTTPException(503, "ffmpeg is not available")  # unread: share

    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "concat",
        "-safe",
        "0",
        "-i",
        str(concat_path),
        "-c:a",
        "libmp3lame",
        "-b:a",
        "192k",
        str(output_path),
    ]
    try:
        run_process(cmd, timeout_seconds=FFMPEG_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        output_path.unlink(missing_ok=True)
        raise HTTPException(504, "Queue stream build timed out") from exc  # unread: share
    except subprocess.CalledProcessError as exc:
        output_path.unlink(missing_ok=True)
        log.warning("queue_stream.build_failed", extra={"exit_code": exc.returncode})
        raise HTTPException(422, "Could not build queue stream") from exc  # unread: share


def public_queue_stream_manifest(
    snapshot: QueueStreamManifestResponse,
) -> QueueStreamManifestResponse:
    return snapshot.model_copy(
        update={
            "tracks": [
                track.model_copy(update={"lyrics": None, "seed": None, "mp3_path": ""})
                for track in snapshot.tracks
            ]
        }
    )


def _track_response(
    source: QueueStreamSource,
    gen: Generation,
    duration: float,
    start: float,
    end: float,
) -> QueueStreamTrackResponse:
    song = gen.song
    album = song.album if song else None
    return QueueStreamTrackResponse(
        key=source.key,
        index=source.index,
        entry_id=source.entry_id,
        generation_id=gen.id,
        song_id=song.id if song else "",
        song_title=song.title if song else "",
        artist=album.artist if album else "",
        album_title=album.title if album else "",
        lyrics=generation_version_lyrics(gen),
        generation_number=gen.generation_number,
        mp3_path=gen.mp3_path,
        audio_url=source.audio_url,
        seed=gen.seed,
        model_mode=gen.model_mode,
        duration=round(duration, 3),
        start_offset=round(start, 3),
        end_offset=round(end, 3),
    )


def _enforce_cache_quota(
    ctx: AppContext,
    *,
    protected_snapshot_ids: set[str] | None = None,
) -> None:
    # Just-built snapshots (protected_snapshot_ids) are counted but never evicted.
    eviction_protected = protected_snapshot_ids or set()

    total_bytes = 0
    sized_snapshots: list[tuple[datetime, int, str]] = []
    for entry in ctx.object_store.list(QUEUE_STREAM_KEY_PREFIX):
        snapshot_id = _snapshot_id_of_object(entry.key, QUEUE_STREAM_AUDIO_SUFFIX)
        if snapshot_id is None:
            continue
        total_bytes += entry.size
        sized_snapshots.append((entry.last_modified, entry.size, snapshot_id))

    for _, size, snapshot_id in sorted(sized_snapshots):
        if total_bytes <= QUEUE_STREAM_MAX_CACHE_BYTES:
            break
        if snapshot_id in eviction_protected:
            continue
        delete_snapshot_files(ctx, snapshot_id)
        total_bytes -= size


def _snapshot_id_of_object(key: str, suffix: str) -> str | None:
    """The snapshot id a key of this kind names, or None for any other object."""
    name = key.removeprefix(QUEUE_STREAM_KEY_PREFIX)
    snapshot_id = name.removesuffix(suffix)
    return snapshot_id if name.endswith(suffix) and _valid_snapshot_id(snapshot_id) else None


def _owner_snapshot_id(key: str) -> str | None:
    return _snapshot_id_of_object(key, QUEUE_STREAM_AUDIO_SUFFIX) or _snapshot_id_of_object(
        key, QUEUE_STREAM_MANIFEST_SUFFIX,
    )


def _valid_snapshot_id(snapshot_id: str) -> bool:
    return len(snapshot_id) == 32 and all(c in "0123456789abcdef" for c in snapshot_id)


def _escape_concat_path(path: Path) -> str:
    return str(path).replace("'", r"'\''")

