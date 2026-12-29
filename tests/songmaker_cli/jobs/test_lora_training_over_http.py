"""A training runs over HTTP: the recordings go up, the adapter comes back.

The music worker and the real GPU worker application speak over loopback, and each has a
directory of its own that the other cannot see.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send
from support.fake_training_worker import FAKE_ADAPTER_BYTES, build_fake_worker_deps
from support.lora_training_world import (
    HandedOverTraining,
    give_the_voice_an_adapter,
    queued_training_job,
    seed_queued_lora,
    web_of_the_person,
)
from support.object_store import an_object_store
from support.worker_http_peer import GenerationWorkerPeer
from support.wrapper_deps import gpu_hold_generation

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME
from songmaker_acestep_worker import task_store
from songmaker_cli.app_context import AppContext
from songmaker_cli.audio_paths import lora_root
from songmaker_cli.constants import (
    USER_LORA_DATASET_DIRNAME,
    USER_LORA_OUTPUT_DIRNAME,
    USER_LORA_TRAINING_TMP_DIRNAME,
    LoraStatus,
)
from songmaker_cli.db.models import UserLora, UserLoraSample
from songmaker_cli.db.queries.jobs import JOB_ERROR_TOOK_TOO_LONG, get_job
from songmaker_cli.db.queries.loras import get_user_lora
from songmaker_cli.job_types import JobStatus
from songmaker_cli.jobs import lora_training
from songmaker_cli.jobs.lora_training import reconcile_crashed_loras
from songmaker_cli.lifecycle import run_stale_job_reaper_tick
from songmaker_cli.settings import get_settings
from songmaker_cli.timestamps import utcnow
from songmaker_cli.words import SOURCE_LANGUAGE, message, message_text

pytestmark = pytest.mark.integration

_SECRET = b"SECRET-of-the-music-worker"
# Two recordings are the same file, so the worker needs it once.
_RECORDINGS = {"sample-a": b"RIFF-first", "sample-b": b"RIFF-first", "sample-c": b"RIFF-third"}
_PATH_STEPS = {
    ("POST", "/load_model"): "load",
    ("POST", "/tasks/train_lora"): "submit",
}

Answer = Callable[[ASGIApp, Scope, Receive, Send], Awaitable[None]]


def _step_of(method: str, path: str) -> str | None:
    if path.startswith("/inputs/"):
        return "upload"
    if path.endswith("/result"):
        return "fetch" if method == "GET" else "release"
    return _PATH_STEPS.get((method, path))


class _WatchedWorker:
    """The real worker application, noting each step of a training before it arrives there."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.steps: list[str] = []
        self.uploaded: list[bytes] = []
        self.answers: dict[str, Answer] = {}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        step = _step_of(scope.get("method", ""), scope.get("path", ""))
        if step is None:
            await self.app(scope, receive, send)
            return
        self.steps.append(step)
        if step == "upload":
            receive = self._noting_the_body(receive)
        answer = self.answers.get(step)
        if answer is None:
            await self.app(scope, receive, send)
        else:
            await answer(self.app, scope, receive, send)

    def _noting_the_body(self, receive: Receive) -> Receive:
        position = len(self.uploaded)
        self.uploaded.append(b"")

        async def noting():
            received = await receive()
            self.uploaded[position] += received.get("body", b"")
            return received

        return noting


