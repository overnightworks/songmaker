"""Query functions for background jobs."""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping
from dataclasses import KW_ONLY, dataclass, fields
from datetime import datetime, timedelta
from typing import Final

from sqlalchemy import ColumnElement, and_, func, not_, or_, update
from sqlalchemy.orm import Session
from tandem import Liveness

from songmaker_cli.db.models import Job
from songmaker_cli.db.queries.sentinels import UNSET, Unset
from songmaker_cli.job_payloads import JobPayload
from songmaker_cli.job_timing import STALE_JOB_THRESHOLDS, JobStaleThresholds
from songmaker_cli.job_types import (
    JOB_ACTIVE_STATUSES,
    JOB_TERMINAL_STATUSES,
    AgentProblem,
    GenerationPhase,
    JobStatus,
    JobType,
)
from songmaker_cli.messages import Message, message
from songmaker_cli.settings import get_settings
from songmaker_cli.timestamps import aware_timestamp, utcnow
from songmaker_cli.worker_liveness import (
    JobOwner,
    JobOwnerStamp,
    WorkerLiveness,
    liveness_for_job_type,
)

log = logging.getLogger(__name__)

_GENERATING_PHASES: Final = frozenset(
    {GenerationPhase.WRITING, GenerationPhase.RENDERING, GenerationPhase.SAVING_TAKE}
)


def create_job(
    session: Session,
    job_type: str,
    user_id: str | None = None,
    song_id: str | None = None,
    album_id: str | None = None,
    version_id: str | None = None,
    session_id: str | None = None,
    owner: JobOwner | None = None,
    payload: JobPayload | None = None,
) -> Job:
    """Add the job's row; the payload is stored with it, in the transaction that creates it."""
    job = Job(
        type=job_type, user_id=user_id, song_id=song_id, album_id=album_id,
        version_id=version_id, session_id=session_id, payload=payload, run_after=utcnow(),
        **owner_columns(owner),
    )
    session.add(job)
    session.flush()
    return job


def owner_columns(owner: JobOwner | None) -> dict[str, str | None]:
    """The columns that name a job's owner; every write of one goes through here, together."""
    if owner is None:
        return {"owner_id": None, "owner_generation": None}
    return {"owner_id": owner.owner_id, "owner_generation": owner.generation}


class ActiveJobError(Exception):
    """A queued or running job still points at the songs; their purge waits for a later run."""


def has_active_job_for_songs(
    session: Session, song_ids: Collection[str], album_id: str | None = None,
) -> bool:
    """True while a queued or running job points at one of the songs or at the album."""
    owner = Job.song_id.in_(song_ids)
    if album_id is not None:
        owner = or_(owner, Job.album_id == album_id)
    return session.query(
        session.query(Job).filter(owner, Job.status.in_(JOB_ACTIVE_STATUSES)).exists()
    ).scalar()


def has_active_job_for_version(session: Session, version_id: str) -> bool:
    return session.query(
        session.query(Job)
        .filter(Job.version_id == version_id, Job.status.in_(JOB_ACTIVE_STATUSES))
        .exists()
    ).scalar()


def count_user_jobs_in_window(
    session: Session, user_id: str, job_type: str, window_seconds: int = 3600,
) -> int:
    cutoff = utcnow() - timedelta(seconds=window_seconds)
    return (
        session.query(Job)
        .filter(
            Job.user_id == user_id,
            Job.type == job_type,
            Job.started_at >= cutoff,
        )
        .count()
    )


def has_active_cover_job(session: Session, album_id: str) -> bool:
    return (
        session.query(Job)
        .filter(
            Job.album_id == album_id,
            Job.type == JobType.COVER,
            Job.status.in_(JOB_ACTIVE_STATUSES),
        )
        .first()
        is not None
    )


def get_last_cover_job_for_album(session: Session, album_id: str) -> Job | None:
    return (
        session.query(Job)
        .filter(Job.album_id == album_id, Job.type == JobType.COVER)
        .order_by(Job.started_at.desc())
        .first()
    )


def count_user_active_jobs(session: Session, user_id: str, job_type: str | None = None) -> int:
    query = session.query(Job).filter(
        Job.user_id == user_id,
        Job.status.in_(JOB_ACTIVE_STATUSES),
    )
    if job_type is not None:
        query = query.filter(Job.type == job_type)
    return query.count()


