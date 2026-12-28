"""A training a person cancels gives the voice back as soon as the training has stopped."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import timedelta
from enum import Enum, auto
from functools import partial
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send
from starlette.types import Message as AsgiMessage
from support.fake_training_worker import build_fake_worker_deps
from support.generation_job_world import job_outcome
from support.lora_training_world import (
    HandedOverTraining,
    a_music_worker,
    give_the_voice_an_adapter,
    patch_worker_calls,
    queued_training_job,
    registered_worker,
    web_of_the_person,
)
from support.worker_http_peer import GenerationWorkerPeer, WorkerScenario, load_peer_model

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME
from songmaker_acestep_worker.model_cache import LoadedModel
from songmaker_acestep_worker.models import TrainLoraTaskResult
from songmaker_acestep_worker.task_store import TaskStore
from songmaker_cli import jobs_api
from songmaker_cli.app_context import AppContext
from songmaker_cli.audio_paths import lora_root
from songmaker_cli.constants import (
    LORA_ACTIVE_STATUSES,
    MODEL_DEFAULT_MODE,
    USER_LORA_DATASET_DIRNAME,
    USER_LORA_OUTPUT_DIRNAME,
    USER_LORA_TRAINING_TMP_DIRNAME,
    LoraStatus,
)
from songmaker_cli.db.models import UserLora
from songmaker_cli.db.queries.jobs import create_job, get_job
from songmaker_cli.db.queries.loras import add_user_lora_sample, get_user_lora
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.jobs import lora_training
from songmaker_cli.jobs._runtime import defer_job
from songmaker_cli.lifecycle import run_stale_job_reaper_tick
from songmaker_cli.timestamps import utcnow
from songmaker_cli.words import message

pytestmark = pytest.mark.integration

RETURNS_WITHIN_SECONDS = 10


@pytest.fixture(params=[False, True], ids=["first-training", "retrain"])
def trained_before(request: pytest.FixtureRequest, seeded, pg_factory) -> bool:
    if request.param:
        give_the_voice_an_adapter(pg_factory, seeded)
    return request.param


def _voice(db_factory: sessionmaker, seeded: dict) -> UserLora:
    with db_factory() as session:
        return get_user_lora(session, seeded["lora_id"])


def _job_status(db_factory: sessionmaker, job_id: str) -> str:
    with db_factory() as session:
        return get_job(session, job_id).status


def _voice_dir(seeded: dict) -> Path:
    return lora_root(seeded["audio_dir"], seeded["user_id"], seeded["lora_id"])


def _assert_the_cancel_gave_the_voice_back(
    db_factory: sessionmaker, seeded: dict, job_id: str, trained_before: bool,
) -> None:
    voice = _voice(db_factory, seeded)
    assert voice.status == (LoraStatus.READY if trained_before else LoraStatus.DRAFT)
    assert voice.model_mode == ("turbo" if trained_before else MODEL_DEFAULT_MODE)
    assert voice.error_message == message["voiceFailure.cancelled"]()
    assert voice.completed_at is None
    assert _job_status(db_factory, job_id) == JobStatus.CANCELLED
    voice_dir = _voice_dir(seeded)
    kept = {"samples", USER_LORA_OUTPUT_DIRNAME} if trained_before else {"samples"}
    assert {path.name for path in voice_dir.iterdir()} == kept
    if trained_before:
        adapter = voice_dir / USER_LORA_OUTPUT_DIRNAME
        assert [(path.name, path.read_text()) for path in adapter.iterdir()] == [
            ("adapter.txt", "old"),
        ]


async def _start_a_new_training(client: TestClient, seeded: dict) -> str:
    response = await asyncio.to_thread(
        client.post, f"/api/loras/{seeded['lora_id']}/train", json={"model": "sft"},
    )
    assert response.status_code == 200, response.text
    return response.json()["training_job_id"]


def _write_into_the_training_folders(seeded: dict) -> list[Path]:
    """Files in the voice's work folders, as a training that still works writes them."""
    written = [
        _voice_dir(seeded) / folder / "written-by-a-training"
        for folder in (USER_LORA_DATASET_DIRNAME, USER_LORA_TRAINING_TMP_DIRNAME)
    ]
    for path in written:
        path.parent.mkdir(exist_ok=True)
        path.write_text("written")
    return written


