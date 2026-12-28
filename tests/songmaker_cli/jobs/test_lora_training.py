"""Tests for songmaker_cli.jobs.lora_training.run_lora_training_job.

The worker HTTP bridge is mocked: we stub ``pick_worker`` and
``iterate_task_events`` so the unit test exercises the songmaker-side
orchestration (dataset materialization, DB state transitions, cleanup,
audit) without a real ACE-Step subprocess.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from support.fake_training_worker import (
    FakeTrainingWorkerSettings,
    create_fake_training_worker_app,
)
from support.job_owner import an_owner
from support.lora_training_world import (
    FakeWorker,
    fail_the_adapter_move_into_place,
    give_the_voice_an_adapter,
    patch_worker_calls,
    queued_training_job,
)
from support.object_store import an_object_store
from support.web_app import SettledFakeAsyncRedis
from support.worker_http_peer import LoopbackServer
from support.wrapper_deps import reserved_gpu_hold, settled_fake_redis

from songmaker_acestep_engine.worker_redis import GpuHoldCause
from songmaker_acestep_worker.settings import WorkerSettings
from songmaker_cli.audio_paths import USER_LORAS_DIRNAME
from songmaker_cli.constants import (
    MODEL_AVAILABLE_MODES,
    USER_LORA_DATASET_DIRNAME,
    USER_LORA_OUTPUT_DIRNAME,
    LoraStatus,
)
from songmaker_cli.db.models import AuditLog, Job
from songmaker_cli.db.queries.jobs import get_job
from songmaker_cli.db.queries.loras import get_user_lora, update_user_lora
from songmaker_cli.job_timing import STALE_JOB_THRESHOLDS
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.jobs.lora_training import (
    LoraProgressThrottle,
    cleanup_failed_lora_with_factory,
    reconcile_crashed_loras,
    run_lora_training_job,
    worker_training_started_at,
)
from songmaker_cli.lifecycle import reap_stale_jobs
from songmaker_cli.scheduler import AllWorkersHeld, WorkerProtocolError
from songmaker_cli.settings import Settings
from songmaker_cli.timestamps import utcnow
from songmaker_cli.words import SOURCE_LANGUAGE, message, message_text
from songmaker_cli.worker_liveness import WorkerLiveness

pytestmark = pytest.mark.integration


TEST_SETTINGS = Settings(
    database_url="postgresql://example",
    redis_url="redis://example",
    session_secret="session-secret",
    songmaker_internal_token="internal-token",
)
TEST_LORA_TRAINING_CONFIG = TEST_SETTINGS.lora_training_config


@pytest.fixture(autouse=True)
def lora_training_config(monkeypatch: pytest.MonkeyPatch) -> None:
    job_runner = run_lora_training_job

    async def run_with_test_training_config(*args, **kwargs) -> None:
        kwargs.setdefault("training_config", TEST_LORA_TRAINING_CONFIG)
        await job_runner(*args, **kwargs)

    monkeypatch.setattr("test_lora_training.run_lora_training_job", run_with_test_training_config)


def _run(coro):
    return asyncio.run(coro)


@pytest.mark.parametrize("value", [1, "not-a-timestamp", "2026-09-05T12:00:00"])
def test_worker_training_started_at_rejects_invalid_worker_values(value: object) -> None:
    with pytest.raises(WorkerProtocolError, match="invalid training start time"):
        worker_training_started_at(value)


def test_lora_progress_throttles_until_interval_or_epoch_or_start_changes(
    seeded, db_factory,
) -> None:
    started_at = datetime(2026, 9, 19, 12, tzinfo=timezone.utc)
    now = 0.0
    throttle = LoraProgressThrottle(db_factory, "job-1", seeded["lora_id"], clock=lambda: now)
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        lora.status = LoraStatus.PREPROCESSING
        session.commit()

    reports = [
        (0.0, 0.05, 0, None, True, LoraStatus.PREPROCESSING),
        (1.99, 0.10, 0, None, False, LoraStatus.PREPROCESSING),
        (2.0, 0.15, 0, None, True, LoraStatus.PREPROCESSING),
        (2.1, 0.20, 1, None, True, LoraStatus.TRAINING),
        (2.2, 0.25, 1, started_at, True, LoraStatus.TRAINING),
        (2.3, 0.90, 1, started_at, False, LoraStatus.TRAINING),
        (4.2, 0.80, 1, started_at, True, LoraStatus.TRAINING),
        (4.3, 0.90, 500, started_at, True, LoraStatus.EXPORTING),
        (4.4, 0.95, 500, started_at, False, LoraStatus.EXPORTING),
    ]
    expected = None
    for now, fraction, epoch, start, published, status in reports:
        throttle.report(fraction, epoch, 500, start)
        if published:
            expected = (fraction, epoch, start)
        with db_factory() as session:
            job = get_job(session, "job-1")
            saved_start = (
                job.training_started_at.replace(tzinfo=timezone.utc)
                if job.training_started_at is not None else None
            )
            saved_progress = (job.progress, job.current_epoch, saved_start)
            assert saved_progress == expected
            assert job.train_epochs == 500
            assert job.status == JobStatus.RUNNING
            assert get_user_lora(session, seeded["lora_id"]).status == status


async def _train_on_a_fake_worker(
    seeded, db_factory, tmp_path: Path, internal_token: str, *,
    card_held: bool = False, job_id: str = "job-1", **job_options,
) -> None:
    """Run the seeded training job against the fake ACE-Step worker on a real socket."""
    settings = FakeTrainingWorkerSettings(
        redis_url="redis://unused",
        internal_token=internal_token,
        audio_dir=seeded["audio_dir"],
        output_dir=tmp_path / "worker-output",
        control_plane_url="",
        progress_pause_seconds=0,
    )
    worker_redis = settled_fake_redis()
    if card_held:
        await reserved_gpu_hold(worker_redis, settings.worker_id)
    server = LoopbackServer(create_fake_training_worker_app(settings, redis=worker_redis))
    worker = SimpleNamespace(id=settings.worker_id, base_url=await server.start())
    try:
        with patch(
            "songmaker_cli.jobs.lora_training.pick_worker", AsyncMock(return_value=worker),
        ):
            await run_lora_training_job(
                job_id, seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"], redis=MagicMock(),
                owner=an_owner("o1"), **job_options,
            )
    finally:
        await server.stop()


@pytest.mark.parametrize("model_mode", sorted(MODEL_AVAILABLE_MODES))
def test_a_voice_of_every_model_is_stored_and_trained_against_the_fake_worker(
    seeded, db_factory, tmp_path, internal_token, model_mode,
) -> None:
    with db_factory() as session:
        update_user_lora(session, seeded["lora_id"], model_mode=model_mode)
        session.commit()
    job_id = queued_training_job(seeded, db_factory)

    _run(_train_on_a_fake_worker(
        seeded, db_factory, tmp_path, internal_token, job_id=job_id, target_mode=model_mode,
    ))

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert get_job(session, job_id).status == JobStatus.COMPLETED
        assert lora.status == LoraStatus.READY
        assert lora.model_mode == model_mode
        assert any((seeded["audio_dir"] / lora.storage_path).iterdir())


def test_happy_path_transitions_and_persists(seeded, db_factory, tmp_path, caplog) -> None:
    output_dir = (
        seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"] / seeded["lora_id"]
        / "training_tmp"
    )

    def _create_adapter_dir() -> str:
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / "adapter_config.json").write_text("{}")
        return str(output_dir)

    adapter_src = _create_adapter_dir()

    submitted_requests: list[tuple[str, dict]] = []
    with patch_worker_calls(adapter_src, submitted_requests=submitted_requests):
        _run(
            run_lora_training_job(
                "job-1", seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"], redis=MagicMock(),
                training_config=TEST_LORA_TRAINING_CONFIG, owner=an_owner("o1"),
            )
        )

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.READY
        assert lora.storage_path is not None
        assert lora.storage_path.endswith(f"/{seeded['lora_id']}/{USER_LORA_OUTPUT_DIRNAME}")
        assert lora.error_message is None
        assert lora.completed_at is not None

        job = get_job(session, "job-1")
        assert job.status == JobStatus.COMPLETED
        assert job.owner_id == "o1"
        assert job.current_epoch == 500
        assert job.train_epochs == 500

        audits = (
            session.query(AuditLog)
            .filter_by(
                user_id=seeded["user_id"],
                resource_id=seeded["lora_id"],
            )
            .all()
        )
        actions = [a.detail for a in audits]
        assert any("ready" in d for d in actions)

    final_path = (
        seeded["audio_dir"]
        / USER_LORAS_DIRNAME
        / seeded["user_id"]
        / seeded["lora_id"]
        / USER_LORA_OUTPUT_DIRNAME
    )
    dataset_path = (
        seeded["audio_dir"]
        / USER_LORAS_DIRNAME
        / seeded["user_id"]
        / seeded["lora_id"]
        / USER_LORA_DATASET_DIRNAME
    )
    assert final_path.exists()
    assert not dataset_path.exists()
    assert not any(
        "Failed to remove tmp training dir" in record.message for record in caplog.records
    )
    assert submitted_requests == [
        ("http://fake/gpu_hold/reserve", None),
        ("http://fake/load_model", {"mode": "sft"}),
        (
            "http://fake/tasks/train_lora",
            {
                "mode": "sft",
                "dataset_dir": str(dataset_path),
                "output_dir": str(output_dir),
                "hold_token": "hold-token", "task_id": "job-1",
                **TEST_LORA_TRAINING_CONFIG.payload(),
            },
        ),
    ]


def test_matching_worker_mode_is_recorded_when_training_completes(
    seeded, db_factory,
) -> None:
    output_dir = (
        seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"]
        / seeded["lora_id"] / "training_tmp"
    )

    async def turbo_training_events(*_args, **_kwargs):
        yield (
            "done",
            {"result": {"mode": "turbo", "adapter_dir": "", "num_samples": 3}},
        )

    with patch_worker_calls(str(output_dir), events=turbo_training_events):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(),
                target_mode="turbo",
                training_config=TEST_LORA_TRAINING_CONFIG, owner=an_owner("o1"),
            )
        )

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.READY
        assert lora.model_mode == "turbo"
        assert get_job(session, "job-1").status == JobStatus.COMPLETED


@pytest.mark.parametrize(
    ("worker_mode", "expected_error", "expected_error_type"),
    [
        (
            "turbo",
            "The training used 'turbo' instead of 'sft'. Train the voice again.",
            "lora_mode_mismatch",
        ),
        (
            "unoffered",
            (
                "The training used a model that is not offered: 'unoffered'. Train the voice again."
            ),
            "lora_mode_invalid",
        ),
    ],
)
def test_invalid_worker_completion_mode_fails_without_readying_the_voice(
    seeded,
    db_factory,
    worker_mode: str,
    expected_error: str,
    expected_error_type: str,
) -> None:
    output_dir = (
        seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"]
        / seeded["lora_id"] / "training_tmp"
    )

    async def invalid_mode_events(*_args, **_kwargs):
        yield (
            "done",
            {"result": {"mode": worker_mode, "adapter_dir": "", "num_samples": 3}},
        )

    with patch_worker_calls(str(output_dir), events=invalid_mode_events):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(),
                training_config=TEST_LORA_TRAINING_CONFIG, owner=an_owner("o1"),
            )
        )

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        job = get_job(session, "job-1")
        assert lora.status == LoraStatus.FAILED
        assert lora.model_mode == "sft"
        assert message_text(SOURCE_LANGUAGE, lora.error_message) == expected_error
        assert job.status == JobStatus.FAILED
        assert job.error_message == lora.error_message
        assert job.error_type == expected_error_type
    assert not (
        seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"]
        / seeded["lora_id"] / USER_LORA_OUTPUT_DIRNAME
    ).exists()


def test_lora_training_model_mode_error_types_fit_the_job_column() -> None:
    error_type_column = Job.__table__.c.error_type.type

    assert error_type_column.length == 30
    assert all(
        len(error_type) <= error_type_column.length
        for error_type in ("lora_mode_invalid", "lora_mode_mismatch")
    )


@pytest.fixture
def fake_clock():
    class FakeClock:
        now = datetime(2030, 1, 1, tzinfo=timezone.utc)

        def advance(self, seconds: int) -> None:
            self.now += timedelta(seconds=seconds)

    return FakeClock()


def _heartbeats_on(fake_clock):
    """The job's heartbeats carry the fake clock's time."""
    def touch_heartbeat(db_factory, job_id: str) -> None:
        with db_factory() as session:
            get_job(session, job_id).heartbeat_at = fake_clock.now
            session.commit()

    return patch("songmaker_cli.jobs.lora_training.touch_heartbeat", touch_heartbeat)


def test_a_model_load_of_several_minutes_does_not_get_the_training_reaped(
    seeded, db_factory, fake_clock,
) -> None:
    load_seconds = WorkerSettings.model_fields["acestep_startup_timeout_seconds"].default
    fake_clock.now = utcnow()
    load_ends_at = fake_clock.now + timedelta(seconds=load_seconds)
    reaped_during_the_load: list[int] = []
    real_sleep = asyncio.sleep

    async def pass_time(seconds: float) -> None:
        fake_clock.advance(seconds)
        await real_sleep(0)

    full_queue_bound = STALE_JOB_THRESHOLDS[JobType.LORA_TRAINING].full_queue_bound_seconds(
        TEST_SETTINGS.max_queue_depth,
    )
    with db_factory() as session:
        session.add(Job(
            id="queued-behind", type=JobType.LORA_TRAINING, status=JobStatus.QUEUED,
            started_at=fake_clock.now - timedelta(seconds=full_queue_bound + 1),
        ))
        session.commit()

    async def load_the_model() -> None:
        while fake_clock.now < load_ends_at:
            await real_sleep(0)
        reaped_during_the_load.append(reap_stale_jobs(
            SimpleNamespace(db=db_factory),
            now=fake_clock.now,
            worker_liveness={JobType.LORA_TRAINING: WorkerLiveness.ALIVE},
        ))

    output_dir = (
        seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"]
        / seeded["lora_id"] / "training_tmp"
    )
    with (
        patch_worker_calls(str(output_dir), while_loading=load_the_model),
        _heartbeats_on(fake_clock),
        patch("songmaker_cli.jobs.lora_training.asyncio.sleep", pass_time),
    ):
        _run(run_lora_training_job(
            "job-1", seeded["lora_id"], seeded["user_id"],
            db_factory=db_factory, audio_dir=seeded["audio_dir"], redis=MagicMock(),
            owner=an_owner("o1"),
        ))

    assert reaped_during_the_load == [0]
    with db_factory() as session:
        assert get_job(session, "job-1").status == JobStatus.COMPLETED


def test_training_progress_keeps_a_long_running_lora_alive(
    seeded, db_factory, fake_clock,
) -> None:
    generation_timeout_seconds = TEST_SETTINGS.worker_job_timeout
    assert TEST_LORA_TRAINING_CONFIG.train_epochs == 500
    assert TEST_SETTINGS.lora_training_job_timeout > generation_timeout_seconds

    output_dir = (
        seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"]
        / seeded["lora_id"] / "training_tmp"
    )

    async def progress_for_long_training(*_args, **_kwargs):
        yield ("progress", {"progress": 0.20, "current_epoch": 0, "train_epochs": 500})
        fake_clock.advance(generation_timeout_seconds + 1)
        yield ("progress", {"progress": 0.80, "current_epoch": 400, "train_epochs": 500})
        assert reap_stale_jobs(
            SimpleNamespace(db=db_factory),
            now=fake_clock.now,
            worker_liveness={JobType.LORA_TRAINING: WorkerLiveness.ALIVE},
        ) == 0
        yield (
            "done",
            {"result": {"mode": "sft", "adapter_dir": "", "num_samples": 3}},
        )

    with (
        patch_worker_calls(str(output_dir), events=progress_for_long_training),
        _heartbeats_on(fake_clock),
    ):
        _run(run_lora_training_job(
            "job-1", seeded["lora_id"], seeded["user_id"],
            db_factory=db_factory,
            audio_dir=seeded["audio_dir"],
            redis=MagicMock(),
            training_config=TEST_LORA_TRAINING_CONFIG, owner=an_owner("o1"),
        ))

    with db_factory() as session:
        assert get_user_lora(session, seeded["lora_id"]).status == LoraStatus.READY
        assert get_job(session, "job-1").status == JobStatus.COMPLETED


def test_dataset_materialization_writes_files(seeded, db_factory, tmp_path) -> None:
    from songmaker_cli.jobs.lora_training import materialize_dataset

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        samples = list(lora.samples)

    dataset_dir = materialize_dataset(
        audio_dir=seeded["audio_dir"],
        user_id=seeded["user_id"],
        lora_id=seeded["lora_id"],
        samples=samples,
    )
    for sid in seeded["sample_ids"]:
        assert (dataset_dir / f"{sid}.wav").exists()
        caption = (dataset_dir / f"{sid}.caption.txt").read_text()
        lyrics = (dataset_dir / f"{sid}.lyrics.txt").read_text()
        assert "caption" in caption
        assert "lyrics" in lyrics


def test_missing_sample_audio_raises_and_marks_failed(
    seeded,
    db_factory,
) -> None:
    sample_path = seeded["audio_dir"] / (
        f"{USER_LORAS_DIRNAME}/{seeded['user_id']}/{seeded['lora_id']}/samples/sample-a.wav"
    )
    sample_path.unlink()

    _run(
        run_lora_training_job(
            "job-1",
            seeded["lora_id"],
            seeded["user_id"],
            db_factory=db_factory,
            audio_dir=seeded["audio_dir"],
            redis=MagicMock(), owner=an_owner("o1"),
        )
    )
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.FAILED
        assert lora.error_message is not None


def test_worker_training_failure_keeps_a_training_specific_reason(
    seeded, db_factory, tmp_path
) -> None:
    async def failed_training_events(*args, **kwargs):
        yield ("error", {"error": "fake worker training failure"})

    with patch_worker_calls(str(tmp_path / "adapter"), events=failed_training_events):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        job = get_job(session, "job-1")
        assert lora.status == LoraStatus.FAILED
        assert lora.error_message == message["voiceFailure.workerTrainingFailed"]()
        assert job.status == JobStatus.FAILED
        assert job.error_message == message["voiceFailure.workerTrainingFailed"]()


def _worker_answers_error(error_kind: str):
    async def events(*_args, **_kwargs):
        yield ("error", {"error": "the worker's account", "error_kind": error_kind})

    return events


_NO_MEMORY = ("voiceFailure.gpuOutOfMemory", {"model": "SFT"}, "gpu_out_of_memory")


@pytest.mark.parametrize(
    ("worker", "named"),
    [
        pytest.param(
            {"events": _worker_answers_error("gpu_out_of_memory")},
            _NO_MEMORY,
            id="out-of-memory-in-the-training",
        ),
        pytest.param(
            {"events": _worker_answers_error("samples_not_prepared")},
            ("voiceFailure.samplesNotPrepared", {}, "samples_not_prepared"),
            id="lost-recording",
        ),
        pytest.param(
            {"load_model_refusal": (409, "Cannot fit 12.0GB within the 24.0GB budget")},
            _NO_MEMORY,
            id="no-room-for-the-model",
        ),
        pytest.param(
            {"load_model_refusal": (502, "ACE-Step subprocess exited: CUDA out of memory")},
            _NO_MEMORY,
            id="out-of-memory-at-the-model-start",
        ),
        pytest.param(
            {"load_model_refusal": (502, "ACE-Step subprocess exited: no such checkpoint")},
            ("voiceFailure.modelNotStarted", {"model": "SFT"}, "model_not_started"),
            id="model-not-started",
        ),
    ],
)
def test_a_training_failure_songmaker_can_name_is_said_on_the_voice_and_the_job(
    seeded, db_factory, tmp_path, worker: dict, named: tuple[str, dict, str]
) -> None:
    key, gaps, error_type = named

    with patch_worker_calls(str(tmp_path / "adapter"), **worker):
        _run(
            run_lora_training_job(
                "job-1", seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        job = get_job(session, "job-1")
        assert lora.status == LoraStatus.FAILED
        assert job.status == JobStatus.FAILED
        assert job.error_type == error_type
        for said in (lora.error_message, job.error_message):
            assert said == {"key": key, "values": gaps}


async def _events_without_weights(*_args, **_kwargs):
    yield ("done", {"result": {"mode": "sft", "adapter_dir": "", "num_samples": 3}})


async def _events_of_a_cancelled_training(*_args, **_kwargs):
    raise asyncio.CancelledError
    yield  # unreachable


@pytest.mark.parametrize(
    ("worker", "breaks_the_swap", "key"),
    [
        pytest.param(
            {"events": _worker_answers_error("gpu_out_of_memory")},
            False,
            "voiceFailure.gpuOutOfMemory",
            id="out-of-memory",
        ),
        pytest.param(
            {"load_model_refusal": (502, "no such checkpoint")},
            False,
            "voiceFailure.modelNotStarted",
            id="model-not-started",
        ),
        pytest.param(
            {"events": _events_of_a_cancelled_training},
            False,
            "voiceFailure.cancelled",
            id="cancelled-or-timed-out",
        ),
        pytest.param({}, True, "jobFailure.unexpected", id="interrupted-adapter-swap"),
    ],
)
def test_a_failed_retraining_leaves_the_voice_ready_with_its_old_model_and_says_why(
    seeded, db_factory, monkeypatch, worker: dict, breaks_the_swap: bool, key: str
) -> None:
    final_dir = give_the_voice_an_adapter(db_factory, seeded)
    temporary_dir = final_dir.with_name("training_tmp")
    if breaks_the_swap:
        fail_the_adapter_move_into_place(monkeypatch)

    with patch_worker_calls(str(temporary_dir), **worker), suppress(asyncio.CancelledError):
        _run(
            run_lora_training_job(
                "job-1", seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )
    reconcile_crashed_loras(db_factory, seeded["audio_dir"], an_object_store())

    assert (final_dir / "adapter.txt").read_text() == "old"
    assert not final_dir.with_name(f"{final_dir.name}.previous").exists()
    assert not temporary_dir.exists()
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        job = get_job(session, "job-1")
        assert lora.status == LoraStatus.READY
        assert lora.model_mode == "turbo"
        assert lora.error_message["key"] == key
        assert job.status == JobStatus.FAILED
        assert job.error_message == lora.error_message


def test_a_retraining_that_hands_over_no_weights_keeps_the_old_adapter(
    seeded, db_factory
) -> None:
    final_dir = give_the_voice_an_adapter(db_factory, seeded)
    temporary_dir = final_dir.with_name("training_tmp")

    async def events(*_args, **_kwargs):
        temporary_dir.mkdir()
        async for event in _events_without_weights():
            yield event

    with patch_worker_calls(str(temporary_dir), events=events):
        _run(
            run_lora_training_job(
                "job-1", seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )

    assert (final_dir / "adapter.txt").read_text() == "old"
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.READY
        assert lora.error_message is not None
        assert get_job(session, "job-1").status == JobStatus.FAILED


@pytest.mark.parametrize(
    "stays_away", [False, True], ids=["back-for-the-failure", "away-until-reconciled"],
)
def test_a_retrained_voice_whose_last_database_write_fails_names_its_new_adapters_model(
    seeded, db_factory, session_commit_failure, stays_away: bool
) -> None:
    final_dir = give_the_voice_an_adapter(db_factory, seeded)
    refused = {JobStatus.COMPLETED, JobStatus.FAILED} if stays_away else {JobStatus.COMPLETED}

    with (
        patch_worker_calls(str(final_dir.with_name("training_tmp"))),
        session_commit_failure(
            db_factory, when=lambda session: get_job(session, "job-1").status in refused,
        ),
        suppress(RuntimeError),
    ):
        _run(
            run_lora_training_job(
                "job-1", seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )
    if stays_away:
        with db_factory() as session:
            get_job(session, "job-1").status = JobStatus.FAILED
            session.commit()
    reconcile_crashed_loras(db_factory, seeded["audio_dir"], an_object_store())

    assert (final_dir / "adapter_config.json").exists()
    assert not (final_dir / "adapter.txt").exists()
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.READY
        assert lora.model_mode == "sft"
        assert lora.error_message is None


@pytest.mark.parametrize("swap_interrupted", [False, True], ids=["mid-training", "mid-swap"])
def test_reconciliation_keeps_a_voice_that_sang_before_ready_and_says_the_retraining_failed(
    seeded, db_factory, swap_interrupted: bool
) -> None:
    final_dir = give_the_voice_an_adapter(db_factory, seeded)
    previous_dir = final_dir.with_name(f"{final_dir.name}.previous")
    if swap_interrupted:
        final_dir.rename(previous_dir)
    with db_factory() as session:
        get_user_lora(session, seeded["lora_id"]).status = LoraStatus.TRAINING
        get_job(session, "job-1").status = JobStatus.FAILED
        session.commit()

    assert reconcile_crashed_loras(db_factory, seeded["audio_dir"], an_object_store()) == 1

    assert (final_dir / "adapter.txt").read_text() == "old"
    assert not previous_dir.exists()
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.READY
        assert lora.model_mode == "turbo"
        assert lora.error_message == message["voiceFailure.crashed"]()


def test_cancellation_triggers_cleanup(seeded, db_factory) -> None:
    @contextmanager
    def patches():
        submit = AsyncMock()
        response = MagicMock()
        response.raise_for_status = MagicMock()

        async def post(url, **kwargs):
            response.json = MagicMock(
                return_value={"token": "hold-token"}
                if url.endswith("/gpu_hold/reserve")
                else {"task_id": "t-1"},
            )
            return response

        submit.post = AsyncMock(side_effect=post)
        submit.__aenter__ = AsyncMock(return_value=submit)
        submit.__aexit__ = AsyncMock(return_value=None)
        with (
            patch(
                "songmaker_cli.jobs.lora_training.pick_worker",
                AsyncMock(return_value=FakeWorker()),
            ),
            patch(
                "songmaker_cli.jobs.lora_training.iterate_task_events",
                _events_of_a_cancelled_training,
            ),
            patch("httpx.AsyncClient", return_value=submit),
        ):
            yield

    with db_factory() as session:
        get_job(session, "job-1").queue_reason_message = message["jobWait.voiceTraining"]()
        session.commit()

    with patches():
        training = run_lora_training_job(
            "job-1",
            seeded["lora_id"],
            seeded["user_id"],
            db_factory=db_factory,
            audio_dir=seeded["audio_dir"],
            redis=MagicMock(), owner=an_owner("o1"),
        )
        with pytest.raises(asyncio.CancelledError):
            _run(training)

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.FAILED
        assert lora.error_message == message["voiceFailure.cancelled"]()
        job = get_job(session, "job-1")
        assert job.error_message == message["voiceFailure.cancelled"]()
        assert job.queue_reason_message is None


def test_path_traversal_in_adapter_dir_rejected(seeded, db_factory) -> None:
    malicious = "/etc/passwd"
    with patch_worker_calls(malicious):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.error_message == message["jobFailure.internal"]()
        assert lora.status == LoraStatus.FAILED


def test_cleanup_failed_lora_removes_dirs(seeded, db_factory) -> None:
    audio_dir = seeded["audio_dir"]
    lora_root = audio_dir / USER_LORAS_DIRNAME / seeded["user_id"] / seeded["lora_id"]
    (lora_root / USER_LORA_DATASET_DIRNAME).mkdir(parents=True, exist_ok=True)
    (lora_root / USER_LORA_OUTPUT_DIRNAME).mkdir(parents=True, exist_ok=True)
    (lora_root / "training_tmp").mkdir(parents=True, exist_ok=True)
    (lora_root / USER_LORA_DATASET_DIRNAME / "stub.txt").write_text("x")

    cleanup_failed_lora_with_factory(
        lora_id=seeded["lora_id"],
        user_id=seeded["user_id"],
        audio_dir=audio_dir,
        db_factory=db_factory,
        error_message=message["voiceFailure.recorded"](cause="testing"),
        job_id="job-1",
        error_type="lora_training_error",
    )
    assert not (lora_root / USER_LORA_DATASET_DIRNAME).exists()
    assert (lora_root / USER_LORA_OUTPUT_DIRNAME).exists()
    assert not (lora_root / "training_tmp").exists()

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.FAILED
        assert message_text(SOURCE_LANGUAGE, lora.error_message) == "testing"
        audit = session.query(AuditLog).filter_by(resource_id=seeded["lora_id"]).all()
        assert [a.detail for a in audit if "failed" in (a.detail or "")] == ["failed: testing"]


@pytest.mark.parametrize(
    ("crash_point", "reconciled_count"),
    [
        ("after_first_rename", 1),
        ("after_second_rename", 1),
        ("after_previous_cleanup", 1),
        ("after_record_clear", 0),
    ],
)
def test_reconcile_crashed_lora_preserves_an_adapter_after_adoption_crash(
    seeded, db_factory, monkeypatch, crash_point: str, reconciled_count: int
) -> None:
    from songmaker_cli.jobs import lora_training
    lora_root = seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"] / seeded["lora_id"]
    final_dir = lora_root / USER_LORA_OUTPUT_DIRNAME
    previous_dir = final_dir.with_name(f"{final_dir.name}.previous")
    final_dir.mkdir(parents=True)
    (final_dir / "adapter.txt").write_text("old")
    temporary_dir = lora_root / "training_tmp"

    def crash_after_call(owner, name: str, nth_call: int, path: Path | None = None) -> None:
        original = getattr(owner, name)
        calls = 0

        def crashing(*args, **kwargs) -> None:
            nonlocal calls
            original(*args, **kwargs)
            if path is None or Path(args[0]) == path:
                calls += 1
                if calls == nth_call:
                    raise SystemExit("simulated process crash")

        monkeypatch.setattr(owner, name, crashing)

    crash_targets = {
        "after_first_rename": (lora_training.os, "rename", 1),
        "after_second_rename": (lora_training.os, "rename", 2),
        "after_previous_cleanup": (lora_training.shutil, "rmtree", 1, previous_dir),
        "after_record_clear": (lora_training, "clear_completed_training_model_mode", 1),
    }
    crash_after_call(*crash_targets[crash_point])

    async def turbo_training_events(*_args, **_kwargs):
        yield ("done", {"result": {"mode": "turbo", "adapter_dir": "", "num_samples": 3}})

    with patch_worker_calls(str(temporary_dir), events=turbo_training_events):
        training = run_lora_training_job(
            "job-1",
            seeded["lora_id"],
            seeded["user_id"],
            db_factory=db_factory,
            audio_dir=seeded["audio_dir"],
            redis=MagicMock(),
            target_mode="turbo", owner=an_owner("o1"),
        )
        with pytest.raises(SystemExit, match="simulated process crash"):
            _run(training)

    with db_factory() as session:
        get_job(session, "job-1").status = JobStatus.FAILED
        session.commit()

    reconciled = reconcile_crashed_loras(db_factory, seeded["audio_dir"], an_object_store())
    assert reconciled == reconciled_count
    assert (final_dir / "adapter_config.json").exists()
    assert not previous_dir.exists()
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.READY
        assert lora.model_mode == "turbo"


def test_reconcile_ignores_a_stale_completion_mode_during_a_retrain_crash(
    seeded, db_factory, monkeypatch, caplog,
) -> None:
    from songmaker_cli.jobs import lora_training

    lora_root = seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"] / seeded["lora_id"]
    final_dir = lora_root / USER_LORA_OUTPUT_DIRNAME
    final_dir.mkdir(parents=True)
    (final_dir / "adapter_config.json").write_text("{}")
    lora_training.record_completed_training_model_mode(
        seeded["audio_dir"],
        seeded["user_id"],
        seeded["lora_id"],
        "job-1",
        "turbo",
    )

    with db_factory() as session:
        get_job(session, "job-1").status = JobStatus.FAILED
        session.commit()

    original_clear = lora_training.clear_completed_training_model_mode
    original_cleanup = lora_training.cleanup_failed_lora_paths
    monkeypatch.setattr(lora_training, "clear_completed_training_model_mode", lambda *_args: None)
    monkeypatch.setattr(lora_training, "cleanup_failed_lora_paths", lambda *_args: True)
    assert reconcile_crashed_loras(db_factory, seeded["audio_dir"], an_object_store()) == 1
    monkeypatch.setattr(lora_training, "clear_completed_training_model_mode", original_clear)
    monkeypatch.setattr(lora_training, "cleanup_failed_lora_paths", original_cleanup)

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        lora.status = LoraStatus.QUEUED
        lora.training_job_id = "job-2"
        session.add(Job(id="job-2", type=JobType.LORA_TRAINING, status=JobStatus.FAILED))
        session.commit()

    temporary_dir = lora_root / "training_tmp"
    temporary_dir.mkdir()
    (temporary_dir / "partial-adapter").write_text("incomplete")

    assert reconcile_crashed_loras(db_factory, seeded["audio_dir"], an_object_store()) == 1

    assert (final_dir / "adapter_config.json").exists()
    assert not (final_dir / "partial-adapter").exists()
    assert not temporary_dir.exists()
    assert not lora_training.completed_training_mode_path(
        seeded["audio_dir"], seeded["user_id"], seeded["lora_id"],
    ).exists()
    assert "lora_training_mode_record.stale" in caplog.text
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.READY
        assert lora.model_mode == "turbo"


def test_adoption_stays_ready_when_previous_cleanup_fails(
    seeded,
    db_factory,
    monkeypatch,
    caplog,
) -> None:
    from songmaker_cli.jobs import lora_training

    lora_root = seeded["audio_dir"] / USER_LORAS_DIRNAME / seeded["user_id"] / seeded["lora_id"]
    final_dir = lora_root / USER_LORA_OUTPUT_DIRNAME
    previous_dir = final_dir.with_name(f"{final_dir.name}.previous")
    final_dir.mkdir(parents=True)
    (final_dir / "adapter.txt").write_text("old")
    temporary_dir = lora_root / "training_tmp"
    original_rmtree = lora_training.shutil.rmtree

    def fail_to_remove_previous(path, *args, **kwargs) -> None:
        if Path(path) == previous_dir:
            raise OSError("simulated cleanup failure")
        original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(lora_training.shutil, "rmtree", fail_to_remove_previous)

    with patch_worker_calls(str(temporary_dir)):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )

    assert (final_dir / "adapter_config.json").exists()
    assert previous_dir.exists()
    assert "lora_adapter.remove_failed" in caplog.text
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.READY


def test_deleted_lora_rejected(seeded, db_factory) -> None:
    from datetime import datetime, timezone

    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"], include_deleted_rows=True)
        lora.deleted_at = datetime.now(timezone.utc)
        session.commit()

    _run(
        run_lora_training_job(
            "job-1",
            seeded["lora_id"],
            seeded["user_id"],
            db_factory=db_factory,
            audio_dir=seeded["audio_dir"],
            redis=MagicMock(), owner=an_owner("o1"),
        )
    )
    with db_factory() as session:
        job = get_job(session, "job-1")
        assert job.status == JobStatus.FAILED
        assert job.error_message == message["voiceFailure.deleted"]()


def test_missing_lora_fails_job(seeded, db_factory) -> None:
    _run(
        run_lora_training_job(
            "job-1",
            "does-not-exist",
            seeded["user_id"],
            db_factory=db_factory,
            audio_dir=seeded["audio_dir"],
            redis=MagicMock(), owner=an_owner("o1"),
        )
    )
    with db_factory() as session:
        job = get_job(session, "job-1")
        assert job.status == JobStatus.FAILED


def test_no_capacity_marks_failed(seeded, db_factory) -> None:
    from songmaker_cli.scheduler import NoCapacityError

    with patch(
        "songmaker_cli.jobs.lora_training.pick_worker",
        AsyncMock(side_effect=NoCapacityError("no workers")),
    ):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )
    with db_factory() as session:
        lora = get_user_lora(session, seeded["lora_id"])
        assert lora.status == LoraStatus.FAILED
        job = get_job(session, "job-1")
        assert job.status == JobStatus.FAILED


def _queued_since(db_factory, seconds_ago: float) -> None:
    with db_factory() as session:
        get_job(session, "job-1").started_at = utcnow() - timedelta(seconds=seconds_ago)
        session.commit()


def _run_seeded_training(seeded, db_factory) -> None:
    _run(run_lora_training_job(
        "job-1", seeded["lora_id"], seeded["user_id"],
        db_factory=db_factory, audio_dir=seeded["audio_dir"], redis=MagicMock(),
        owner=an_owner("o1"),
    ))


_DRAIN_SECONDS = STALE_JOB_THRESHOLDS[JobType.LORA_TRAINING].queued_seconds


def _another_training(
    status: JobStatus, *, held_the_card: bool, ended_seconds_ago: float | None = None,
) -> dict:
    """The columns of a second training's row."""
    return {
        "status": status,
        "train_epochs": TEST_LORA_TRAINING_CONFIG.train_epochs if held_the_card else None,
        "completed_at": (
            None if ended_seconds_ago is None
            else utcnow() - timedelta(seconds=ended_seconds_ago)
        ),
    }


