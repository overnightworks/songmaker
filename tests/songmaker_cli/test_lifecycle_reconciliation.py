"""Tests for lifecycle.reconcile_crashed_loras — detect + cleanup on startup."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from support.job_owner import an_owner, create_job_of_owner
from support.object_store import an_unreachable_object_store, write_object
from support.web_app import (
    make_fake_async_redis,
    settle_owner_leases,
)

from songmaker_cli.app_context import AppContext
from songmaker_cli.audio_paths import USER_LORAS_DIRNAME, lora_relative_root, stored_file_key
from songmaker_cli.constants import USER_LORA_DATASET_DIRNAME, USER_LORA_OUTPUT_DIRNAME, LoraStatus
from songmaker_cli.db.models import AuditLog, Job, User, UserLora
from songmaker_cli.db.queries.loras import get_user_lora
from songmaker_cli.job_timing import STALE_JOB_THRESHOLDS
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.lifecycle import (
    fail_jobs_of_dead_owners,
    reconcile_crashed_loras,
    run_stale_job_reaper_tick,
)
from songmaker_cli.words import message
from songmaker_cli.worker_liveness import owner_leases

pytestmark = pytest.mark.integration


def _create_stuck_lora(
    ctx: AppContext, *,
    lora_id: str, status: LoraStatus,
    job_status: str | None,
    owner_name: str | None = None,
    storage_path: str | None = None,
) -> None:
    with ctx.db() as session:
        if session.query(User).filter_by(id="u1").first() is None:
            session.add(User(id="u1", username="u1"))
        job_id = None
        if job_status is not None:
            if owner_name is None:
                job = Job(id=f"job-{lora_id}", type=JobType.LORA_TRAINING, status=job_status)
                session.add(job)
            else:
                job = create_job_of_owner(session, JobType.LORA_TRAINING, an_owner(owner_name))
                job.status = job_status
            job_id = job.id
        session.add(
            UserLora(
                id=lora_id, user_id="u1", name=lora_id, slug=lora_id,
                status=status, training_job_id=job_id, storage_path=storage_path,
                model_mode="turbo",
            ),
        )
        session.commit()
    root = ctx.audio_dir / USER_LORAS_DIRNAME / "u1" / lora_id
    (root / USER_LORA_DATASET_DIRNAME).mkdir(parents=True, exist_ok=True)
    (root / USER_LORA_DATASET_DIRNAME / "x.wav").write_text("x")


def test_reconciles_when_job_terminal(ctx) -> None:
    _create_stuck_lora(
        ctx, lora_id="L1", status=LoraStatus.TRAINING,
        job_status=JobStatus.FAILED,
    )
    n = reconcile_crashed_loras(ctx)
    assert n == 1
    with ctx.db() as s:
        lora = get_user_lora(s, "L1", include_deleted_rows=True)
        assert lora.status == LoraStatus.FAILED
        assert lora.error_message == message["voiceFailure.crashed"]()


def _create_stuck_lora_naming_an_adapter_object(ctx: AppContext, lora_id: str) -> str:
    object_path = str(lora_relative_root("u1", lora_id) / "adapters" / "adapter.safetensors")
    _create_stuck_lora(
        ctx, lora_id=lora_id, status=LoraStatus.TRAINING, job_status=JobStatus.FAILED,
        storage_path=object_path,
    )
    return object_path


def _status_of(ctx: AppContext, lora_id: str) -> LoraStatus:
    with ctx.db() as session:
        return get_user_lora(session, lora_id, include_deleted_rows=True).status


def test_a_voice_whose_adapter_is_a_stored_object_stays_ready_with_that_adapter(
    ctx, object_store,
) -> None:
    storage_path = _create_stuck_lora_naming_an_adapter_object(ctx, "L-object")
    write_object(
        stored_file_key(storage_path), b"adapter", content_type="application/octet-stream",
    )

    assert reconcile_crashed_loras(ctx) == 1

    with ctx.db() as session:
        lora = get_user_lora(session, "L-object", include_deleted_rows=True)
    assert lora.status == LoraStatus.READY
    assert lora.storage_path == storage_path
    assert lora.model_mode == "turbo"
    assert lora.error_message == message["voiceFailure.crashed"]()


@pytest.mark.parametrize(
    ("trained_before", "adapter_kept", "voice_status"),
    [
        (True, True, LoraStatus.READY),
        (True, False, LoraStatus.FAILED),
        (False, False, LoraStatus.DRAFT),
    ],
    ids=[
        "a-cancelled-retraining-stays-ready",
        "a-cancelled-retraining-without-its-adapter-fails",
        "a-cancelled-first-training-is-a-draft-again",
    ],
)
def test_a_voice_whose_training_was_cancelled_says_so_instead_of_crashed(
    ctx, object_store, trained_before: bool, adapter_kept: bool, voice_status: LoraStatus,
) -> None:
    claim = lora_relative_root("u1", "L-cancelled") / USER_LORA_OUTPUT_DIRNAME
    _create_stuck_lora(
        ctx, lora_id="L-cancelled", status=LoraStatus.PREPROCESSING,
        job_status=JobStatus.CANCELLED,
        storage_path=str(claim) if trained_before else None,
    )
    if adapter_kept:
        (ctx.audio_dir / claim).mkdir(parents=True)

    assert reconcile_crashed_loras(ctx) == 1

    with ctx.db() as session:
        lora = get_user_lora(session, "L-cancelled", include_deleted_rows=True)
    assert lora.status == voice_status
    assert lora.error_message == message["voiceFailure.cancelled"]()
    assert (lora.completed_at is None) == (voice_status != LoraStatus.FAILED)


def test_a_voice_whose_adapter_key_names_no_object_and_no_claim_fails(ctx, object_store) -> None:
    _create_stuck_lora_naming_an_adapter_object(ctx, "L-gone")

    assert reconcile_crashed_loras(ctx) == 1

    assert _status_of(ctx, "L-gone") == LoraStatus.FAILED


def test_a_voice_whose_adapter_is_a_claim_path_without_that_directory_fails(
    ctx, object_store,
) -> None:
    _create_stuck_lora(
        ctx, lora_id="L-claim", status=LoraStatus.TRAINING, job_status=JobStatus.FAILED,
        storage_path=str(lora_relative_root("u1", "L-claim") / USER_LORA_OUTPUT_DIRNAME),
    )

    assert reconcile_crashed_loras(ctx) == 1

    assert _status_of(ctx, "L-claim") == LoraStatus.FAILED


def test_a_voice_stays_unreconciled_while_the_store_cannot_be_asked(ctx, monkeypatch) -> None:
    _create_stuck_lora_naming_an_adapter_object(ctx, "L-unreachable")
    ctx.object_store = an_unreachable_object_store(monkeypatch)

    assert reconcile_crashed_loras(ctx) == 0

    assert _status_of(ctx, "L-unreachable") == LoraStatus.TRAINING


def test_reconciliation_is_idempotent_and_records_one_audit(ctx) -> None:
    _create_stuck_lora(
        ctx, lora_id="L-lock", status=LoraStatus.TRAINING,
        job_status=JobStatus.FAILED,
    )

    assert reconcile_crashed_loras(ctx) == 1
    assert reconcile_crashed_loras(ctx) == 0

    with ctx.db() as session:
        audits = session.query(AuditLog).filter_by(resource_id="L-lock").all()
    assert len(audits) == 1


def test_reconciliation_continues_after_one_lora_database_failure(ctx, monkeypatch) -> None:
    _create_stuck_lora(
        ctx, lora_id="L-error", status=LoraStatus.TRAINING,
        job_status=JobStatus.FAILED,
    )
    _create_stuck_lora(
        ctx, lora_id="L-next", status=LoraStatus.TRAINING,
        job_status=JobStatus.FAILED,
    )

    from songmaker_cli.jobs import lora_training

    original_cleanup = lora_training.cleanup_failed_lora

    def fail_one_lora(**kwargs) -> None:
        if kwargs["lora_id"] == "L-error":
            raise RuntimeError("database unavailable")
        original_cleanup(**kwargs)

    monkeypatch.setattr(lora_training, "cleanup_failed_lora", fail_one_lora)

    assert reconcile_crashed_loras(ctx) == 1
    with ctx.db() as session:
        failed = get_user_lora(session, "L-next", include_deleted_rows=True)
        retryable = get_user_lora(session, "L-error", include_deleted_rows=True)
    assert failed.status == LoraStatus.FAILED
    assert retryable.status == LoraStatus.TRAINING


def test_reconciliation_commits_before_disk_cleanup_failure_and_continues(
    ctx, monkeypatch,
) -> None:
    _create_stuck_lora(
        ctx, lora_id="L-first", status=LoraStatus.TRAINING,
        job_status=JobStatus.FAILED,
    )
    _create_stuck_lora(
        ctx, lora_id="L-second", status=LoraStatus.TRAINING,
        job_status=JobStatus.FAILED,
    )

    from songmaker_cli.jobs import lora_training

    first_dataset = (
        ctx.audio_dir / USER_LORAS_DIRNAME / "u1" / "L-first" / USER_LORA_DATASET_DIRNAME
    )
    original_rmtree = lora_training.shutil.rmtree
    committed_before_cleanup: list[tuple[str, int]] = []
    audit_calls: list[tuple[object, Path]] = []

    def fail_first_dataset(path, *args, **kwargs) -> None:
        if Path(path) == first_dataset:
            with ctx.db() as session:
                lora = get_user_lora(session, "L-first", include_deleted_rows=True)
                audits = session.query(AuditLog).filter_by(resource_id="L-first").count()
            committed_before_cleanup.append((lora.status, audits))
            raise OSError("disk unavailable")
        original_rmtree(path, *args, **kwargs)

    original_log = lora_training.log_orphaned_lora_work_dirs

    def record_orphan_log(db_factory, audio_dir: Path) -> None:
        audit_calls.append((db_factory, audio_dir))
        original_log(db_factory, audio_dir)

    monkeypatch.setattr(lora_training.shutil, "rmtree", fail_first_dataset)
    monkeypatch.setattr(lora_training, "log_orphaned_lora_work_dirs", record_orphan_log)

    assert reconcile_crashed_loras(ctx) == 2
    assert committed_before_cleanup == [(LoraStatus.FAILED, 1)]
    assert audit_calls == [(ctx.db, ctx.audio_dir)]
    with ctx.db() as session:
        first = get_user_lora(session, "L-first", include_deleted_rows=True)
        second = get_user_lora(session, "L-second", include_deleted_rows=True)
        first_audits = session.query(AuditLog).filter_by(resource_id="L-first").count()
        second_audits = session.query(AuditLog).filter_by(resource_id="L-second").count()
    assert first.status == LoraStatus.FAILED
    assert second.status == LoraStatus.FAILED
    assert first_audits == 1
    assert second_audits == 1


def test_reconciles_when_job_missing(ctx) -> None:
    _create_stuck_lora(
        ctx, lora_id="L2", status=LoraStatus.PREPROCESSING, job_status=None,
    )
    n = reconcile_crashed_loras(ctx)
    assert n == 1
    with ctx.db() as s:
        assert get_user_lora(s, "L2", include_deleted_rows=True).status == LoraStatus.FAILED


def test_leaves_active_job_alone(ctx) -> None:
    _create_stuck_lora(
        ctx, lora_id="L3", status=LoraStatus.TRAINING,
        job_status=JobStatus.RUNNING,
    )
    n = reconcile_crashed_loras(ctx)
    assert n == 0
    with ctx.db() as s:
        assert get_user_lora(s, "L3").status == LoraStatus.TRAINING


def test_reconciles_exporting_state(ctx) -> None:
    _create_stuck_lora(
        ctx, lora_id="L4", status=LoraStatus.EXPORTING,
        job_status=JobStatus.COMPLETED,
    )
    n = reconcile_crashed_loras(ctx)
    assert n == 1


def test_reconciliation_removes_dataset_dir(ctx) -> None:
    _create_stuck_lora(
        ctx, lora_id="L5", status=LoraStatus.PREPROCESSING, job_status=None,
    )
    root = ctx.audio_dir / USER_LORAS_DIRNAME / "u1" / "L5"
    assert (root / USER_LORA_DATASET_DIRNAME).exists()
    reconcile_crashed_loras(ctx)
    assert not (root / USER_LORA_DATASET_DIRNAME).exists()


def test_no_stuck_loras_returns_zero(ctx) -> None:
    assert reconcile_crashed_loras(ctx) == 0


def test_reaper_tick_reconciles_when_worker_process_died_without_terminalizing_the_job(
    ctx,
) -> None:
    now = datetime.now(timezone.utc)
    stale = now - timedelta(
        seconds=STALE_JOB_THRESHOLDS[JobType.LORA_TRAINING].heartbeat_seconds + 60,
    )
    with ctx.db() as session:
        session.add(User(id="u1", username="u1"))
        session.add(
            Job(
                id="job-L6", type=JobType.LORA_TRAINING, status=JobStatus.RUNNING,
                started_at=stale, heartbeat_at=stale,
            ),
        )
        session.add(
            UserLora(
                id="L6", user_id="u1", name="L6", slug="L6",
                status=LoraStatus.TRAINING, training_job_id="job-L6",
            ),
        )
        session.commit()

    recovered, reconciled = run_stale_job_reaper_tick(ctx, now=now)

    assert recovered == 1
    assert reconciled == 1
    with ctx.db() as s:
        assert get_user_lora(s, "L6", include_deleted_rows=True).status == LoraStatus.FAILED
        job = s.query(Job).filter_by(id="job-L6").first()
        assert job.status == JobStatus.FAILED


def test_owner_pass_fails_the_voice_whose_training_job_it_failed(ctx) -> None:
    _create_stuck_lora(
        ctx, lora_id="L7", status=LoraStatus.TRAINING,
        job_status=JobStatus.RUNNING, owner_name="gone-process",
    )
    server = make_fake_async_redis()

    async def run_the_owner_pass() -> int:
        await settle_owner_leases(server)
        ctx.owner_leases = owner_leases(server)
        return await fail_jobs_of_dead_owners(ctx)

    assert asyncio.run(run_the_owner_pass()) == 1
    with ctx.db() as s:
        assert get_user_lora(s, "L7", include_deleted_rows=True).status == LoraStatus.FAILED
