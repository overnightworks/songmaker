"""A training songmaker gives up after handing it over stops on the worker and frees the card."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send
from support.job_owner import an_owner, stored_status
from support.web_app import make_app_context, make_authenticated_user, make_router_app, web_client
from support.worker_http_peer import (
    GenerationWorkerPeer,
    LoopbackServer,
    WorkerReply,
    WorkerScenario,
    load_peer_model,
)
from support.wrapper_deps import INTERNAL_TOKEN_HEADER, gpu_hold_generation

from songmaker_acestep_worker.downloads import background_tasks
from songmaker_acestep_worker.model_cache import LoadedModel
from songmaker_acestep_worker.task_store import TaskStore
from songmaker_cli.app_context import AppContext
from songmaker_cli.db.models import Job
from songmaker_cli.db.queries.loras import get_user_lora
from songmaker_cli.db.queries.workers import register_worker
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.jobs.lora_training import run_lora_training_job
from songmaker_cli.lifecycle import run_stale_job_reaper_tick
from songmaker_cli.scheduler import cancel_worker_training
from songmaker_cli.settings import get_settings
from songmaker_cli.timestamps import utcnow

pytestmark = pytest.mark.integration


def _queued_training(seeded: dict, db_factory: sessionmaker) -> str:
    """A queued job for the seeded voice, under an id of the form the application gives one."""
    with db_factory() as session:
        job = Job(type=JobType.LORA_TRAINING, status=JobStatus.QUEUED, user_id=seeded["user_id"])
        session.add(job)
        session.flush()
        get_user_lora(session, seeded["lora_id"]).training_job_id = job.id
        session.commit()
        return job.id


def _web(seeded: dict, db_factory: sessionmaker, tmp_path: Path) -> tuple[AppContext, TestClient]:
    ctx = make_app_context(
        db=db_factory, audio_dir=seeded["audio_dir"], data_dir=tmp_path / "data",
    )
    person = make_authenticated_user(seeded["user_id"])
    return ctx, web_client(make_router_app(ctx, user=person))


@asynccontextmanager
async def _registered_worker(db_factory: sessionmaker, app: ASGIApp) -> AsyncIterator[None]:
    server = LoopbackServer(app)
    await server.start()
    try:
        with db_factory() as session:
            register_worker(
                session, worker_id="observing-worker", host="127.0.0.1",
                port=server.socket.getsockname()[1], gpu_id=None, vram_total_gb=1.0,
            )
            session.commit()
        yield
    finally:
        await server.stop()


@dataclass
class _HandedOverTraining:
    """A voice's training job running as the music worker runs it, against a real worker app."""

    peer: GenerationWorkerPeer
    job_id: str
    ctx: AppContext
    client: TestClient
    runs: asyncio.Event = field(default_factory=asyncio.Event)
    time_limit: asyncio.Timeout | None = None
    job: asyncio.Task | None = None

    async def train_until_cancelled(self, task_store: TaskStore, task_id: str, **_: object) -> None:
        try:
            await task_store.mark_running(task_id)
            self.runs.set()
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            await task_store.fail(task_id, "cancelled")
            raise

    async def followed(self) -> None:
        """Wait until the worker trains and the music worker, past the handover, follows it."""
        await self.runs.wait()
        await self.peer.stream_requested.wait()

    def start(self, seeded: dict, db_factory: sessionmaker) -> None:
        self.peer.deps.train_lora_runner = self.train_until_cancelled
        self.job = asyncio.create_task(self._run_as_the_music_worker(seeded, db_factory))

    async def _run_as_the_music_worker(self, seeded: dict, db_factory: sessionmaker) -> None:
        async with asyncio.timeout(None) as self.time_limit:
            await run_lora_training_job(
                self.job_id, seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"], redis=self.peer.redis,
                owner=an_owner("o1"), target_mode="sft",
                training_config=get_settings().lora_training_config,
            )

    async def cancel_as_the_person(self) -> int:
        response = await asyncio.to_thread(self.client.post, f"/api/jobs/{self.job_id}/cancel")
        return response.status_code

    async def ended(self) -> None:
        """Wait until the job and the worker's own cleanup of the training are over."""
        assert self.job is not None
        try:
            await self.job
        finally:
            await asyncio.gather(*background_tasks, return_exceptions=True)

    async def assert_the_card_is_free(self) -> None:
        deps = self.peer.deps
        assert await gpu_hold_generation(self.peer.redis, deps.worker_id) is None
        assert deps.cache.loaded_modes() == []
        snapshot = await deps.task_store.get(self.job_id)
        assert snapshot is not None
        assert (snapshot.state, snapshot.error) == ("error", "cancelled")
        port = self.peer.http_server.socket.getsockname()[1]
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{port}",
            headers={INTERNAL_TOKEN_HEADER: self.peer.settings.internal_token},
        ) as worker:
            loaded = await worker.post("/load_model", json={"mode": "sft"})
            admitted = await worker.post(
                "/generate", json={"mode": "sft", "config": {"prompt": "next", "lyrics": ""}},
            )
        assert (loaded.status_code, admitted.status_code) == (200, 200)


