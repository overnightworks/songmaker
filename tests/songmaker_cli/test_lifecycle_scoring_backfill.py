"""Score backfill (issue #222) — throttled catch-up for scoreless generations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

import fakeredis
import pytest
from sqlalchemy import select
from support.log_fields import logged_field_values
from support.score_jobs import ScoringRedis

from songmaker_cli.constants import (
    SCORE_BACKFILL_ATTEMPT_TTL_SECONDS,
    SCORE_BACKFILL_ATTEMPTS_KEY_PREFIX,
    SCORE_BACKFILL_BATCH_SIZE,
)
from songmaker_cli.db.models import Album, Generation, Job, Score, Song, User, Version
from songmaker_cli.db.queries.jobs import create_job
from songmaker_cli.job_payloads import ScorePayload
from songmaker_cli.job_types import JOB_ACTIVE_STATUSES, JobStatus, JobType
from songmaker_cli.lifecycle import (
    backfill_unscored_generations,
    exhausted_backfill_ids,
    pick_unscored_generations,
)

pytestmark = pytest.mark.integration


def _run(coro):
    return asyncio.run(coro)


def _fake_redis() -> fakeredis.FakeAsyncRedis:
    return fakeredis.FakeAsyncRedis(decode_responses=True)


def _attempt_key(gen_id: str) -> str:
    return f"{SCORE_BACKFILL_ATTEMPTS_KEY_PREFIX}:{gen_id}"


@dataclass
class _FakeContext:
    db: object


def _seed_song(factory, *, album_id: str = "a1", song_id: str = "s1") -> None:
    with factory() as session:
        session.add(User(id="u1", username="user1", role="user"))
        session.flush()
        session.add(Album(id=album_id, title="Album", artist="Artist", created_by="u1"))
        session.add(Song(id=song_id, title="Song", album_id=album_id, track_number=1))
        session.commit()


@pytest.fixture
def seeded_generations(tmp_path: Path, pg_factory):
    """Three generations on one song, oldest first: g0 already scored, g1 and g2 are not."""
    with pg_factory() as session:
        session.add(User(id="u1", username="user1", role="user"))
        session.flush()
        session.add(Album(id="a1", title="Album", artist="Artist", created_by="u1"))
        session.add(Song(id="s1", title="Song", album_id="a1", track_number=1))
        session.add(Version(
            id="v1", song_id="s1", version_number=1, lyrics="", prompt="",
            bpm=120, audio_duration=60, key_scale="Am",
        ))
        for i in range(3):
            session.add(Generation(
                id=f"g{i}", song_id="s1", version_id="v1",
                generation_number=i + 1, mp3_path=f"g{i}.mp3",
                created_at=datetime(2026, 1, 1 + i, tzinfo=timezone.utc),
            ))
        session.add(Score(
            id="sc0", generation_id="g0", scorer="batch",
            value={"text_accuracy": 90},
        ))
        session.commit()
    return pg_factory


def test_pick_unscored_generations_excludes_scored_rows(seeded_generations) -> None:
    with seeded_generations() as session:
        picked = pick_unscored_generations(session, limit=10)
    assert {gen_id for gen_id, _song_id in picked} == {"g1", "g2"}


def test_pick_unscored_generations_respects_the_limit(seeded_generations) -> None:
    with seeded_generations() as session:
        picked = pick_unscored_generations(session, limit=1)
    assert len(picked) == 1


def test_pick_unscored_generations_reports_the_owning_song(seeded_generations) -> None:
    with seeded_generations() as session:
        picked = pick_unscored_generations(session, limit=10)
    assert dict(picked) == {"g1": "s1", "g2": "s1"}


def test_backfill_dispatches_auto_score_for_every_unscored_generation(
    seeded_generations,
) -> None:
    ctx = _FakeContext(db=seeded_generations)
    auto_score = AsyncMock()
    with patch("songmaker_cli.jobs.generation.auto_score_generation", auto_score):
        result = _run(backfill_unscored_generations(ctx, redis=_fake_redis()))

    assert result.dispatched == 2
    assert result.first_error is None
    dispatched = {call.args[2] for call in auto_score.await_args_list}
    assert dispatched == {"g1", "g2"}


def test_backfill_leaves_the_already_scored_generation_alone(seeded_generations) -> None:
    ctx = _FakeContext(db=seeded_generations)
    auto_score = AsyncMock()
    with patch("songmaker_cli.jobs.generation.auto_score_generation", auto_score):
        _run(backfill_unscored_generations(ctx, redis=_fake_redis()))

    dispatched = {call.args[2] for call in auto_score.await_args_list}
    assert "g0" not in dispatched


def test_backfill_survives_one_generations_failure_and_scores_the_rest(
    seeded_generations,
) -> None:
    auto_score = AsyncMock(side_effect=[RuntimeError("boom"), None])
    ctx = _FakeContext(db=seeded_generations)
    with patch("songmaker_cli.jobs.generation.auto_score_generation", auto_score):
        result = _run(backfill_unscored_generations(ctx, redis=_fake_redis()))

    assert result.dispatched == 1
    assert isinstance(result.first_error, RuntimeError)
    assert auto_score.await_count == 2


def test_backfill_logs_every_failed_generation(seeded_generations, caplog) -> None:
    auto_score = AsyncMock(side_effect=[RuntimeError("first"), RuntimeError("second")])
    ctx = _FakeContext(db=seeded_generations)

    with patch("songmaker_cli.jobs.generation.auto_score_generation", auto_score):
        result = _run(backfill_unscored_generations(ctx, redis=_fake_redis()))

    assert result.dispatched == 0
    assert isinstance(result.first_error, RuntimeError)
    assert logged_field_values(caplog, "generation_id") == ["g1", "g2"]


def test_backfill_respects_the_named_batch_size(tmp_path: Path, pg_factory) -> None:
    with pg_factory() as session:
        session.add(User(id="u1", username="user1", role="user"))
        session.flush()
        session.add(Album(id="a1", title="Album", artist="Artist", created_by="u1"))
        session.add(Song(id="s1", title="Song", album_id="a1", track_number=1))
        for i in range(SCORE_BACKFILL_BATCH_SIZE + 3):
            session.add(Generation(
                id=f"g{i}", song_id="s1", generation_number=i + 1, mp3_path=f"g{i}.mp3",
            ))
        session.commit()

    ctx = _FakeContext(db=pg_factory)
    auto_score = AsyncMock()
    with patch("songmaker_cli.jobs.generation.auto_score_generation", auto_score):
        result = _run(backfill_unscored_generations(ctx, redis=_fake_redis()))

    assert result.dispatched == SCORE_BACKFILL_BATCH_SIZE
    assert result.first_error is None


# ── Starvation guard (issue #222 review) ───────────────────────────


def test_backfill_stops_picking_a_chronically_unscorable_generation(
    tmp_path: Path, pg_factory,
) -> None:
    """A generation that never gets a Score row must not win every batch
    forever: once it hits SCORE_BACKFILL_MAX_ATTEMPTS the next-oldest
    unscored generation gets a turn instead.

    Before the attempt-tracking fix, ``pick_unscored_generations`` alone
    decides the batch and has no memory of prior attempts — with batch
    size 1 it would return the same oldest, still-unscored generation on
    every single tick and g_good would never be reached.
    """
    with pg_factory() as session:
        session.add(User(id="u1", username="user1", role="user"))
        session.flush()
        session.add(Album(id="a1", title="Album", artist="Artist", created_by="u1"))
        session.add(Song(id="s1", title="Song", album_id="a1", track_number=1))
        session.add(Generation(
            id="g_bad", song_id="s1", generation_number=1, mp3_path="g_bad.mp3",
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ))
        session.add(Generation(
            id="g_good", song_id="s1", generation_number=2, mp3_path="g_good.mp3",
            created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
        ))
        session.commit()

    ctx = _FakeContext(db=pg_factory)
    auto_score = AsyncMock()  # never actually creates a Score row for either

    async def _three_ticks() -> None:
        redis = _fake_redis()
        await backfill_unscored_generations(ctx, redis)
        await backfill_unscored_generations(ctx, redis)
        await backfill_unscored_generations(ctx, redis)

    with (
        patch("songmaker_cli.jobs.generation.auto_score_generation", auto_score),
        patch("songmaker_cli.constants.SCORE_BACKFILL_BATCH_SIZE", 1),
        patch("songmaker_cli.constants.SCORE_BACKFILL_MAX_ATTEMPTS", 2),
    ):
        _run(_three_ticks())

    dispatched = [call.args[2] for call in auto_score.await_args_list]
    assert dispatched == ["g_bad", "g_bad", "g_good"]


def test_exhausted_backfill_ids_excludes_only_ids_at_or_over_the_limit() -> None:
    async def _scenario() -> set[str]:
        redis = _fake_redis()
        await redis.set(_attempt_key("g1"), "3")
        await redis.set(_attempt_key("g2"), "2")
        return await exhausted_backfill_ids(redis, ["g1", "g2", "g3"])

    with patch("songmaker_cli.constants.SCORE_BACKFILL_MAX_ATTEMPTS", 3):
        exhausted = _run(_scenario())

    assert exhausted == {"g1"}


def test_backfill_becomes_eligible_again_once_its_attempt_key_expires(
    tmp_path: Path, pg_factory,
) -> None:
    """The TTL is what lets a chronically-failing generation retry later
    (e.g. after a scorer bug fix) — simulated here by deleting the counter
    key directly, the same state a lapsed TTL leaves behind."""
    _seed_song(pg_factory)
    with pg_factory() as session:
        session.add(Generation(id="g1", song_id="s1", generation_number=1, mp3_path="g1.mp3"))
        session.commit()

    ctx = _FakeContext(db=pg_factory)
    first_attempt = AsyncMock()
    retried = AsyncMock()

    async def _scenario() -> None:
        redis = _fake_redis()
        with (
            patch("songmaker_cli.jobs.generation.auto_score_generation", first_attempt),
            patch("songmaker_cli.constants.SCORE_BACKFILL_MAX_ATTEMPTS", 1),
        ):
            await backfill_unscored_generations(ctx, redis)  # attempt 1 — now exhausted
            await backfill_unscored_generations(ctx, redis)  # skipped: exhausted

        await redis.delete(_attempt_key("g1"))

        with (
            patch("songmaker_cli.jobs.generation.auto_score_generation", retried),
            patch("songmaker_cli.constants.SCORE_BACKFILL_MAX_ATTEMPTS", 1),
        ):
            await backfill_unscored_generations(ctx, redis)

    _run(_scenario())

    assert first_attempt.await_count == 1
    retried.assert_awaited_once()


def test_backfill_sets_a_ttl_on_the_attempt_counter(tmp_path: Path, pg_factory) -> None:
    _seed_song(pg_factory)
    with pg_factory() as session:
        session.add(Generation(id="g1", song_id="s1", generation_number=1, mp3_path="g1.mp3"))
        session.commit()

    ctx = _FakeContext(db=pg_factory)

    async def _scenario() -> int:
        redis = _fake_redis()
        await backfill_unscored_generations(ctx, redis)
        return await redis.ttl(_attempt_key("g1"))

    with patch("songmaker_cli.jobs.generation.auto_score_generation", AsyncMock()):
        ttl = _run(_scenario())

    assert 0 < ttl <= SCORE_BACKFILL_ATTEMPT_TTL_SECONDS


def test_backfill_clears_attempt_tracking_once_a_generation_gets_scored(
    tmp_path: Path, pg_factory,
) -> None:
    """A tracked generation that finally has a score — however it got
    scored — has its counter actively dropped rather than left to expire,
    so it starts with a clean budget if it were ever unscored again."""
    _seed_song(pg_factory)
    with pg_factory() as session:
        session.add(Generation(id="g1", song_id="s1", generation_number=1, mp3_path="g1.mp3"))
        session.commit()

    ctx = _FakeContext(db=pg_factory)
    second_tick = AsyncMock()

    async def _scenario() -> tuple[int, int]:
        redis = _fake_redis()
        with patch("songmaker_cli.jobs.generation.auto_score_generation", AsyncMock()):
            await backfill_unscored_generations(ctx, redis)
        tracked_after_first_attempt = await redis.exists(_attempt_key("g1"))

        with pg_factory() as session:
            session.add(Score(
                id="sc1", generation_id="g1", scorer="batch", value={"text_accuracy": 90},
            ))
            session.commit()

        with patch("songmaker_cli.jobs.generation.auto_score_generation", second_tick):
            await backfill_unscored_generations(ctx, redis)
        tracked_after_scoring = await redis.exists(_attempt_key("g1"))

        return tracked_after_first_attempt, tracked_after_scoring

    tracked_after_first_attempt, tracked_after_scoring = _run(_scenario())

    assert tracked_after_first_attempt == 1
    assert tracked_after_scoring == 0
    second_tick.assert_not_awaited()


# ── A take a score job already serves ──────────────────────────────


def _job_on_the_song(
    factory,
    status: JobStatus,
    gen_id: str | None,
    job_type: JobType = JobType.SCORE,
    *,
    user_id: str | None = None,
    scorers: tuple[str, ...] | None = None,
) -> None:
    with factory() as session:
        payload = None if gen_id is None else ScorePayload(gen_id=gen_id, scorers=scorers)
        job = create_job(session, job_type, user_id=user_id, song_id="s1", payload=payload)
        job.status = status
        session.commit()


def _backfill_once(factory, redis: ScoringRedis) -> set[str]:
    """Run one tick and return the takes its newly queued score jobs name."""
    with factory() as session:
        earlier = set(session.scalars(select(Job.id)))
    _run(backfill_unscored_generations(_FakeContext(db=factory), redis))
    with factory() as session:
        queued = session.scalars(select(Job).where(
            Job.id.not_in(earlier),
            Job.type == JobType.SCORE,
            Job.status == JobStatus.QUEUED,
        ))
        return {job.payload.gen_id for job in queued}


@pytest.mark.parametrize(
    ("status", "user_id", "scorers"),
    [
        *(
            pytest.param(status, None, None, id=f"{status}-automatic")
            for status in sorted(JOB_ACTIVE_STATUSES)
        ),
        pytest.param(JobStatus.QUEUED, "u1", ("text_accuracy",), id="a-persons-rescore"),
    ],
)
def test_backfill_spends_nothing_on_a_take_with_an_active_score_job(
    seeded_generations,
    status: JobStatus,
    user_id: str | None,
    scorers: tuple[str, ...] | None,
) -> None:
    _job_on_the_song(seeded_generations, status, "g1", user_id=user_id, scorers=scorers)
    redis = ScoringRedis()
    _run(redis.set(_attempt_key("g1"), "1"))

    assert _backfill_once(seeded_generations, redis) == {"g2"}
    assert _run(redis.get(_attempt_key("g1"))) == b"1"


@pytest.mark.parametrize("status", [JobStatus.FAILED, JobStatus.CANCELLED])
def test_backfill_takes_up_a_take_again_whose_score_job_ended_without_a_score(
    seeded_generations, status: JobStatus,
) -> None:
    _job_on_the_song(seeded_generations, status, "g1")

    assert _backfill_once(seeded_generations, ScoringRedis()) == {"g1", "g2"}


@pytest.mark.parametrize(
    ("job_type", "served_take", "expected"),
    [
        pytest.param(JobType.SCORE, "g2", {"g1"}, id="score-job-of-another-take"),
        pytest.param(JobType.COVER, None, {"g1", "g2"}, id="job-of-another-type"),
        pytest.param(JobType.SCORE, None, {"g1", "g2"}, id="score-job-without-payload"),
    ],
)
def test_backfill_holds_back_only_the_take_an_active_score_job_names(
    seeded_generations, job_type: JobType, served_take: str | None, expected: set[str],
) -> None:
    _job_on_the_song(seeded_generations, JobStatus.RUNNING, served_take, job_type)

    assert _backfill_once(seeded_generations, ScoringRedis()) == expected


def test_backfill_served_takes_do_not_fill_the_candidate_pool(seeded_generations) -> None:
    with seeded_generations() as session:
        session.add(Generation(
            id="g3", song_id="s1", version_id="v1", generation_number=4, mp3_path="g3.mp3",
            created_at=datetime(2026, 1, 4, tzinfo=timezone.utc),
        ))
        session.commit()
    _job_on_the_song(seeded_generations, JobStatus.RUNNING, "g1")
    _job_on_the_song(seeded_generations, JobStatus.QUEUED, "g2")

    with patch("songmaker_cli.constants.SCORE_BACKFILL_CANDIDATE_POOL_SIZE", 1):
        handed_out = _backfill_once(seeded_generations, ScoringRedis())

    assert handed_out == {"g3"}
