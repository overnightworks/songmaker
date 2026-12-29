"""A generation's inputs go to the GPU worker over HTTP.

The music worker and the real GPU worker application speak over loopback, and the worker reads
nothing from music's audio directory: what its runner finds behind the config's paths are its own
copies.
"""

from __future__ import annotations

import asyncio
import os
import struct
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send
from support.generation_job_world import job_outcome, worker_up
from support.library_rows import a_song, a_take, a_version, an_album
from support.lora_training_world import (
    a_music_worker,
    captured_time_limits,
    pass_the_time_limit,
    web_of_the_person,
)
from support.reference_rows import a_reference
from support.worker_http_peer import (
    GenerationWorkerPeer,
    HeldRequest,
    WatchedWorker,
    answering_first,
    losing_inputs,
    replying,
)

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME, MODE_NOT_LOADED_DETAIL
from songmaker_acestep_engine.models import AceStepConfig, InputRole, InputSuffix
from songmaker_acestep_engine.worker_redis import read_queue_depth
from songmaker_audio_engine import read_wav_bytes
from songmaker_cli.constants import GENERATION_UNAVAILABLE_ERROR_TYPE, LoraStatus
from songmaker_cli.db.models import Generation, User, UserLora, Version
from songmaker_cli.db.queries.jobs import JOB_ERROR_TOOK_TOO_LONG, get_job
from songmaker_cli.job_types import JobStatus
from songmaker_cli.scheduler import (
    DispatchOptions,
    PickedWorker,
    WorkerGenerationUnavailable,
    dispatch_generation_on_worker,
)
from songmaker_cli.words import message
from songmaker_cli.worker_transfer import InputFile

pytestmark = pytest.mark.integration

_SOURCE = "u1/takes/g0.wav"
_RAW = "u1/takes/g0.raw.wav"
_REFERENCE = "u1/refs/ref.wav"
_ADAPTER_DIR = "user_loras/u1/l1/lora"
_INPUT_FILES = {
    "source": _SOURCE,
    "raw-wav": _RAW,
    "reference": _REFERENCE,
    "adapter": f"{_ADAPTER_DIR}/{LOKR_WEIGHTS_FILENAME}",
}
# The config field the worker fills with its own copy of each role.
_CONFIG_PATHS = {
    "source": "src_audio_path", "reference": "reference_audio_path", "adapter": "lora_path",
}
_SAMPLE_RATE = 8_000
_RAW_LEVEL, _SOURCE_LEVEL = 1_000, 3_000

_COMPLETED = (JobStatus.COMPLETED, None, None)
_UNEXPECTED = (JobStatus.FAILED, message["jobFailure.unexpected"](), "generation_error")
_GENERATION_FAILED = (
    JobStatus.FAILED, message["jobFailure.generationFailed"](), "generation_error",
)
_UNAVAILABLE = (
    JobStatus.FAILED,
    message["jobFailure.generationUnavailable"](),
    GENERATION_UNAVAILABLE_ERROR_TYPE,
)
_REFERENCE_GONE = (
    JobStatus.FAILED, message["jobFailure.referenceAudioNotFound"](), "setup_error",
)
_REFUSALS = {
    "source": _UNEXPECTED, "raw-wav": _UNEXPECTED,
    "reference": _REFERENCE_GONE, "adapter": _GENERATION_FAILED,
}


def _one_second_of(level: int) -> bytes:
    """The samples of a constant signal."""
    return struct.pack(f"<{_SAMPLE_RATE}h", *[level] * _SAMPLE_RATE)