@pytest.mark.parametrize(
    ("worker_busy", "another_training", "expected_status"),
    [
        (False, None, JobStatus.FAILED),
        (True, None, JobStatus.FAILED),
        (
            False,
            partial(
                _another_training, JobStatus.COMPLETED,
                held_the_card=True, ended_seconds_ago=_DRAIN_SECONDS + 1,
            ),
            JobStatus.FAILED,
        ),
        (
            False,
            partial(
                _another_training, JobStatus.COMPLETED,
                held_the_card=True, ended_seconds_ago=1,
            ),
            JobStatus.QUEUED,
        ),
        (
            False,
            partial(
                _another_training, JobStatus.CANCELLED,
                held_the_card=False, ended_seconds_ago=1,
            ),
            JobStatus.FAILED,
        ),
        (False, partial(_another_training, JobStatus.RUNNING, held_the_card=True),
         JobStatus.QUEUED),
        (False, partial(_another_training, JobStatus.RUNNING, held_the_card=False),
         JobStatus.FAILED),
    ],
    ids=[
        "a waiting generation",
        "a worker busy generating",
        "a training ended long ago",
        "a training just ended",
        "a training cancelled while it waited",
        "another training holds the card",
        "another training only asks for the card",
    ],
)
def test_a_wait_for_generations_is_bounded_from_the_last_training_end(
    seeded, db_factory, tmp_path, internal_token, worker_busy, another_training, expected_status,
) -> None:
    _queued_since(db_factory, _DRAIN_SECONDS * 20)
    with db_factory() as session:
        if not worker_busy:
            session.add(Job(id="generation", type=JobType.GENERATE, status=JobStatus.QUEUED))
        if another_training is not None:
            session.add(Job(
                id="other-training", type=JobType.LORA_TRAINING, **another_training(),
            ))
        session.commit()
    _run(_train_on_a_fake_worker(
        seeded, db_factory, tmp_path, internal_token, card_held=worker_busy,
    ))

    with db_factory() as session:
        job = get_job(session, "job-1")
        lora = get_user_lora(session, seeded["lora_id"])
        assert job.status == expected_status
        if expected_status == JobStatus.FAILED:
            assert job.error_message == message["voiceFailure.drainTimeout"]()
            assert lora.error_message == message["voiceFailure.drainTimeout"]()
        else:
            assert job.queue_reason_message == message["jobWait.queuedGenerations"]()
            assert lora.status == LoraStatus.QUEUED


