"""The workers' readiness record and lease families, and the readers of their rosters."""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from logline.testing import configured
from support.readiness_probe import run_probe
from support.redis_proxy import redis_proxy
from tandem import LeaseState, Liveness, StoreError

from songmaker_cli.job_timing import OWNER_LEASE_TTL_SECONDS
from songmaker_cli.job_types import WorkerLivenessSignal
from songmaker_cli.music_worker import MusicWorker
from songmaker_cli.redis_client import create_async_redis
from songmaker_cli.scoring_worker import ScoringWorker
from songmaker_cli.settings import Settings
from songmaker_cli.worker_liveness import (
    WORKER_KINDS,
    keep_readiness_recorded,
    kind_has_a_live_holder,
    owner_leases,
    read_kind_roster,
    record_readiness,
    worker_kind_leases,
)
from songmaker_cli.worker_readiness_file import (
    pid_one_start_ticks,
    readiness_file_says_ready,
    write_readiness_file,
)

pytestmark = pytest.mark.integration


OWNER_ID = "owner-of-this-start"
THIS_START_TICKS = "4242"
EARLIER_START_TICKS = "4141"
READ_AT = 1000.0
LATER = 2000.0
Observation = tuple[bool, set[str]]
"""Whether the worker reads ready, and who holds a lease of its kind."""


@pytest.fixture
def restored_logging() -> Iterator[None]:
    with configured("restored-after-the-test"):
        yield


def _stat_line(command_name: str, start_ticks: str) -> str:
    fields_between_state_and_start_ticks = ["0"] * 18
    return " ".join(["1", f"({command_name})", "S", *fields_between_state_and_start_ticks,
                     start_ticks, "0"])


def test_pid_one_start_ticks_read_field_22_whatever_the_command_name_holds(
    tmp_path: Path,
) -> None:
    stat_file = tmp_path / "stat"
    stat_file.write_text(_stat_line("songmaker-worker (worker) 1", "987654"))

    assert pid_one_start_ticks(stat_file) == "987654"


def test_pid_one_has_start_ticks_on_this_machine() -> None:
    assert pid_one_start_ticks().isdigit()


def test_a_second_write_replaces_the_first_and_leaves_nothing_beside_it(
    readiness_file: Path,
) -> None:
    write_readiness_file(readiness_file, EARLIER_START_TICKS, READ_AT)
    write_readiness_file(readiness_file, THIS_START_TICKS, LATER)

    assert readiness_file_says_ready(readiness_file, THIS_START_TICKS, READ_AT)
    assert list(readiness_file.parent.iterdir()) == [readiness_file]


def _deadline(readiness_file: Path) -> float:
    return float(readiness_file.read_text().split()[1])


def _stopped_at(instant: float) -> Callable[[], float]:
    return lambda: instant


def test_a_live_lease_is_recorded_until_no_later_than_it_expires(
    redis_url: str, readiness_file: Path,
) -> None:
    async def record() -> None:
        async with create_async_redis(redis_url) as redis:
            leases = owner_leases(redis)
            await leases.renew(OWNER_ID)
            await record_readiness(leases, OWNER_ID, readiness_file, clock=_stopped_at(READ_AT))

    asyncio.run(record())

    assert READ_AT < _deadline(readiness_file) <= READ_AT + OWNER_LEASE_TTL_SECONDS
    assert readiness_file_says_ready(readiness_file, pid_one_start_ticks(), READ_AT)


def test_the_time_a_slow_read_takes_does_not_lengthen_the_record(readiness_file: Path) -> None:
    now = [READ_AT]
    remaining = timedelta(seconds=OWNER_LEASE_TTL_SECONDS)

    async def answer_slowly(holders: set[str]) -> dict[str, LeaseState]:
        now[0] = LATER
        return {OWNER_ID: LeaseState(Liveness.ALIVE, "generation", remaining)}

    leases = MagicMock(state=answer_slowly)

    asyncio.run(record_readiness(leases, OWNER_ID, readiness_file, clock=lambda: now[0]))

    assert _deadline(readiness_file) == READ_AT + remaining.total_seconds()


def test_a_lost_lease_is_neither_recorded_nor_extended(
    redis_url: str, readiness_file: Path,
) -> None:
    write_readiness_file(readiness_file, pid_one_start_ticks(), READ_AT)

    async def record() -> Liveness:
        async with create_async_redis(redis_url) as redis:
            leases = owner_leases(redis)
            await record_readiness(leases, OWNER_ID, readiness_file, clock=_stopped_at(LATER))
            return (await leases.state({OWNER_ID}))[OWNER_ID].liveness

    liveness = asyncio.run(record())

    assert _deadline(readiness_file) == READ_AT
    assert liveness is not Liveness.ALIVE


def test_a_lost_redis_leaves_the_deadline_where_it_was(
    redis_url: str, readiness_file: Path,
) -> None:
    async def record_before_and_after_the_cut() -> tuple[float, float]:
        with redis_proxy(redis_url) as proxy:
            async with create_async_redis(proxy.url) as redis:
                leases = owner_leases(redis)
                await leases.renew(OWNER_ID)
                await record_readiness(leases, OWNER_ID, readiness_file, clock=_stopped_at(READ_AT))
                before = _deadline(readiness_file)
                proxy.cut()
                await record_readiness(leases, OWNER_ID, readiness_file, clock=_stopped_at(LATER))
                return before, _deadline(readiness_file)

    before, after = asyncio.run(record_before_and_after_the_cut())

    assert after == before