@pytest.fixture
def library(pg_factory, tmp_path: Path, make_wav_bytes) -> dict:
    """A person's song with a take, a reference and a voice, in music's own audio directory."""
    audio_dir = tmp_path / "music" / "audio"
    files = {
        _SOURCE: make_wav_bytes(_one_second_of(_SOURCE_LEVEL), sample_rate=_SAMPLE_RATE),
        _RAW: make_wav_bytes(_one_second_of(_RAW_LEVEL), sample_rate=_SAMPLE_RATE),
        "u1/takes/g0.mp3": b"mp3",
        _REFERENCE: make_wav_bytes(_one_second_of(500), sample_rate=_SAMPLE_RATE),
        _INPUT_FILES["adapter"]: b"the voice adapter",
    }
    for relative, content in files.items():
        (audio_dir / relative).parent.mkdir(parents=True, exist_ok=True)
        (audio_dir / relative).write_bytes(content)
    with pg_factory() as session:
        session.add(User(id="u1", username="user1", role="user"))
        session.flush()
        an_album(session, "rock", created_by="u1")
        a_song(session, "s1", "rock", vocal_language="en")
        a_version(
            session, "v1", "s1", lyrics="Hello world", prompt="rock style", bpm=120,
            audio_duration=60, key_scale="Am",
        )
        a_take(
            session, "g0", "s1", owner="u1", version_id="v1",
            mp3_path="u1/takes/g0.mp3", wav_path=_SOURCE,
        )
        a_reference(
            session, "u1", name="ref.wav", storage_path=_REFERENCE, reference_id="r1",
        )
        session.add(UserLora(
            id="l1", user_id="u1", name="My voice", slug="my-voice", status=LoraStatus.READY,
            storage_path=_ADAPTER_DIR, model_mode="sft",
        ))
        session.commit()
    return {"audio_dir": audio_dir, "user_id": "u1"}


@dataclass
class _Studio:
    """The person's web, the music worker and a watched GPU worker."""

    library: dict
    db: sessionmaker
    data_dir: Path
    client: TestClient
    peer: GenerationWorkerPeer
    worker: WatchedWorker
    runs: list[dict[str, bytes | Path]]
    job_id: str = ""
    time_limits: list[asyncio.Timeout] = field(default_factory=list)
    job: asyncio.Task | None = None

    @property
    def audio_dir(self) -> Path:
        return self.library["audio_dir"]

    def picked_worker(self) -> PickedWorker:
        """The GPU worker as the scheduler sees it, for a dispatch without a job."""
        return PickedWorker(
            id=self.peer.settings.worker_id,
            host="127.0.0.1",
            port=self.peer.http_server.socket.getsockname()[1],
            loaded_modes=[],
            queue_depth=0,
        )

    def music_bytes(self, role: str) -> bytes:
        return (self.audio_dir / _INPUT_FILES[role]).read_bytes()

    async def queue(self, kind: str, *, count: int = 1) -> None:
        """Ask the web for a job of ``kind``, as the person does."""
        await asyncio.to_thread(self._ask_the_web, kind, count)

    def _ask_the_web(self, kind: str, count: int) -> None:
        request: dict[str, object] = {"count": count, "model": "sft"}
        path = "/api/songs/s1/generate"
        if kind != "generate":
            path = f"/api/generations/g0/{kind}"
            request["src_generation_id"] = "g0"
        if kind == "repaint":
            request |= {"repainting_start": 0.25, "repainting_end": 0.5}
        with worker_up(self.client):
            response = self.client.post(path, json=request)
        assert response.status_code == 200, response.text
        self.job_id = response.json()["id"]

    def link_to_the_version(self, *, reference: bool = False, voice: bool = False) -> None:
        with self.db() as session:
            version = session.get(Version, "v1")
            version.reference_recording_id = "r1" if reference else None
            version.generation_params = {"user_lora_id": "l1"} if voice else {}
            session.commit()

    def start(self) -> asyncio.Task:
        self.job = asyncio.create_task(self._as_the_music_worker())
        return self.job

    async def run(self) -> None:
        await self.start()

    async def _as_the_music_worker(self) -> None:
        music = a_music_worker(self.library, self.db, self.peer.redis)
        music.data_dir = lambda: self.data_dir
        claimed = music.claim_next_job()
        assert claimed is not None
        assert claimed.job_id == self.job_id
        with captured_time_limits() as self.time_limits:
            await music.run_claimed(claimed)

    def outcome(self) -> tuple:
        return job_outcome(self.db, self.job_id)

    def heartbeat(self) -> datetime:
        with self.db() as session:
            return get_job(session, self.job_id).heartbeat_at

    def new_take(self) -> Generation:
        with self.db() as session:
            return session.query(Generation).filter(Generation.id != "g0").one()


