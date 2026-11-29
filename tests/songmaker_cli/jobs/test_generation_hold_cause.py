"""A generation the GPU hold defers names the cause of its wait, at admission and during a take."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from support.generation_job_world import run_async, seed_healthy_worker
from support.job_owner import an_owner
from support.web_app import SettledFakeAsyncRedis
from support.wrapper_deps import reserved_gpu_hold

from songmaker_cli.acestep_state import GpuHoldCause
from songmaker_cli.db.queries.jobs import get_job
from songmaker_cli.jobs import run_generation_job
from songmaker_cli.messages import message
from songmaker_cli.scheduler import WorkerHeld

WAIT_OF_CAUSE = {
    GpuHoldCause.LIVE: message("jobWait.voiceTraining"),
    GpuHoldCause.UNSETTLED: message("jobWait.gpuStateUnsettled"),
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
    seeded_db, tmp_path: Path, cause: GpuHoldCause,
) -> None:
    async def exercise() -> None:
        redis = SettledFakeAsyncRedis()
        await put_the_hold_in(cause, redis, seeded_db)
        with (
            patch(
                "songmaker_cli.jobs.admit_generation_worker",
                AsyncMock(return_value=MagicMock(id="w1")),
            ),
            patch(
                "songmaker_cli.jobs.dispatch_generation_on_worker",
                AsyncMock(side_effect=WorkerHeld("held")),
            ),
            patch("songmaker_cli.jobs.load_generation_defaults", return_value={}),
        ):
            await run_the_job(seeded_db, tmp_path, redis)

    run_async(exercise())

    assert_queued_for(seeded_db, cause)