def test_the_record_is_renewed_while_the_loop_runs_and_removed_when_it_is_left(
    redis_url: str, readiness_file: Path,
) -> None:
    async def watch_two_records() -> tuple[float, float]:
        third_read_began = asyncio.Event()
        reads = itertools.count(1)

        def clock() -> float:
            read = next(reads)
            if read == 3:
                third_read_began.set()
            return read * READ_AT

        async with create_async_redis(redis_url) as redis:
            leases = owner_leases(redis)
            await leases.renew(OWNER_ID)
            async with keep_readiness_recorded(
                leases, OWNER_ID, readiness_file, every=timedelta(0), clock=clock,
            ):
                first = _deadline(readiness_file)
                async with asyncio.timeout(30):
                    await third_read_began.wait()
                return first, _deadline(readiness_file)

    first, later = asyncio.run(watch_two_records())

    assert later > first
    assert not readiness_file.exists()


def test_a_hung_event_loop_lets_the_record_expire(redis_url: str, readiness_file: Path) -> None:
    redis = create_async_redis(redis_url)
    leases = owner_leases(redis)
    recorder = keep_readiness_recorded(
        leases, OWNER_ID, readiness_file, every=timedelta(0), clock=_stopped_at(READ_AT),
    )
    with asyncio.Runner() as runner:
        runner.run(leases.renew(OWNER_ID))
        runner.run(recorder.__aenter__())
        recorded = readiness_file.read_text()
        deadline = _deadline(readiness_file)

        ready_before = readiness_file_says_ready(
            readiness_file, pid_one_start_ticks(), deadline - 0.001,
        )
        ready_after = readiness_file_says_ready(readiness_file, pid_one_start_ticks(), deadline)
        unmoved = readiness_file.read_text() == recorded

        runner.run(recorder.__aexit__(None, None, None))
        runner.run(redis.aclose())

    assert (ready_before, ready_after, unmoved) == (True, False, True)
    assert deadline <= READ_AT + OWNER_LEASE_TTL_SECONDS


def test_a_record_that_cannot_be_written_ends_neither_the_block_nor_its_exit(
    redis_url: str, tmp_path: Path,
) -> None:
    unwritable = tmp_path / "readiness"
    unwritable.mkdir()

    async def run_the_block() -> str:
        async with create_async_redis(redis_url) as redis:
            leases = owner_leases(redis)
            await leases.renew(OWNER_ID)
            async with keep_readiness_recorded(leases, OWNER_ID, unwritable):
                return "served"

    assert asyncio.run(run_the_block()) == "served"


@pytest.mark.parametrize(
    ("worker_class", "kind"),
    [
        (MusicWorker, WorkerLivenessSignal.MUSIC),
        (ScoringWorker, WorkerLivenessSignal.SCORING),
    ],
    ids=["music", "scoring"],
)
def test_a_running_worker_is_ready_and_listed_and_is_neither_after_its_shutdown(
    restored_logging: None, installed_scorer_restored: None, redis_url: str,
    readiness_file: Path, worker_class, kind: WorkerLivenessSignal,
) -> None:
    worker = worker_class(
        Settings(
            database_url="postgresql://example", redis_url=redis_url,
            session_secret="session-secret", songmaker_internal_token="internal-token",
        ),
        readiness_file=readiness_file,
    )
    worker.get_db_factory = MagicMock()

    async def observe_the_start_and_the_end() -> tuple[Observation, Observation]:
        reader = create_async_redis(redis_url)

        async def observation() -> Observation:
            ready = run_probe(readiness_file).returncode == 0
            roster = await worker_kind_leases(reader, kind).live()
            return ready, set(roster.holders)

        try:
            await worker.start()
            running = await observation()
            await worker.stop()
            return running, await observation()
        finally:
            await reader.aclose()

    running, ended = asyncio.run(observe_the_start_and_the_end())

    assert running == (True, {worker.owner_id})
    assert ended == (False, set())
    assert not readiness_file.exists()


@pytest.fixture(params=WORKER_KINDS, ids=lambda kind: kind.value)
def kind(request) -> WorkerLivenessSignal:
    return request.param


def test_a_live_holder_makes_the_worker_healthy_and_none_does_not(
    redis_url: str, kind: WorkerLivenessSignal,
) -> None:
    async def healthy_without_and_with_a_holder() -> tuple[bool, bool]:
        redis = create_async_redis(redis_url)
        try:
            leases = worker_kind_leases(redis, kind)
            without = await kind_has_a_live_holder(kind, leases)
            await leases.renew(OWNER_ID)
            return without, await kind_has_a_live_holder(kind, leases)
        finally:
            await redis.aclose()

    assert asyncio.run(healthy_without_and_with_a_holder()) == (False, True)


def test_a_holder_of_the_owner_family_alone_does_not_make_the_worker_healthy(
    redis_url: str, kind: WorkerLivenessSignal,
) -> None:
    async def healthy_with_an_owner() -> bool:
        redis = create_async_redis(redis_url)
        try:
            await owner_leases(redis).renew(OWNER_ID)
            return await kind_has_a_live_holder(kind, worker_kind_leases(redis, kind))
        finally:
            await redis.aclose()

    assert asyncio.run(healthy_with_an_owner()) is False


def test_a_worker_whose_roster_cannot_be_read_is_not_healthy(
    refused_port: int, kind: WorkerLivenessSignal,
) -> None:
    async def healthy_while_redis_refuses() -> bool:
        redis = create_async_redis(f"redis://127.0.0.1:{refused_port}/0")
        try:
            return await kind_has_a_live_holder(kind, worker_kind_leases(redis, kind))
        finally:
            await redis.aclose()

    assert asyncio.run(healthy_while_redis_refuses()) is False


def test_a_roster_that_cannot_be_read_reads_as_none() -> None:
    leases = MagicMock(live=AsyncMock(side_effect=StoreError("down")))

    assert asyncio.run(read_kind_roster(WorkerLivenessSignal.MUSIC, leases)) is None
