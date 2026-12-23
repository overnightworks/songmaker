"""Sweep the queue-stream prefix of the object store.

Nothing writes under the prefix; the sweep empties what earlier builds left there and
reports how many objects it left, so the count shows when nothing remains.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Final

from pydantic import BaseModel, ValidationError

from songmaker_cli.app_context import AppContext
from songmaker_cli.object_store import ObjectMissingError, StoredObject
from songmaker_cli.timestamps import utcnow

log = logging.getLogger(__name__)

QUEUE_STREAM_KEY_PREFIX = "queue-streams/"
QUEUE_STREAM_ORPHAN_MAX_AGE = timedelta(hours=24)
QUEUE_STREAM_MAX_CACHE_BYTES = 1024 * 1024 * 1024
QUEUE_STREAM_MANIFEST_SUFFIX: Final = ".json"
QUEUE_STREAM_AUDIO_SUFFIX: Final = ".mp3"


class QueueStreamManifest(BaseModel):
    """What the sweep reads of a snapshot's record in the bucket: when it expires.

    ``parse`` is the only deserializer, so a truncated or field-missing object fails
    validation once, in one place, instead of raising a raw ``KeyError`` deep in a caller.
    """

    expires_at: datetime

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


def queue_stream_audio_object_key(snapshot_id: str) -> str:
    return f"{QUEUE_STREAM_KEY_PREFIX}{snapshot_id}{QUEUE_STREAM_AUDIO_SUFFIX}"


def queue_stream_manifest_object_key(snapshot_id: str) -> str:
    return f"{QUEUE_STREAM_KEY_PREFIX}{snapshot_id}{QUEUE_STREAM_MANIFEST_SUFFIX}"


def _stored_manifest(ctx: AppContext, snapshot_id: str) -> QueueStreamManifest | None:
    """The snapshot's record in the bucket; None when it is absent or unreadable."""
    try:
        raw = ctx.object_store.get_bytes(queue_stream_manifest_object_key(snapshot_id))
    except ObjectMissingError:
        return None
    return QueueStreamManifest.parse(snapshot_id, raw)


def cleanup_expired_queue_streams(ctx: AppContext) -> None:
    now = utcnow()
    stored = list(ctx.object_store.list(QUEUE_STREAM_KEY_PREFIX))
    live_snapshot_ids = _remove_expired_queue_stream_snapshots(ctx, stored, now)
    _remove_expired_queue_stream_orphans(ctx, stored, live_snapshot_ids, now)
    _enforce_cache_quota(ctx)
    objects_left = sum(1 for _ in ctx.object_store.list(QUEUE_STREAM_KEY_PREFIX))
    log.info("queue_stream_cleanup.swept", extra={"objects_left": objects_left})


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


def _enforce_cache_quota(ctx: AppContext) -> None:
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