@pytest.mark.parametrize(
    ("cause", "wait_reason"),
    [
        (GpuHoldCause.LIVE, "jobWait.voiceTraining"),
        (GpuHoldCause.UNSETTLED, "jobWait.gpuStateUnsettled"),
    ],
    ids=["a training holds the card", "the card's hold is unsettled"],
)
def test_a_training_waits_behind_a_running_one_however_long_it_takes(
    seeded, db_factory, cause, wait_reason,
) -> None:
    _queued_since(db_factory, TEST_SETTINGS.lora_training_job_timeout * 20)

    with patch(
        "songmaker_cli.jobs.lora_training.pick_worker",
        AsyncMock(side_effect=AllWorkersHeld("held", cause)),
    ):
        _run_seeded_training(seeded, db_factory)

    with db_factory() as session:
        job = get_job(session, "job-1")
        assert job.status == JobStatus.QUEUED
        assert job.run_after > utcnow()
        assert job.queue_reason_message == message[wait_reason]()
        assert get_user_lora(session, seeded["lora_id"]).status == LoraStatus.QUEUED
    dataset_dir = (
        seeded["audio_dir"]
        / USER_LORAS_DIRNAME
        / seeded["user_id"]
        / seeded["lora_id"]
        / USER_LORA_DATASET_DIRNAME
    )
    assert not dataset_dir.exists()


