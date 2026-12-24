"""Query functions for UserLora + UserLoraSample — CRUD, soft delete, ordering."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import exists, or_, select
from sqlalchemy.orm import Session, joinedload

from songmaker_cli.constants import (
    LORA_ACTIVE_STATUSES,
    MODEL_AVAILABLE_MODES,
    MODEL_DEFAULT_MODE,
    LoraStatus,
)
from songmaker_cli.db.models import Job, User, UserLora, UserLoraSample
from songmaker_cli.job_payloads import LoraTrainingPayload
from songmaker_cli.job_types import JOB_TERMINAL_STATUSES, JobStatus
from songmaker_cli.timestamps import utcnow
from songmaker_cli.words import Message


@dataclass(frozen=True)
class LastTraining:
    """The model a voice's last training job was asked for, and whether it was cancelled."""

    model: str | None
    cancelled: bool


def lora_slug_taken(session: Session, user_id: str, slug: str) -> bool:
    """Whether the musician already holds a LoRA under this slug."""
    return bool(
        session.scalar(
            select(exists().where(UserLora.user_id == user_id, UserLora.slug == slug)),
        ),
    )


def create_user_lora(
    session: Session, user_id: str, name: str, slug: str,
    *, model_mode: str = MODEL_DEFAULT_MODE,
) -> UserLora:
    _validate_voice_model_mode(model_mode)
    lora = UserLora(
        user_id=user_id,
        name=name,
        slug=slug,
        model_mode=model_mode,
        status=LoraStatus.DRAFT,
    )
    session.add(lora)
    session.flush()
    return lora


def get_user_lora(
    session: Session, lora_id: str, *, include_deleted_rows: bool = False,
) -> UserLora | None:
    query = session.query(UserLora).options(joinedload(UserLora.samples))
    if not include_deleted_rows:
        query = query.filter(UserLora.deleted_at.is_(None))
    return query.filter(UserLora.id == lora_id).first()


def list_user_loras_for_user(
    session: Session, user_id: str, *, include_deleted: bool = False,
) -> list[UserLora]:
    query = session.query(UserLora).options(joinedload(UserLora.samples)).filter(
        UserLora.user_id == user_id,
    )
    if not include_deleted:
        query = query.filter(UserLora.deleted_at.is_(None))
    return query.order_by(UserLora.created_at.desc()).all()


def last_trainings(session: Session, loras: list[UserLora]) -> dict[str, LastTraining]:
    """Each voice's last training job, by voice id, in one query."""
    voice_of_job = {lora.training_job_id: lora.id for lora in loras if lora.training_job_id}
    if not voice_of_job:
        return {}
    rows = session.execute(
        select(Job.id, Job.status, Job.payload).where(Job.id.in_(voice_of_job)),
    )
    return {
        voice_of_job[job_id]: LastTraining(
            model=payload.target_mode if isinstance(payload, LoraTrainingPayload) else None,
            cancelled=status == JobStatus.CANCELLED,
        )
        for job_id, status, payload in rows
    }


def list_user_loras_for_admin(session: Session) -> list[tuple[UserLora, str]]:
    """Return every active voice with its owner's username for operations."""
    return (
        session.query(UserLora, User.username)
        .join(User, User.id == UserLora.user_id)
        .filter(UserLora.deleted_at.is_(None))
        .order_by(User.username.asc(), UserLora.created_at.desc())
        .all()
    )


def count_active_user_loras(session: Session, user_id: str) -> int:
    """Count a musician's voices that have not been soft-deleted."""
    return (
        session.query(UserLora)
        .filter(UserLora.user_id == user_id, UserLora.deleted_at.is_(None))
        .count()
    )


def update_user_lora(
    session: Session, lora_id: str,
    *,
    status: str | None = None,
    storage_path: str | None = None,
    tensor_path: str | None = None,
    training_job_id: str | None = None,
    error_message: Message | None = None,
    completed_at: datetime | None = None,
    model_mode: str | None = None,
    clear_error: bool = False,
) -> UserLora:
    lora = session.query(UserLora).filter_by(id=lora_id).first()
    if not lora:
        raise ValueError(f"UserLora not found: {lora_id}")
    if status is not None:
        lora.status = status
    if storage_path is not None:
        lora.storage_path = storage_path
    if tensor_path is not None:
        lora.tensor_path = tensor_path
    if training_job_id is not None:
        lora.training_job_id = training_job_id
    if error_message is not None:
        lora.error_message = error_message
    elif clear_error:
        lora.error_message = None
    if completed_at is not None:
        lora.completed_at = completed_at
    if model_mode is not None:
        _validate_voice_model_mode(model_mode)
        lora.model_mode = model_mode
    session.flush()
    return lora


def _validate_voice_model_mode(model_mode: str) -> None:
    if model_mode not in MODEL_AVAILABLE_MODES:
        msg = f"Unsupported voice model mode: {model_mode}"
        raise ValueError(msg)


def soft_delete_user_lora(session: Session, lora_id: str) -> datetime:
    lora = session.query(UserLora).filter_by(id=lora_id).first()
    if not lora:
        raise ValueError(f"UserLora not found: {lora_id}")
    now = utcnow()
    lora.deleted_at = now
    session.flush()
    return now


def list_expired_user_loras(session: Session, cutoff: datetime) -> list[tuple[str, str]]:
    """The (id, owner) of every voice deleted before ``cutoff`` that no training job still holds."""
    return [
        (lora_id, user_id)
        for lora_id, user_id in session.execute(
            select(UserLora.id, UserLora.user_id)
            .where(*_expired_user_lora_conditions(cutoff))
            .order_by(UserLora.id),
        )
    ]


