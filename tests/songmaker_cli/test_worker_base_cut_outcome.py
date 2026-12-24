"""How a claimed job ends when its time limit or its worker's shutdown cuts it, on PostgreSQL."""

from __future__ import annotations

import asyncio
import gc
import json
import logging
import threading
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path

import pytest
from support.app_processes import JOB_ENDED_EVENT
from support.generation_job_world import (
    job_outcome,
    patch_generation_dispatch,
)
from support.job_owner import given_owner_redis
from support.lora_training_world import (
    HandedOverTraining,
    captured_time_limits,
    give_the_voice_an_adapter,
    pass_the_time_limit,
    queued_training_job,
    seed_queued_lora,
    web_of_the_person,
)
from support.web_app import SettledFakeAsyncRedis, make_fake_async_redis, settle_owner_leases

from songmaker_acestep_engine.constants import worker_state_key
from songmaker_acestep_worker.downloads import background_tasks
from songmaker_cli import music_worker as music_worker_module
from songmaker_cli.acestep_state import single_flight_download
from songmaker_cli.constants import LORA_ACTIVE_STATUSES, LoraStatus
from songmaker_cli.db.queries.jobs import create_job
from songmaker_cli.db.queries.loras import get_user_lora
from songmaker_cli.job_payloads import DownloadModelPayload, GeneratePayload, LoadModelPayload
from songmaker_cli.job_queue import ClaimedJob
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.jobs import lora_training
from songmaker_cli.jobs._runtime import update_job
from songmaker_cli.lifecycle import fail_jobs_of_dead_owners
from songmaker_cli.music_worker import MusicWorker
from songmaker_cli.scheduler import cancel_worker_training
from songmaker_cli.words import message
from songmaker_cli.worker_liveness import owner_leases

pytestmark = pytest.mark.integration


TOOK_TOO_LONG = (JobStatus.FAILED, message["jobFailure.tookTooLong"](), "timeout")
STILL_RUNNING = (JobStatus.RUNNING, None, None)
SERVER_RESTARTED = (
    JobStatus.FAILED, message["jobFailure.serverRestarted"](), "server_restart",
)
RAISED_AFTER_CUT_EVENT = "job.raised_after_cut"

Cut = Callable[[asyncio.Task, list[asyncio.Timeout]], Awaitable[None]]


async def _the_limit_passes(job: asyncio.Task, limits: list[asyncio.Timeout]) -> None:
    pass_the_time_limit(limits)
    await job


async def _the_worker_shuts_down(job: asyncio.Task, _limits: list[asyncio.Timeout]) -> None:
    job.cancel()
    with pytest.raises(asyncio.CancelledError):
        await job


def _every_cut(*extra: tuple[object, object]):
    """Both cuts, each with what ``extra`` says it expects: first the limit, then the shutdown."""
    limit_expects, shutdown_expects = zip(*extra, strict=True) if extra else ((), ())
    return [
        pytest.param(_the_limit_passes, *limit_expects, id="time-limit"),
        pytest.param(_the_worker_shuts_down, *shutdown_expects, id="shutdown"),
    ]


async def _reached(job: asyncio.Task, event: asyncio.Event) -> None:
    """Wait for ``event``; a job that ends before it fails the test with its own end."""
    waiting = asyncio.create_task(event.wait())
    done, _ = await asyncio.wait({job, waiting}, return_when=asyncio.FIRST_COMPLETED)
    if waiting not in done:
        waiting.cancel()
        job.result()
        pytest.fail("the job ended before it got there")


async def _runs_until_cut(under_way: asyncio.Event) -> None:
    under_way.set()
    await asyncio.Event().wait()


@pytest.fixture
def worker(workers_on_db, readiness_file: Path, tmp_path: Path) -> MusicWorker:
    """The music worker on this test's database and folders, with a Redis client of its own."""
    music_worker = given_owner_redis(MusicWorker(readiness_file=readiness_file))
    music_worker.audio_dir = lambda: tmp_path / "audio"
    music_worker.data_dir = lambda: tmp_path / "data"
    return music_worker