async def _reaper_tick(ctx: AppContext, *, days_later: int = 0) -> None:
    await asyncio.to_thread(
        run_stale_job_reaper_tick, ctx, now=utcnow() + timedelta(days=days_later),
    )


def _assert_the_new_training_holds_the_voice(
    db_factory: sessionmaker, seeded: dict, new_job_id: str,
) -> None:
    voice = _voice(db_factory, seeded)
    assert (voice.status, voice.training_job_id) == (LoraStatus.QUEUED, new_job_id)
    assert _job_status(db_factory, new_job_id) == JobStatus.QUEUED


async def _a_new_training_is_left_alone(
    training: HandedOverTraining, seeded: dict, db_factory: sessionmaker,
) -> None:
    new_job_id = await _start_a_new_training(training.client, seeded)
    await _reaper_tick(training.ctx)
    _assert_the_new_training_holds_the_voice(db_factory, seeded, new_job_id)


@dataclass
class _Run:
    """A running training and the holds a test puts on it before the person cancels."""

    training: HandedOverTraining
    seeded: dict
    db_factory: sessionmaker
    monkeypatch: pytest.MonkeyPatch
    model_loader: _HeldModelLoader

    def start(self, train: Callable[..., Awaitable[None]] | None = None) -> None:
        self.training.start(self.seeded, self.db_factory, train)

    async def cancel_while_the_training_holds_the_voice(self) -> None:
        await self.training.cancel_as_the_person()
        assert _voice(self.db_factory, self.seeded).status in LORA_ACTIVE_STATUSES


@dataclass
class _HeldModelLoader:
    """The worker's model load, held while ``held``; it can be made to fail once released."""

    held: bool = False
    fails: bool = False
    loading: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(self, mode: str) -> LoadedModel:
        if self.held:
            self.loading.set()
            await self.released.wait()
        if self.fails:
            raise RuntimeError("no such checkpoint")
        return await load_peer_model(mode)


async def _during_the_dataset(run: _Run) -> None:
    building = asyncio.Event()
    cancelled = threading.Event()
    loop = asyncio.get_running_loop()
    original_symlink = lora_training.os.symlink

    def link_after_the_cancel(source, destination, *args, **kwargs) -> None:
        loop.call_soon_threadsafe(building.set)
        cancelled.wait()
        original_symlink(source, destination, *args, **kwargs)

    run.monkeypatch.setattr(lora_training.os, "symlink", link_after_the_cancel)
    run.start()
    await building.wait()
    try:
        await run.cancel_while_the_training_holds_the_voice()
    finally:
        cancelled.set()
    await run.training.ended()


async def _held_in_the_model_load(run: _Run) -> None:
    run.model_loader.held = True
    run.start()
    await run.model_loader.loading.wait()
    await run.cancel_while_the_training_holds_the_voice()


async def _during_the_model_load(run: _Run) -> None:
    await _held_in_the_model_load(run)
    run.model_loader.released.set()
    await run.training.ended()


async def _and_the_model_load_then_fails(run: _Run) -> None:
    await _held_in_the_model_load(run)
    run.model_loader.fails = True
    run.model_loader.released.set()
    await run.training.ended()


async def _and_the_time_limit_then_passes(run: _Run) -> None:
    await _held_in_the_model_load(run)
    run.training.reach_the_time_limit()
    await run.training.ended()


async def _during_the_training(run: _Run) -> None:
    run.start()
    await run.training.followed()
    await run.training.cancel_as_the_person()
    await run.training.ended()


async def _the_training_that_finishes(
    task_store: TaskStore, task_id: str, *, request, **_: object,
) -> None:
    output_dir = request.shared_directories.output_dir
    output_dir.mkdir(parents=True)
    (output_dir / LOKR_WEIGHTS_FILENAME).write_bytes(b"weights")
    await task_store.mark_running(task_id)
    await task_store.complete(
        task_id,
        TrainLoraTaskResult(mode=request.mode, adapter_dir=str(output_dir), num_samples=3),
    )


