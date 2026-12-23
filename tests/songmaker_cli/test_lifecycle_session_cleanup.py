"""defect:#1590: database expiry owns periodic session cleanup."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from support.stored_sessions import read_session, reference_of, store_session, stored_sessions
from support.web_app import make_app_context

from songmaker_cli.constants import BACKGROUND_LOOP_FAILURE_THRESHOLD
from songmaker_cli.db.models import User
from songmaker_cli.health_types import (
    BackgroundLoopName,
    BackgroundLoopStatus,
)
from songmaker_cli.lifecycle import cleanup_sessions, session_cleanup_loop
from songmaker_cli.lifecycle import log as lifecycle_logger

pytestmark = pytest.mark.integration


@pytest.fixture
def cleanup_context(tmp_path, pg_factory):
    return make_app_context(
        db=pg_factory,
        audio_dir=tmp_path / "audio",
        data_dir=tmp_path / "data",
        redis=None,
    )


@pytest.fixture
def seed_cleanup_sessions(cleanup_context):
    def seed(*, expired_ids=("expired",), live_expiry=None):
        with cleanup_context.db() as db:
            db.add(User(id="user", username="user"))
            for session_id in expired_ids:
                expired_at = datetime.now(timezone.utc) - timedelta(days=1)
                store_session(db, "user", session_id, expires_at=expired_at)
            if live_expiry is not None:
                store_session(db, "user", "live", expires_at=live_expiry)
            db.commit()

    return seed


@pytest.mark.parametrize("expired_count", [0, 1, 3])
def test_cleanup_commits_expiry_without_redis_or_changing_live_sessions(
    cleanup_context, expired_count, seed_cleanup_sessions,
):
    """defect:#1590: purge only DB-expired sessions, durably and idempotently."""
    now = datetime.now(timezone.utc)
    live_expiry = now + timedelta(days=1)
    seed_cleanup_sessions(
        expired_ids=[f"expired-{i}" for i in range(expired_count)], live_expiry=live_expiry,
    )

    assert cleanup_sessions(cleanup_context) == expired_count
    assert cleanup_sessions(cleanup_context) == 0

    with cleanup_context.db() as db:
        remaining = stored_sessions(db)
        assert [stored.key for stored in remaining] == [reference_of("live")]
        assert remaining[0].expires_at.replace(tzinfo=timezone.utc) == live_expiry


def test_failed_cleanup_commit_preserves_expired_sessions(
    cleanup_context, seed_cleanup_sessions, session_commit_failure,
):
    """defect:#1590: a commit failure surfaces and rolls the deletion back."""
    seed_cleanup_sessions()
    factory = cleanup_context.db
    with session_commit_failure(factory, message="commit unavailable"), pytest.raises(
        RuntimeError, match="commit unavailable",
    ):
        cleanup_sessions(cleanup_context)

    with factory() as db:
        assert read_session(db, reference_of("expired")) is not None


def test_cleanup_loop_runs_without_redis_and_recovers_after_database_failure(
    cleanup_context, seed_cleanup_sessions,
):
    """defect:#1590: failed ticks remain observable and the next tick retries."""
    app = FastAPI()
    app.state.ctx = cleanup_context
    registry = cleanup_context.background_loops
    factory = cleanup_context.db
    seed_cleanup_sessions()

    def unavailable_database():
        raise RuntimeError("database unavailable")

    cleanup_context.db = unavailable_database
    ticks = 0

    async def advance_tick(_seconds):
        nonlocal ticks
        ticks += 1
        health = registry.loop_health()[BackgroundLoopName.SESSION_CLEANUP]
        if ticks == 2:
            assert health.consecutive_failures == 1
            assert health.last_error == "RuntimeError"
            cleanup_context.db = factory
        elif ticks == 3:
            assert health.consecutive_failures == 0
            assert health.last_error is None
            raise asyncio.CancelledError

    cleanup_loop = session_cleanup_loop(app, wait=advance_tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cleanup_loop)

    with factory() as db:
        assert read_session(db, reference_of("expired")) is None


def test_cleanup_loop_keeps_a_live_session_and_resets_a_failing_loop_when_nothing_expired(
    cleanup_context, seed_cleanup_sessions,
):
    app = FastAPI()
    app.state.ctx = cleanup_context
    registry = cleanup_context.background_loops
    for _ in range(BACKGROUND_LOOP_FAILURE_THRESHOLD):
        registry.record_failure(BackgroundLoopName.SESSION_CLEANUP, RuntimeError("earlier"))
    seed_cleanup_sessions(
        expired_ids=(), live_expiry=datetime.now(timezone.utc) + timedelta(days=1),
    )
    ticks = 0

    async def advance_tick(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks == 2:
            raise asyncio.CancelledError

    cleanup_loop = session_cleanup_loop(app, wait=advance_tick)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cleanup_loop)

    health = registry.loop_health()[BackgroundLoopName.SESSION_CLEANUP]
    assert health.status is BackgroundLoopStatus.OK
    with cleanup_context.db() as db:
        assert read_session(db, reference_of("live")) is not None


def test_cleanup_loop_reads_failing_after_the_threshold_of_failed_ticks(cleanup_context, caplog):
    app = FastAPI()
    app.state.ctx = cleanup_context
    registry = cleanup_context.background_loops

    def unavailable_database():
        raise RuntimeError("database unavailable")

    cleanup_context.db = unavailable_database
    ticks = 0

    async def advance_tick(_seconds):
        nonlocal ticks
        ticks += 1
        if ticks == BACKGROUND_LOOP_FAILURE_THRESHOLD + 1:
            raise asyncio.CancelledError

    cleanup_loop = session_cleanup_loop(app, wait=advance_tick)
    with caplog.at_level(logging.WARNING, logger=lifecycle_logger.name):
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(cleanup_loop)

    health = registry.loop_health()[BackgroundLoopName.SESSION_CLEANUP]
    assert health.consecutive_failures == BACKGROUND_LOOP_FAILURE_THRESHOLD
    assert health.status is BackgroundLoopStatus.FAILING
    failure_records = [record for record in caplog.records if record.name == lifecycle_logger.name]
    assert [record.levelno for record in failure_records] == (
        [logging.WARNING] * (BACKGROUND_LOOP_FAILURE_THRESHOLD - 1) + [logging.ERROR]
    )
    assert all(record.exc_info for record in failure_records)