@pytest.mark.parametrize("generation_status", [JobStatus.QUEUED, JobStatus.RUNNING])
def test_a_generation_that_has_not_started_a_take_defers_lora_before_running(
    seeded, db_factory, generation_status,
) -> None:
    from songmaker_cli.job_types import JobFunction

    with db_factory() as session:
        session.add(
            Job(id="generation-waiting", type=JobFunction.GENERATE, status=generation_status)
        )
        session.commit()

    redis = MagicMock()
    materialize = MagicMock()
    with (
        patch(
            "songmaker_cli.jobs.lora_training.pick_worker",
            AsyncMock(return_value=FakeWorker()),
        ),
        patch("songmaker_cli.jobs.lora_training.materialize_dataset", materialize),
    ):
        _run(
            run_lora_training_job(
                "job-1", seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"], redis=redis,
                owner=an_owner("o1"),
            )
        )

    materialize.assert_not_called()
    with db_factory() as session:
        job = get_job(session, "job-1")
        assert job.status == JobStatus.QUEUED
        assert job.queue_reason_message == message["jobWait.queuedGenerations"]()
        assert get_user_lora(session, seeded["lora_id"]).status == LoraStatus.QUEUED


def test_lora_defer_passes_do_not_sleep_in_their_place(seeded, db_factory) -> None:
    async def exercise() -> None:
        redis = MagicMock()
        materialize = MagicMock()
        with (
            patch(
                "songmaker_cli.jobs.lora_training.reserve_lora_worker",
                AsyncMock(side_effect=AllWorkersHeld("held")),
            ),
            patch("songmaker_cli.jobs.lora_training.materialize_dataset", materialize),
            patch(
                "songmaker_cli.jobs.lora_training.asyncio.sleep",
                AsyncMock(side_effect=AssertionError("defer must not sleep in its place")),
            ),
        ):
            for _ in range(1100):
                await run_lora_training_job(
                    "job-1", seeded["lora_id"], seeded["user_id"],
                    db_factory=db_factory, audio_dir=seeded["audio_dir"], redis=redis,
                    owner=an_owner("o1"),
                )

        materialize.assert_not_called()
        with db_factory() as session:
            assert get_job(session, "job-1").status == JobStatus.QUEUED

    _run(exercise())


