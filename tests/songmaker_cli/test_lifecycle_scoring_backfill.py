"""Score backfill (issue #222) — throttled catch-up for scoreless generations."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import fakeredis
import pytest
from redis.exceptions import RedisError
from sqlalchemy import select, update
from support.log_fields import logged_field_values
from support.score_jobs import ScoringRedis, refused_score_job_inserts

from songmaker_cli.constants import (
    REDIS_KEY_PREFIX,
    SCORE_BACKFILL_ATTEMPT_TTL_SECONDS,
    SCORE_BACKFILL_ATTEMPTS_KEY_PREFIX,
    SCORE_BACKFILL_BATCH_SIZE,
    SCORE_BACKFILL_MAX_ATTEMPTS,
)
from songmaker_cli.db.models import Album, Generation, Job, Score, Song, User, Version
from songmaker_cli.db.queries.jobs import create_job
from songmaker_cli.job_payloads import ScorePayload
from songmaker_cli.job_queue import JobQueue
from songmaker_cli.job_types import JOB_ACTIVE_STATUSES, JobStatus, JobType
from songmaker_cli.lifecycle import (
    BackfillResult,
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


def _tick(factory, redis: ScoringRedis) -> tuple[BackfillResult, set[str]]:
    """Run one tick; return its result and the takes its newly queued score jobs name."""
    with factory() as session:
        earlier = set(session.scalars(select(Job.id)))
    result = _run(backfill_unscored_generations(_FakeContext(db=factory), redis))
    with factory() as session:
        queued = session.scalars(select(Job).where(
            Job.id.not_in(earlier),
            Job.type == JobType.SCORE,
            Job.status == JobStatus.QUEUED,
        ))
        takes = {job.payload.gen_id for job in queued}
    assert result.dispatched == len(takes)
    return result, takes


def _backfill_once(factory, redis: ScoringRedis) -> set[str]:
    return _tick(factory, redis)[1]


def _end_every_job(factory) -> None:
    with factory() as session:
        session.execute(update(Job).values(status=JobStatus.FAILED))
        session.commit()


def _make_uncountable(redis: ScoringRedis, gen_ids: set[str]) -> None:
    """Redis refuses the write of these takes' attempt counters."""
    refused = {_attempt_key(gen_id) for gen_id in gen_ids}
    incr = redis.incr

    async def _incr(key: str, amount: int = 1) -> int:
        if key in refused:
            raise RedisError("write refused")
        return await incr(key, amount)

    redis.incr = _incr


def _delete_once_counted(redis: ScoringRedis, factory, gen_id: str) -> None:
    """The take is deleted while the backfill writes its attempt counter."""
    incr = redis.incr

    async def _incr(key: str, amount: int = 1) -> int:
        if key == _attempt_key(gen_id):
            with factory() as session:
                session.delete(session.get(Generation, gen_id))
                session.commit()
        return await incr(key, amount)

    redis.incr = _incr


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


def test_backfill_queues_a_score_job_for_every_unscored_take_and_no_other(
    seeded_generations,
) -> None:
    redis = ScoringRedis()

    assert _backfill_once(seeded_generations, redis) == {"g1", "g2"}
    assert redis.woken_queues() == [JobQueue.SCORE, JobQueue.SCORE]


@pytest.mark.parametrize(
    ("uncountable", "expected"),
    [
        pytest.param({"g1"}, {"g2"}, id="one-take-fails"),
        pytest.param({"g1", "g2"}, set(), id="every-take-fails"),
    ],
)
def test_backfill_queues_no_job_for_a_take_whose_attempt_cannot_be_counted(
    seeded_generations, caplog, uncountable: set[str], expected: set[str],
) -> None:
    redis = ScoringRedis()
    _make_uncountable(redis, uncountable)

    result, queued = _tick(seeded_generations, redis)

    assert queued == expected
    assert isinstance(result.first_error, RedisError)
    assert logged_field_values(caplog, "generation_id") == sorted(uncountable)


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

    result, queued = _tick(pg_factory, ScoringRedis())

    assert len(queued) == SCORE_BACKFILL_BATCH_SIZE
    assert result.first_error is None