async def _the_time_limit_passes(training: _HandedOverTraining, _db: sessionmaker) -> None:
    await training.followed()
    assert training.time_limit is not None
    training.time_limit.reschedule(asyncio.get_running_loop().time())
    with pytest.raises(TimeoutError):
        await training.ended()


async def _the_person_cancels(training: _HandedOverTraining, _db: sessionmaker) -> None:
    await training.followed()
    assert await training.cancel_as_the_person() == 200
    await training.ended()


async def _the_reaper_ends_the_job(
    training: _HandedOverTraining, db_factory: sessionmaker,
) -> None:
    await training.followed()
    # A tick leaves a row whose heartbeat moved while it read it; the next one takes it.
    while stored_status(db_factory, training.job_id) != JobStatus.FAILED:
        await asyncio.to_thread(
            run_stale_job_reaper_tick, training.ctx, now=utcnow() + timedelta(days=1),
        )
    await training.ended()


async def _the_job_fails(training: _HandedOverTraining, db_factory: sessionmaker) -> None:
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
    seeded, pg_factory, tmp_path, generation_worker_peer,
    give_up: Callable[[_HandedOverTraining, sessionmaker], Awaitable[None]],
    scenario: WorkerScenario,
) -> None:
    job_id = _queued_training(seeded, pg_factory)
    ctx, client = _web(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        async with generation_worker_peer(scenario, db_factory=pg_factory) as peer:
            training = _HandedOverTraining(peer, job_id, ctx, client)
            training.start(seeded, pg_factory)
            await give_up(training, pg_factory)
            await training.assert_the_card_is_free()

    asyncio.run(proof())


def test_a_job_cancelled_while_its_model_loads_leaves_no_training_running(
    seeded, pg_factory, tmp_path, generation_worker_peer,
) -> None:
    job_id = _queued_training(seeded, pg_factory)
    ctx, client = _web(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        loading = asyncio.Event()
        cancelled = asyncio.Event()

        async def load_after_the_cancel(mode: str) -> LoadedModel:
            loading.set()
            await cancelled.wait()
            return await load_peer_model(mode)

        scenario = WorkerScenario(model_loader=load_after_the_cancel)
        async with generation_worker_peer(scenario, db_factory=pg_factory) as peer:
            training = _HandedOverTraining(peer, job_id, ctx, client)
            training.start(seeded, pg_factory)
            await loading.wait()
            assert await training.cancel_as_the_person() == 200
            cancelled.set()
            await training.ended()
            await training.assert_the_card_is_free()

    asyncio.run(proof())


def test_a_person_cancel_counts_when_the_worker_cannot_be_reached(
    seeded, pg_factory, tmp_path, caplog: pytest.LogCaptureFixture,
) -> None:
    job_id = _queued_training(seeded, pg_factory)
    with pg_factory() as session:
        register_worker(
            session, worker_id="unreachable-worker", host="127.0.0.1", port=1,
            gpu_id=None, vram_total_gb=1.0,
        )
        session.commit()
    _, client = _web(seeded, pg_factory, tmp_path)

    with caplog.at_level(logging.WARNING):
        response = client.post(f"/api/jobs/{job_id}/cancel")

    assert response.status_code == 200
    assert stored_status(pg_factory, job_id) == JobStatus.CANCELLED
    assert "unreachable-worker" in [
        getattr(record, "worker_id", None) for record in caplog.records
    ]


def test_a_person_cancel_holds_no_database_connection_while_the_worker_is_asked(
    seeded, pg_factory, tmp_path,
) -> None:
    job_id = _queued_training(seeded, pg_factory)
    ctx, client = _web(seeded, pg_factory, tmp_path)
    engine = ctx.db.kw["bind"]
    held_while_asked: list[int] = []

    async def worker(scope: Scope, receive: Receive, send: Send) -> None:
        held_while_asked.append(engine.pool.checkedout())
        await Response(status_code=204)(scope, receive, send)

    async def proof() -> None:
        async with _registered_worker(pg_factory, worker):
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
        async with _registered_worker(pg_factory, worker):
            await asyncio.to_thread(cancel_worker_training, pg_factory, "../gpu_hold/release?")

    asyncio.run(proof())

    assert asked == [b"/tasks/..%2Fgpu_hold%2Frelease%3F/cancel"]
