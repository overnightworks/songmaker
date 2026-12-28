"""Database and audio-directory arrangement for LoRA training job tests."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from starlette.types import ASGIApp
from support.job_owner import an_owner, given_owner_redis
from support.web_app import make_app_context, make_authenticated_user, make_router_app, web_client
from support.worker_http_peer import GenerationWorkerPeer, LoopbackServer, streamed
from support.wrapper_deps import INTERNAL_TOKEN_HEADER, gpu_hold_generation

from songmaker_acestep_worker.downloads import background_tasks
from songmaker_acestep_worker.task_store import TaskStore
from songmaker_cli import worker_base
from songmaker_cli.app_context import AppContext
from songmaker_cli.audio_paths import USER_LORAS_DIRNAME
from songmaker_cli.constants import USER_LORA_OUTPUT_DIRNAME, LoraStatus
from songmaker_cli.db.models import Job, User, UserLora, UserLoraSample
from songmaker_cli.db.queries.jobs import create_job
from songmaker_cli.db.queries.loras import get_user_lora
from songmaker_cli.db.queries.workers import register_worker
from songmaker_cli.job_payloads import LoraTrainingPayload
from songmaker_cli.job_types import JobType
from songmaker_cli.music_worker import MusicWorker

FETCHED_ADAPTER = b"weights"


def seed_queued_lora(db_factory: sessionmaker[Session], tmp_path: Path) -> dict:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    user_id = "user-1"
    lora_id = "lora-1"
    sample_dir = audio_dir / USER_LORAS_DIRNAME / user_id / lora_id / "samples"
    sample_dir.mkdir(parents=True)
    sample_ids = ["sample-a", "sample-b", "sample-c"]
    sample_files: list[str] = []
    for sid in sample_ids:
        f = sample_dir / f"{sid}.wav"
        f.write_bytes(b"RIFF0000WAVEfmt ")
        sample_files.append(
            f"{USER_LORAS_DIRNAME}/{user_id}/{lora_id}/samples/{sid}.wav",
        )

    with db_factory() as session:
        session.add(
            User(id=user_id, username="u1", role="user"),
        )
        session.add(
            UserLora(
                id=lora_id,
                user_id=user_id,
                name="My LoRA",
                slug="my-lora",
                status=LoraStatus.QUEUED,
                training_job_id="job-1",
            ),
        )
        for idx, sid in enumerate(sample_ids):
            session.add(
                UserLoraSample(
                    id=sid,
                    user_lora_id=lora_id,
                    audio_path=sample_files[idx],
                    caption=f"caption {idx}",
                    lyrics=f"lyrics {idx}",
                    position=idx,
                ),
            )
        session.add(Job(id="job-1", type=JobType.LORA_TRAINING, status="queued"))
        session.commit()

    return {
        "audio_dir": audio_dir,
        "user_id": user_id,
        "lora_id": lora_id,
        "sample_ids": sample_ids,
    }


def queued_training_job(seeded: dict, db_factory: sessionmaker[Session]) -> str:
    """A queued job for the seeded voice, as the application writes one: a worker can claim it."""
    with db_factory() as session:
        job = create_job(
            session, JobType.LORA_TRAINING, user_id=seeded["user_id"],
            payload=LoraTrainingPayload(
                lora_id=seeded["lora_id"], user_id=seeded["user_id"], target_mode="sft",
            ),
        )
        get_user_lora(session, seeded["lora_id"]).training_job_id = job.id
        session.commit()
        return job.id


def give_the_voice_an_adapter(
    db_factory: sessionmaker[Session], seeded: dict, *, model_mode: str = "turbo",
) -> Path:
    """Make the seeded voice one that sang before and is now training again; returns its adapter."""
    relative = (
        Path(USER_LORAS_DIRNAME) / seeded["user_id"] / seeded["lora_id"] / USER_LORA_OUTPUT_DIRNAME
    )
    final_dir = seeded["audio_dir"] / relative
    final_dir.mkdir(parents=True)
    (final_dir / "adapter.txt").write_text("old")
    with db_factory() as session:
        lora = session.get(UserLora, seeded["lora_id"])
        lora.storage_path = str(relative)
        lora.model_mode = model_mode
        session.commit()
    return final_dir


def web_of_the_person(
    seeded: dict, db_factory: sessionmaker[Session], tmp_path: Path,
) -> tuple[AppContext, TestClient]:
    """The web application over the seeded voice, signed in as its owner."""
    ctx = make_app_context(
        db=db_factory, audio_dir=seeded["audio_dir"], data_dir=tmp_path / "data",
    )
    person = make_authenticated_user(seeded["user_id"])
    return ctx, web_client(make_router_app(ctx, user=person))


@asynccontextmanager
async def registered_worker(
    db_factory: sessionmaker[Session], app: ASGIApp,
) -> AsyncIterator[None]:
    """An ACE-Step worker the web asks, answering with ``app`` on a real socket."""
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


def a_music_worker(seeded: dict, db_factory: sessionmaker[Session], redis) -> MusicWorker:
    """The music worker over the test's database and audio, with the Redis a started one owns."""
    worker = MusicWorker(readiness_file=seeded["audio_dir"].parent / "music-worker-ready")
    worker.owner = an_owner(worker.owner_id)
    given_owner_redis(worker, redis)
    worker.get_db_factory = lambda: db_factory
    worker.audio_dir = lambda: seeded["audio_dir"]
    return worker