def _record_the_runs(peer: GenerationWorkerPeer) -> list[dict[str, bytes | Path]]:
    """What the worker's runner finds behind the config's paths, take by take."""
    runs: list[dict[str, bytes | Path]] = []
    run_generation = peer.deps.generate_runner

    async def recording(task_store, task_id: str, *, config, **kwargs) -> None:
        named = {
            role: Path(getattr(config, name))
            for role, name in _CONFIG_PATHS.items() if getattr(config, name)
        }
        # A path outside the pool is kept as it is: it is no copy of the worker's own.
        runs.append({
            role: path.read_bytes() if path.parent == peer.settings.input_pool_dir else path
            for role, path in named.items()
        })
        await run_generation(task_store, task_id, config=config, **kwargs)

    peer.deps.generate_runner = recording
    return runs


@pytest.fixture
def studio(library, pg_factory, tmp_path, generation_worker_peer, locked_ffmpeg):
    @asynccontextmanager
    async def open_studio(
        *, reference: bool = False, voice: bool = False,
    ) -> AsyncIterator[_Studio]:
        _, client = web_of_the_person(library, pg_factory, tmp_path)
        async with generation_worker_peer(db_factory=pg_factory) as peer:
            runs = _record_the_runs(peer)
            watched = WatchedWorker(peer.worker_app)
            peer.worker_app = watched
            opened = _Studio(
                library, pg_factory, tmp_path / "data", client, peer, watched, runs,
            )
            opened.link_to_the_version(reference=reference, voice=voice)
            yield opened

    return open_studio


@pytest.mark.parametrize(
    ("kind", "linked", "role"),
    [
        pytest.param("generate", {"reference": True}, "reference", id="reference"),
        pytest.param("generate", {"voice": True}, "adapter", id="voice"),
        pytest.param("repaint", {}, "source", id="repaint"),
        pytest.param("cover", {}, "source", id="cover"),
    ],
)
def test_a_generation_runs_on_the_workers_own_copies(
    studio, kind: str, linked: dict, role: str,
) -> None:
    async def proof() -> None:
        async with studio(**linked) as opened:
            await opened.queue(kind)

            await opened.run()

            assert opened.outcome() == _COMPLETED
            assert opened.runs == [{role: opened.music_bytes(role)}]
            assert not (opened.audio_dir / ".tmp").exists()

    asyncio.run(proof())


def test_a_second_take_is_sent_the_source_and_reference_again_but_not_the_adapter(
    studio,
) -> None:
    async def proof() -> None:
        async with studio(reference=True, voice=True) as opened:
            await opened.queue("repaint", count=2)

            await opened.run()

            assert opened.outcome() == _COMPLETED
            every_role = {role: opened.music_bytes(role) for role in _CONFIG_PATHS}
            assert opened.runs == [every_role, every_role]
            assert Counter(opened.worker.uploaded) == {
                every_role["source"]: 2, every_role["reference"]: 2, every_role["adapter"]: 1,
            }

    asyncio.run(proof())


@pytest.mark.parametrize(
    ("lost_times", "outcome", "takes_run"),
    [
        pytest.param(1, _COMPLETED, 2, id="lost-once"),
        pytest.param(
            2,
            (JobStatus.PARTIAL, message["jobFailure.generationFailed"](), "generation_error"),
            1,
            id="lost-twice",
        ),
    ],
)
def test_an_input_the_worker_lost_is_sent_once_more_in_a_take(
    studio, lost_times: int, outcome: tuple, takes_run: int,
) -> None:
    async def proof() -> None:
        async with studio(reference=True) as opened:
            opened.worker.answers["submit"] = losing_inputs(
                opened.peer.deps.input_pool, times=lost_times,
            )
            await opened.queue("generate", count=2)

            await opened.run()

            assert opened.outcome() == outcome
            assert opened.worker.steps.count("submit") == 3
            assert opened.worker.steps.count("upload") == 3
            assert len(opened.runs) == takes_run

    asyncio.run(proof())