def _first(before: Callable[[], Awaitable[None]]) -> Answer:
    """Do ``before``, once, then answer as the worker does."""
    done = []

    async def answer(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        if not done:
            done.append(True)
            await before()
        await app(scope, receive, send)

    return answer


def _replying(response: Response, *, times: int | None = None) -> Answer:
    """Answer ``response`` instead of the worker, the first ``times`` times or always."""
    replied = []

    async def answer(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        if times is None or len(replied) < times:
            replied.append(True)
            await response(scope, receive, send)
        else:
            await app(scope, receive, send)

    return answer


def _announcing(length: int, body: bytes, *, times: int | None = None) -> Answer:
    """Announce ``length`` bytes, send ``body`` and hang up: a cut result."""
    replied = []

    async def answer(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        if times is not None and len(replied) >= times:
            await app(scope, receive, send)
            return
        replied.append(True)
        await send({
            "type": "http.response.start", "status": 200,
            "headers": [(b"content-length", str(length).encode())],
        })
        await send({"type": "http.response.body", "body": body, "more_body": True})
        await send({"type": "http.response.body", "body": b""})

    return answer


@dataclass
class _Held:
    """A request the worker does not answer until the test lets go of it."""

    reached: asyncio.Event = field(default_factory=asyncio.Event)
    released: asyncio.Event = field(default_factory=asyncio.Event)

    async def __call__(self, app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        self.reached.set()
        await self.released.wait()
        await app(scope, receive, send)


async def _a_byte_now_and_then(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
    await send({
        "type": "http.response.start", "status": 200,
        "headers": [(b"content-length", b"100000")],
    })
    while True:
        await send({"type": "http.response.body", "body": b"x", "more_body": True})
        await asyncio.sleep(0.02)


@pytest.fixture
def seeded(pg_factory, tmp_path: Path) -> dict:
    """The voice in music's own audio directory, which the worker cannot see."""
    music = tmp_path / "music"
    music.mkdir()
    seeded = seed_queued_lora(pg_factory, music)
    with pg_factory() as session:
        for sample in session.query(UserLoraSample).all():
            (seeded["audio_dir"] / sample.audio_path).write_bytes(_RECORDINGS[sample.id])
    return seeded


@dataclass
class _Training:
    """The seeded voice's training on a watched worker."""

    seeded: dict
    db: sessionmaker
    ctx: AppContext
    client: TestClient
    caplog: pytest.LogCaptureFixture
    peer: GenerationWorkerPeer
    worker: _WatchedWorker
    job_id: str
    run: HandedOverTraining | None = None

    @property
    def voice_dir(self) -> Path:
        return lora_root(
            self.seeded["audio_dir"], self.seeded["user_id"], self.seeded["lora_id"],
        )

    def start(self) -> HandedOverTraining:
        runner = build_fake_worker_deps(
            replace(self.peer.settings, progress_pause_seconds=0), redis=self.peer.redis,
        ).train_lora_runner
        self.run = HandedOverTraining(
            self.peer, self.job_id, self.ctx, self.client, self.caplog,
        )
        self.run.start(self.seeded, self.db, runner)
        return self.run

    async def train(self) -> None:
        await self.start().ended()

    async def train_again(self) -> None:
        response = await asyncio.to_thread(
            self.client.post, f"/api/loras/{self.seeded['lora_id']}/train",
            json={"model": "sft"},
        )
        assert response.status_code == 200, response.text
        self.job_id = response.json()["training_job_id"]
        await self.train()

    def voice(self) -> UserLora:
        with self.db() as session:
            return get_user_lora(session, self.seeded["lora_id"])

    def job_status(self) -> str:
        with self.db() as session:
            return get_job(session, self.job_id).status

    def adapter(self) -> dict[str, bytes]:
        return {
            path.name: path.read_bytes()
            for path in (self.voice_dir / USER_LORA_OUTPUT_DIRNAME).iterdir()
        }

    def assert_it_landed(self) -> None:
        assert self.job_status() == JobStatus.COMPLETED
        assert self.voice().status == LoraStatus.READY
        assert self.adapter() == {LOKR_WEIGHTS_FILENAME: FAKE_ADAPTER_BYTES}

    def assert_the_earlier_voice_is_kept(self) -> None:
        voice = self.voice()
        assert (voice.status, voice.model_mode) == (LoraStatus.READY, "turbo")
        assert self.adapter() == {"adapter.txt": b"old"}
        temporary = self.voice_dir / USER_LORA_TRAINING_TMP_DIRNAME
        assert not temporary.exists()
        assert not temporary.is_symlink()

    async def assert_the_card_is_free(self) -> None:
        assert await gpu_hold_generation(self.peer.redis, self.peer.deps.worker_id) is None


@pytest.fixture
def on_a_worker(seeded, pg_factory, tmp_path, generation_worker_peer, caplog):
    """The voice's queued training next to a worker whose requests a test may change."""

    @asynccontextmanager
    async def open_training(*, trained_before: bool = True) -> AsyncIterator[_Training]:
        if trained_before:
            give_the_voice_an_adapter(pg_factory, seeded)
        job_id = queued_training_job(seeded, pg_factory)
        ctx, client = web_of_the_person(seeded, pg_factory, tmp_path)
        async with generation_worker_peer(db_factory=pg_factory) as peer:
            watched = _WatchedWorker(peer.worker_app)
            peer.worker_app = watched
            yield _Training(
                seeded, pg_factory, ctx, client, caplog, peer, watched, job_id,
            )

    return open_training


@pytest.fixture
def short_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lora_training, "ADAPTER_FETCH_ATTEMPT_SECONDS", 0.2)
    monkeypatch.setattr(lora_training, "ADAPTER_FETCH_TOTAL_SECONDS", 3.0)
    monkeypatch.setattr(lora_training, "ADAPTER_FETCH_RETRY_WAIT_SECONDS", (0.01, 0.01))


def test_a_training_reaches_ready_with_the_workers_bytes(on_a_worker) -> None:
    async def proof() -> None:
        async with on_a_worker(trained_before=False) as training:
            await training.train()

            training.assert_it_landed()
            assert sorted(training.worker.uploaded) == [b"RIFF-first", b"RIFF-third"]
            assert not (training.voice_dir / USER_LORA_DATASET_DIRNAME).exists()
            assert not (training.voice_dir / USER_LORA_TRAINING_TMP_DIRNAME).exists()
            assert list(training.peer.settings.output_dir.rglob("*.safetensors")) == []
            assert training.peer.deps.input_pool.held == {}
            assert list(training.peer.settings.input_pool_dir.iterdir()) == []
            await training.assert_the_card_is_free()

    asyncio.run(proof())


@pytest.mark.parametrize("lost_times", [1, 2], ids=["lost-once", "lost-again"])
def test_a_recording_the_worker_lost_is_sent_once_more(on_a_worker, lost_times: int) -> None:
    async def proof() -> None:
        async with on_a_worker() as training:
            submits = []

            async def lose(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
                submits.append(True)
                if len(submits) <= lost_times:
                    training.peer.deps.input_pool.held.clear()
                await app(scope, receive, send)

            training.worker.answers["submit"] = lose

            await training.train()

            assert training.worker.steps.count("submit") == 2
            assert training.worker.steps.count("upload") == 4
            if lost_times == 1:
                training.assert_it_landed()
            else:
                assert training.job_status() == JobStatus.FAILED
                training.assert_the_earlier_voice_is_kept()
            await training.assert_the_card_is_free()

    asyncio.run(proof())


@pytest.mark.parametrize(
    "detail",
    [
        pytest.param(
            {"absent": [{"sha256": "0" * 64, "suffix": ".wav"}]}, id="one-music-never-sent",
        ),
        pytest.param("gone", id="no-list-of-recordings"),
    ],
)
def test_an_answer_about_absent_recordings_that_music_cannot_follow_fails_the_training(
    on_a_worker, detail: object,
) -> None:
    async def proof() -> None:
        async with on_a_worker() as training:
            training.worker.answers["submit"] = _replying(
                JSONResponse({"detail": detail}, status_code=424),
            )

            await training.train()

            assert training.job_status() == JobStatus.FAILED
            assert training.worker.steps.count("submit") == 1
            assert training.worker.steps.count("upload") == 2
            training.assert_the_earlier_voice_is_kept()
            await training.assert_the_card_is_free()

    asyncio.run(proof())


@pytest.mark.parametrize(
    "cut",
    [
        pytest.param(_announcing(len(FAKE_ADAPTER_BYTES), b"voi", times=1), id="cut-body"),
        pytest.param(_replying(Response(status_code=503), times=2), id="server-error-twice"),
    ],
)
def test_a_fetch_that_fails_and_may_pass_is_repeated(
    on_a_worker, short_fetch, cut: Answer,
) -> None:
    async def proof() -> None:
        async with on_a_worker() as training:
            training.worker.answers["fetch"] = cut

            await training.train()

            assert training.worker.steps.count("fetch") >= 2
            assert training.worker.steps[-1] == "release"
            training.assert_it_landed()

    asyncio.run(proof())


# An empty result arrives whole, so it is released; the adoption refuses it.
@pytest.mark.parametrize(
    ("answer", "attempts", "limit", "released"),
    [
        pytest.param(
            _announcing(len(FAKE_ADAPTER_BYTES), b"voi"), 3, None, False, id="always-cut",
        ),
        pytest.param(_replying(Response(status_code=404)), 1, None, False, id="gone"),
        pytest.param(None, 1, len(FAKE_ADAPTER_BYTES) - 1, False, id="too-large"),
        pytest.param(_replying(Response(b"")), 1, None, True, id="empty"),
        pytest.param(_Held(), 3, None, False, id="silent"),
        pytest.param(_a_byte_now_and_then, 1, None, False, id="a-byte-now-and-then"),
    ],
)
def test_a_fetch_that_fails_keeps_the_earlier_voice(
    on_a_worker, short_fetch, monkeypatch, answer: Answer | None, attempts: int,
    limit: int | None, released: bool,
) -> None:
    if limit is not None:
        monkeypatch.setenv("GENERATION_RESULT_MAX_BYTES", str(limit))
        get_settings.cache_clear()

    async def proof() -> None:
        async with on_a_worker() as training:
            if answer is not None:
                training.worker.answers["fetch"] = answer

            await training.train()

            assert training.worker.steps.count("fetch") == attempts
            assert ("release" in training.worker.steps) is released
            assert training.job_status() == JobStatus.FAILED
            assert training.voice().error_message == message["voiceFailure.workerTrainingFailed"]()
            training.assert_the_earlier_voice_is_kept()

    asyncio.run(proof())


@pytest.mark.parametrize("appears", ["before-the-training", "while-the-worker-trains"])
def test_a_training_folder_an_earlier_run_left_is_removed(on_a_worker, appears: str) -> None:
    async def proof() -> None:
        async with on_a_worker() as training:
            temporary = training.voice_dir / USER_LORA_TRAINING_TMP_DIRNAME
            there_at_the_submit = []

            def leave() -> None:
                temporary.mkdir()
                (temporary / "left-behind").write_bytes(b"left")

            async def at_the_submit() -> None:
                there_at_the_submit.append(temporary.exists())
                if appears == "while-the-worker-trains":
                    leave()

            training.worker.answers["submit"] = _first(at_the_submit)
            if appears == "before-the-training":
                leave()

            await training.train()

            assert there_at_the_submit == [False]
            training.assert_it_landed()

    asyncio.run(proof())


def test_music_gives_up_a_fetch_before_the_worker_drops_the_result() -> None:
    assert lora_training.ADAPTER_FETCH_TOTAL_SECONDS < task_store.TERMINAL_RETENTION_SECONDS


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param(_replying(Response(status_code=500)), id="refused"),
        pytest.param(_Held(), id="never-answered"),
    ],
)
def test_a_release_that_fails_does_not_fail_the_training(
    on_a_worker, monkeypatch, answer: Answer,
) -> None:
    # Only the release's total limit may end an unanswered one here, not an attempt's silence.
    monkeypatch.setattr(lora_training, "ADAPTER_FETCH_ATTEMPT_SECONDS", 60.0)
    monkeypatch.setattr(lora_training, "ADAPTER_RELEASE_TOTAL_SECONDS", 0.2)

    async def proof() -> None:
        async with on_a_worker() as training:
            training.worker.answers["release"] = answer

            await training.train()

            assert training.worker.steps[-1] == "release"
            training.assert_it_landed()

    asyncio.run(proof())


def test_a_cancel_during_the_upload_submits_nothing(on_a_worker) -> None:
    async def proof() -> None:
        async with on_a_worker() as training:
            training.worker.answers["upload"] = _first(
                lambda: training.run.cancel_as_the_person(),
            )

            await training.train()

            assert {"load", "submit"}.isdisjoint(training.worker.steps)
            assert training.job_status() == JobStatus.CANCELLED
            training.assert_the_earlier_voice_is_kept()
            await training.assert_the_card_is_free()

    asyncio.run(proof())


def test_a_cancel_during_the_fetch_lands_nothing(on_a_worker) -> None:
    async def proof() -> None:
        async with on_a_worker() as training:
            training.worker.answers["fetch"] = _first(
                lambda: training.run.cancel_as_the_person(),
            )

            await training.train()

            assert training.job_status() == JobStatus.CANCELLED
            training.assert_the_earlier_voice_is_kept()

    asyncio.run(proof())


@pytest.mark.parametrize("step", ["upload", "fetch"])
@pytest.mark.parametrize("cut", ["time-limit", "shutdown"])
def test_a_time_limit_or_a_shutdown_keeps_the_earlier_voice(
    on_a_worker, step: str, cut: str,
) -> None:
    async def proof() -> None:
        async with on_a_worker() as training:
            held = _Held()
            training.worker.answers[step] = held
            run = training.start()
            await held.reached.wait()

            if cut == "time-limit":
                run.reach_the_time_limit()
                await run.ended()
                assert training.voice().error_message == JOB_ERROR_TOOK_TOO_LONG.error_message
            else:
                run.drain_the_worker()
                with pytest.raises(asyncio.CancelledError):
                    await run.ended()
                assert training.job_status() == JobStatus.RUNNING
                await asyncio.to_thread(
                    run_stale_job_reaper_tick, training.ctx, now=utcnow() + timedelta(days=1),
                )
            held.released.set()

            assert training.job_status() == JobStatus.FAILED
            training.assert_the_earlier_voice_is_kept()

    asyncio.run(proof())


class _Crash(BaseException):
    """The process dies here: nothing handles it."""


def test_a_crash_between_the_parts_rename_and_the_record_keeps_the_earlier_voice(
    on_a_worker, monkeypatch,
) -> None:
    rename = os.rename

    def crash_after_the_parts_rename(source, destination, **kwargs) -> None:
        rename(source, destination, **kwargs)
        if str(source).endswith(".part"):
            raise _Crash

    async def proof() -> None:
        async with on_a_worker() as training:
            monkeypatch.setattr(os, "rename", crash_after_the_parts_rename)
            with pytest.raises(_Crash):
                await training.train()
            monkeypatch.setattr(os, "rename", rename)
            with training.db() as session:
                get_job(session, training.job_id).status = JobStatus.FAILED
                session.commit()

            await asyncio.to_thread(
                reconcile_crashed_loras, training.db, training.seeded["audio_dir"],
                an_object_store(),
            )

            training.assert_the_earlier_voice_is_kept()

    asyncio.run(proof())


Undo = Callable[[], None]
Plant = Callable[[_Training, Path, pytest.MonkeyPatch], Undo]


def _moved_and_linked(path: Path, elsewhere: Path) -> Undo:
    path.rename(elsewhere)
    path.symlink_to(elsewhere)

    def undo() -> None:
        path.unlink()
        elsewhere.rename(path)

    return undo


def _a_recording_is_a_link(training: _Training, secret: Path, _patching) -> Undo:
    recording = training.voice_dir / "samples" / "sample-c.wav"
    recording.unlink()
    recording.symlink_to(secret)

    def undo() -> None:
        recording.unlink()
        recording.write_bytes(_RECORDINGS["sample-c"])

    return undo


def _the_recordings_lie_below_a_link(training: _Training, secret: Path, _patching) -> Undo:
    return _moved_and_linked(training.voice_dir / "samples", secret.parent / "samples")


def _the_voice_is_a_link(training: _Training, secret: Path, _patching) -> Undo:
    return _moved_and_linked(training.voice_dir, secret.parent / "voice")


def _a_recording_is_a_named_pipe(training: _Training, _secret: Path, _patching) -> Undo:
    recording = training.voice_dir / "samples" / "sample-c.wav"
    recording.unlink()
    os.mkfifo(recording)

    def undo() -> None:
        recording.unlink()
        recording.write_bytes(_RECORDINGS["sample-c"])

    return undo


def _a_link_appears_at_the_parts_name(training: _Training, secret: Path, patching) -> Undo:
    temporary = training.voice_dir / USER_LORA_TRAINING_TMP_DIRNAME
    part = temporary / f"{training.job_id}.part"
    mkdir = os.mkdir

    def mkdir_then_plant(path, *args, **kwargs) -> None:
        mkdir(path, *args, **kwargs)
        if path == USER_LORA_TRAINING_TMP_DIRNAME:
            part.symlink_to(secret)

    patching.setattr(os, "mkdir", mkdir_then_plant)
    return lambda: None


def _a_link_appears_at_the_records_temporary_name(
    training: _Training, secret: Path, patching,
) -> Undo:
    name = f"{lora_training.completed_training_mode_path(Path(), 'u', 'l').name}.new"
    unlink = os.unlink
    planted = []

    def unlink_then_plant(path, *args, **kwargs) -> None:
        try:
            unlink(path, *args, **kwargs)
        finally:
            if path == name and not planted:
                planted.append(True)
                (training.voice_dir / name).symlink_to(secret)

    patching.setattr(os, "unlink", unlink_then_plant)
    return lambda: None


def _a_link_takes_the_parts_place_while_the_release_is_answered(
    training: _Training, secret: Path, _patching,
) -> Undo:
    temporary = training.voice_dir / USER_LORA_TRAINING_TMP_DIRNAME
    part = temporary / f"{training.job_id}.part"

    async def swap() -> None:
        part.unlink()
        part.symlink_to(secret)

    training.worker.answers["release"] = _first(swap)
    return lambda: None


def _the_training_folder_is_a_link(training: _Training, secret: Path, _patching) -> Undo:
    (training.voice_dir / USER_LORA_TRAINING_TMP_DIRNAME).symlink_to(secret.parent)
    return lambda: None


def _the_training_folder_is_a_dangling_link(
    training: _Training, secret: Path, _patching,
) -> Undo:
    (training.voice_dir / USER_LORA_TRAINING_TMP_DIRNAME).symlink_to(secret.parent / "nowhere")
    return lambda: None


def _everything_below(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir() if path.is_file()}


# Music meets these names only after it submitted; every other one costs no card time.
_MET_AFTER_THE_SUBMIT = (
    _a_link_appears_at_the_parts_name,
    _a_link_takes_the_parts_place_while_the_release_is_answered,
    _a_link_appears_at_the_records_temporary_name,
)


@pytest.mark.parametrize(
    "plant",
    [
        _a_recording_is_a_link,
        _the_recordings_lie_below_a_link,
        _the_voice_is_a_link,
        _a_recording_is_a_named_pipe,
        _a_link_appears_at_the_parts_name,
        _a_link_takes_the_parts_place_while_the_release_is_answered,
        _a_link_appears_at_the_records_temporary_name,
        _the_training_folder_is_a_link,
        _the_training_folder_is_a_dangling_link,
    ],
    ids=lambda plant: plant.__name__.strip("_").replace("_", "-"),
)
def test_nothing_is_sent_or_written_through_a_planted_name(
    on_a_worker, tmp_path, plant: Plant,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "secret"
    secret.write_bytes(_SECRET)

    async def proof() -> None:
        async with on_a_worker() as training:
            with pytest.MonkeyPatch.context() as patching:
                undo = plant(training, secret, patching)

                await training.train()

            assert training.job_status() == JobStatus.FAILED
            assert ("submit" in training.worker.steps) is (plant in _MET_AFTER_THE_SUBMIT)
            assert all(_SECRET not in body for body in training.worker.uploaded)
            assert _everything_below(outside) == {"secret": _SECRET}
            said = message_text(SOURCE_LANGUAGE, training.voice().error_message)
            assert str(tmp_path) not in said
            assert str(tmp_path) not in training.caplog.text
            await training.assert_the_card_is_free()

            undo()
            training.assert_the_earlier_voice_is_kept()
            await training.train_again()

            training.assert_it_landed()

    asyncio.run(proof())


def _the_record_is_a_link(record: Path, secret: Path) -> None:
    record.symlink_to(secret)


def _the_record_is_a_named_pipe(record: Path, _secret: Path) -> None:
    os.mkfifo(record)


@pytest.mark.parametrize(
    "plant",
    [_the_record_is_a_link, _the_record_is_a_named_pipe],
    ids=lambda plant: plant.__name__.strip("_").replace("_", "-"),
)
def test_a_planted_record_is_refused_unread_until_it_is_gone(
    on_a_worker, tmp_path, plant: Callable[[Path, Path], None],
) -> None:
    secret = tmp_path / "secret"
    secret.write_bytes(_SECRET)

    async def proof() -> None:
        async with on_a_worker() as training:
            record = lora_training.completed_training_mode_path(
                training.seeded["audio_dir"], training.seeded["user_id"],
                training.seeded["lora_id"],
            )
            plant(record, secret)
            training.worker.answers["fetch"] = _first(
                lambda: training.run.cancel_as_the_person(),
            )

            await training.train()

            assert training.job_status() == JobStatus.CANCELLED
            assert training.voice().status != LoraStatus.READY
            assert _SECRET.decode() not in training.caplog.text

            record.unlink()
            await asyncio.to_thread(
                reconcile_crashed_loras, training.db, training.seeded["audio_dir"],
                an_object_store(),
            )
            training.assert_the_earlier_voice_is_kept()

    asyncio.run(proof())


def test_a_link_left_at_the_records_temporary_name_is_replaced_not_followed(
    on_a_worker, tmp_path,
) -> None:
    secret = tmp_path / "secret"
    secret.write_bytes(_SECRET)

    async def proof() -> None:
        async with on_a_worker() as training:
            record = lora_training.completed_training_mode_path(
                training.seeded["audio_dir"], training.seeded["user_id"],
                training.seeded["lora_id"],
            )
            record.with_name(f"{record.name}.new").symlink_to(secret)

            await training.train()

            training.assert_it_landed()
            assert secret.read_bytes() == _SECRET

    asyncio.run(proof())