def _claimed_job(worker: MusicWorker, factory, job_type: JobType, payload) -> ClaimedJob:
    with factory() as session:
        create_job(session, job_type, payload=payload)
        session.commit()
    return worker.claim_next_job()


@pytest.fixture
def claimed_load(worker, pg_factory) -> ClaimedJob:
    """A claimed model load: the job whose body a test stands in for."""
    return _claimed_job(
        worker, pg_factory, JobType.LOAD_MODEL_ON_WORKER,
        LoadModelPayload(worker_id="gpu", mode="turbo"),
    )


@pytest.fixture
def the_load_does(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """Make ``body`` the work of a claimed model load."""
    def replace(body: Callable[[], Awaitable[None]]) -> None:
        async def load(*_args, **_kwargs) -> None:
            await body()

        monkeypatch.setattr(music_worker_module, "load_model_on_worker_impl", load)

    return replace


@pytest.mark.parametrize(
    ("cut", "row", "line"),
    _every_cut((TOOK_TOO_LONG, STILL_RUNNING), ("failed", "cancelled")),
)
def test_a_cut_generation_ends_as_its_cause_decides(
    cut: Cut, row: tuple, line: str, seeded_db, worker, caplog,
) -> None:
    claimed = ClaimedJob("j1", JobType.GENERATE, GeneratePayload(
        song_id="s1", version_id="v1", count=1, user_id="u1", seed=None, target_model="sft",
        task_params=None,
    ))
    under_way = asyncio.Event()

    async def dispatch(**_kwargs) -> None:
        await _runs_until_cut(under_way)

    async def proof() -> None:
        with captured_time_limits() as limits:
            job = asyncio.create_task(worker.run_claimed(claimed))
            await _reached(job, under_way)
            await cut(job, limits)

    admitted, post_process, defaults = patch_generation_dispatch(dispatch)
    with admitted, post_process, defaults, caplog.at_level("INFO"):
        asyncio.run(proof())

    assert job_outcome(seeded_db) == row
    (ended,) = [record for record in caplog.records if record.getMessage() == JOB_ENDED_EVENT]
    assert ended.outcome == line


@pytest.mark.parametrize(("cut", "row"), _every_cut((TOOK_TOO_LONG, STILL_RUNNING)))
def test_a_cut_download_ends_as_its_cause_decides_and_frees_its_lock(
    cut: Cut, row: tuple, worker, pg_factory, generation_worker_peer,
) -> None:
    redis = SettledFakeAsyncRedis()
    given_owner_redis(worker, redis)
    claimed = _claimed_job(
        worker, pg_factory, JobType.DOWNLOAD_MODEL_ON_WORKER, DownloadModelPayload(mode="sft"),
    )

    async def proof() -> None:
        release = asyncio.Event()

        async def transfer(_repo_id: str, _local_dir: Path) -> None:
            await release.wait()

        async with generation_worker_peer(db_factory=pg_factory) as peer:
            peer.deps.download_fn = transfer
            await redis.set(
                worker_state_key(peer.settings.worker_id),
                json.dumps({"loaded": [], "gpu_healthy": True}),
            )
            with captured_time_limits() as limits:
                job = asyncio.create_task(worker.run_claimed(claimed))
                try:
                    await _reached(job, peer.stream_requested)
                    await cut(job, limits)
                finally:
                    release.set()
                    await asyncio.gather(*background_tasks)
        async with single_flight_download(redis, "sft", "the-next-download"):
            pass

    asyncio.run(proof())

    assert job_outcome(pg_factory, claimed.job_id) == row


@pytest.fixture(params=[False, True], ids=["first-training", "retrain"])
def voice_to_train(request: pytest.FixtureRequest, pg_factory, tmp_path: Path) -> dict:
    """A voice with a queued training, with and without an adapter from an earlier one."""
    seeded = seed_queued_lora(pg_factory, tmp_path)
    seeded["adapter"] = (
        give_the_voice_an_adapter(pg_factory, seeded) if request.param else None
    )
    seeded["job_id"] = queued_training_job(seeded, pg_factory)
    return seeded


def _voice_after_a_failed_training(factory, seeded: dict) -> tuple:
    """The voice's status and sentence; a retrained one keeps the adapter it sang with."""
    if seeded["adapter"] is not None:
        assert (seeded["adapter"] / "adapter.txt").read_text() == "old"
    with factory() as session:
        voice = get_user_lora(session, seeded["lora_id"])
        return voice.status, voice.error_message


def _status_of_a_failed_voice(seeded: dict) -> LoraStatus:
    return LoraStatus.FAILED if seeded["adapter"] is None else LoraStatus.READY


async def _the_owner_pass_after_the_worker_is_gone(ctx) -> None:
    server = make_fake_async_redis()
    await settle_owner_leases(server)
    ctx.owner_leases = owner_leases(server)
    await fail_jobs_of_dead_owners(ctx)


def test_a_training_at_its_limit_frees_its_voice_at_once_saying_it_took_too_long(
    voice_to_train, pg_factory, tmp_path, generation_worker_peer, caplog,
) -> None:
    job_id = voice_to_train["job_id"]
    ctx, client = web_of_the_person(voice_to_train, pg_factory, tmp_path)

    async def proof() -> None:
        async with generation_worker_peer(db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            training.start(voice_to_train, pg_factory)
            await training.followed()
            training.reach_the_time_limit()
            await training.ended()
            await training.assert_the_card_is_free()

    asyncio.run(proof())

    assert job_outcome(pg_factory, job_id) == TOOK_TOO_LONG
    assert _voice_after_a_failed_training(pg_factory, voice_to_train) == (
        _status_of_a_failed_voice(voice_to_train), message["jobFailure.tookTooLong"](),
    )


def test_a_training_cut_by_a_shutdown_keeps_its_voice_until_the_owner_pass_ends_it(
    voice_to_train, pg_factory, tmp_path, generation_worker_peer, caplog,
) -> None:
    job_id = voice_to_train["job_id"]
    ctx, client = web_of_the_person(voice_to_train, pg_factory, tmp_path)
    after_the_shutdown: list = []

    async def proof() -> None:
        async with generation_worker_peer(db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            training.start(voice_to_train, pg_factory)
            await training.followed()
            training.drain_the_worker()
            with pytest.raises(asyncio.CancelledError):
                await training.ended()
            await training.assert_the_card_is_free()
            with pg_factory() as session:
                voice = get_user_lora(session, voice_to_train["lora_id"])
                after_the_shutdown.extend(
                    [job_outcome(pg_factory, job_id), voice.status in LORA_ACTIVE_STATUSES],
                )
            await _the_owner_pass_after_the_worker_is_gone(ctx)

    asyncio.run(proof())

    assert after_the_shutdown == [STILL_RUNNING, True]
    assert job_outcome(pg_factory, job_id) == SERVER_RESTARTED
    assert _voice_after_a_failed_training(pg_factory, voice_to_train) == (
        _status_of_a_failed_voice(voice_to_train), message["voiceFailure.crashed"](),
    )


def test_the_second_cancel_of_the_process_end_leaves_a_trainings_stop_of_the_card_whole(
    pg_factory, tmp_path, generation_worker_peer, monkeypatch, caplog,
) -> None:
    seeded = seed_queued_lora(pg_factory, tmp_path)
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)
    bodies: list[asyncio.Task] = []
    run_training = music_worker_module.run_lora_training_job

    async def observed_training(*args, **kwargs) -> None:
        bodies.append(asyncio.current_task())
        await run_training(*args, **kwargs)

    monkeypatch.setattr(music_worker_module, "run_lora_training_job", observed_training)

    async def proof() -> None:
        loop = asyncio.get_running_loop()
        stopping, stopped, may_stop = asyncio.Event(), asyncio.Event(), threading.Event()

        def held_card_stop(db_factory, cancelled_job_id: str) -> None:
            loop.call_soon_threadsafe(stopping.set)
            may_stop.wait()
            cancel_worker_training(db_factory, cancelled_job_id)
            loop.call_soon_threadsafe(stopped.set)

        monkeypatch.setattr(lora_training, "cancel_worker_training", held_card_stop)
        async with generation_worker_peer(db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            training.start(seeded, pg_factory)
            await training.followed()
            training.drain_the_worker()
            try:
                await _reached(training.job, stopping)
                (body,) = bodies
                training.job.cancel()
                body.cancel()
                with suppress(asyncio.CancelledError):
                    await training.job
            finally:
                may_stop.set()
            await stopped.wait()
            await asyncio.wait({body})
            with pytest.raises(asyncio.CancelledError):
                await training.ended()
            await training.assert_the_card_is_free()

    asyncio.run(proof())

    assert job_outcome(pg_factory, job_id) == STILL_RUNNING


async def _limit_then_shutdown(job: asyncio.Task, limit: asyncio.Timeout) -> None:
    pass_the_time_limit([limit])
    while not limit.expired():
        await asyncio.sleep(0)
    job.cancel()


async def _shutdown_then_limit(job: asyncio.Task, limit: asyncio.Timeout) -> None:
    pass_the_time_limit([limit])
    assert not limit.expired()
    job.cancel()


@pytest.mark.parametrize("cut_twice", [_limit_then_shutdown, _shutdown_then_limit])
def test_a_limit_and_a_shutdown_in_the_same_moment_write_no_verdict(
    cut_twice, worker, claimed_load, the_load_does, pg_factory,
) -> None:
    under_way = asyncio.Event()
    the_load_does(lambda: _runs_until_cut(under_way))

    async def proof() -> None:
        with captured_time_limits() as limits:
            job = asyncio.create_task(worker.run_claimed(claimed_load))
            await _reached(job, under_way)
            (limit,) = limits
            await cut_twice(job, limit)
            with pytest.raises(asyncio.CancelledError):
                await job
            assert limit.expired()

    asyncio.run(proof())

    assert job_outcome(pg_factory, claimed_load.job_id) == STILL_RUNNING


async def _completed(_ctx, factory, job_id: str) -> None:
    update_job(factory, job_id, JobStatus.COMPLETED, progress=1.0)


async def _cancelled_by_its_person(_ctx, factory, job_id: str) -> None:
    update_job(factory, job_id, JobStatus.CANCELLED)


async def _failed_as_its_owner_is_gone(ctx, _factory, _job_id: str) -> None:
    await _the_owner_pass_after_the_worker_is_gone(ctx)


@pytest.mark.parametrize(
    ("ended_first", "row"),
    [
        (_completed, (JobStatus.COMPLETED, None, None)),
        (_cancelled_by_its_person, (JobStatus.CANCELLED, None, None)),
        (_failed_as_its_owner_is_gone, SERVER_RESTARTED),
    ],
    ids=["completion", "person-cancel", "owner-gone"],
)
def test_an_end_written_before_the_limit_passes_stays(
    ended_first, row: tuple, worker, claimed_load, the_load_does, ctx, pg_factory,
) -> None:
    under_way = asyncio.Event()
    the_load_does(lambda: _runs_until_cut(under_way))

    async def proof() -> None:
        with captured_time_limits() as limits:
            job = asyncio.create_task(worker.run_claimed(claimed_load))
            await _reached(job, under_way)
            await ended_first(ctx, pg_factory, claimed_load.job_id)
            await _the_limit_passes(job, limits)

    asyncio.run(proof())

    assert job_outcome(pg_factory, claimed_load.job_id) == row


async def _returns_at_once(_factory, _job_id: str) -> None:
    return None


async def _completes_late(factory, job_id: str) -> None:
    await asyncio.to_thread(update_job, factory, job_id, JobStatus.COMPLETED, progress=1.0)


@pytest.mark.parametrize(
    "after_the_cancel", [_returns_at_once, _completes_late],
    ids=["swallows-the-cancel", "completes-late"],
)
def test_a_body_that_goes_on_after_the_verdict_changes_nothing_and_is_waited_for(
    after_the_cancel, worker, claimed_load, the_load_does, pg_factory,
) -> None:
    under_way = asyncio.Event()
    body_ended: list[bool] = []

    async def body() -> None:
        try:
            await _runs_until_cut(under_way)
        except asyncio.CancelledError:
            await after_the_cancel(pg_factory, claimed_load.job_id)
            body_ended.append(True)

    the_load_does(body)

    async def proof() -> None:
        with captured_time_limits() as limits:
            job = asyncio.create_task(worker.run_claimed(claimed_load))
            await _reached(job, under_way)
            await _the_limit_passes(job, limits)
        assert body_ended == [True]

    asyncio.run(proof())

    assert job_outcome(pg_factory, claimed_load.job_id) == TOOK_TOO_LONG


def test_a_timeout_error_of_the_body_is_the_jobs_own_error_not_its_limit(
    worker, claimed_load, the_load_does, pg_factory,
) -> None:
    async def body() -> None:
        raise TimeoutError("the worker did not answer")

    the_load_does(body)

    with pytest.raises(TimeoutError, match="the worker did not answer"):
        asyncio.run(worker.run_claimed(claimed_load))

    assert job_outcome(pg_factory, claimed_load.job_id) == STILL_RUNNING


@pytest.mark.parametrize(
    "error", [None, ValueError("the body's own error")], ids=["returns", "raises"],
)
def test_a_body_that_ends_as_the_limit_passes_keeps_its_own_outcome(
    error, worker, claimed_load, the_load_does, pg_factory,
) -> None:
    expired: list[asyncio.Timeout] = []

    async def proof() -> None:
        with captured_time_limits() as limits:
            async def body() -> None:
                pass_the_time_limit(limits)
                expired.extend(limits)
                if error is not None:
                    raise error

            the_load_does(body)
            if error is None:
                await worker.run_claimed(claimed_load)
            else:
                with pytest.raises(ValueError, match="the body's own error"):
                    await worker.run_claimed(claimed_load)
        assert [limit.expired() for limit in expired] == [True]

    asyncio.run(proof())

    assert job_outcome(pg_factory, claimed_load.job_id) == STILL_RUNNING


@pytest.mark.parametrize(("cut", "row"), _every_cut((TOOK_TOO_LONG, STILL_RUNNING)))
def test_an_error_a_cut_body_still_raises_is_logged_once_and_not_raised(
    cut: Cut, row: tuple, worker, claimed_load, the_load_does, pg_factory, caplog,
) -> None:
    under_way = asyncio.Event()
    the_error = ValueError("the cut turned into an error")

    async def body() -> None:
        try:
            await _runs_until_cut(under_way)
        except asyncio.CancelledError:
            raise the_error from None

    the_load_does(body)

    async def proof() -> None:
        with captured_time_limits() as limits:
            job = asyncio.create_task(worker.run_claimed(claimed_load))
            await _reached(job, under_way)
            await cut(job, limits)

    with caplog.at_level(logging.INFO):
        asyncio.run(proof())
        gc.collect()

    # asyncio's report of an unread task exception would carry the error a second time.
    (logged,) = [
        record for record in caplog.records
        if record.exc_info is not None and record.exc_info[1] is the_error
    ]
    assert (logged.getMessage(), logged.job_id) == (RAISED_AFTER_CUT_EVENT, claimed_load.job_id)
    assert job_outcome(pg_factory, claimed_load.job_id) == row


def test_a_shutdown_while_the_verdict_is_written_leaves_the_verdict(
    worker, claimed_load, the_load_does, pg_factory,
) -> None:
    under_way = asyncio.Event()
    the_load_does(lambda: _runs_until_cut(under_way))
    fail_job = worker.fail_job

    async def proof() -> None:
        loop = asyncio.get_running_loop()
        writing, written, may_write = asyncio.Event(), asyncio.Event(), threading.Event()

        def held_verdict(*args) -> None:
            loop.call_soon_threadsafe(writing.set)
            may_write.wait()
            fail_job(*args)
            loop.call_soon_threadsafe(written.set)

        worker.fail_job = held_verdict
        with captured_time_limits() as limits:
            job = asyncio.create_task(worker.run_claimed(claimed_load))
            await _reached(job, under_way)
            pass_the_time_limit(limits)
            try:
                await _reached(job, writing)
                await _the_worker_shuts_down(job, limits)
            finally:
                may_write.set()
        await written.wait()

    asyncio.run(proof())

    assert job_outcome(pg_factory, claimed_load.job_id) == TOOK_TOO_LONG