@contextmanager
def captured_time_limits() -> Iterator[list[asyncio.Timeout]]:
    """The job time limits a worker starts during the block, for a test to fire one."""
    limits: list[asyncio.Timeout] = []

    def capture(seconds: float) -> asyncio.Timeout:
        limit = asyncio.timeout(seconds)
        limits.append(limit)
        return limit

    with patch.object(worker_base, "time_limit", capture):
        yield limits


def pass_the_time_limit(limits: list[asyncio.Timeout]) -> None:
    """Fire the one job limit ``captured_time_limits`` holds, without waiting for its seconds."""
    (limit,) = limits
    limit.reschedule(asyncio.get_running_loop().time())


@dataclass
class HandedOverTraining:
    """A voice's queued training run by the music worker, against a real worker app."""

    peer: GenerationWorkerPeer
    job_id: str
    ctx: AppContext
    client: TestClient
    caplog: pytest.LogCaptureFixture
    runs: asyncio.Event = field(default_factory=asyncio.Event)
    time_limits: list[asyncio.Timeout] = field(default_factory=list)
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

    def start(
        self, seeded: dict, db_factory: sessionmaker[Session],
        train: Callable[..., Awaitable[None]] | None = None,
    ) -> None:
        self.peer.deps.train_lora_runner = train or self.train_until_cancelled
        self.job = asyncio.create_task(self._run_as_the_music_worker(seeded, db_factory))

    async def _run_as_the_music_worker(
        self, seeded: dict, db_factory: sessionmaker[Session],
    ) -> None:
        worker = a_music_worker(seeded, db_factory, self.peer.redis)
        claimed = worker.claim_next_job()
        assert claimed is not None and claimed.job_id == self.job_id
        with captured_time_limits() as self.time_limits:
            await worker.run_claimed(claimed)

    def reach_the_time_limit(self) -> None:
        pass_the_time_limit(self.time_limits)

    def drain_the_worker(self) -> None:
        """Cancel the job's task, as a stopping music worker does once its drain time is up."""
        assert self.job is not None
        self.job.cancel()

    async def cancel_as_the_person(self) -> None:
        response = await asyncio.to_thread(self.client.post, f"/api/jobs/{self.job_id}/cancel")
        assert response.status_code == 200, response.text

    async def ended(self) -> None:
        """Wait until the job and the worker's own cleanup of the training are over."""
        assert self.job is not None
        try:
            await self.job
        finally:
            await asyncio.gather(*background_tasks, return_exceptions=True)

    async def assert_the_card_is_free(self, *, task_taken: bool = True) -> None:
        deps = self.peer.deps
        assert await gpu_hold_generation(self.peer.redis, deps.worker_id) is None
        snapshot = await deps.task_store.get(self.job_id)
        if task_taken:
            # The end of its task unloads the model; a worker that never took one keeps it.
            assert deps.cache.loaded_modes() == []
            assert snapshot is not None
            assert (snapshot.state, snapshot.error) == ("error", "cancelled")
        else:
            assert snapshot is None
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


