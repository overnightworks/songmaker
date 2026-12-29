"""A seeded job database and the generation dispatch doubles the job-runner tests share."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from support.job_owner import an_owner
from support.score_jobs import ScoringRedis
from support.take_evidence_builder import an_evidence_record
from support.web_app import hold_a_worker_lease, publish_worker_heartbeat

from songmaker_acestep_engine.constants import worker_state_key
from songmaker_cli.db.models import AceStepWorker, Album, Generation, Job, Song, User, Version
from songmaker_cli.db.queries.jobs import get_job
from songmaker_cli.db.queries.workers import register_worker
from songmaker_cli.job_types import WorkerLivenessSignal
from songmaker_cli.jobs import run_generation_job
from songmaker_cli.jobs.take_persistence import persist_generation_row, stored_generation_params
from songmaker_cli.scheduler import FetchedGeneration
from songmaker_cli.words import Message

ONLINE_GPU_WORKER_ID = "online-gpu-worker"


def run_async(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def make_generation_dto(
    seed: int = 42,
    audio_path: str = "/worker-output/fake.wav",
    delivered_batch_size: int | None = None,
) -> FetchedGeneration:
    return FetchedGeneration(
        mode="turbo",
        audio_path=audio_path,
        seed=seed,
        cot_caption="",
        cot_lyrics="",
        delivered_batch_size=delivered_batch_size,
    )


def persist_via_post_process(*, ctx, generation_id, db_factory, **kwargs):
    return persist_generation_row(
        db_factory=db_factory,
        ctx=ctx,
        generation_id=generation_id,
        seed=kwargs.get("worker_seed", 0),
        generation_params=stored_generation_params(
            ctx,
            kwargs.get("worker_cot_caption", ""),
            kwargs.get("worker_cot_lyrics", ""),
            kwargs.get("worker_delivered_batch_size"),
        ),
        evidence=an_evidence_record(),
        job_id=kwargs["job_id"],
    )


def post_process_with_stubbed_audio(*, on_outputs_written, **kwargs):
    """Run the real post_process_generation; only the audio encoding is stubbed.

    The stubs write the take's mp3, wav and raw wav, each holding its own name, then report
    them together with the worker's audio, so production's own cleanup is what removes them.
    """
    from songmaker_cli.jobs.generation import post_process_generation

    worker_audio = Path(kwargs["worker_audio_path"])
    outputs: list[Path] = []

    def write_raw_wav(path, *_samples):
        outputs.append(Path(path))
        Path(path).write_bytes(Path(path).name.encode())

    def write_encoded_outputs(_decoded, _seed, mp3_path, wav_path, *_meta):
        for path in (mp3_path, wav_path):
            outputs.append(Path(path))
            Path(path).write_bytes(Path(path).name.encode())
        on_outputs_written([*outputs, worker_audio])

    with (
        patch(
            "songmaker_cli.jobs.generation.decode_audio",
            return_value=MagicMock(left=b"", right=b"", sample_rate=44100),
        ),
        patch("songmaker_cli.jobs.generation.write_stereo_wav", side_effect=write_raw_wav),
        patch("songmaker_cli.jobs.generation.write_output", side_effect=write_encoded_outputs),
    ):
        return post_process_generation(**kwargs)


@pytest.fixture
def db_factory(pg_factory, fresh_settings):
    return pg_factory


@pytest.fixture
def seeded_db(db_factory, tmp_path: Path):
    with db_factory() as session:
        session.add(User(id="u1", username="user1", role="user"))
        session.flush()
        session.add(Album(id="rock", title="Rock", artist="Band", created_by="u1"))
        session.add(
            Song(
                id="s1",
                title="Song One",
                album_id="rock",
                track_number=1,
                vocal_language="en",
            )
        )
        session.add(
            Version(
                id="v1",
                song_id="s1",
                version_number=1,
                lyrics="Hello world",
                prompt="rock style",
                bpm=120,
                audio_duration=60,
                key_scale="Am",
            )
        )
        session.add(Job(id="j1", type="generate", status="queued", user_id="u1"))
        session.add(Job(id="j2", type="score", status="queued"))
        session.commit()

    mp3_dir = tmp_path / "audio" / "user1"
    mp3_dir.mkdir(parents=True)
    mp3 = mp3_dir / "g_seed42.mp3"
    mp3.write_bytes(b"\xff\xfb\x90\x00" * 100)

    (tmp_path / "data").mkdir(exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname = 'test'\n")
    return db_factory


def failing_first_job_read_after(
    db_factory, has_happened: Callable[[], bool], failure: BaseException
):
    """Wrap a session factory: the first session opened after ``has_happened()`` raises ``failure``.

    Later sessions pass through, so the job's failure write still lands.
    """
    raised = False

    def factory():
        nonlocal raised
        if has_happened() and not raised:
            raised = True
            raise failure
        return db_factory()

    return factory


def patch_generation_dispatch(dto_or_side_effect, post_process=persist_via_post_process):
    if isinstance(dto_or_side_effect, list):
        dispatch = AsyncMock(side_effect=dto_or_side_effect)
    elif callable(dto_or_side_effect) or isinstance(dto_or_side_effect, BaseException):
        dispatch = AsyncMock(side_effect=dto_or_side_effect)
    else:
        dispatch = AsyncMock(return_value=dto_or_side_effect)

    @contextmanager
    def patch_dispatch():
        with (
            patch.multiple(
                "songmaker_cli.jobs",
                admit_generation_worker=AsyncMock(return_value=MagicMock(id="w1")),
                dispatch_generation_on_worker=dispatch,
            ),
            patch("songmaker_cli.jobs.generation.release_admission", AsyncMock()),
        ):
            yield

    return (
        patch_dispatch(),
        patch("songmaker_cli.jobs.post_process_generation", side_effect=post_process),
        patch("songmaker_cli.jobs.load_generation_defaults", return_value={}),
    )


def seeded_generation_job(
    seeded_db,
    tmp_path: Path,
    *,
    song_id: str = "s1",
    version_id: str = "v1",
    count: int = 1,
    user_id: str = "u1",
    redis=None,
    target_model: str = "sft",
    **task,
) -> Coroutine[Any, Any, None]:
    """The seeded generate job, to run or await, with no scoring worker up unless ``redis`` says so.

    ``task`` reaches the job as further keyword arguments.
    """
    return run_generation_job(
        "j1", song_id, version_id, count, user_id, db_factory=seeded_db,
        audio_dir=tmp_path / "audio", data_dir=tmp_path / "data",
        redis=ScoringRedis(worker_running=False) if redis is None else redis,
        target_model=target_model, owner=an_owner("o1"), **task,
    )


def run_generation_with_doubles(
    seeded_db, tmp_path: Path, dispatch=None, *, post_process=persist_via_post_process, **job,
) -> None:
    """Run the seeded generate job with the GPU dispatch and the post-processing doubled.

    ``dispatch`` answers one take unless the test names its own. ``job`` is what differs from
    ``seeded_generation_job``.
    """
    dispatch_patch, post_process_patch, defaults = patch_generation_dispatch(
        make_generation_dto() if dispatch is None else dispatch, post_process,
    )
    with dispatch_patch, post_process_patch, defaults:
        run_async(seeded_generation_job(seeded_db, tmp_path, **job))


def saved_takes(factory: sessionmaker[Session]) -> list[Generation]:
    """The takes of the seeded song."""
    with factory() as session:
        return session.query(Generation).filter_by(song_id="s1").all()


def job_outcome(
    factory: sessionmaker[Session], job_id: str = "j1",
) -> tuple[str, Message | None, str | None]:
    """A job's status and failure pair, the seeded generate job's unless ``job_id`` names one."""
    with factory() as session:
        job = get_job(session, job_id)
        return job.status, job.error_message, job.error_type


def files_under_audio(tmp_path: Path) -> set[Path]:
    return {path for path in (tmp_path / "audio").rglob("*") if path.is_file()}


def register_online_gpu_worker(factory: sessionmaker[Session]) -> None:
    """Register the GPU worker ``worker_up`` makes heartbeat; a registered one stays as it is."""
    with factory() as session:
        if session.get(AceStepWorker, ONLINE_GPU_WORKER_ID) is None:
            register_worker(
                session, worker_id=ONLINE_GPU_WORKER_ID, host=ONLINE_GPU_WORKER_ID, port=8001,
                gpu_id=0, vram_total_gb=24.0,
            )
            session.commit()


async def seed_healthy_worker(redis, db_factory, worker_id: str = "w1") -> None:
    """Register a worker with sft loaded and publish its healthy state on ``redis``."""
    with db_factory() as session:
        register_worker(
            session,
            worker_id=worker_id,
            host="worker",
            port=8001,
            gpu_id=0,
            vram_total_gb=24.0,
        )
        session.commit()
    await redis.set(
        worker_state_key(worker_id),
        json.dumps({"gpu_healthy": True, "loaded": [{"mode": "sft", "size_gb": 0}]}),
    )


@contextmanager
def worker_up(client: TestClient) -> Iterator[None]:
    """The generation routes admit: a music and a scoring worker hold their leases on the app's
    Redis, and a registered GPU worker heartbeats there."""
    for kind in (WorkerLivenessSignal.MUSIC, WorkerLivenessSignal.SCORING):
        hold_a_worker_lease(client, kind)
    register_online_gpu_worker(client.app.state.ctx.db)
    publish_worker_heartbeat(client, ONLINE_GPU_WORKER_ID, {"gpu_healthy": True, "loaded": []})
    yield
