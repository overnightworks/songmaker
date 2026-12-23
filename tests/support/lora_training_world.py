"""Database and audio-directory arrangement for LoRA training job tests."""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME
from songmaker_cli.audio_paths import USER_LORAS_DIRNAME
from songmaker_cli.constants import USER_LORA_OUTPUT_DIRNAME, LoraStatus
from songmaker_cli.db.models import Job, User, UserLora, UserLoraSample
from songmaker_cli.db.queries.loras import get_user_lora
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.jobs import lora_training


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
    """A queued job for the seeded voice, under an id of the form the application gives one."""
    with db_factory() as session:
        job = Job(type=JobType.LORA_TRAINING, status=JobStatus.QUEUED, user_id=seeded["user_id"])
        session.add(job)
        session.flush()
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
                "adapter_dir": "",
                "num_samples": 3,
            },
        },
    )


def _training_http_client(
    submitted_requests: list | None,
    load_model_refusal: tuple[int, str] | None,
    while_loading: Callable[[], Awaitable[None]] | None,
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
    submit.__aenter__ = AsyncMock(return_value=submit)
    submit.__aexit__ = AsyncMock(return_value=None)
    return submit


def patch_worker_calls(
    adapter_dir: str,
    *,
    events=None,
    submitted_requests=None,
    load_model_refusal: tuple[int, str] | None = None,
    while_loading=None,
):
    """Return context-manager patches for worker-side HTTP + SSE stubs.

    ``load_model_refusal`` is the status and detail the worker answers ``/load_model`` with.
    """
    events = events or fake_events_ok

    @contextmanager
    def _cm():
        submit = _training_http_client(
            submitted_requests, load_model_refusal, while_loading,
        )

        async def async_events(*_a, **_kw):
            async for ev_type, data in events(*_a, **_kw):
                if ev_type == "done" and isinstance(data.get("result"), dict):
                    if not data["result"].get("adapter_dir"):
                        data["result"]["adapter_dir"] = adapter_dir
                    Path(adapter_dir).parent.mkdir(parents=True, exist_ok=True)
                    if not Path(adapter_dir).exists():
                        Path(adapter_dir).mkdir(parents=True)
                        (Path(adapter_dir) / "adapter_config.json").write_text("{}")
                        (Path(adapter_dir) / LOKR_WEIGHTS_FILENAME).write_bytes(b"weights")
                yield ev_type, data

        with (
            patch(
                "songmaker_cli.jobs.lora_training.pick_worker",
                AsyncMock(return_value=FakeWorker()),
            ),
            patch(
                "songmaker_cli.jobs.lora_training.iterate_task_events",
                async_events,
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
    original_rename = lora_training.os.rename

    def rename_that_fails_the_second_time(source, destination) -> None:
        nonlocal renames
        renames += 1
        if renames == 2:
            raise OSError("the move into place failed")
        original_rename(source, destination)

    monkeypatch.setattr(lora_training.os, "rename", rename_that_fails_the_second_time)


def refuse_the_completion_write(monkeypatch, *, stays_away: bool) -> None:
    """Refuse the write that completes a training; ``stays_away`` refuses every later one too."""
    refused = False
    original = lora_training.update_job_status

    def update_refused_once_completing(session, job_id, update):
        nonlocal refused
        if update.status == JobStatus.COMPLETED or (stays_away and refused):
            refused = True
            raise OperationalError("COMMIT", None, ConnectionError("database away"))
        return original(session, job_id, update)

    monkeypatch.setattr(lora_training, "update_job_status", update_refused_once_completing)