def count_total_queued_jobs(session: Session) -> int:
    return (
        session.query(Job)
        .filter(Job.status.in_(JOB_ACTIVE_STATUSES))
        .count()
    )


def count_queued_jobs(session: Session, *job_types: JobType) -> int:
    """Count the waiting jobs of the types, running jobs excluded."""
    return (
        session.query(Job)
        .filter(Job.status == JobStatus.QUEUED, Job.type.in_(job_types))
        .count()
    )


def count_generation_jobs_awaiting_the_gpu(session: Session) -> int:
    """Count the generations that have not started a take: waiting, or claimed and not yet taking.

    A claim moves a generation to running before it is admitted to a worker, so LoRA training,
    which yields to generations, counts the claimed ones too.
    """
    return (
        session.query(Job)
        .filter(
            Job.type == JobType.GENERATE,
            or_(
                Job.status == JobStatus.QUEUED,
                and_(Job.status == JobStatus.RUNNING, Job.take_index.is_(None)),
            ),
        )
        .count()
    )


def count_queued_lora_training_jobs(session: Session) -> int:
    """Count globally waiting LoRA trainings, excluding running jobs."""
    return count_queued_jobs(session, JobType.LORA_TRAINING)


def claim_next_cover_job(session: Session, owner: JobOwner) -> Job | None:
    """Atomically move the oldest queued cover job to running, owned by ``owner``."""
    return claim_next_queued_job(session, owner, JobType.COVER)


def claim_next_queued_job(session: Session, owner: JobOwner, *job_types: JobType) -> Job | None:
    """Atomically move the job of ``job_types`` that is due first to running, owned by ``owner``.

    Due means queued with a ``run_after`` that has passed: a cancelled job keeps its
    ``run_after`` and is never due. A queued job without one (written before rows carried
    their arguments) is due, and its claimer fails it as having no payload. SKIP LOCKED makes
    competing workers take different rows instead of waiting on each other's.
    """
    due = or_(Job.run_after <= utcnow(), Job.run_after.is_(None))
    candidate_id = (
        session.query(Job.id)
        .filter(Job.type.in_(job_types), Job.status == JobStatus.QUEUED, due)
        .order_by(Job.run_after.asc(), Job.id.asc())
        .limit(1)
        .with_for_update(skip_locked=True)
        .scalar_subquery()
    )
    claimed_id = _claim_queued_row(session, owner, Job.id == candidate_id)
    return None if claimed_id is None else session.get(Job, claimed_id)


def _claim_queued_row(session: Session, owner: JobOwner, *conditions) -> str | None:
    """The id of the row this call moved from queued to running, or none.

    The status predicate is deliberately part of the UPDATE: a row changed by another claimer
    after the caller chose it no longer matches, so only one claimer receives it through RETURNING.
    """
    claimed_id = session.execute(
        update(Job)
        .where(*conditions, Job.status == JobStatus.QUEUED)
        .values(
            status=JobStatus.RUNNING, heartbeat_at=utcnow(), run_after=None,
            **owner_columns(owner),
        )
        .returning(Job.id),
    ).scalar_one_or_none()
    if claimed_id is not None:
        session.flush()
    return claimed_id


@dataclass(frozen=True)
class JobStatusUpdate:
    """One status write for a job; each field names the job column it writes.

    A job put back in the queue has no owner, whatever ``owner`` says.

    Progress, error, error type, the wait a busy refusal named, queue reason and the takes that
    completed describe the job at this write, so leaving them out resets them. The remaining
    fields only some writers know; ``UNSET`` keeps what the job already holds.
    """

    status: JobStatus
    _: KW_ONLY
    progress: float = 0.0
    error_message: Message | None = None
    completed_takes: int | None = None
    error_type: str | None = None
    retry_after_seconds: int | None = None
    queue_reason_message: Message | None = None
    owner: JobOwner | Unset = UNSET
    run_after: datetime | None | Unset = UNSET
    payload: JobPayload | None | Unset = UNSET
    current_epoch: int | Unset = UNSET
    train_epochs: int | Unset = UNSET
    training_started_at: datetime | Unset = UNSET
    take_index: int | Unset = UNSET
    take_count: int | Unset = UNSET
    phase: GenerationPhase | Unset = UNSET