def test_renewal_failure_cancels_materialization_and_releases_the_hold(seeded, db_factory) -> None:
    materialization_started = asyncio.Event()
    materialization_cancelled = asyncio.Event()

    async def slow_materialization(*args, **kwargs):
        materialization_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            materialization_cancelled.set()

    async def failed_renewal(*args, **kwargs):
        await materialization_started.wait()
        raise RuntimeError("hold renewal failed")

    release = AsyncMock()
    with (
        patch(
            "songmaker_cli.jobs.lora_training.reserve_lora_worker",
            AsyncMock(return_value=(FakeWorker(), "hold-token")),
        ),
        patch("songmaker_cli.jobs.lora_training.renew_lora_hold", failed_renewal),
        patch("songmaker_cli.jobs.lora_training.asyncio.to_thread", slow_materialization),
        patch("songmaker_cli.jobs.lora_training.release_lora_hold", release),
    ):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )

    assert materialization_cancelled.is_set()
    release.assert_awaited_once()
    with db_factory() as session:
        assert get_job(session, "job-1").status == JobStatus.FAILED


def test_lora_renews_repeatedly_while_model_load_outlasts_the_hold_ttl(tmp_path: Path) -> None:
    from songmaker_cli.jobs.lora_training import (
        WorkerHandle,
        pick_and_call_worker,
        renew_lora_hold,
    )

    async def exercise() -> int:
        real_sleep = asyncio.sleep
        renewals = 0
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json = MagicMock(return_value={"task_id": "task-1"})
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)

        async def post(url, **kwargs):
            nonlocal renewals

            if url.endswith("/gpu_hold/renew"):
                renewals += 1
                return response
            if url.endswith("/load_model"):
                while renewals < 4:
                    await asyncio.sleep(0)
                return response
            return response

        client.post = AsyncMock(side_effect=post)

        async def events(*args, **kwargs):
            yield ("done", {"result": {"mode": "sft", "adapter_dir": str(tmp_path / "adapter")}})

        async def immediate_sleep(*args, **kwargs) -> None:
            await real_sleep(0)

        worker = WorkerHandle(base_url="http://fake", id="w0")
        renew_task = asyncio.create_task(renew_lora_hold(worker, "hold-token", lambda: None))
        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("songmaker_cli.jobs.lora_training.iterate_task_events", events),
            patch("songmaker_cli.jobs.lora_training.asyncio.sleep", immediate_sleep),
        ):
            await pick_and_call_worker(
                target_mode="sft",
                request_payload={},
                worker=worker,
                hold_token="hold-token",
                renew_task=renew_task,
                on_progress=lambda _fraction, _current_epoch, _train_epochs, _started_at: None,
                on_heartbeat=lambda: None,
            )
        return renewals

    assert _run(exercise()) >= 4