def delete_expired_user_loras(session: Session, lora_ids: list[str], cutoff: datetime) -> int:
    """Delete the listed voices that are still expired at ``cutoff``, their samples with them;
    returns how many went."""
    return (
        session.query(UserLora)
        .filter(UserLora.id.in_(lora_ids), *_expired_user_lora_conditions(cutoff))
        .delete(synchronize_session=False)
    )


def _expired_user_lora_conditions(cutoff: datetime) -> tuple:
    return (
        UserLora.deleted_at < cutoff,
        UserLora.status.notin_(LORA_ACTIVE_STATUSES),
    )


def list_active_user_loras(
    session: Session,
    *,
    reconcilable_only: bool = False,
    excluded_ids: set[str] | None = None,
    training_job_id: str | None = None,
) -> list[UserLora]:
    """Return active LoRAs, optionally locking one eligible crash-recovery row.

    The default returns every active, non-deleted LoRA as before.  Recovery
    callers request ``reconcilable_only`` to select an unlocked LoRA whose
    training job is missing or terminal; PostgreSQL then locks that LoRA row
    with ``SKIP LOCKED`` so one process owns its failure audit.
    ``training_job_id`` narrows recovery to the voice of that job.
    """
    query = (
        session.query(UserLora)
        .filter(
            UserLora.status.in_(LORA_ACTIVE_STATUSES),
            UserLora.deleted_at.is_(None),
        )
    )
    if not reconcilable_only:
        return query.all()

    query = query.outerjoin(Job, UserLora.training_job_id == Job.id).filter(
        or_(
            UserLora.training_job_id.is_(None),
            Job.id.is_(None),
            Job.status.in_(JOB_TERMINAL_STATUSES),
        ),
    )
    if excluded_ids:
        query = query.filter(UserLora.id.notin_(excluded_ids))
    if training_job_id is not None:
        query = query.filter(UserLora.training_job_id == training_job_id)
    query = query.order_by(UserLora.id).with_for_update(
        of=UserLora, skip_locked=True,
    )
    return query.limit(1).all()


def user_lora_id_of_training_job(session: Session, training_job_id: str) -> str | None:
    """The voice, deleted or not, whose last training is this job."""
    return session.scalar(select(UserLora.id).where(UserLora.training_job_id == training_job_id))


def lock_user_lora(session: Session, lora_id: str) -> UserLora | None:
    """The voice, deleted or not, its row locked against writes until the transaction ends.

    The lock leaves the row's key alone, so it neither waits for a sample that is being added
    nor holds one up.
    """
    return session.scalar(
        select(UserLora).where(UserLora.id == lora_id).with_for_update(key_share=True),
    )


def count_user_lora_samples(session: Session, lora_id: str) -> int:
    return (
        session.query(UserLoraSample)
        .filter(UserLoraSample.user_lora_id == lora_id)
        .count()
    )


def add_user_lora_sample(
    session: Session, lora_id: str, audio_path: str,
    *,
    caption: str = "",
    lyrics: str = "",
    position: int | None = None,
) -> UserLoraSample:
    if position is None:
        position = count_user_lora_samples(session, lora_id)
    sample = UserLoraSample(
        user_lora_id=lora_id, audio_path=audio_path,
        caption=caption, lyrics=lyrics, position=position,
    )
    session.add(sample)
    session.flush()
    return sample


def get_user_lora_sample(
    session: Session, sample_id: str,
) -> UserLoraSample | None:
    return (
        session.query(UserLoraSample)
        .options(joinedload(UserLoraSample.user_lora))
        .filter(UserLoraSample.id == sample_id)
        .first()
    )


def update_user_lora_sample(
    session: Session, sample_id: str,
    *,
    caption: str | None = None,
    lyrics: str | None = None,
    position: int | None = None,
) -> UserLoraSample:
    sample = session.query(UserLoraSample).filter_by(id=sample_id).first()
    if not sample:
        raise ValueError(f"UserLoraSample not found: {sample_id}")
    if caption is not None:
        sample.caption = caption
    if lyrics is not None:
        sample.lyrics = lyrics
    if position is not None:
        _reorder_sample(session, sample, position)
    session.flush()
    return sample


def _reorder_sample(
    session: Session, sample: UserLoraSample, new_position: int,
) -> None:
    siblings = (
        session.query(UserLoraSample)
        .filter(UserLoraSample.user_lora_id == sample.user_lora_id)
        .order_by(UserLoraSample.position)
        .all()
    )
    ordered = [s for s in siblings if s.id != sample.id]
    target = max(0, min(new_position, len(ordered)))
    ordered.insert(target, sample)
    for idx, s in enumerate(ordered):
        s.position = idx


def delete_user_lora_sample(session: Session, sample_id: str) -> str:
    """Remove a sample row. Returns the on-disk audio_path for post-commit cleanup."""
    sample = session.query(UserLoraSample).filter_by(id=sample_id).first()
    if not sample:
        raise ValueError(f"UserLoraSample not found: {sample_id}")
    audio_path = sample.audio_path
    lora_id = sample.user_lora_id
    session.delete(sample)
    session.flush()
    remaining = (
        session.query(UserLoraSample)
        .filter(UserLoraSample.user_lora_id == lora_id)
        .order_by(UserLoraSample.position)
        .all()
    )
    for idx, s in enumerate(remaining):
        s.position = idx
    session.flush()
    return audio_path