class FakeWorker:
    id = "w0"
    base_url = "http://fake"
    loaded_modes = ("sft",)


async def fake_events_ok(*args, **kwargs) -> AsyncIterator[tuple[str, dict]]:
    yield ("progress", {"progress": 0.05, "current_epoch": 0, "train_epochs": 500})
    yield ("progress", {"progress": 0.25, "current_epoch": 25, "train_epochs": 500})
    yield ("progress", {"progress": 0.90, "current_epoch": 500, "train_epochs": 500})
    yield (
        "done",
        {
            "result": {
                "mode": "sft",
                "num_samples": 3,
            },
        },
    )


def _transfers(while_uploading: Callable[[], Awaitable[None]] | None):
    """The worker's side of an upload, the adapter's fetch and its release."""

    @asynccontextmanager
    async def transfer(method: str, url: str, **_: object) -> AsyncIterator[httpx.Response]:
        if while_uploading is not None and method == "PUT":
            await while_uploading()
        content = streamed(FETCHED_ADAPTER) if method == "GET" else None
        yield httpx.Response(
            200 if method == "GET" else 204, content=content,
            request=httpx.Request(method, url),
        )

    return transfer


def _training_http_client(
    submitted_requests: list | None,
    load_model_refusal: tuple[int, str] | None,
    while_loading: Callable[[], Awaitable[None]] | None,
    while_uploading: Callable[[], Awaitable[None]] | None,
) -> AsyncMock:
    """The HTTP client of a worker that admits a training, or refuses its ``/load_model``."""
    submit = AsyncMock()
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value={"task_id": "t-1"})

    async def post(*args, **kwargs):
        if submitted_requests is not None:
            submitted_requests.append((args[0], kwargs.get("json")))
        if while_loading is not None and args[0].endswith("/load_model"):
            await while_loading()
        if load_model_refusal is not None and args[0].endswith("/load_model"):
            status, detail = load_model_refusal
            return httpx.Response(
                status, json={"detail": detail}, request=httpx.Request("POST", args[0]),
            )
        if args[0].endswith("/gpu_hold/reserve"):
            response.json = MagicMock(return_value={"token": "hold-token"})
        elif args[0].endswith("/tasks/train_lora"):
            response.json = MagicMock(return_value={"task_id": "t-1"})
        return response

    submit.post = AsyncMock(side_effect=post)
    submit.stream = _transfers(while_uploading)
    submit.__aenter__ = AsyncMock(return_value=submit)
    submit.__aexit__ = AsyncMock(return_value=None)
    return submit


def patch_worker_calls(
    *,
    events=None,
    submitted_requests=None,
    load_model_refusal: tuple[int, str] | None = None,
    while_loading=None,
    while_uploading=None,
):
    """Return context-manager patches for worker-side HTTP + SSE stubs.

    ``load_model_refusal`` is the status and detail the worker answers ``/load_model`` with.
    """
    events = events or fake_events_ok

    @contextmanager
    def _cm():
        submit = _training_http_client(
            submitted_requests, load_model_refusal, while_loading, while_uploading,
        )
        with (
            patch(
                "songmaker_cli.jobs.lora_training.pick_worker",
                AsyncMock(return_value=FakeWorker()),
            ),
            patch(
                "songmaker_cli.jobs.lora_training.iterate_task_events",
                events,
            ),
            patch(
                "httpx.AsyncClient",
                return_value=submit,
            ),
        ):
            yield

    return _cm()


def fail_the_adapter_move_into_place(monkeypatch) -> None:
    """Fail the second rename of a training's adapter swap."""
    renames = 0
    original_rename = os.rename

    def rename_that_fails_the_second_time(source, destination, **kwargs) -> None:
        nonlocal renames
        # The swap renames by path; the fetched part is named below a descriptor.
        if not kwargs:
            renames += 1
            if renames == 2:
                raise OSError("the move into place failed")
        original_rename(source, destination, **kwargs)

    monkeypatch.setattr(os, "rename", rename_that_fails_the_second_time)