def test_lora_worker_progress_requires_training_epochs() -> None:
    from songmaker_cli.jobs.lora_training import WorkerHandle, pick_and_call_worker

    async def exercise() -> None:
        renew_task = asyncio.create_task(asyncio.Event().wait())
        response = MagicMock()
        response.raise_for_status = MagicMock()
        response.json.return_value = {"task_id": "task-1"}
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(return_value=response)

        async def events(*_args, **_kwargs):
            yield ("progress", {"progress": 0.5})

        worker = WorkerHandle(base_url="http://fake", id="w0")
        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("songmaker_cli.jobs.lora_training.iterate_task_events", events),
        ):
            with pytest.raises(WorkerProtocolError, match="invalid training epoch fields"):
                await pick_and_call_worker(
                    target_mode="sft",
                    request_payload={},
                    worker=worker,
                    hold_token="hold-token",
                    renew_task=renew_task,
                    on_progress=lambda _fraction, _current_epoch, _train_epochs, _started_at: None,
                    on_heartbeat=lambda: None,
                )

        assert renew_task.cancelled()

    _run(exercise())


def test_lora_starts_hold_renewal_before_marking_the_job_running(seeded, db_factory) -> None:
    renewal_started = asyncio.Event()

    async def renewal(*args, **kwargs) -> None:
        renewal_started.set()
        await asyncio.Event().wait()

    from songmaker_cli.jobs import lora_training

    update_job = lora_training.update_job

    def checked_update_job(*args, **kwargs) -> None:
        if kwargs.get("owner") is not None:
            assert renewal_started.is_set()
        update_job(*args, **kwargs)

    with (
        patch(
            "songmaker_cli.jobs.lora_training.reserve_lora_worker",
            AsyncMock(return_value=(FakeWorker(), "hold-token")),
        ),
        patch("songmaker_cli.jobs.lora_training.renew_lora_hold", renewal),
        patch("songmaker_cli.jobs.lora_training.update_job", checked_update_job),
        patch(
            "songmaker_cli.jobs.lora_training.materialize_dataset",
            side_effect=RuntimeError("dataset setup failed"),
        ),
        patch("songmaker_cli.jobs.lora_training.release_lora_hold", AsyncMock()),
    ):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )


def test_running_update_failure_releases_the_new_lora_hold(seeded, db_factory) -> None:
    renew_task: asyncio.Task[None] | None = None

    async def start_renewal(*args, **kwargs) -> asyncio.Task[None]:
        nonlocal renew_task

        renew_task = asyncio.create_task(asyncio.Event().wait())
        return renew_task

    from songmaker_cli.jobs import lora_training

    update_job = lora_training.update_job

    def fail_first_running_update(*args, **kwargs) -> None:
        if kwargs.get("owner") is not None:
            raise RuntimeError("running update failed")
        update_job(*args, **kwargs)

    release = AsyncMock()
    with (
        patch(
            "songmaker_cli.jobs.lora_training.reserve_lora_worker",
            AsyncMock(return_value=(FakeWorker(), "hold-token")),
        ),
        patch("songmaker_cli.jobs.lora_training.start_lora_hold_renewal", start_renewal),
        patch("songmaker_cli.jobs.lora_training.update_job", fail_first_running_update),
        patch("songmaker_cli.jobs.lora_training.release_lora_hold", release),
    ):
        _run(
            run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=MagicMock(), owner=an_owner("o1"),
            )
        )

    release.assert_awaited_once()
    assert renew_task is not None
    assert renew_task.cancelled()