def update_job_status(session: Session, job_id: str, update: JobStatusUpdate) -> bool:
    job = (
        session.query(Job)
        .filter_by(id=job_id)
        .execution_options(populate_existing=True)
        .with_for_update()
        .first()
    )
    if job is None or job.status in JOB_TERMINAL_STATUSES:
        return False
    now = utcnow()
    status = update.status
    _move_generation_start(job, status, update.phase, now)
    if _enters_running(job, status):
        job.phase = None
    if status == JobStatus.QUEUED:
        job.take_index = None
        job.take_count = None
    for column in fields(update):
        value = getattr(update, column.name)
        if value is not UNSET and column.name != "owner":
            setattr(job, column.name, value)
    owner = None if status == JobStatus.QUEUED else update.owner
    if not isinstance(owner, Unset):
        for column_name, value in owner_columns(owner).items():
            setattr(job, column_name, value)
    if status in (JobStatus.RUNNING, JobStatus.PARTIAL):
        job.heartbeat_at = now
    if status in JOB_TERMINAL_STATUSES:
        _apply_terminal_values(job, now)
    session.flush()
    return True


def _terminal_values(now: datetime) -> dict[str, object]:
    """The columns every write that ends a job sets."""
    return {
        "completed_at": now,
        "queue_reason_message": None,
        "generation_started_at": None,
        "session_id": None,
    }


def _apply_terminal_values(job: Job, now: datetime) -> None:
    for column, value in _terminal_values(now).items():
        setattr(job, column, value)


def _enters_running(job: Job, status: str) -> bool:
    return status == JobStatus.RUNNING and job.status != JobStatus.RUNNING


def _move_generation_start(
    job: Job, status: str, phase: GenerationPhase | Unset, now: datetime,
) -> None:
    """Anchor the remaining-time estimate at the first generating phase.

    Each RUNNING entry starts without an anchor, so a requeue excludes the
    earlier queue time, and loading the model never counts: a cold start
    and a warm one reach the same progress in the same generating time.
    """
    if status != JobStatus.RUNNING or _enters_running(job, status):
        job.generation_started_at = None
    if (
        status == JobStatus.RUNNING
        and phase in _GENERATING_PHASES
        and job.generation_started_at is None
    ):
        job.generation_started_at = now


def update_job_heartbeat(session: Session, job_id: str) -> None:
    job = (
        session.query(Job)
        .filter_by(id=job_id)
        .with_for_update()
        .first()
    )
    if job is None or job.status in JOB_TERMINAL_STATUSES:
        return
    job.heartbeat_at = utcnow()
    session.flush()


def get_job(session: Session, job_id: str) -> Job | None:
    return session.query(Job).filter_by(id=job_id).first()


def get_last_generate_job_for_song(session: Session, song_id: str) -> Job | None:
    """Return the song's most recent generate/repaint/cover job, regardless
    of outcome.

    Used to hydrate the failure banner when a song is opened after the
    generating job's SSE stream is long gone (page reload, new visit): the
    caller decides whether its failure is recoverable; any newer attempt
    supersedes an older failure, regardless of outcome.
    """
    return (
        session.query(Job)
        .filter(Job.song_id == song_id, Job.type == JobType.GENERATE)
        .order_by(Job.started_at.desc())
        .first()
    )


def get_active_generate_job_for_song(session: Session, song_id: str) -> Job | None:
    """Return the song's newest queued/running generate job; used to
    recover the SSE stream after a reload."""
    return (
        session.query(Job)
        .filter(
            Job.song_id == song_id,
            Job.type == JobType.GENERATE,
            Job.status.in_(JOB_ACTIVE_STATUSES),
        )
        .order_by(Job.started_at.desc())
        .first()
    )


def lock_active_job(session: Session, job_id: str) -> Job | None:
    job = (
        session.query(Job)
        .filter_by(id=job_id)
        .with_for_update()
        .first()
    )
    if job is None or job.status in JOB_TERMINAL_STATUSES:
        return None
    return job


def get_queue_position(session: Session, job: Job) -> int | None:
    """Return 1-based queue position for a queued job, or None if not queued.

    Filtered by ``job.type`` — music and scoring queues are independent
    worker pools, so ordering across them is meaningless.
    """
    session.flush()
    if job.status != JobStatus.QUEUED:
        return None
    ahead = (
        session.query(Job)
        .filter(
            Job.status == JobStatus.QUEUED,
            Job.type == job.type,
            Job.started_at < job.started_at,
        )
        .count()
    )
    return ahead + 1


