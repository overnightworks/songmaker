"""The queue-stream sweep: what it keeps, what it removes, the size quota and its report."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from logline.testing import captured
from support.object_store import AgedObjectStore, an_aged_object_store, isolate_queue_stream_keys
from support.web_app import SettledFakeAsyncRedis, make_app_context, make_fake_redis

from songmaker_cli import queue_streams
from songmaker_cli.app_context import AppContext
from songmaker_cli.queue_streams import (
    QUEUE_STREAM_ORPHAN_MAX_AGE,
    QueueStreamManifest,
    cleanup_expired_queue_streams,
    queue_stream_audio_object_key,
    queue_stream_manifest_object_key,
)

pytestmark = pytest.mark.integration


OTHER_SNAPSHOT_ID = "f" * 32
PAST_ORPHAN_AGE = QUEUE_STREAM_ORPHAN_MAX_AGE + timedelta(hours=1)
SWEPT_EVENT = "queue_stream_cleanup.swept"


@pytest.fixture
def ctx(tmp_path: Path, pg_factory, monkeypatch) -> AppContext:
    isolate_queue_stream_keys(monkeypatch)
    return make_app_context(
        object_store=an_aged_object_store(),
        db=pg_factory,
        audio_dir=tmp_path / "audio",
        data_dir=tmp_path / "data",
        redis=make_fake_redis(),
        async_redis=SettledFakeAsyncRedis(),
    )


def _aged_store(ctx: AppContext) -> AgedObjectStore:
    assert isinstance(ctx.object_store, AgedObjectStore)
    return ctx.object_store


def _keys(ctx: AppContext) -> set[str]:
    return {entry.key for entry in ctx.object_store.list(queue_streams.QUEUE_STREAM_KEY_PREFIX)}


def _snapshot_keys(snapshot_id: str) -> set[str]:
    return {
        queue_stream_audio_object_key(snapshot_id),
        queue_stream_manifest_object_key(snapshot_id),
    }


def _plant(ctx: AppContext, name: str, age: timedelta, size: int = 1) -> str:
    key = f"{queue_streams.QUEUE_STREAM_KEY_PREFIX}{name}"
    ctx.object_store.put_bytes(key, b"x" * size, content_type="application/octet-stream")
    _aged_store(ctx).age(key, age)
    return key


def _plant_snapshot(
    ctx: AppContext, snapshot_id: str, *, expires_in: timedelta, **legacy_fields: object,
) -> None:
    """A snapshot as the build wrote it: its record beside its audio."""
    record = {
        "snapshot_id": snapshot_id,
        "scope": "shared-album",
        "scope_id": "album",
        "content_hash": "0" * 64,
        "expires_at": (datetime.now(timezone.utc) + expires_in).isoformat(),
        "total_duration": 10.0,
        "tracks": [{"key": "take", "index": 0, "entry_id": None, "generation_id": "take"}],
        "windowed": False,
        **legacy_fields,
    }
    ctx.object_store.put_bytes(
        queue_stream_manifest_object_key(snapshot_id),
        json.dumps(record).encode(),
        content_type="application/json",
    )
    ctx.object_store.put_bytes(
        queue_stream_audio_object_key(snapshot_id), b"\xff\xfb\x90\x00" * 100,
        content_type="audio/mpeg",
    )


def test_a_record_the_sweep_cannot_read_is_ignored() -> None:
    parse = QueueStreamManifest.parse
    snapshot_id = "0" * 32

    assert (
        parse(snapshot_id, b"{not-json"), parse(snapshot_id, b"[]"),
        parse(snapshot_id, b'{"expires_at": "not-a-date"}'),
        parse(snapshot_id, b'{"snapshot_id": "abc"}'),
    ) == (None, None, None, None)


def test_the_sweep_keeps_every_object_of_a_live_snapshot_however_old(ctx) -> None:
    _plant_snapshot(ctx, OTHER_SNAPSHOT_ID, expires_in=timedelta(hours=1))
    for key in _snapshot_keys(OTHER_SNAPSHOT_ID):
        _aged_store(ctx).age(key, PAST_ORPHAN_AGE)

    cleanup_expired_queue_streams(ctx)

    assert _keys(ctx) == _snapshot_keys(OTHER_SNAPSHOT_ID)


@pytest.mark.parametrize(
    "legacy_fields",
    [{}, {"pinned": True, "pinned_at": "2026-01-01T00:00:00+00:00"}],
    ids=["expired", "expired-but-still-says-pinned"],
)
def test_the_sweep_removes_the_objects_of_an_expired_snapshot(ctx, legacy_fields) -> None:
    _plant_snapshot(ctx, OTHER_SNAPSHOT_ID, expires_in=-timedelta(seconds=1), **legacy_fields)

    cleanup_expired_queue_streams(ctx)

    assert _keys(ctx) == set()


@pytest.mark.parametrize(
    "unreadable_record",
    [b"{", b'{"snapshot_id": "abc"}'],
    ids=["malformed-json", "missing-required-fields"],
)
def test_the_sweep_removes_the_objects_of_a_snapshot_whose_record_is_unreadable(
    ctx, unreadable_record: bytes,
) -> None:
    _plant_snapshot(ctx, OTHER_SNAPSHOT_ID, expires_in=timedelta(hours=1))
    ctx.object_store.put_bytes(
        queue_stream_manifest_object_key(OTHER_SNAPSHOT_ID), unreadable_record,
        content_type="application/json",
    )

    cleanup_expired_queue_streams(ctx)

    assert _keys(ctx) == set()


@pytest.mark.parametrize(
    "name",
    ["stray.mp3", "notes.txt", f"{OTHER_SNAPSHOT_ID}.mp3", f"{OTHER_SNAPSHOT_ID}.json"],
)
def test_the_sweep_removes_an_object_older_than_a_day_whether_or_not_it_names_a_snapshot(
    ctx, name
) -> None:
    leftover = _plant(ctx, name, PAST_ORPHAN_AGE)

    cleanup_expired_queue_streams(ctx)

    assert leftover not in _keys(ctx)


@pytest.mark.parametrize("name", ["stray.mp3", f"{OTHER_SNAPSHOT_ID}.mp3"])
def test_the_sweep_keeps_an_object_younger_than_a_day(ctx, name) -> None:
    leftover = _plant(ctx, name, timedelta(hours=1))

    cleanup_expired_queue_streams(ctx)

    assert leftover in _keys(ctx)


def test_eviction_neither_counts_nor_removes_a_stray_mp3(ctx, monkeypatch) -> None:
    monkeypatch.setattr(queue_streams, "QUEUE_STREAM_MAX_CACHE_BYTES", 10)
    stray = _plant(ctx, "stray.mp3", timedelta(hours=1), size=100)

    cleanup_expired_queue_streams(ctx)

    assert stray in _keys(ctx)


def test_eviction_removes_the_oldest_snapshot_first_and_stops_once_the_cache_fits(
    ctx, monkeypatch
) -> None:
    oldest, middle, newest = "a" * 32, "b" * 32, "c" * 32
    for index, snapshot_id in enumerate((oldest, middle, newest)):
        _plant_snapshot(ctx, snapshot_id, expires_in=timedelta(hours=1))
        _aged_store(ctx).age(queue_stream_audio_object_key(snapshot_id), timedelta(hours=3 - index))
    one_snapshot = next(
        entry.size for entry in ctx.object_store.list(queue_streams.QUEUE_STREAM_KEY_PREFIX)
        if entry.key == queue_stream_audio_object_key(newest)
    )
    monkeypatch.setattr(queue_streams, "QUEUE_STREAM_MAX_CACHE_BYTES", 2 * one_snapshot)

    cleanup_expired_queue_streams(ctx)

    assert _keys(ctx) == _snapshot_keys(middle) | _snapshot_keys(newest)


@pytest.mark.parametrize(
    ("planted_age", "objects_left"),
    [
        pytest.param(timedelta(hours=1), 1, id="a-pass-that-leaves-an-object-younger-than-a-day"),
        pytest.param(PAST_ORPHAN_AGE, 0, id="a-pass-that-empties-the-prefix"),
    ],
)
def test_a_sweep_pass_logs_how_many_objects_it_left_under_the_prefix(
    ctx, planted_age: timedelta, objects_left: int,
) -> None:
    _plant(ctx, "stray.mp3", planted_age)

    with captured("songmaker-web") as stream:
        cleanup_expired_queue_streams(ctx)

    (line,) = stream.events(SWEPT_EVENT)
    assert line["objects_left"] == objects_left
