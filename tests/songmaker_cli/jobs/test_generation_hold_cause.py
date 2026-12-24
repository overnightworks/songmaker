"""A generation the GPU hold defers names the cause of its wait, at admission and during a take."""

from __future__ import annotations

from pathlib import Path

import pytest
from support.generation_job_world import run_async, seed_healthy_worker
from support.job_owner import an_owner
from support.web_app import SettledFakeAsyncRedis
from support.worker_http_peer import WorkerReply, WorkerScenario, load_peer_model
from support.wrapper_deps import reserved_gpu_hold

from songmaker_acestep_engine.constants import GPU_HELD_DETAIL
from songmaker_acestep_engine.worker_redis import GpuHoldCause, gpu_hold_locks
from songmaker_acestep_worker.model_cache import LoadedModel
from songmaker_cli.db.queries.jobs import get_job
from songmaker_cli.jobs import run_generation_job
from songmaker_cli.words import message

pytestmark = pytest.mark.integration


WAIT_OF_CAUSE = {
    GpuHoldCause.LIVE: message["jobWait.voiceTraining"](),
    GpuHoldCause.UNSETTLED: message["jobWait.gpuStateUnsettled"](),
}
EVERY_CAUSE = pytest.mark.parametrize("cause", list(GpuHoldCause), ids=lambda cause: cause.value)


async def put_the_hold_in(cause: GpuHoldCause, redis, db_factory) -> None:
    """Make the GPU hold of worker ``w1`` read as ``cause`` to the scheduler."""
    if cause is GpuHoldCause.UNSETTLED:
        await redis.flushall()
    await seed_healthy_worker(redis, db_factory)
    if cause is GpuHoldCause.LIVE:
        await reserved_gpu_hold(redis, "w1")


def run_the_job(seeded_db, tmp_path: Path, redis):
    return run_generation_job(
        "j1", "s1", "v1", 1, "u1", db_factory=seeded_db,
        audio_dir=tmp_path / "audio", data_dir=tmp_path / "data", redis=redis,
        target_model="sft", owner=an_owner("o1"),
    )


def assert_queued_for(seeded_db, cause: GpuHoldCause) -> None:
    with seeded_db() as session:
        job = get_job(session, "j1")
        assert (job.status, job.queue_reason_message) == ("queued", WAIT_OF_CAUSE[cause])


@EVERY_CAUSE
def test_a_generation_the_scheduler_cannot_admit_names_the_cause_of_its_wait(
    seeded_db, tmp_path: Path, cause: GpuHoldCause,
) -> None:
    async def exercise() -> None:
        redis = SettledFakeAsyncRedis()
        await put_the_hold_in(cause, redis, seeded_db)
        await run_the_job(seeded_db, tmp_path, redis)

    run_async(exercise())

    assert_queued_for(seeded_db, cause)


@EVERY_CAUSE
def test_a_take_the_worker_refuses_as_held_names_the_cause_of_its_wait(
    seeded_db, generation_worker_peer, tmp_path: Path, cause: GpuHoldCause, locked_ffmpeg,
) -> None:
    """The hold state appears once the take was admitted, before the worker answers its 409."""
    redis_of_peer: list = []

    async def hold_state_appears_while_loading(mode: str) -> LoadedModel:
        redis = redis_of_peer[0]
        if cause is GpuHoldCause.UNSETTLED:
            await redis.flushall()
        else:
            assert await gpu_hold_locks(redis).acquire("generation-test-worker")
        return await load_peer_model(mode)

    async def exercise() -> None:
        scenario = WorkerScenario(
            submit_answers=(WorkerReply(409, GPU_HELD_DETAIL),),
            model_loader=hold_state_appears_while_loading,
        )
        async with generation_worker_peer(scenario, db_factory=seeded_db) as peer:
            redis_of_peer.append(peer.redis)
            await run_the_job(seeded_db, tmp_path, peer.redis)

    run_async(exercise())

    assert_queued_for(seeded_db, cause)