async def _after_the_done_event(run: _Run) -> None:
    worker_app = run.training.peer.worker_app

    async def cancelled_before_the_result_arrives(
        scope: Scope, receive: Receive, send: Send,
    ) -> None:
        async def send_after_the_cancel(reply: AsgiMessage) -> None:
            if reply.get("body", b"").startswith(b"event: done"):
                await run.cancel_while_the_training_holds_the_voice()
            await send(reply)

        await worker_app(scope, receive, send_after_the_cancel)

    run.training.peer.worker_app = cancelled_before_the_result_arrives
    run.start(_the_training_that_finishes)
    await run.training.ended()


@pytest.mark.parametrize(
    "cancelled",
    [
        pytest.param(_during_the_dataset, id="during-the-dataset"),
        pytest.param(_during_the_model_load, id="during-the-model-load"),
        pytest.param(_during_the_training, id="during-the-training"),
        pytest.param(_after_the_done_event, id="after-the-done-event"),
        pytest.param(_and_the_time_limit_then_passes, id="then-the-time-limit-passes"),
        pytest.param(_and_the_model_load_then_fails, id="then-the-model-load-fails"),
    ],
)
def test_a_cancel_of_a_running_training_gives_the_voice_back_once_it_has_stopped(
    seeded, pg_factory, tmp_path, generation_worker_peer, monkeypatch, caplog,
    trained_before: bool, cancelled: Callable[[_Run], Awaitable[None]],
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        model_loader = _HeldModelLoader()
        scenario = WorkerScenario(model_loader=model_loader)
        async with generation_worker_peer(scenario, db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            await cancelled(
                _Run(training, seeded, pg_factory, monkeypatch, model_loader),
            )
            _assert_the_cancel_gave_the_voice_back(pg_factory, seeded, job_id, trained_before)
            await _a_new_training_is_left_alone(training, seeded, pg_factory)

    asyncio.run(proof())


def test_a_cancelled_training_of_the_test_stacks_runner_ends_as_cancelled(
    seeded, pg_factory, tmp_path, generation_worker_peer, caplog,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        async with generation_worker_peer(db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            never_reports_on = build_fake_worker_deps(
                replace(peer.settings, progress_pause_seconds=3600), redis=peer.redis,
            ).train_lora_runner

            async def train(*args, **kwargs) -> None:
                # Runs once the runner waits, so the cancel reaches it inside its training.
                asyncio.get_running_loop().call_soon(training.runs.set)
                await never_reports_on(*args, **kwargs)

            training.start(seeded, pg_factory, train)
            await training.followed()
            await training.cancel_as_the_person()
            await training.ended()
            await training.assert_the_card_is_free()

    asyncio.run(proof())


async def _still_queued(training: HandedOverTraining, seeded: dict, db: sessionmaker) -> None:
    del training, seeded, db


async def _deferred_for_a_waiting_generation(
    training: HandedOverTraining, seeded: dict, db_factory: sessionmaker,
) -> None:
    with db_factory() as session:
        create_job(session, JobType.GENERATE, user_id=seeded["user_id"])
        session.commit()
    training.start(seeded, db_factory)
    await training.ended()
    assert _job_status(db_factory, training.job_id) == JobStatus.QUEUED


@pytest.mark.parametrize(
    "waiting",
    [
        pytest.param(_still_queued, id="queued"),
        pytest.param(_deferred_for_a_waiting_generation, id="deferred"),
    ],
)
def test_a_cancel_of_a_training_nothing_runs_gives_the_voice_back_at_once(
    seeded, pg_factory, tmp_path, generation_worker_peer, caplog,
    trained_before: bool,
    waiting: Callable[[HandedOverTraining, dict, sessionmaker], Awaitable[None]],
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        async with generation_worker_peer(db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            await waiting(training, seeded, pg_factory)
            await training.cancel_as_the_person()
            _assert_the_cancel_gave_the_voice_back(pg_factory, seeded, job_id, trained_before)
            await _a_new_training_is_left_alone(training, seeded, pg_factory)

    asyncio.run(proof())


def _claimed_before_the_cancel_writes(run_claimed: list, worker, _db, _job_id) -> None:
    run_claimed.append(worker.claim_next_job())


def _deferred_before_the_cancel_writes(run_claimed: list, worker, db_factory, job_id) -> None:
    del run_claimed, worker
    assert defer_job(db_factory, job_id, message["jobWait.queuedGenerations"]())


@pytest.mark.parametrize(
    ("claimed_first", "meanwhile"),
    [
        pytest.param(False, _claimed_before_the_cancel_writes, id="claim"),
        pytest.param(True, _deferred_before_the_cancel_writes, id="defer"),
    ],
)
def test_a_cancel_racing_the_music_worker_frees_the_voice_only_of_a_job_nothing_runs(
    seeded, pg_factory, tmp_path, monkeypatch, trained_before: bool,
    claimed_first: bool, meanwhile: Callable[..., None],
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    _, client = web_of_the_person(seeded, pg_factory, tmp_path)
    worker = a_music_worker(seeded, pg_factory, None)
    if claimed_first:
        assert worker.claim_next_job().job_id == job_id
    claims: list = []
    original_update = jobs_api.update_job_status

    def update_after_the_music_worker(session, cancelled_job_id, update):
        meanwhile(claims, worker, pg_factory, cancelled_job_id)
        return original_update(session, cancelled_job_id, update)

    monkeypatch.setattr(jobs_api, "update_job_status", update_after_the_music_worker)

    assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 200

    if claims:
        assert _voice(pg_factory, seeded).status == LoraStatus.QUEUED
        with patch_worker_calls("unused"):
            asyncio.run(worker.run_claimed(claims[0]))
    _assert_the_cancel_gave_the_voice_back(pg_factory, seeded, job_id, trained_before)


def test_a_cancelled_trainings_late_end_leaves_a_new_trainings_folders_alone(
    seeded, pg_factory, tmp_path, generation_worker_peer, monkeypatch, caplog,
    trained_before: bool,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        model_loader = _HeldModelLoader()
        scenario = WorkerScenario(model_loader=model_loader)
        async with generation_worker_peer(scenario, db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            await _held_in_the_model_load(
                _Run(training, seeded, pg_factory, monkeypatch, model_loader),
            )
            await _reaper_tick(ctx)
            new_job_id = await _start_a_new_training(client, seeded)
            new_work = _write_into_the_training_folders(seeded)
            model_loader.released.set()
            await training.ended()
            assert [path.read_text() for path in new_work] == ["written", "written"]
            _assert_the_new_training_holds_the_voice(pg_factory, seeded, new_job_id)

    asyncio.run(proof())


def test_a_cancelled_trainings_end_removes_the_folders_of_a_voice_deleted_meanwhile(
    seeded, pg_factory, tmp_path, generation_worker_peer, monkeypatch, caplog,
    trained_before: bool,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        model_loader = _HeldModelLoader()
        scenario = WorkerScenario(model_loader=model_loader)
        async with generation_worker_peer(scenario, db_factory=pg_factory) as peer:
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            await _held_in_the_model_load(
                _Run(training, seeded, pg_factory, monkeypatch, model_loader),
            )
            await _reaper_tick(ctx)
            deleted = await asyncio.to_thread(client.delete, f"/api/loras/{seeded['lora_id']}")
            assert deleted.status_code == 200, deleted.text
            _write_into_the_training_folders(seeded)
            model_loader.released.set()
            await training.ended()

    asyncio.run(proof())

    kept = {"samples", USER_LORA_OUTPUT_DIRNAME} if trained_before else {"samples"}
    assert {path.name for path in _voice_dir(seeded).iterdir()} == kept


async def _reconcile_and_meanwhile(
    seeded: dict, db_factory: sessionmaker, ctx: AppContext,
    meanwhile: Callable[[], Awaitable[None]],
) -> None:
    """End a job whose worker is gone and act between the voice's release and the removal.

    The reconciliation asks every registered worker to cancel in exactly that gap.
    """
    a_music_worker(seeded, db_factory, None).claim_next_job()

    async def acestep_worker(scope: Scope, receive: Receive, send: Send) -> None:
        await meanwhile()
        await Response(status_code=204)(scope, receive, send)

    async with registered_worker(db_factory, acestep_worker):
        tick = asyncio.create_task(_reaper_tick(ctx, days_later=1))
        done, _ = await asyncio.wait({tick}, timeout=RETURNS_WITHIN_SECONDS)
        assert tick in done
        await tick


def test_the_reconciliations_late_removal_leaves_a_new_trainings_folders_alone(
    seeded, pg_factory, tmp_path, trained_before: bool,
) -> None:
    queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)
    new_work: list[Path] = []
    new_job_ids: list[str] = []

    async def start_again() -> None:
        new_job_ids.append(await _start_a_new_training(client, seeded))
        new_work.extend(_write_into_the_training_folders(seeded))

    asyncio.run(_reconcile_and_meanwhile(seeded, pg_factory, ctx, start_again))

    assert [path.read_text() for path in new_work] == ["written", "written"]
    _assert_the_new_training_holds_the_voice(pg_factory, seeded, new_job_ids[0])


def test_a_sample_being_added_does_not_hold_up_the_removal_of_a_trainings_folders(
    seeded, pg_factory, tmp_path,
) -> None:
    queued_training_job(seeded, pg_factory)
    ctx, _ = web_of_the_person(seeded, pg_factory, tmp_path)
    left_over = _write_into_the_training_folders(seeded)
    adding = pg_factory()

    async def add_a_sample_without_committing() -> None:
        add_user_lora_sample(adding, seeded["lora_id"], "take.wav")

    try:
        asyncio.run(
            _reconcile_and_meanwhile(seeded, pg_factory, ctx, add_a_sample_without_committing),
        )
        assert [path.exists() for path in left_over] == [False, False]
    finally:
        adding.close()


def test_a_cancel_whose_voice_cannot_be_ended_is_still_answered(
    seeded, pg_factory, tmp_path, caplog,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    _, client = web_of_the_person(seeded, pg_factory, tmp_path)
    lora_training.completed_training_mode_path(
        seeded["audio_dir"], seeded["user_id"], seeded["lora_id"],
    ).write_text("not a record")

    response = client.post(f"/api/jobs/{job_id}/cancel")

    assert response.status_code == 200
    assert _job_status(pg_factory, job_id) == JobStatus.CANCELLED
    assert _voice(pg_factory, seeded).status == LoraStatus.QUEUED
    assert job_id in [getattr(record, "job_id", None) for record in caplog.records]


def test_a_cancel_that_meets_a_failing_end_leaves_the_new_adapter_to_the_reconciliation(
    seeded, pg_factory, tmp_path, session_commit_failure, monkeypatch, trained_before: bool,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)
    worker = a_music_worker(seeded, pg_factory, None)
    claimed = worker.claim_next_job()
    original_wording = lora_training.sanitize_training_error

    def cancel_before_the_failure_is_written(exc, failed_job_id):
        assert client.post(f"/api/jobs/{job_id}/cancel").status_code == 200
        return original_wording(exc, failed_job_id)

    monkeypatch.setattr(
        lora_training, "sanitize_training_error", cancel_before_the_failure_is_written,
    )
    voice_dir = _voice_dir(seeded)
    with (
        patch_worker_calls(str(voice_dir / USER_LORA_TRAINING_TMP_DIRNAME)),
        session_commit_failure(
            pg_factory,
            when=lambda session: get_job(session, job_id).status == JobStatus.COMPLETED,
        ),
    ):
        asyncio.run(worker.run_claimed(claimed))
    assert _voice(pg_factory, seeded).status in LORA_ACTIVE_STATUSES

    run_stale_job_reaper_tick(ctx, now=utcnow())

    voice = _voice(pg_factory, seeded)
    assert (voice.status, voice.model_mode) == (LoraStatus.READY, "sft")
    assert (voice_dir / USER_LORA_OUTPUT_DIRNAME / LOKR_WEIGHTS_FILENAME).exists()


class _Submit(Enum):
    """What the worker makes of the submit whose hold renewal fails during its recovery."""

    TAKEN_AND_NEVER_ANSWERED = auto()
    NOT_TAKEN_AND_NEVER_ANSWERED = auto()
    REFUSED_AND_THE_RELEASE_NEVER_ANSWERED = auto()


@dataclass
class _SubmitWhoseRenewalFailsInTheRecovery:
    """A worker whose next renewal of the card's hold fails while the music worker asks whether
    the hold was handed over, and which leaves one request unanswered for the test to cut."""

    peer: GenerationWorkerPeer
    submit: _Submit
    unanswered: asyncio.Event = field(default_factory=asyncio.Event)
    recovering: asyncio.Event = field(default_factory=asyncio.Event)
    renewal_failed: asyncio.Event = field(default_factory=asyncio.Event)
    over: asyncio.Event = field(default_factory=asyncio.Event)

    def take_over(self, monkeypatch: pytest.MonkeyPatch) -> None:
        worker_app = self.peer.worker_app
        renew = lora_training.renew_lora_hold

        async def renew_and_tell(*args) -> None:
            try:
                await renew(*args)
            except httpx.HTTPStatusError:
                self.renewal_failed.set()
                raise

        async def answer(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["path"] == "/tasks/train_lora":
                await self._answer_the_submit(worker_app, scope, receive, send)
                return
            if scope["path"] == "/gpu_hold/renew":
                await self.recovering.wait()
                await Response(status_code=500)(scope, receive, send)
                return
            if scope["path"] == "/gpu_hold/handover":
                self.recovering.set()
                await self.renewal_failed.wait()
            if (
                scope["path"] == "/gpu_hold/release"
                and self.submit is _Submit.REFUSED_AND_THE_RELEASE_NEVER_ANSWERED
                and not self.unanswered.is_set()
            ):
                await self._leave_unanswered()
                return
            await worker_app(scope, receive, send)

        self.peer.worker_app = answer
        monkeypatch.setattr(lora_training, "renew_lora_hold", renew_and_tell)
        monkeypatch.setattr(lora_training, "GPU_HOLD_POLL_INTERVAL_SECONDS", 0)

    async def _answer_the_submit(
        self, worker_app: ASGIApp, scope: Scope, receive: Receive, send: Send,
    ) -> None:
        if self.submit is _Submit.REFUSED_AND_THE_RELEASE_NEVER_ANSWERED:
            await Response(status_code=500)(scope, receive, send)
            return
        if self.submit is _Submit.TAKEN_AND_NEVER_ANSWERED:

            async def keep_the_answer(_reply: AsgiMessage) -> None:
                return

            await worker_app(scope, receive, keep_the_answer)
        await self._leave_unanswered()

    async def _leave_unanswered(self) -> None:
        self.unanswered.set()
        await self.over.wait()


@pytest.mark.parametrize("submit", list(_Submit), ids=lambda submit: submit.name.lower())
@pytest.mark.parametrize(
    ("cut", "ending", "job_row", "voice_statuses", "voice_sentence"),
    [
        pytest.param(
            HandedOverTraining.reach_the_time_limit, nullcontext,
            (JobStatus.FAILED, message["jobFailure.tookTooLong"](), "timeout"), {LoraStatus.FAILED},
            message["jobFailure.tookTooLong"](), id="time-limit",
        ),
        pytest.param(
            HandedOverTraining.drain_the_worker, partial(pytest.raises, asyncio.CancelledError),
            (JobStatus.RUNNING, None, None), LORA_ACTIVE_STATUSES, None, id="drain",
        ),
    ],
)
def test_a_training_cut_during_its_submit_ends_though_the_holds_renewal_fails_meanwhile(
    seeded, pg_factory, tmp_path, generation_worker_peer, monkeypatch, caplog,
    cut: Callable[[HandedOverTraining], None], ending: Callable[[], AbstractContextManager],
    job_row: tuple, voice_statuses: set[LoraStatus], voice_sentence, submit: _Submit,
) -> None:
    job_id = queued_training_job(seeded, pg_factory)
    ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)

    async def proof() -> None:
        async with generation_worker_peer(db_factory=pg_factory) as peer:
            worker = _SubmitWhoseRenewalFailsInTheRecovery(peer, submit)
            worker.take_over(monkeypatch)
            training = HandedOverTraining(peer, job_id, ctx, client, caplog)
            training.start(seeded, pg_factory)
            followed = asyncio.create_task(peer.stream_requested.wait())
            try:
                await worker.unanswered.wait()
                cut(training)
                done, _ = await asyncio.wait(
                    {training.job, followed}, return_when=asyncio.FIRST_COMPLETED,
                )
                assert training.job in done, "the cut was swallowed: the training goes on"
                with ending():
                    await training.ended()
                await training.assert_the_card_is_free(
                    task_taken=submit is _Submit.TAKEN_AND_NEVER_ANSWERED,
                )
            finally:
                worker.over.set()
                followed.cancel()
                training.job.cancel()
                await asyncio.gather(training.job, followed, return_exceptions=True)

    asyncio.run(proof())

    assert job_outcome(pg_factory, job_id) == job_row
    voice = _voice(pg_factory, seeded)
    assert voice.status in voice_statuses
    assert voice.error_message == voice_sentence