@pytest.mark.parametrize(
    "detail",
    [
        pytest.param(
            {"absent": [{"sha256": "0" * 64, "suffix": ".wav"}]}, id="one-music-never-named",
        ),
        pytest.param({"absent": []}, id="nothing-named"),
        pytest.param("gone", id="no-list-of-inputs"),
    ],
)
def test_an_answer_about_absent_inputs_that_music_cannot_follow_fails_the_take(
    studio, detail: object,
) -> None:
    async def proof() -> None:
        async with studio(reference=True) as opened:
            opened.worker.answers["submit"] = replying(
                JSONResponse({"detail": detail}, status_code=424),
            )
            await opened.queue("generate")

            await opened.run()

            assert opened.outcome() == _GENERATION_FAILED
            assert opened.worker.steps.count("submit") == 1
            assert opened.worker.steps.count("upload") == 1

    asyncio.run(proof())


def _unreachable(opened: _Studio) -> None:
    async def stop_listening() -> None:
        opened.peer.http_server.server.servers[0].close()

    opened.worker.answers["load"] = answering_first(stop_listening)


def _server_error(opened: _Studio) -> None:
    opened.worker.answers["upload"] = replying(Response(status_code=503))


def _too_large(opened: _Studio) -> None:
    opened.peer.deps.input_pool.max_input_bytes = 4


@pytest.mark.parametrize(
    ("break_the_upload", "outcome"),
    [
        pytest.param(_unreachable, _UNAVAILABLE, id="unreachable"),
        pytest.param(_server_error, _UNAVAILABLE, id="server-error"),
        pytest.param(_too_large, _GENERATION_FAILED, id="refused-as-too-large"),
    ],
)
def test_an_upload_that_fails_ends_the_take_before_it_is_submitted(
    studio, break_the_upload: Callable[[_Studio], None], outcome: tuple,
) -> None:
    async def proof() -> None:
        async with studio(reference=True) as opened:
            break_the_upload(opened)
            await opened.queue("generate")

            await opened.run()

            assert opened.outcome() == outcome
            assert "submit" not in opened.worker.steps

    asyncio.run(proof())


def _moved_behind_a_link(path: Path, outside: Path) -> None:
    path.rename(outside / path.name)
    path.symlink_to(outside / path.name)


def _below_a_linked_directory(path: Path, outside: Path) -> None:
    path.parent.rename(outside / path.parent.name)
    path.parent.symlink_to(outside / path.parent.name)


def _named_pipe(path: Path, outside: Path) -> None:
    path.unlink()
    os.mkfifo(path)


@pytest.mark.parametrize(
    "plant",
    [
        pytest.param(_moved_behind_a_link, id="link"),
        pytest.param(_below_a_linked_directory, id="below-a-linked-directory"),
        pytest.param(_named_pipe, id="named-pipe"),
    ],
)
@pytest.mark.parametrize("planted", list(_INPUT_FILES))
def test_an_input_that_is_no_plain_file_is_never_read_and_fails_the_job(
    studio, tmp_path, planted: str, plant: Callable[[Path, Path], None],
) -> None:
    async def proof() -> None:
        async with studio(reference=True, voice=True) as opened:
            await opened.queue("repaint")
            outside = tmp_path / "outside"
            outside.mkdir()
            plant(opened.audio_dir / _INPUT_FILES[planted], outside)

            await opened.run()

            assert opened.outcome() == _REFUSALS[planted]
            assert opened.worker.steps == []

    asyncio.run(proof())