def test_backfill_neither_dispatches_nor_wakes_for_a_take_deleted_before_its_job_is_created(
    seeded_generations,
) -> None:
    redis = ScoringRedis()
    _delete_once_counted(redis, seeded_generations, "g1")

    result, queued = _tick(seeded_generations, redis)

    assert queued == {"g2"}
    assert result.first_error is None
    assert redis.woken_queues() == [JobQueue.SCORE]


# ── Starvation guard (issue #222 review) ───────────────────────────


def test_backfill_skips_a_take_whose_job_is_never_created_after_its_attempts(
    seeded_generations,
) -> None:
    redis = ScoringRedis()

    with refused_score_job_inserts(seeded_generations, gen_id="g1"):
        first, queued_first = _tick(seeded_generations, redis)
        for _tick_number in range(SCORE_BACKFILL_MAX_ATTEMPTS):
            assert _backfill_once(seeded_generations, redis) == set()

    assert queued_first == {"g2"}
    assert first.first_error is None
    assert _run(redis.get(_attempt_key("g1"))) == str(SCORE_BACKFILL_MAX_ATTEMPTS).encode()


def test_backfill_reaches_the_next_take_once_an_older_one_is_exhausted(
    seeded_generations,
) -> None:
    redis = ScoringRedis()

    with (
        refused_score_job_inserts(seeded_generations, gen_id="g1"),
        patch("songmaker_cli.constants.SCORE_BACKFILL_BATCH_SIZE", 1),
        patch("songmaker_cli.constants.SCORE_BACKFILL_MAX_ATTEMPTS", 2),
    ):
        ticks = [_backfill_once(seeded_generations, redis) for _ in range(3)]

    assert ticks == [set(), set(), {"g2"}]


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
    seeded_generations,
) -> None:
    """The TTL is what lets a chronically-failing generation retry later
    (e.g. after a scorer bug fix) — simulated here by deleting the counter
    key directly, the same state a lapsed TTL leaves behind."""
    redis = ScoringRedis()

    with patch("songmaker_cli.constants.SCORE_BACKFILL_MAX_ATTEMPTS", 1):
        assert _backfill_once(seeded_generations, redis) == {"g1", "g2"}
        _end_every_job(seeded_generations)
        assert _backfill_once(seeded_generations, redis) == set()

        _run(redis.delete(_attempt_key("g1")))

        assert _backfill_once(seeded_generations, redis) == {"g1"}


def test_backfill_sets_a_ttl_on_the_attempt_counter(seeded_generations) -> None:
    redis = ScoringRedis()

    _backfill_once(seeded_generations, redis)

    assert 0 < _run(redis.ttl(_attempt_key("g1"))) <= SCORE_BACKFILL_ATTEMPT_TTL_SECONDS


def test_backfill_clears_attempt_tracking_once_a_generation_gets_scored(
    seeded_generations,
) -> None:
    """A tracked generation that finally has a score — however it got
    scored — has its counter actively dropped rather than left to expire,
    so it starts with a clean budget if it were ever unscored again."""
    redis = ScoringRedis()
    _backfill_once(seeded_generations, redis)
    assert _run(redis.exists(_attempt_key("g1"))) == 1

    _end_every_job(seeded_generations)
    with seeded_generations() as session:
        session.add(Score(
            id="sc1", generation_id="g1", scorer="batch", value={"text_accuracy": 90},
        ))
        session.commit()

    assert _backfill_once(seeded_generations, redis) == {"g2"}
    assert _run(redis.exists(_attempt_key("g1"))) == 0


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


# ── A scoring worker outage ────────────────────────────────────────


def test_backfill_spends_no_attempt_during_an_outage_and_queues_after_it(
    seeded_generations, caplog,
) -> None:
    redis = ScoringRedis(worker_running=False)

    for _tick_number in range(SCORE_BACKFILL_MAX_ATTEMPTS):
        result, queued = _tick(seeded_generations, redis)
        assert queued == set()
        assert result.first_error is None
    assert logged_field_values(caplog, "generation_id") == ["g1"] * SCORE_BACKFILL_MAX_ATTEMPTS
    assert _run(redis.keys(f"{REDIS_KEY_PREFIX}:score_backfill:*")) == []

    redis.start_worker()

    assert _backfill_once(seeded_generations, redis) == {"g1", "g2"}
