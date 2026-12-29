"""Application lifecycle helpers -- admin auto-setup and session cleanup."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from typing import Final

from fastapi import FastAPI
from redis.asyncio import Redis as AsyncRedis
from redis.exceptions import RedisError
from sqlalchemy.orm import Session
from tandem import Client, Lapse, Liveness, Locks, Roster, StoreError
from webauth.postgres import delete_expired

from songmaker_cli.acestep_state import decode_redis_text, remove_admissions_of_ended_jobs
from songmaker_cli.app_context import AppContext
from songmaker_cli.constants import (
    BACKGROUND_LOOP_FAILURE_THRESHOLD,
    REDIS_KEY_PREFIX,
    RESOURCE_EVENT_CLEANUP_INTERVAL_SECONDS,
    RESOURCE_EVENT_RETENTION_DAYS,
)
from songmaker_cli.cover_runner import reconcile_reaped_cover_jobs
from songmaker_cli.db.models import sessions_table
from songmaker_cli.db.queries.generations import (
    list_scored_generation_ids,
    list_unscored_generation_ids,
)
from songmaker_cli.health_types import (
    BackgroundLoopName,
    BackgroundLoopRegistry,
)
from songmaker_cli.job_timing import (
    JOB_REAPER_INTERVAL_SECONDS,
    OWNER_GONE_CHECK_INTERVAL_SECONDS,
)
from songmaker_cli.job_types import JobType, WorkerLivenessSignal
from songmaker_cli.timestamps import utcnow
from songmaker_cli.worker_liveness import (
    JobOwnerStamp,
    WorkerLiveness,
    owner_lease_liveness,
    read_kind_rosters,
)
from songmaker_cli.worker_liveness import read_worker_liveness as read_liveness_signals

log = logging.getLogger(__name__)

QUEUE_STREAM_CLEANUP_INTERVAL_SECONDS: Final = 4 * 60 * 60
QUEUE_STREAM_CLEANUP_EVERY_N_TICKS: Final = max(
    1, QUEUE_STREAM_CLEANUP_INTERVAL_SECONDS // RESOURCE_EVENT_CLEANUP_INTERVAL_SECONDS
)
# The web process owns stale-job recovery for every job type.
TICK_LOCK_FAMILY: Final = "tick"
TICK_LOCK_LASTS: Final = timedelta(seconds=60)
JOB_REAPER_LOCK_NAME: Final = "job-reaper"
SCORE_BACKFILL_LOCK_NAME: Final = "score-backfill"


def tick_locks(redis: Client) -> Locks:
    """The locks that let one web process run each periodic tick.

    A tick takes its lock and never releases it: the lock lasts ``TICK_LOCK_LASTS``, which is the
    throttle, so the other processes skip every tick inside that span. After a Redis restart
    ``acquire`` returns None for the same span, and every process skips its ticks until then.
    """
    return Locks(
        redis, key_prefix=REDIS_KEY_PREFIX, family=TICK_LOCK_FAMILY, lasts=TICK_LOCK_LASTS,
    )


def cleanup_expired_resource_events(ctx: AppContext) -> int:
    """Delete delivered event history beyond retention, preserving cursors."""
    from songmaker_cli.db.queries.resource_events import delete_resource_events_before

    cutoff = utcnow() - timedelta(days=RESOURCE_EVENT_RETENTION_DAYS)
    with ctx.db() as session:
        deleted = delete_resource_events_before(session, cutoff)
        session.commit()
    if deleted:
        log.info("resource_events.cleaned", extra={"deleted_count": deleted})
    return deleted


async def resource_event_cleanup_loop(app: FastAPI) -> None:
    """Run periodic background maintenance for the server lifetime.

    Sweeps expired resource-event history every tick and the queue-stream
    snapshot cache every ``QUEUE_STREAM_CLEANUP_EVERY_N_TICKS`` ticks. The
    queue-stream sweep used to run inline on every snapshot request, holding
    that request's DB session for the duration; it now runs here instead so
    request latency is decoupled from cache-directory size.
    """
    from songmaker_cli.queue_streams import cleanup_expired_queue_streams

    ctx: AppContext = app.state.ctx
    registry = ctx.background_loops
    tick = 0
    while True:
        await asyncio.sleep(RESOURCE_EVENT_CLEANUP_INTERVAL_SECONDS)
        tick += 1
        error: Exception | None = None
        try:
            await asyncio.to_thread(cleanup_expired_resource_events, ctx)
        except Exception as exc:
            error = exc
            log.exception("resource_event_cleanup.failed")
        if tick % QUEUE_STREAM_CLEANUP_EVERY_N_TICKS == 0:
            try:
                await asyncio.to_thread(cleanup_expired_queue_streams, ctx)
            except Exception as exc:
                if error is None:
                    error = exc
                log.exception("queue_stream_cleanup.failed")
        if error is None:
            registry.record_success(BackgroundLoopName.RESOURCE_EVENT_CLEANUP)
        else:
            registry.record_failure(BackgroundLoopName.RESOURCE_EVENT_CLEANUP, error)


def pick_unscored_generations(session: Session, limit: int) -> list[tuple[str, str]]:
    """Return (generation_id, song_id) for up to ``limit`` scoreless generations no job serves.

    A take with a queued or running score job is left out. Oldest first, so a
    long-standing backlog of generations that predate auto-scoring drains before
    generations an auto-score attempt recently failed to reach.
    """
    return list_unscored_generation_ids(session, limit)


def _backfill_attempt_key(gen_id: str) -> str:
    from songmaker_cli.constants import SCORE_BACKFILL_ATTEMPTS_KEY_PREFIX

    return f"{SCORE_BACKFILL_ATTEMPTS_KEY_PREFIX}:{gen_id}"


async def record_backfill_attempt(redis: AsyncRedis, gen_id: str) -> None:
    """Bump ``gen_id``'s backfill attempt counter and refresh its TTL.

    Tracking only covers attempts the backfill loop itself makes — the
    real-time auto-score trigger on a fresh generation never touches this.
    """
    from songmaker_cli.constants import (
        SCORE_BACKFILL_ATTEMPT_TTL_SECONDS,
        SCORE_BACKFILL_TRACKED_SET_KEY,
    )

    key = _backfill_attempt_key(gen_id)
    await redis.incr(key)
    await redis.expire(key, SCORE_BACKFILL_ATTEMPT_TTL_SECONDS)
    await redis.sadd(SCORE_BACKFILL_TRACKED_SET_KEY, gen_id)


async def exhausted_backfill_ids(redis: AsyncRedis, gen_ids: list[str]) -> set[str]:
    """Ids that already hit ``SCORE_BACKFILL_MAX_ATTEMPTS``.

    These are skipped until their attempt counter's TTL lapses, so a
    chronically-unscorable generation cannot keep winning the same
    oldest-first batch and starve the rest of the backlog.
    """
    from songmaker_cli.constants import SCORE_BACKFILL_MAX_ATTEMPTS

    if not gen_ids:
        return set()
    counts = await redis.mget([_backfill_attempt_key(gen_id) for gen_id in gen_ids])
    return {
        gen_id
        for gen_id, raw_count in zip(gen_ids, counts, strict=True)
        if (decoded := decode_redis_text(raw_count)) is not None
        and int(decoded) >= SCORE_BACKFILL_MAX_ATTEMPTS
    }


async def clear_resolved_backfill_attempts(ctx: AppContext, redis: AsyncRedis) -> None:
    """Drop attempt-tracking for a tracked generation that now has a score.

    Covers both a backfill dispatch that eventually succeeded and a
    generation scored some other way (e.g. a manual re-score) while it was
    still being tracked here — either way it no longer needs a counter, and
    dropping it now (rather than waiting out the TTL) frees its budget
    immediately if it were ever to regress.
    """
    from songmaker_cli.constants import SCORE_BACKFILL_TRACKED_SET_KEY
    tracked_raw = await redis.smembers(SCORE_BACKFILL_TRACKED_SET_KEY)
    if not tracked_raw:
        return
    tracked_ids = [decode_redis_text(gen_id) for gen_id in tracked_raw]

    with ctx.db() as session:
        resolved = list_scored_generation_ids(session, tracked_ids)

    for gen_id in resolved:
        await redis.delete(_backfill_attempt_key(gen_id))
        await redis.srem(SCORE_BACKFILL_TRACKED_SET_KEY, gen_id)


@dataclass(frozen=True)
class BackfillResult:
    dispatched: int
    first_error: Exception | None


async def backfill_unscored_generations(
    ctx: AppContext,
    redis: AsyncRedis,
) -> BackfillResult:
    """Auto-score one throttled batch of unscored generations no score job serves.

    Covers both a generation that predates auto-scoring and one an earlier
    auto-score attempt could not reach (worker down, enqueue failure) — both
    look identical here: no ``Score`` row and no queued or running score job.
    A take with such a job is not dispatched and spends no attempt. Each
    generation is handled independently so one bad row cannot stop the rest of
    the batch, and a generation that keeps failing to ever get a score row is
    skipped after ``SCORE_BACKFILL_MAX_ATTEMPTS`` so it cannot starve the rest
    of the backlog out of every batch.

    An attempt is on record before the job is created, so a take whose counter
    cannot be written gets no job. Without a live scoring worker nothing is
    tried or counted and the tick ends, since every further take would meet the
    same answer; that is no failure of this loop.
    """
    from songmaker_cli.constants import (
        SCORE_BACKFILL_BATCH_SIZE,
        SCORE_BACKFILL_CANDIDATE_POOL_SIZE,
    )
    from songmaker_cli.jobs.generation import AutoScoreOutcome, auto_score_generation

    await clear_resolved_backfill_attempts(ctx, redis)

    with ctx.db() as session:
        candidates = pick_unscored_generations(session, SCORE_BACKFILL_CANDIDATE_POOL_SIZE)

    exhausted = await exhausted_backfill_ids(redis, [gen_id for gen_id, _song_id in candidates])
    eligible = [
        (gen_id, song_id) for gen_id, song_id in candidates if gen_id not in exhausted
    ][:SCORE_BACKFILL_BATCH_SIZE]

    dispatched = 0
    first_error: Exception | None = None
    for gen_id, song_id in eligible:
        try:
            outcome = await auto_score_generation(
                redis, ctx.db, gen_id, song_id,
                before_creation=partial(record_backfill_attempt, redis, gen_id),
            )
            if outcome is AutoScoreOutcome.NO_LIVE_WORKER:
                break
            if outcome is AutoScoreOutcome.QUEUED:
                dispatched += 1
        except Exception as exc:
            log.exception("score_backfill.generation_failed", extra={"generation_id": gen_id})
            if first_error is None:
                first_error = exc
    return BackfillResult(dispatched=dispatched, first_error=first_error)


async def score_backfill_loop(app: FastAPI) -> None:
    """Run the throttled score-backfill tick for the server lifetime.

    Uses a tandem lock so only one web replica dispatches a given tick's batch.
    """
    from songmaker_cli.constants import SCORE_BACKFILL_INTERVAL_SECONDS

    ctx: AppContext = app.state.ctx
    registry = ctx.background_loops
    locks = tick_locks(ctx.async_redis)
    while True:
        await asyncio.sleep(SCORE_BACKFILL_INTERVAL_SECONDS)
        try:
            if await locks.acquire(SCORE_BACKFILL_LOCK_NAME) is None:
                registry.record_success(BackgroundLoopName.SCORE_BACKFILL)
                continue
            result = await backfill_unscored_generations(ctx, ctx.async_redis)
            if result.first_error is not None:
                registry.record_failure(BackgroundLoopName.SCORE_BACKFILL, result.first_error)
            else:
                registry.record_success(BackgroundLoopName.SCORE_BACKFILL)
            if result.dispatched:
                log.info("score_backfill.dispatched", extra={"dispatched_count": result.dispatched})
        except Exception as exc:
            registry.record_failure(BackgroundLoopName.SCORE_BACKFILL, exc)
            log.exception("score_backfill_tick.failed")


def read_worker_liveness(
    ctx: AppContext, rosters: Mapping[WorkerLivenessSignal, Roster | None],
) -> dict[JobType, WorkerLiveness]:
    """Read lifecycle liveness after the database owner supplies the registry."""
    from songmaker_cli.db.queries.workers import list_worker_identities

    with ctx.db() as session:
        worker_ids = [worker.id for worker in list_worker_identities(session)]
    return read_liveness_signals(ctx.redis, worker_ids, rosters=rosters)


def reap_stale_jobs(
    ctx: AppContext,
    *,
    now: datetime | None = None,
    worker_liveness: Mapping[JobType, WorkerLiveness] | None = None,
    rosters: Mapping[WorkerLivenessSignal, Roster | None] | None = None,
) -> int:
    """Terminalize every stale job according to the shared type table.

    ``rosters`` is what the caller read of each worker kind's leases (``read_kind_rosters``); it
    matters only when ``worker_liveness`` is not given.
    """
    recovered_count = _recover_stale_jobs(ctx, now, worker_liveness, rosters)
    reconcile_admitted_generations(ctx)
    return recovered_count


def _recover_stale_jobs(
    ctx: AppContext,
    now: datetime | None,
    worker_liveness: Mapping[JobType, WorkerLiveness] | None,
    rosters: Mapping[WorkerLivenessSignal, Roster | None] | None,
) -> int:
    from songmaker_cli.db.queries.jobs import recover_stale_jobs_by_age_and_type

    if worker_liveness is None:
        worker_liveness = read_worker_liveness(ctx, rosters or {})
    with ctx.db() as session:
        recovered = recover_stale_jobs_by_age_and_type(
            session, now=now, worker_liveness=worker_liveness,
        )
        session.commit()
    recovered_count = sum(recovered.values())
    if recovered_count:
        log.warning("stale_jobs.recovered", extra={"recovered_count": recovered_count})
    return recovered_count


def reconcile_admitted_generations(ctx: AppContext) -> int:
    """Remove from every ACE-Step worker's queue depth the admissions whose job has ended.

    A generation killed after its admission never releases it, whichever path then failed its job.
    Run after the recovery has committed, it removes exactly the ids the database calls terminal,
    so an admission made meanwhile stays. A Redis that cannot be reached leaves the depth for the
    next pass, so the database clean-ups and the start of the server never wait on it. Returns the
    number of ids removed.
    """
    from songmaker_cli.db.queries.jobs import terminal_job_ids
    from songmaker_cli.db.queries.workers import list_worker_identities

    def ended_among(job_ids: Collection[str]) -> set[str]:
        with ctx.db() as session:
            return terminal_job_ids(session, job_ids)

    with ctx.db() as session:
        worker_ids = [worker.id for worker in list_worker_identities(session)]
    try:
        removed = sum(
            remove_admissions_of_ended_jobs(ctx.redis, worker_id, ended_among)
            for worker_id in worker_ids
        )
    except RedisError:
        log.warning("queue_depth.reconcile_failed", exc_info=True)
        return 0
    if removed:
        log.warning("queue_depth_admissions.removed", extra={"removed_count": removed})
    return removed


def reconcile_crashed_loras(ctx: AppContext) -> int:
    """Settle LoRAs stuck in active statuses when their job is terminal.

    Runs at web-process startup and on every :func:`stale_job_reaper_loop`
    tick. If the music worker crashed mid-training, the LoRA row stays in
    PREPROCESSING / TRAINING / EXPORTING even though no job is running. It
    delegates locked, per-LoRA database reconciliation and post-commit
    filesystem cleanup to the LoRA job owner after the lifecycle reaper has
    terminalized its job.

    Returns the number of rows reconciled.
    """
    from songmaker_cli.jobs.lora_training import reconcile_crashed_loras as reconcile

    reconciled = reconcile(ctx.db, ctx.audio_dir, ctx.object_store)
    if reconciled:
        log.info("crashed_loras.reconciled", extra={"reconciled_count": reconciled})
    return reconciled


def run_stale_job_reaper_tick(
    ctx: AppContext,
    *,
    now: datetime | None = None,
    rosters: Mapping[WorkerLivenessSignal, Roster | None] | None = None,
) -> tuple[int, int]:
    """Reap all stale jobs, reconcile crashed LoRAs and clean ended covers for one tick.

    Returns ``(jobs_recovered, loras_reconciled)``.
    """
    recovered_jobs = _recover_stale_jobs(ctx, now, None, rosters)
    reconciled_loras = reconcile_crashed_loras(ctx)
    reconcile_reaped_cover_jobs(ctx.db, ctx.audio_dir)
    reconcile_admitted_generations(ctx)
    return recovered_jobs, reconciled_loras


async def stale_job_reaper_loop(app: FastAPI) -> None:
    """Run stale-job reaping and LoRA reconciliation for the server lifetime.

    The lifecycle loop is the one periodic job-reaper owner. It uses the same
    tandem lock as ``score_backfill_loop`` so one web replica handles each tick.
    """
    ctx: AppContext = app.state.ctx
    registry = ctx.background_loops
    locks = tick_locks(ctx.async_redis)
    while True:
        await asyncio.sleep(JOB_REAPER_INTERVAL_SECONDS)
        try:
            if await locks.acquire(JOB_REAPER_LOCK_NAME) is None:
                registry.record_success(BackgroundLoopName.STALE_JOB_REAPER)
                continue
            rosters = await read_kind_rosters(ctx.kind_leases)
            await asyncio.to_thread(run_stale_job_reaper_tick, ctx, rosters=rosters)
        except Exception as exc:
            registry.record_failure(BackgroundLoopName.STALE_JOB_REAPER, exc)
            log.exception("stale_job_reaper_tick.failed")
        else:
            registry.record_success(BackgroundLoopName.STALE_JOB_REAPER)


async def fail_jobs_of_dead_owners(ctx: AppContext) -> int:
    """Fail the active jobs whose lease generation is gone, then clean their covers and voices.

    A job fails only when the lease generation it names is gone: its owner's lease ended, or
    started anew under another generation. A job that names no generation fails with its owner.
    This process's own jobs are judged like any other's: those of a generation its lease lost
    fail although the process lives on. A Redis that cannot be read, or that may have restarted
    empty, reads UNKNOWN. A job written after the stamps were read is left alone.
    """
    stamps = await asyncio.to_thread(_active_job_owner_stamps, ctx)
    owner_liveness = await owner_lease_liveness(ctx.owner_leases, stamps)
    return await asyncio.to_thread(_fail_jobs_of_gone_owners, ctx, owner_liveness)


async def reconcile_ended_covers(ctx: AppContext) -> None:
    """Clean what every cover whose stored status has ended left behind, whichever owner ran it.

    The stored status is the fence: a job that another process failed while this one's lease had
    lapsed stays failed, for a write to an ended job changes nothing.
    """
    await asyncio.to_thread(reconcile_reaped_cover_jobs, ctx.db, ctx.audio_dir)


def _active_job_owner_stamps(ctx: AppContext) -> set[JobOwnerStamp]:
    from songmaker_cli.db.queries.jobs import active_job_owner_stamps

    with ctx.db() as session:
        return active_job_owner_stamps(session)


def _fail_jobs_of_gone_owners(
    ctx: AppContext, owner_liveness: Mapping[JobOwnerStamp, Liveness],
) -> int:
    from songmaker_cli.db.queries.jobs import recover_jobs_of_dead_owners

    with ctx.db() as session:
        recovered = recover_jobs_of_dead_owners(session, owner_liveness)
        session.commit()
    recovered_count = sum(recovered.values())
    if recovered_count:
        reconcile_reaped_cover_jobs(ctx.db, ctx.audio_dir)
        reconcile_crashed_loras(ctx)
    reconcile_admitted_generations(ctx)
    return recovered_count


async def owner_lapse_loop(app: FastAPI) -> None:
    """Fail the jobs of an owner as soon as its lease lapses, on the one web process that claims it.

    A lapse is only a trigger: the pass reads liveness again, so the jobs of the lapsed
    generation fail and those an owner that started anew has written since keep running, and
    a lapse lost with a Redis restart is found by ``owner_gone_reaper_loop``. The lapses of every
    worker kind's family are served beside them, so each family's state ends with its leases.
    """
    ctx: AppContext = app.state.ctx
    registry = ctx.background_loops

    async def fail_jobs_of_lapsed_owner(_lapse: Lapse) -> None:
        try:
            await fail_jobs_of_dead_owners(ctx)
        except Exception as exc:
            registry.record_failure(BackgroundLoopName.OWNER_LAPSES, exc)
            raise
        registry.record_success(BackgroundLoopName.OWNER_LAPSES)

    every = timedelta(seconds=OWNER_GONE_CHECK_INTERVAL_SECONDS)
    async with asyncio.TaskGroup() as serving:
        serving.create_task(ctx.owner_leases.serve_lapses(fail_jobs_of_lapsed_owner, every=every))
        for leases in ctx.kind_leases.values():
            serving.create_task(leases.serve_lapses(_end_worker_lapse, every=every))


async def _end_worker_lapse(_lapse: Lapse) -> None:
    """Take a worker's lapse off its kind's queue, which ends the lease's last traces in Redis.

    The jobs of that worker fail through its owner lease, so the lapse needs no pass of its own;
    the sweep and the hand-out clear the family's holders and lapses.
    """


class OwnerLeaseNotAliveError(Exception):
    """The lease this process keeps is not alive in Redis: its renewals do not land."""


async def record_own_owner_lease_health(ctx: AppContext, registry: BackgroundLoopRegistry) -> None:
    """Show whether tandem's lease of this process is live; tandem only logs a failed renewal.

    The roster is read from the lease alone.
    """
    try:
        if ctx.owner_id not in (await ctx.owner_leases.live()).holders:
            raise OwnerLeaseNotAliveError(ctx.owner_id)
    except (StoreError, OwnerLeaseNotAliveError) as exc:
        registry.record_failure(BackgroundLoopName.OWNER_LEASE, exc)
        log.warning("owner_lease.lost", exc_info=True)
    else:
        registry.record_success(BackgroundLoopName.OWNER_LEASE)


async def owner_gone_reaper_loop(app: FastAPI) -> None:
    """Fail the jobs of processes that are gone, on every web process.

    No lock orders the processes: each failing update is conditional on the row
    it read, so the second one to reach a job changes nothing. Each tick also reads
    this process's own lease into the ``owner_lease`` health.
    """
    ctx: AppContext = app.state.ctx
    registry = ctx.background_loops
    while True:
        await asyncio.sleep(OWNER_GONE_CHECK_INTERVAL_SECONDS)
        await record_own_owner_lease_health(ctx, registry)
        try:
            await fail_jobs_of_dead_owners(ctx)
        except Exception as exc:
            registry.record_failure(BackgroundLoopName.OWNER_GONE_REAPER, exc)
            log.exception("owner_gone_pass.failed")
        else:
            registry.record_success(BackgroundLoopName.OWNER_GONE_REAPER)


def cleanup_sessions(ctx: AppContext) -> int:
    """Commit expired-session removal without changing surviving sessions."""
    with ctx.db() as db:
        purged = delete_expired(db.connection(), sessions_table, utcnow())
        db.commit()
    return purged


async def session_cleanup_loop(
    app: FastAPI, *, wait: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    from songmaker_cli.constants import SESSION_CLEANUP_INTERVAL_SECONDS

    ctx: AppContext = app.state.ctx
    registry = ctx.background_loops

    while True:
        await wait(SESSION_CLEANUP_INTERVAL_SECONDS)
        try:
            purged = await asyncio.to_thread(cleanup_sessions, ctx)
            if purged:
                log.info("sessions.purged", extra={"purged_count": purged})
        except Exception as exc:
            consecutive_failures = registry.record_failure(BackgroundLoopName.SESSION_CLEANUP, exc)
            if consecutive_failures >= BACKGROUND_LOOP_FAILURE_THRESHOLD:
                log.exception(
                    "session_cleanup.failed_repeatedly",
                    extra={"consecutive_failure_count": consecutive_failures},
                )
            else:
                log.warning("session_cleanup.failed", exc_info=True)
        else:
            registry.record_success(BackgroundLoopName.SESSION_CLEANUP)