@pytest.mark.parametrize(
    ("replaced", "at_step"),
    [
        pytest.param("source", "load", id="source-before-its-upload"),
        pytest.param("raw-wav", "fetch", id="raw-wav-before-the-splice"),
    ],
)
def test_an_input_that_turns_into_a_link_during_the_job_fails_its_take(
    studio, tmp_path, make_wav_bytes, replaced: str, at_step: str,
) -> None:
    async def proof() -> None:
        async with studio() as opened:
            secret = tmp_path / "secret.wav"
            secret.write_bytes(
                make_wav_bytes(_one_second_of(7_000), sample_rate=_SAMPLE_RATE),
            )

            async def replace_with_a_link() -> None:
                path = opened.audio_dir / _INPUT_FILES[replaced]
                path.unlink()
                path.symlink_to(secret)

            opened.worker.answers[at_step] = answering_first(replace_with_a_link)
            await opened.queue("repaint")

            await opened.run()

            assert opened.outcome() == _GENERATION_FAILED
            assert secret.read_bytes() not in opened.worker.uploaded

    asyncio.run(proof())


def test_a_reload_between_two_submits_still_runs_a_take_whose_reference_was_lost(
    studio,
) -> None:
    async def proof() -> None:
        async with studio(reference=True) as opened:
            loads, submits = [], []
            refused_once = replying(
                JSONResponse(
                    {"detail": MODE_NOT_LOADED_DETAIL.format(mode="sft")}, status_code=409,
                ),
                times=1,
            )

            async def load(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
                loads.append(opened.heartbeat())
                if len(loads) == 2:
                    opened.peer.deps.input_pool.held.clear()
                await app(scope, receive, send)

            async def submit(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
                submits.append(opened.heartbeat())
                await refused_once(app, scope, receive, send)

            opened.worker.answers["load"] = load
            opened.worker.answers["submit"] = submit
            await opened.queue("generate")

            await opened.run()

            assert opened.outcome() == _COMPLETED
            assert opened.worker.steps[:7] == [
                "load", "upload", "submit", "load", "submit", "upload", "submit",
            ]
            # The submit after the reload arrives at a later beat than the reload itself.
            assert submits[1] > loads[1]

    asyncio.run(proof())


@dataclass
class _Trickled(HeldRequest):
    """A request the worker takes piece by piece until the test lets go of it."""

    async def __call__(self, app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
        async def slowly():
            if not self.released.is_set():
                await asyncio.sleep(0.05)
            return await receive()

        await app(scope, slowly, send)


@pytest.mark.parametrize(
    ("options", "held_up"),
    [
        pytest.param(
            DispatchOptions(input_upload_total_seconds=0.5), _Trickled,
            id="trickles-past-the-total-limit",
        ),
        pytest.param(
            DispatchOptions(generate_submit_timeout_seconds=0.5), HeldRequest,
            id="silent-past-the-stall-limit",
        ),
    ],
)
def test_an_upload_past_a_time_limit_is_unavailable_and_never_submitted(
    studio, options: DispatchOptions, held_up: type[HeldRequest],
) -> None:
    async def proof() -> None:
        async with studio() as opened:
            # Large enough that loopback's buffers cannot take it off music's hands.
            (opened.audio_dir / _REFERENCE).write_bytes(bytes(16 * 1024 * 1024))
            upload = opened.worker.answers["upload"] = held_up()
            submit = dispatch_generation_on_worker(
                worker=opened.picked_worker(),
                ace_config=AceStepConfig(prompt="x", lyrics="la la", audio_duration=60),
                target_mode="sft",
                inputs={InputRole.REFERENCE: InputFile(
                    open=partial((opened.audio_dir / _REFERENCE).open, "rb"),
                    suffix=InputSuffix.WAV,
                )},
                options=options,
            )

            with pytest.raises(WorkerGenerationUnavailable):
                await submit
            upload.released.set()

            assert opened.worker.steps == ["load", "upload"]

    asyncio.run(proof())


def test_the_jobs_heartbeat_moves_after_the_model_load_and_after_each_file(studio) -> None:
    async def proof() -> None:
        async with studio(reference=True) as opened:
            beats = []

            async def noting(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
                beats.append(opened.heartbeat())
                await app(scope, receive, send)

            for step in ("load", "upload", "submit"):
                opened.worker.answers[step] = noting
            await opened.queue("cover")

            await opened.run()

            # The load, the source, the reference and the submit each arrive at a later beat.
            assert len(beats) == 4
            assert beats == sorted(set(beats))

    asyncio.run(proof())


@pytest.mark.parametrize(
    ("kind", "missing"),
    [
        pytest.param("repaint", "source", id="repaint-source"),
        pytest.param("cover", "source", id="cover-source"),
        pytest.param("generate", "reference", id="reference"),
        pytest.param("generate", "adapter", id="adapter"),
    ],
)
def test_a_missing_input_fails_the_job_before_a_model_is_loaded(
    studio, kind: str, missing: str,
) -> None:
    async def proof() -> None:
        linked = {"reference": missing == "reference", "voice": missing == "adapter"}
        async with studio(**linked) as opened:
            await opened.queue(kind)
            (opened.audio_dir / _INPUT_FILES[missing]).unlink()

            await opened.run()

            assert opened.outcome() == _REFUSALS[missing]
            assert opened.worker.steps == []

    asyncio.run(proof())


def test_a_source_outside_the_audio_root_fails_the_job(studio, make_wav_bytes) -> None:
    async def proof() -> None:
        async with studio() as opened:
            (opened.audio_dir.parent / "outside.wav").write_bytes(
                make_wav_bytes(_one_second_of(7_000), sample_rate=_SAMPLE_RATE),
            )
            with opened.db() as session:
                session.get(Generation, "g0").wav_path = "../outside.wav"
                session.commit()
            await opened.queue("cover")

            await opened.run()

            assert opened.outcome() == _UNEXPECTED
            assert opened.worker.steps == []

    asyncio.run(proof())


@pytest.mark.parametrize(
    ("raw_wav", "level"),
    [
        pytest.param(True, _RAW_LEVEL, id="the-raw-wav"),
        pytest.param(False, _SOURCE_LEVEL, id="else-the-wav"),
    ],
)
def test_a_repaint_splices_the_take_back_around_the_window(
    studio, raw_wav: bool, level: int,
) -> None:
    async def proof() -> None:
        async with studio() as opened:
            if not raw_wav:
                (opened.audio_dir / _RAW).unlink()
            await opened.queue("repaint")

            await opened.run()

            assert opened.outcome() == _COMPLETED
            raw = (opened.audio_dir / opened.new_take().mp3_path).with_suffix(".raw.wav")
            left, _, _ = read_wav_bytes(raw.read_bytes())
            outside_the_window = left[_SAMPLE_RATE // 10]
            assert outside_the_window == pytest.approx(level / 32_768, abs=2 / 32_768)

    asyncio.run(proof())


@pytest.mark.parametrize(
    ("stop", "status", "error"),
    [
        pytest.param(
            lambda opened: pass_the_time_limit(opened.time_limits),
            JobStatus.FAILED, JOB_ERROR_TOOK_TOO_LONG.error_message, id="time-limit",
        ),
        pytest.param(
            lambda opened: opened.job.cancel(), JobStatus.RUNNING, None, id="shutdown",
        ),
    ],
)
def test_a_job_stopped_during_an_upload_frees_the_card_and_leaves_no_partial_file(
    studio, stop: Callable[[_Studio], object], status: JobStatus, error: object,
) -> None:
    async def proof() -> None:
        async with studio(reference=True) as opened:
            reached, release = asyncio.Event(), asyncio.Event()

            async def stall(app: ASGIApp, scope: Scope, receive: Receive, send: Send) -> None:
                stalled = False

                async def half_a_body():
                    nonlocal stalled
                    if not stalled:
                        stalled = True
                        return {**await receive(), "more_body": True}
                    reached.set()
                    await release.wait()
                    return await receive()

                await app(scope, half_a_body, send)

            opened.worker.answers["upload"] = stall
            await opened.queue("generate")
            job = opened.start()
            await reached.wait()
            pool = opened.peer.settings.input_pool_dir
            assert list(pool.glob("*.part"))

            stop(opened)
            with suppress(asyncio.CancelledError):
                await job
            release.set()
            while list(pool.iterdir()):
                await asyncio.sleep(0.01)

            assert opened.outcome()[:2] == (status, error)
            assert await read_queue_depth(opened.peer.redis, opened.peer.settings.worker_id) == 0

    asyncio.run(proof())