def _is_heartbeat_stale(job: Job, cutoff: datetime) -> bool:
    """Check if the job's heartbeat indicates a hung worker.

    heartbeat_at is now NOT NULL (backfilled from started_at on migration,
    populated on every insert via SQLAlchemy default). Old PID-based
    fallback removed — PID reuse on long-running containers made it
    unreliable.
    """
    return job.heartbeat_at < cutoff


@dataclass(frozen=True)
class JobVerdict:
    error_message: Message
    error_type: str


JOB_ERROR_SERVER_RESTARTED: Final = JobVerdict(
    error_message=message("jobFailure.serverRestarted"), error_type="server_restart",
)


def lora_training_waits_since(session: Session, job: Job) -> datetime:
    """Since when a queued voice training has waited for something other than a training.

    A training waits as long as another one runs, so its wait is bounded from the end of the
    last one that held the card. A row names its epochs once its training holds the card, so a
    training that ended while it still waited restarts no other wait.
    """
    last_ended = (
        session.query(func.max(Job.completed_at))
        .filter(*_other_trainings_that_held_the_card(job))
        .scalar()
    )
    return job.started_at if last_ended is None else max(job.started_at, last_ended)


def _other_trainings_that_held_the_card(job: Job) -> tuple[ColumnElement[bool], ...]:
    return (
        Job.type == JobType.LORA_TRAINING, Job.id != job.id, Job.train_epochs.is_not(None),
    )


def _queue_wait_start(session: Session, job: Job) -> datetime | None:
    """Where the queued job's wait bounds start, or None while none applies."""
    if job.type != JobType.LORA_TRAINING:
        return job.started_at
    running = session.query(Job).filter(
        *_other_trainings_that_held_the_card(job), Job.status == JobStatus.RUNNING,
    )
    if session.query(running.exists()).scalar():
        return None
    return lora_training_waits_since(session, job)


def _queued_verdict(
    waiting_since: datetime | None,
    thresholds: JobStaleThresholds,
    liveness: WorkerLiveness,
    now: datetime,
    max_queue_depth: int | None,
) -> JobVerdict | None:
    if thresholds.liveness_signal is None:
        liveness = WorkerLiveness.UNKNOWN
    if liveness is WorkerLiveness.DEAD:
        return JobVerdict(
            error_message=message("jobFailure.noWorkerAlive"),
            error_type="no_worker_alive",
        )
    if waiting_since is None:
        return None
    if liveness is WorkerLiveness.ALIVE:
        if max_queue_depth is None:
            max_queue_depth = get_settings().max_queue_depth
        full_queue_cutoff = now - timedelta(
            seconds=thresholds.full_queue_bound_seconds(max_queue_depth),
        )
        if waiting_since < full_queue_cutoff:
            return JobVerdict(
                error_message=message("jobFailure.queuedFullQueueBound"),
                error_type="queued_full_queue_bound",
            )
        return None
    age_cutoff = now - timedelta(seconds=thresholds.queued_seconds)
    if waiting_since < age_cutoff:
        return JobVerdict(
            error_message=message("jobFailure.queuedTooLong"),
            error_type="queued_too_long",
        )
    return None


def before_stale_job_recovery_update(_job: Job) -> None:
    """Provide a deterministic seam between stale-candidate read and update."""


def _recover_stale_job_if_unchanged(
    session: Session,
    job: Job,
    *,
    status: str,
    heartbeat_at: datetime | None,
    error_message: Message,
    error_type: str,
    completed_at: datetime,
) -> bool:
    result = session.execute(
        update(Job)
        .where(
            Job.id == job.id,
            Job.status == status,
            Job.heartbeat_at.is_not_distinct_from(heartbeat_at),
        )
        .values(
            status=JobStatus.FAILED,
            error_message=error_message,
            error_type=error_type,
            **_terminal_values(completed_at),
        )
        .execution_options(synchronize_session=False),
    )
    session.expire(job)
    if result.rowcount != 1:
        log.debug("stale_job_recovery.skipped", extra={"job_id": job.id})
        return False
    return True


