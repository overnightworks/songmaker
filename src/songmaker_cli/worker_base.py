"""Shared infrastructure for the workers.

Provides the WorkerBase class subclassed by MusicWorker and ScoringWorker.
Owns DB engine lifecycle, the worker's owner lease and readiness record, orphan-file audit and
``run``, the process's whole life from the stop-signal handlers to the end of the lease.
A web process fails the jobs of a worker whose lease is gone; no worker fails another's jobs.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import signal
import threading
import uuid
from asyncio import timeout as time_limit
from collections.abc import Awaitable, Callable, Coroutine
from contextlib import AsyncExitStack, suppress
from datetime import timedelta
from pathlib import Path
from typing import ClassVar, Final

from logline import StepTimer, configure, unit_trace
from redis.asyncio import Redis as AsyncRedis
from tandem import WakeChannel

from songmaker_cli.db.database_url import connection_url_from_settings
from songmaker_cli.db.engine import init_db
from songmaker_cli.db.queries.jobs import (
    JOB_ERROR_TOOK_TOO_LONG,
    claim_next_queued_job,
    get_job,
)
from songmaker_cli.job_payloads import JobPayload
from songmaker_cli.job_queue import (
    QUEUE_POLL_INTERVAL_SECONDS,
    ClaimedJob,
    JobQueue,
    app_wake_channel,
    serve_queue,
)
from songmaker_cli.job_timing import OWNER_LEASE_REFRESH_SECONDS
from songmaker_cli.job_types import JobFunction, JobStatus, JobType, WorkerLivenessSignal
from songmaker_cli.jobs._runtime import update_job
from songmaker_cli.redis_client import create_async_redis
from songmaker_cli.settings import Settings, get_settings
from songmaker_cli.words import Message, message
from songmaker_cli.worker_liveness import (
    JobOwner,
    keep_owner_lease,
    keep_readiness_recorded,
    owner_leases,
    worker_kind_leases,
)

log = logging.getLogger(__name__)

CRON_ENDED_EVENT: Final = "cron_job.ended"
JOB_FAILED_REASON = "job_failed"
JOB_STATUS_UNREADABLE_REASON = "status_unreadable"
STOP_SIGNALS: Final = (signal.SIGINT, signal.SIGTERM)


class WorkerStopRequested(Exception):
    """A stop signal arrived while the worker waited for its database."""


def logged_job[Result](
    job_name: str,
    job: Callable[[str, JobPayload | None], Awaitable[Result]],
    *,
    status_of: Callable[[str], JobStatus | None] | None = None,
) -> Callable[[str, JobPayload | None], Awaitable[Result]]:
    """Wrap a claimed job so it runs in a trace of its own and writes one ``queued_job.ended`` line.

    The trace ends with the job, so a failed job leaves nothing for the next one.

    The line carries the job's function name and its job id: ids only, never the job's content.
    A job records its result in its row and returns normally, so ``status_of`` names how that
    row reads once the job returned: ``failed`` ends the line as failed (reason ``job_failed``)
    and ``cancelled`` as cancelled; any other status, or none, leaves it ``ok``. A status that
    cannot be read never fails the job, which finished: the line ends as failed, reason
    ``status_unreadable``, as a warning, and a warning names the read's exception class.
    """

    @functools.wraps(job)
    async def run(job_id: str, payload: JobPayload | None) -> Result:
        with unit_trace(None):
            async with StepTimer(
                "queued_job.ended", log, job_function=job_name, job_id=job_id,
            ) as timer:
                result = await job(job_id, payload)
                if status_of is not None:
                    status = await _read_status(status_of, job_id, timer)
                    if status is JobStatus.FAILED:
                        timer.fail(JOB_FAILED_REASON)
                    elif status is JobStatus.CANCELLED:
                        timer.end_cancelled()
                return result

    return run


def cron_timer(cron_name: str) -> StepTimer:
    """The timer of one cron run: its block writes the run's one ``cron_job.ended`` line.

    The cron's own counts go on it with ``add`` before the block ends.
    """
    return StepTimer(CRON_ENDED_EVENT, log, job_function=cron_name)


def logged_cron[Result](
    cron_name: str, body: Callable[[], Awaitable[Result]],
) -> Callable[[], Awaitable[Result]]:
    """Wrap a cron's body so it writes its one ``cron_job.ended`` line naming the cron.

    A cron runs inside the handling trace of the claiming loop that hands it over: this line
    opens no trace of its own but nests in that handling's span, so a failure line shares its
    ``trace_id`` with the loop's lines for the same key.
    """

    @functools.wraps(body)
    async def run() -> Result:
        async with cron_timer(cron_name):
            return await body()

    return run


async def _cut(body: asyncio.Task[None], job_id: str) -> None:
    """Cancel the body of a cut job and wait for its end."""
    body.add_done_callback(functools.partial(_log_error_raised_after_cut, job_id))
    body.cancel()
    await asyncio.wait({body})


def _log_error_raised_after_cut(job_id: str, body: asyncio.Task[None]) -> None:
    """The cut already decided the job's end, so its body's error is only logged."""
    if not body.cancelled() and (error := body.exception()) is not None:
        log.error("job.raised_after_cut", extra={"job_id": job_id}, exc_info=error)


async def _read_status(
    status_of: Callable[[str], JobStatus | None], job_id: str, timer: StepTimer
) -> JobStatus | None:
    try:
        return await asyncio.to_thread(status_of, job_id)
    except Exception as error:
        timer.handled()
        timer.fail(JOB_STATUS_UNREADABLE_REASON)
        log.warning(
            "queued_job.status_unreadable",
            extra={"job_id": job_id, "error_type": type(error).__name__},
        )
        return None


class WorkerBase:
    """Base class of the workers that claim their queue's jobs from PostgreSQL.

    Subclasses set the ClassVars (service_name, queue, job_types, lease_kind), implement
    ``run_job`` and say in ``limit_repeats`` how often a job's time limit counts. How a claimed
    job ends when its limit or a shutdown cuts it is decided here alone.
    The instance owns the DB engine + factory and the process's owner id: its jobs carry the id
    from the moment they run, and its lease says the process lives.

    ``run`` is the entry point of the worker's process.
    """

    service_name: ClassVar[str]
    queue: ClassVar[JobQueue]
    job_types: ClassVar[tuple[JobType, ...]]
    lease_kind: ClassVar[WorkerLivenessSignal | None] = None
    """The worker kind whose lease family this worker renews beside its owner lease, if any.
    A kind without a row in ``WORKER_KINDS`` fails the worker's start."""

    def __init__(
        self, settings: Settings | None = None, *, readiness_file: Path,
    ) -> None:
        self._settings = settings or get_settings()
        self._readiness_file = readiness_file
        self._db_engine = None
        self._db_factory = None
        self._db_lock = threading.Lock()
        self.owner_id = str(uuid.uuid4())
        self.owner: JobOwner
        self._owner_redis: AsyncRedis
        self.wake_channel: WakeChannel
        self._lease_stack: AsyncExitStack | None = None
        self._stop_requested = threading.Event()
        self._places: asyncio.Semaphore

    def worker_name(self) -> str:
        """Return the stable, human-readable name derived from owned job types."""
        return "+".join(self.job_types)

    def get_db_factory(self):
        with self._db_lock:
            if self._db_factory is None:
                self._db_factory = init_db(
                    connection_url_from_settings(self._settings),
                    sleep=self._wait_unless_stop_requested,
                )
                self._db_engine = self._db_factory.kw["bind"]
        return self._db_factory

    def _wait_unless_stop_requested(self, seconds: float) -> None:
        """Pause between two tries to reach the database; a stop request ends the wait."""
        if self._stop_requested.wait(seconds):
            raise WorkerStopRequested

    def audio_dir(self) -> Path:
        return Path(self._settings.audio_dir)

    def data_dir(self) -> Path:
        return Path(self._settings.data_dir)

    def job_status(self, job_id: str) -> JobStatus | None:
        """The status the job's row holds now, or none for a job without a row."""
        with self.get_db_factory()() as session:
            job = get_job(session, job_id)
            return None if job is None else JobStatus(job.status)

    def fail_job(self, job_id: str, reason: Message, error_type: str) -> None:
        """End a claimed job as failed, saying why in the stored message and error type."""
        update_job(
            self.get_db_factory(), job_id, JobStatus.FAILED,
            error_message=reason, error_type=error_type,
        )

    def fail_job_without_payload(self, job_id: str) -> None:
        """End a claimed job whose row holds no arguments to run it with."""
        log.error("job_payload.missing", extra={"job_id": job_id})
        self.fail_job(job_id, message["jobFailure.unexpected"](), "setup_error")

    def claim_next_job(self) -> ClaimedJob | None:
        """Claim the job of this worker's types that is due first for this process, or none.

        The row's arguments are read before the claim commits, so the caller needs no session.
        """
        with self.get_db_factory()() as session:
            job = claim_next_queued_job(session, self.owner, *self.job_types)
            claimed = None if job is None else ClaimedJob(job.id, JobType(job.type), job.payload)
            session.commit()
        return claimed

    async def run_claimed(self, claimed: ClaimedJob) -> None:
        """Run the claimed row within its time limit, writing the job's one line."""
        run = logged_job(
            JobFunction(claimed.job_type),
            functools.partial(self._run_within_limit, claimed.job_type),
            status_of=self.job_status,
        )
        await run(claimed.job_id, claimed.payload)

    async def run_job(self, job_id: str, payload: JobPayload | None) -> None:
        """The work of one claimed job; it writes its own result and errors to the row."""
        raise NotImplementedError

    async def limit_repeats(self, payload: JobPayload | None) -> int:
        """How often the time limit counts for a job with these arguments, at least once."""
        del payload
        return 1

    async def _run_within_limit(
        self, job_type: JobType, job_id: str, payload: JobPayload | None,
    ) -> None:
        """Run the job's body as a task of its own and decide how a cut one ends.

        At the time limit the verdict is written first and the body cancelled after it, so the
        body's cleanup finds an ended row and nothing it still does changes that row. A shutdown
        cancels the body and writes nothing: the row stays for the owner reaper. A body that
        has ended when the limit passes keeps its own outcome.
        """
        seconds = self._settings.job_time_limit_seconds(
            job_type, repeats=await self.limit_repeats(payload),
        )
        body = asyncio.create_task(self.run_job(job_id, payload))
        try:
            with suppress(TimeoutError):
                async with time_limit(seconds):
                    await asyncio.wait({body})
            timed_out = not body.done()
            if timed_out:
                log.error("job.timed_out", extra={"job_id": job_id})
                await asyncio.to_thread(
                    self.fail_job, job_id,
                    JOB_ERROR_TOOK_TOO_LONG.error_message, JOB_ERROR_TOOK_TOO_LONG.error_type,
                )
        except BaseException:
            await _cut(body, job_id)
            raise
        if timed_out:
            await _cut(body, job_id)
        else:
            body.result()

    async def serve_queued_jobs(self) -> None:
        """Claim and run the jobs queued for this worker until cancelled."""
        await serve_queue(
            self.wake_channel, self.queue,
            claim=self.claim_next_job, run=self.run_claimed,
            places=self._places, poll_interval=QUEUE_POLL_INTERVAL_SECONDS,
            drain_seconds=self._settings.worker_drain_timeout,
        )

    def servings(self) -> tuple[Coroutine[None, None, None], ...]:
        """What ``run`` serves together until a stop signal or the failure of one of them."""
        return (self.serve_queued_jobs(),)

    async def run(self) -> None:
        """Serve as a process: handle stop signals, start, serve until stopped, then stop.

        The stop-signal handlers are installed before ``start``, so a signal while the worker
        waits for its database or opens its lease ends it through ``stop`` like one while it
        serves. The servings are the tasks of one group: a stop cancels each once, which lets a
        running job drain, and a serving that raises cancels the others and ends the worker with
        its error, since a worker that serves only part of its work while its lease says it lives
        would be a silent failure. The database and the lease end only after every serving has.
        """
        lifecycle = asyncio.create_task(self._start_serve_and_stop())
        loop = asyncio.get_running_loop()
        for stop_signal in STOP_SIGNALS:
            loop.add_signal_handler(stop_signal, self._request_stop, lifecycle)
        try:
            await lifecycle
        except asyncio.CancelledError:
            if not self._stop_requested.is_set():
                raise
        finally:
            for stop_signal in STOP_SIGNALS:
                loop.remove_signal_handler(stop_signal)

    def _request_stop(self, lifecycle: asyncio.Task[None]) -> None:
        """Cancel the lifecycle once; a second cancel would cut the drain of its running jobs."""
        self._stop_requested.set()
        if not lifecycle.cancelling():
            lifecycle.cancel()

    async def _start_serve_and_stop(self) -> None:
        try:
            await self.start()
            async with asyncio.TaskGroup() as group:
                for serving in self.servings():
                    group.create_task(serving)
        finally:
            await self.stop()

    async def start(self) -> None:
        """Open the database, then say this process lives."""
        configure(self.service_name)

        log.info("worker.started", extra={"worker_name": self.worker_name()})
        # Opening the database may wait for it to start, in a thread so that a stop signal
        # reaches the loop; the lease says "alive" only after.
        await asyncio.to_thread(self.get_db_factory)
        await self._start_owner_lease()
        log.info("worker.ready", extra={"worker_name": self.worker_name()})

    async def stop(self) -> None:
        if self._lease_stack is not None:
            await self._release_owner_lease()

        if self._db_engine is not None:
            self._db_engine.dispose()
            log.info("database_pool.disposed")

    async def _start_owner_lease(self) -> None:
        """Say this process lives, on a client of its own with retries and timeouts."""
        self._owner_redis = create_async_redis(
            self._settings.redis_url, self._settings.redis_password,
        )
        self.wake_channel = app_wake_channel(self._owner_redis)
        self._lease_stack = AsyncExitStack()
        leases = owner_leases(self._owner_redis)
        try:
            self.owner = await self._lease_stack.enter_async_context(
                keep_owner_lease(leases, self.owner_id),
            )
            if self.lease_kind is not None:
                await self._lease_stack.enter_async_context(
                    worker_kind_leases(self._owner_redis, self.lease_kind).kept(
                        self.owner_id, every=timedelta(seconds=OWNER_LEASE_REFRESH_SECONDS),
                    ),
                )
            await self._lease_stack.enter_async_context(
                keep_readiness_recorded(leases, self.owner_id, self._readiness_file),
            )
        except BaseException:
            await self._owner_redis.aclose()
            await self._lease_stack.aclose()
            raise

    async def _release_owner_lease(self) -> None:
        """End the lease so a web process fails this worker's jobs within one tick."""
        await self._lease_stack.aclose()
        await self._owner_redis.aclose()

    def audit_orphaned_files(self) -> None:
        """Log audio files on disk that have no matching DB record."""
        try:
            self._audit_orphaned_files_inner()
        except Exception:
            log.warning("orphaned_file_audit.failed", exc_info=True)

    def _audit_orphaned_files_inner(self) -> None:
        from songmaker_cli.db.queries.generations import all_generation_paths

        audio_dir = self.audio_dir()
        if not audio_dir.exists():
            return

        with self.get_db_factory()() as session:
            known_paths = all_generation_paths(session)

        orphans: list[Path] = []
        for user_dir in audio_dir.iterdir():
            if not user_dir.is_dir():
                continue
            for audio_file in user_dir.iterdir():
                if audio_file.suffix not in (".mp3", ".wav"):
                    continue
                rel = f"{user_dir.name}/{audio_file.name}"
                if rel not in known_paths:
                    orphans.append(audio_file)

        if orphans:
            log.warning("orphaned_audio.found", extra={"file_count": len(orphans)})