def test_post_materialization_failure_releases_the_hold_and_stops_renewal(
    seeded, db_factory
) -> None:
    from songmaker_acestep_worker.heartbeat import release_gpu_hold, reserve_gpu_hold

    async def exercise() -> None:
        from songmaker_cli.jobs.lora_training import update_user_lora

        redis = SettledFakeAsyncRedis()
        hold_token = await reserved_gpu_hold(redis, "w0")
        renew_task = asyncio.create_task(asyncio.Event().wait())

        async def start_renewal(*_args, **_kwargs) -> asyncio.Task[None]:
            return renew_task

        async def release_hold(*_args, **_kwargs) -> None:
            assert await release_gpu_hold(redis, "w0", hold_token)

        def fail_preprocessing(session, *args, **kwargs) -> None:
            if kwargs.get("status") == LoraStatus.PREPROCESSING:
                raise RuntimeError("preprocessing update failed")
            update_user_lora(session, *args, **kwargs)

        with (
            patch(
                "songmaker_cli.jobs.lora_training.reserve_lora_worker",
                AsyncMock(return_value=(FakeWorker(), hold_token)),
            ),
            patch("songmaker_cli.jobs.lora_training.start_lora_hold_renewal", start_renewal),
            patch(
                "songmaker_cli.jobs.lora_training.materialize_dataset",
                return_value=seeded["audio_dir"],
            ),
            patch(
                "songmaker_cli.jobs.lora_training.update_user_lora",
                fail_preprocessing,
            ),
            patch("songmaker_cli.jobs.lora_training.release_lora_hold", release_hold),
        ):
            await run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=redis, owner=an_owner("o1"),
            )

        assert renew_task.cancelled()
        assert await reserve_gpu_hold(redis, "w0")

    _run(exercise())


def test_post_materialization_cancellation_releases_the_hold_and_stops_renewal(
    seeded, db_factory
) -> None:
    from songmaker_acestep_worker.heartbeat import release_gpu_hold, reserve_gpu_hold

    async def exercise() -> None:
        from songmaker_cli.jobs.lora_training import update_user_lora

        redis = SettledFakeAsyncRedis()
        hold_token = await reserved_gpu_hold(redis, "w0")
        renew_task = asyncio.create_task(asyncio.Event().wait())

        async def start_renewal(*_args, **_kwargs) -> asyncio.Task[None]:
            return renew_task

        async def release_hold(*_args, **_kwargs) -> None:
            assert await release_gpu_hold(redis, "w0", hold_token)

        def cancel_preprocessing(session, *args, **kwargs) -> None:
            if kwargs.get("status") == LoraStatus.PREPROCESSING:
                raise asyncio.CancelledError()
            update_user_lora(session, *args, **kwargs)

        with (
            patch(
                "songmaker_cli.jobs.lora_training.reserve_lora_worker",
                AsyncMock(return_value=(FakeWorker(), hold_token)),
            ),
            patch("songmaker_cli.jobs.lora_training.start_lora_hold_renewal", start_renewal),
            patch(
                "songmaker_cli.jobs.lora_training.materialize_dataset",
                return_value=seeded["audio_dir"],
            ),
            patch("songmaker_cli.jobs.lora_training.update_user_lora", cancel_preprocessing),
            patch("songmaker_cli.jobs.lora_training.release_lora_hold", release_hold),
        ):
            training = run_lora_training_job(
                "job-1",
                seeded["lora_id"],
                seeded["user_id"],
                db_factory=db_factory,
                audio_dir=seeded["audio_dir"],
                redis=redis, owner=an_owner("o1"),
            )
            with pytest.raises(asyncio.CancelledError):
                await training

        assert renew_task.cancelled()
        assert await reserve_gpu_hold(redis, "w0")

    _run(exercise())


def test_lora_releases_its_hold_when_running_cannot_be_applied(seeded, db_factory) -> None:
    renew_task: asyncio.Task[None] | None = None

    async def start_renewal(*args, **kwargs) -> asyncio.Task[None]:
        nonlocal renew_task

        renew_task = asyncio.create_task(asyncio.Event().wait())
        return renew_task

    from songmaker_cli.jobs import lora_training

    update_job = lora_training.update_job

    def refuse_running(*args, **kwargs) -> bool:
        if kwargs.get("owner") is not None:
            return False
        return update_job(*args, **kwargs)

    release = AsyncMock()
    materialize = MagicMock()
    with (
        patch(
            "songmaker_cli.jobs.lora_training.reserve_lora_worker",
            AsyncMock(return_value=(FakeWorker(), "hold-token")),
        ),
        patch("songmaker_cli.jobs.lora_training.start_lora_hold_renewal", start_renewal),
        patch("songmaker_cli.jobs.lora_training.update_job", refuse_running),
        patch("songmaker_cli.jobs.lora_training.release_lora_hold", release),
        patch("songmaker_cli.jobs.lora_training.materialize_dataset", materialize),
    ):
        _run(
            run_lora_training_job(
                "job-1", seeded["lora_id"], seeded["user_id"],
                db_factory=db_factory, audio_dir=seeded["audio_dir"], redis=MagicMock(),
                owner=an_owner("o1"),
            )
        )

    release.assert_awaited_once()
    materialize.assert_not_called()
    assert renew_task is not None
    assert renew_task.cancelled()


def test_cancel_before_handover_releases_the_job_hold() -> None:
    from songmaker_cli.jobs.lora_training import WorkerHandle, pick_and_call_worker

    async def exercise() -> AsyncMock:
        renew_task = asyncio.create_task(asyncio.Event().wait())
        release = AsyncMock()
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        worker = WorkerHandle(base_url="http://fake", id="w0")
        with (
            patch(
                "songmaker_cli.jobs.lora_training.race_with_renewal",
                AsyncMock(side_effect=asyncio.CancelledError()),
            ),
            patch("songmaker_cli.jobs.lora_training.release_lora_hold", release),
            patch("httpx.AsyncClient", return_value=client),
        ):
            with pytest.raises(asyncio.CancelledError):
                await pick_and_call_worker(
                    target_mode="sft",
                    request_payload={},
                    worker=worker,
                    hold_token="hold-token",
                    renew_task=renew_task,
                    on_progress=lambda _fraction, _current_epoch, _train_epochs, _started_at: None,
                    on_heartbeat=lambda: None,
                )
        assert renew_task.cancelled()
        return release

    release = _run(exercise())
    release.assert_awaited_once()


def test_cancel_after_worker_handover_propagates_to_the_lora_job() -> None:
    from songmaker_cli.jobs.lora_training import WorkerHandle, pick_and_call_worker

    async def exercise() -> AsyncMock:
        renew_task = asyncio.create_task(asyncio.Event().wait())
        response = MagicMock()
        response.raise_for_status = MagicMock()

        def task_response() -> dict[str, str]:
            current_task = asyncio.current_task()
            assert current_task is not None
            current_task.cancel()
            return {"task_id": "task-1"}

        response.json.side_effect = task_response
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)
        client.post = AsyncMock(return_value=response)
        release = AsyncMock()

        worker = WorkerHandle(base_url="http://fake", id="w0")
        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("songmaker_cli.jobs.lora_training.release_lora_hold", release),
        ):
            with pytest.raises(asyncio.CancelledError):
                await pick_and_call_worker(
                    target_mode="sft",
                    request_payload={},
                    worker=worker,
                    hold_token="hold-token",
                    renew_task=renew_task,
                    on_progress=lambda _fraction, _current_epoch, _train_epochs, _started_at: None,
                    on_heartbeat=lambda: None,
                )
        assert renew_task.cancelled()
        return release

    release = _run(exercise())
    release.assert_not_awaited()


def test_lost_train_response_keeps_the_hold_for_the_worker(seeded, db_factory, tmp_path) -> None:
    import httpx

    from songmaker_cli.acestep_state import admit_generation
    from songmaker_cli.jobs.lora_training import WorkerHandle, pick_and_call_worker

    async def exercise() -> AsyncMock:
        redis = SettledFakeAsyncRedis()
        hold_token = await reserved_gpu_hold(redis, "w0")
        renew_task = asyncio.create_task(asyncio.Event().wait())
        response = MagicMock()
        response.raise_for_status = MagicMock()
        handover_response = MagicMock()
        handover_response.raise_for_status = MagicMock()
        handover_response.json.return_value = {"claimed": True, "task_id": "t-1"}
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)

        async def post(url, **kwargs):
            if url.endswith("/load_model"):
                return response
            if url.endswith("/gpu_hold/handover"):
                return handover_response
            raise httpx.ReadError("train request was accepted but its response was lost")

        client.post = AsyncMock(side_effect=post)

        async def release_hold(*args, **kwargs) -> None:
            from songmaker_acestep_worker.heartbeat import release_gpu_hold

            await release_gpu_hold(redis, "w0", hold_token)

        release = AsyncMock(side_effect=release_hold)
        async def events(*_args, **_kwargs):
            yield ("done", {"result": {"mode": "sft", "adapter_dir": str(tmp_path / "adapter")}})

        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("songmaker_cli.jobs.lora_training.release_lora_hold", release),
            patch("songmaker_cli.jobs.lora_training.iterate_task_events", events),
        ):
            result = await pick_and_call_worker(
                target_mode="sft",
                request_payload={},
                worker=WorkerHandle(base_url="http://fake", id="w0"),
                hold_token=hold_token,
                renew_task=renew_task,
                on_progress=lambda _fraction, _current_epoch, _train_epochs, _started_at: None,
                on_heartbeat=lambda: None,
            )
        assert result.adapter_dir == str(tmp_path / "adapter")
        assert await admit_generation(redis, "w0", "job-1") is not None
        return release

    release = _run(exercise())
    release.assert_not_awaited()