def active_job_owner_stamps(session: Session) -> set[JobOwnerStamp]:
    """The owners of the queued and running jobs, each with the generation the job names.

    The one reader of the stamps the rate-limit recovery and the owner reaper judge, this
    process's own included: a job of a generation its owner's lease lost fails whoever runs it.
    A job without an owner names none. Read this before the liveness of the leases it names: a
    job written after the read names a stamp the verdict does not know and is left alone.
    """
    return {
        JobOwnerStamp(owner_id, generation)
        for owner_id, generation in session.query(Job.owner_id, Job.owner_generation)
        .filter(Job.owner_id.is_not(None), Job.status.in_(JOB_ACTIVE_STATUSES))
        .distinct()
    }


def terminal_job_ids(session: Session, job_ids: Collection[str]) -> set[str]:
    """The ids among ``job_ids`` whose job is terminal or gone; a terminal status never reverts."""
    still_active = {
        job_id
        for (job_id,) in session.query(Job.id).filter(
            Job.id.in_(job_ids), Job.status.in_(JOB_ACTIVE_STATUSES),
        )
    }
    return set(job_ids) - still_active


def _owner_gone_verdict(
    job: Job, owner_liveness: Mapping[JobOwnerStamp, Liveness] | None,
) -> JobVerdict | None:
    """Fail a job only for an owner stamp read as GONE; a stamp the map lacks reads UNKNOWN."""
    if job.owner_id is None or owner_liveness is None:
        return None
    stamp = JobOwnerStamp(job.owner_id, job.owner_generation)
    if owner_liveness.get(stamp, Liveness.UNKNOWN) is Liveness.GONE:
        return JOB_ERROR_SERVER_RESTARTED
    return None


def recover_jobs_of_dead_owners(
    session: Session, owner_liveness: Mapping[JobOwnerStamp, Liveness],
) -> dict[str, int]:
    """Fail the active jobs of every owner stamp read as GONE and return counts keyed by type."""
    if not owner_liveness:
        return {}
    now = utcnow()
    jobs = (
        session.query(Job)
        .filter(
            Job.owner_id.in_({stamp.owner_id for stamp in owner_liveness}),
            Job.status.in_(JOB_ACTIVE_STATUSES),
        )
        .all()
    )
    recovered: dict[str, int] = {}
    for job in jobs:
        verdict = _owner_gone_verdict(job, owner_liveness)
        if verdict is None:
            continue
        job_type = job.type
        if _recover_stale_job_if_unchanged(
            session, job, status=job.status, heartbeat_at=job.heartbeat_at,
            error_message=verdict.error_message, error_type=verdict.error_type,
            completed_at=now,
        ):
            recovered[job_type] = recovered.get(job_type, 0) + 1
    session.flush()
    if recovered:
        log.warning("owner_jobs.failed", extra={"job_count": sum(recovered.values())})
    return recovered


def recover_stale_jobs_by_age_and_type(
    session: Session,
    *,
    user_id: str | None = None,
    now: datetime | None = None,
    worker_liveness: Mapping[JobType, WorkerLiveness] | None = None,
    owner_liveness: Mapping[JobOwnerStamp, Liveness] | None = None,
    max_queue_depth: int | None = None,
) -> dict[str, int]:
    """Recover stale jobs using the one per-type liveness policy.

    Queued jobs fail immediately when their execution worker is known dead.
    Unknown signals use the #446 age guard; alive signals allow one full queue
    before failing. The lifecycle reaper uses the configured global queue
    depth; a submission supplies its resolved per-user queue depth. Running
    jobs fail only when their heartbeat is old. A job whose owner stamp ``owner_liveness``
    reads as GONE fails at once.
    ``user_id`` lets the submission path apply that exact policy before
    enforcing an active-job limit, without defining a second freshness bound.
    """
    if now is None:
        now = utcnow()
    else:
        now = aware_timestamp(now)

    recovered_by_type: dict[str, int] = {}
    for job, thresholds in _active_jobs_with_thresholds(session, user_id):
        if _recover_stale_job(
            session, job, thresholds, now, worker_liveness, owner_liveness, max_queue_depth,
        ):
            recovered_by_type[job.type] = recovered_by_type.get(job.type, 0) + 1
    session.flush()
    if recovered_by_type:
        log.info("stale_jobs.recovered", extra={"job_count": sum(recovered_by_type.values())})
    return recovered_by_type


