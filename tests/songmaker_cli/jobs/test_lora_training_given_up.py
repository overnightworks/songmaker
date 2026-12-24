"""A training songmaker gives up after handing it over stops on the worker and frees the card."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta

import pytest
from sqlalchemy.orm import sessionmaker
from starlette.responses import Response
from starlette.types import Receive, Scope, Send
from support.job_owner import stored_status
from support.lora_training_world import (
    HandedOverTraining,
    queued_training_job,
    registered_worker,
    web_of_the_person,
)
from support.worker_http_peer import WorkerReply, WorkerScenario, load_peer_model

from songmaker_acestep_worker.model_cache import LoadedModel
from songmaker_cli.constants import LoraStatus
from songmaker_cli.db.queries.loras import get_user_lora
from songmaker_cli.db.queries.workers import register_worker
from songmaker_cli.job_types import JobStatus
from songmaker_cli.lifecycle import run_stale_job_reaper_tick
from songmaker_cli.scheduler import cancel_worker_training
from songmaker_cli.timestamps import utcnow

pytestmark = pytest.mark.integration


async def _the_time_limit_passes(training: HandedOverTraining, _db: sessionmaker) -> None:
    await training.followed()
    training.reach_the_time_limit()
    with pytest.raises(TimeoutError):
        await training.ended()


async def _the_person_cancels(training: HandedOverTraining, _db: sessionmaker) -> None:
    await training.followed()
    await training.cancel_as_the_person()
    await training.ended()
    assert [
        record for record in training.caplog.records
        if record.levelno >= logging.ERROR and getattr(record, "job_id", None) == training.job_id
    ] == []


async def _the_reaper_ends_the_job(
    training: HandedOverTraining, db_factory: sessionmaker,
) -> None:
    await training.followed()
    # A tick leaves a row whose heartbeat moved while it read it; the next one takes it.
    while stored_status(db_factory, training.job_id) != JobStatus.FAILED:
        await asyncio.to_thread(
            run_stale_job_reaper_tick, training.ctx, now=utcnow() + timedelta(days=1),
        )
    await training.ended()


async def _the_job_fails(training: HandedOverTraining, db_factory: sessionmaker) -> None:
    await training.ended()
    assert stored_status(db_factory, training.job_id) == JobStatus.FAILED


@pytest.mark.parametrize(
    ("give_up", "scenario"),
    [
        pytest.param(_the_time_limit_passes, WorkerScenario(), id="time-limit"),
        pytest.param(_the_person_cancels, WorkerScenario(), id="person-cancels"),
        pytest.param(_the_reaper_ends_the_job, WorkerScenario(), id="reaped-job"),
        pytest.param(
            _the_job_fails,
            WorkerScenario(stream_answers=(WorkerReply(500, "progress lost"),)),
            id="progress-stream-refused",
        ),
    ],
)
def test_a_training_songmaker_gives_up_stops_and_a_generation_is_admitted(
    seeded, pg_factory, tmp_path, generation_worker_peer, caplog: pytest.LogCaptureFixture,
    give_up: Callable[[HandedOverTraining, sessionmaker], Awaitable[None]],
    scenario: WorkerScenario,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        async with generation_worker_peer(scenario, db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            training.start(seeded, pg_factory)
            await give_up(training, pg_factory)
            await training.assert_the_card_is_free()

    asyncio.run(proof())


def test_a_job_cancelled_while_its_model_loads_leaves_no_training_running(
    seeded, pg_factory, tmp_path, generation_worker_peer, caplog: pytest.LogCaptureFixture,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        loading = asyncio.Event()
        cancelled = asyncio.Event()

        async def load_after_the_cancel(mode: str) -> LoadedModel:
            loading.set()
            await cancelled.wait()
            return await load_peer_model(mode)

        scenario = WorkerScenario(model_loader=load_after_the_cancel)
        async with generation_worker_peer(scenario, db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            training.start(seeded, pg_factory)
            await loading.wait()
            await training.cancel_as_the_person()
            cancelled.set()
            await training.ended()
            await training.assert_the_card_is_free()

    asyncio.run(proof())


def test_a_person_cancel_counts_when_the_worker_cannot_be_reached(
    seeded, pg_factory, tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    with pg_factory() as session:
        register_worker(
            session, worker_id="unreachable-worker", host="127.0.0.1", port=1,
            gpu_id=None, vram_total_gb=1.0,
        )
        session.commit()
    _, client = web_of_the_person(seeded, pg_factory, tmp_path)

    with caplog.at_level(logging.WARNING):
        response = client.post(f"/api/jobs/{job_id}/cancel")

    assert response.status_code == 200
    assert stored_status(pg_factory, job_id) == JobStatus.CANCELLED
    with pg_factory() as session:
        assert get_user_lora(session, seeded["lora_id"]).status == LoraStatus.DRAFT
    assert "unreachable-worker" in [
        getattr(record, "worker_id", None) for record in caplog.records
    ]


def test_a_person_cancel_holds_no_database_connection_while_the_worker_is_asked(
    seeded, pg_factory, tmp_path,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)
    engine = ctx.db.kw["bind"]
    held_while_asked: list[int] = []

    async def worker(scope: Scope, receive: Receive, send: Send) -> None:
        held_while_asked.append(engine.pool.checkedout())
        await Response(status_code=204)(scope, receive, send)

    async def proof() -> None:
        async with registered_worker(pg_factory, worker):
            response = await asyncio.to_thread(client.post, f"/api/jobs/{job_id}/cancel")
            assert response.status_code == 200

    asyncio.run(proof())

    assert held_while_asked == [0]


def test_a_job_id_with_path_characters_reaches_no_other_route_of_the_worker(pg_factory) -> None:
    asked: list[bytes] = []

    async def worker(scope: Scope, receive: Receive, send: Send) -> None:
        asked.append(scope["raw_path"])
        await Response(status_code=204)(scope, receive, send)

    async def proof() -> None:
        async with registered_worker(pg_factory, worker):
            await asyncio.to_thread(cancel_worker_training, pg_factory, "../gpu_hold/release?")

    asyncio.run(proof())

    assert asked == [b"/tasks/..%2Fgpu_hold%2Frelease%3F/cancel"]