def test_unknown_handover_probe_does_not_release_a_worker_owned_hold() -> None:
    import httpx

    from songmaker_acestep_worker.heartbeat import release_gpu_hold, renew_gpu_hold
    from songmaker_cli.acestep_state import admit_generation
    from songmaker_cli.jobs.lora_training import WorkerHandle, pick_and_call_worker

    async def exercise() -> AsyncMock:
        redis = SettledFakeAsyncRedis()
        hold_token = await reserved_gpu_hold(redis, "w0")
        worker_renewed = asyncio.Event()

        async def worker_renewal() -> None:
            assert await renew_gpu_hold(redis, "w0", hold_token)
            worker_renewed.set()
            await asyncio.Event().wait()

        worker_renew_task = asyncio.create_task(worker_renewal())
        await worker_renewed.wait()
        job_renew_task = asyncio.create_task(asyncio.Event().wait())
        response = MagicMock()
        response.raise_for_status = MagicMock()
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)

        async def post(url, **_kwargs):
            if url.endswith("/load_model"):
                return response
            if url.endswith("/gpu_hold/handover"):
                raise httpx.ConnectError("handover probe unavailable")
            raise httpx.ReadError("train request response lost")

        client.post = AsyncMock(side_effect=post)
        async def release_hold(*_args, **_kwargs) -> None:
            assert await release_gpu_hold(redis, "w0", hold_token)

        release = AsyncMock(side_effect=release_hold)
        worker = WorkerHandle(base_url="http://fake", id="w0")
        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("songmaker_cli.jobs.lora_training.release_lora_hold", release),
        ):
            with pytest.raises(httpx.ReadError):
                await pick_and_call_worker(
                    target_mode="sft",
                    request_payload={},
                    worker=worker,
                    hold_token=hold_token,
                    renew_task=job_renew_task,
                    on_progress=lambda _fraction, _current_epoch, _train_epochs, _started_at: None,
                    on_heartbeat=lambda: None,
                )
        assert job_renew_task.cancelled()
        assert await admit_generation(redis, "w0", "job-1") is not None
        worker_renew_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await worker_renew_task
        assert await release_gpu_hold(redis, "w0", hold_token)
        assert await admit_generation(redis, "w0", "job-1") is None
        return release

    release = _run(exercise())
    release.assert_not_awaited()


@pytest.mark.parametrize("probe_outcome", ["invalid-json", "cancelled"])
def test_handover_probe_failures_do_not_release_the_hold(probe_outcome: str) -> None:
    import httpx

    from songmaker_acestep_worker.heartbeat import release_gpu_hold
    from songmaker_cli.acestep_state import admit_generation
    from songmaker_cli.jobs.lora_training import WorkerHandle, pick_and_call_worker

    async def exercise() -> AsyncMock:
        redis = SettledFakeAsyncRedis()
        hold_token = await reserved_gpu_hold(redis, "w0")
        renew_task = asyncio.create_task(asyncio.Event().wait())
        response = MagicMock()
        response.raise_for_status = MagicMock()
        handover_response = MagicMock()
        handover_response.raise_for_status = MagicMock()
        handover_response.json.side_effect = ValueError("not JSON")
        client = MagicMock()
        client.__aenter__ = AsyncMock(return_value=client)
        client.__aexit__ = AsyncMock(return_value=None)

        async def post(url, **_kwargs):
            if url.endswith("/load_model"):
                return response
            if url.endswith("/gpu_hold/handover"):
                if probe_outcome == "cancelled":
                    raise asyncio.CancelledError()
                return handover_response
            raise httpx.ReadError("train request response lost")

        client.post = AsyncMock(side_effect=post)

        async def release_hold(*_args, **_kwargs) -> None:
            assert await release_gpu_hold(redis, "w0", hold_token)

        release = AsyncMock(side_effect=release_hold)
        expected = asyncio.CancelledError if probe_outcome == "cancelled" else httpx.ReadError
        worker = WorkerHandle(base_url="http://fake", id="w0")
        with (
            patch("httpx.AsyncClient", return_value=client),
            patch("songmaker_cli.jobs.lora_training.release_lora_hold", release),
        ):
            with pytest.raises(expected):
                await pick_and_call_worker(
                    target_mode="sft",
                    request_payload={},
                    worker=worker,
                    hold_token=hold_token,
                    renew_task=renew_task,
                    on_progress=lambda _fraction, _current_epoch, _train_epochs, _started_at: None,
                    on_heartbeat=lambda: None,
                )
        assert renew_task.cancelled()
        assert await admit_generation(redis, "w0", "job-1") is not None
        return release

    release = _run(exercise())
    release.assert_not_awaited()


def test_successful_train_submit_wins_a_simultaneous_job_renewal_failure() -> None:
    from songmaker_cli.jobs.lora_training import race_with_renewal

    async def successful_submit() -> str:
        return "task-1"

    async def failed_renewal() -> None:
        raise RuntimeError("renewal failed")

    async def exercise() -> str:
        renew_task = asyncio.create_task(failed_renewal())
        return await race_with_renewal(successful_submit(), renew_task)

    assert _run(exercise()) == "task-1"


def test_race_owner_cancelled_while_awaiting_its_cancelled_operation_ends_cancelled() -> None:
    """defect:#1509 -- cancelling the race owner while it awaited the operation was swallowed."""
    from songmaker_cli.jobs.lora_training import race_with_renewal

    async def exercise() -> None:
        operation_started = asyncio.Event()
        operation_cancel_seen = asyncio.Event()

        async def operation_cleaning_up_after_cancel() -> None:
            operation_started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                operation_cancel_seen.set()
                await asyncio.Event().wait()

        async def renewal_ending_once_the_operation_runs() -> None:
            await operation_started.wait()

        renew_task = asyncio.create_task(renewal_ending_once_the_operation_runs())
        racing = asyncio.create_task(
            race_with_renewal(operation_cleaning_up_after_cancel(), renew_task)
        )
        await operation_cancel_seen.wait()
        racing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await racing

    _run(exercise())


def test_lora_reserve_checks_waiting_generations_after_selecting_the_worker(
    seeded,
    db_factory,
) -> None:
    from songmaker_cli.db.models import Job
    from songmaker_cli.db.queries.jobs import count_generation_jobs_awaiting_the_gpu
    from songmaker_cli.job_types import JobFunction
    from songmaker_cli.jobs.lora_training import GenerationsGoFirst, reserve_lora_worker

    with db_factory() as session:
        session.add(
            Job(
                id="generation-waiting",
                type=JobFunction.GENERATE,
                status=JobStatus.QUEUED,
            )
        )
        session.commit()

    picked = False

    async def pick(*args, **kwargs):
        nonlocal picked

        picked = True
        return FakeWorker()

    def count(session):
        assert picked
        return count_generation_jobs_awaiting_the_gpu(session)

    redis = MagicMock()
    reservation = reserve_lora_worker(
        target_mode="sft",
        redis=redis,
        db_factory=db_factory,
    )
    with (
        patch("songmaker_cli.jobs.lora_training.pick_worker", pick),
        patch("songmaker_cli.jobs.lora_training.count_generation_jobs_awaiting_the_gpu", count),
    ):
        with pytest.raises(GenerationsGoFirst):
            _run(reservation)


def test_restoring_a_previous_adapter_rejects_a_file_at_the_final_path(tmp_path: Path) -> None:
    from songmaker_cli.lora_adapters import restore_previous_lora_adapter

    final_dir = tmp_path / "adapter"
    previous_dir = tmp_path / "adapter.previous"
    final_dir.write_text("not an adapter directory")
    previous_dir.mkdir()

    with pytest.raises(RuntimeError, match="LoRA adapter path is not a directory"):
        restore_previous_lora_adapter(final_dir, previous_dir)