def _active_jobs_with_thresholds(
    session: Session,
    user_id: str | None,
) -> list[tuple[Job, JobStaleThresholds]]:
    query = session.query(Job).filter(Job.status.in_(JOB_ACTIVE_STATUSES))
    if user_id is not None:
        query = query.filter(Job.user_id == user_id)
    candidates: list[tuple[Job, JobStaleThresholds]] = []
    for job in query.all():
        try:
            thresholds = STALE_JOB_THRESHOLDS[JobType(job.type)]
        except (KeyError, ValueError) as exc:
            raise RuntimeError(
                f"Active job {job.id} has no stale-job threshold for type {job.type!r}",
            ) from exc
        candidates.append((job, thresholds))
    return candidates


def _recover_stale_job(
    session: Session,
    job: Job,
    thresholds: JobStaleThresholds,
    now: datetime,
    worker_liveness: Mapping[JobType, WorkerLiveness] | None,
    owner_liveness: Mapping[JobOwnerStamp, Liveness] | None,
    max_queue_depth: int | None,
) -> bool:
    status = job.status
    heartbeat_at = job.heartbeat_at
    verdict = _owner_gone_verdict(job, owner_liveness) or _stale_job_verdict(
        session, job, thresholds, now, worker_liveness, max_queue_depth,
    )
    if verdict is None:
        return False
    before_stale_job_recovery_update(job)
    return _recover_stale_job_if_unchanged(
        session,
        job,
        status=status,
        heartbeat_at=heartbeat_at,
        error_message=verdict.error_message,
        error_type=verdict.error_type,
        completed_at=now,
    )


def _stale_job_verdict(
    session: Session,
    job: Job,
    thresholds: JobStaleThresholds,
    now: datetime,
    worker_liveness: Mapping[JobType, WorkerLiveness] | None,
    max_queue_depth: int | None,
) -> JobVerdict | None:
    if job.status == JobStatus.QUEUED:
        liveness = liveness_for_job_type(JobType(job.type), worker_liveness)
        waiting_since = _queue_wait_start(session, job)
        return _queued_verdict(waiting_since, thresholds, liveness, now, max_queue_depth)
    cutoff = now - timedelta(seconds=thresholds.heartbeat_seconds)
    if not _is_heartbeat_stale(job, cutoff):
        return None
    return JobVerdict(message("jobFailure.tookTooLong"), "heartbeat_lost")


def job_counts_by_type_and_status(session: Session) -> dict[str, dict[str, int]]:
    """Return {type: {status: count}} for all jobs."""
    rows = (
        session.query(Job.type, Job.status, func.count())
        .group_by(Job.type, Job.status)
        .all()
    )
    result: dict[str, dict[str, int]] = {}
    for job_type, status, count in rows:
        result.setdefault(job_type, {})[status] = count
    return result


_AGENT_JOB_TYPES: Final = (JobType.CHAT, JobType.COVER)


def last_job_failure_time(session: Session) -> datetime | None:
    """When the most recent failed job finished, or None if none ever did.

    Every path that marks a job FAILED also stamps completed_at, so the
    newest of those is the newest failure. A co-writer turn or cover
    suggestion the gateway did not run (a named AgentProblem) is no failure
    of songmaker: the gateway's owner watches the gateway.
    """
    gateway_problem = and_(
        Job.type.in_(_AGENT_JOB_TYPES),
        Job.error_type.in_(list(AgentProblem)),
    )
    newest = (
        session.query(func.max(Job.completed_at))
        .filter(Job.status == JobStatus.FAILED, not_(gateway_problem))
        .scalar()
    )
    if newest is None:
        return None
    return newest


def _duration_seconds_expr():
    """Duration expression in seconds."""
    return func.extract("epoch", Job.completed_at - Job.started_at)


@dataclass(frozen=True)
class JobDurationStats:
    """Avg/min/max duration in seconds for completed jobs."""

    avg: float | None
    min: float | None
    max: float | None


def job_duration_stats(session: Session) -> JobDurationStats:
    """Return avg/min/max duration in seconds for completed jobs."""
    duration_expr = _duration_seconds_expr()
    row = (
        session.query(
            func.avg(duration_expr),
            func.min(duration_expr),
            func.max(duration_expr),
        )
        .filter(Job.status == JobStatus.COMPLETED, Job.completed_at.isnot(None))
        .one()
    )
    return JobDurationStats(
        avg=round(row[0], 1) if row[0] is not None else None,
        min=round(row[1], 1) if row[1] is not None else None,
        max=round(row[2], 1) if row[2] is not None else None,
    )
