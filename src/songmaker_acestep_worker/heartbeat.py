from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from typing import Any

from redis.asyncio import Redis
from tandem import Lapse, Liveness

from songmaker_acestep_engine.constants import admitted_key, worker_state_key
from songmaker_acestep_engine.worker_redis import (
    acestep_worker_leases,
    gpu_hold_locks,
    read_queue_depth,
)
from songmaker_acestep_worker.child_tasks import settle_child_task

log = logging.getLogger(__name__)

DEFAULT_INTERVAL_SECONDS = 5.0
DEFAULT_TTL_SECONDS = 15
LAPSE_SERVE_INTERVAL = timedelta(seconds=5)


async def gpu_hold_matches(redis: Redis, worker_id: str, generation: str) -> bool:
    state = await gpu_hold_locks(redis).state(worker_id)
    return state.liveness is Liveness.ALIVE and state.generation == generation


async def gpu_hold_remaining_seconds(redis: Redis, worker_id: str) -> int | None:
    state = await gpu_hold_locks(redis).state(worker_id)
    if state.liveness is not Liveness.ALIVE or state.remaining is None:
        return None
    return math.ceil(state.remaining.total_seconds())


async def reserve_gpu_hold(redis: Redis, worker_id: str) -> str | None:
    """The generation of a new hold, or None while a generation is queued or a hold is live.

    The depth is read again after ``acquire``: an admission that read the lock free before it
    has raised the depth by then, and one that comes after it reads the lock held.
    """
    if await read_queue_depth(redis, worker_id) > 0:
        return None
    generation = await gpu_hold_locks(redis).acquire(worker_id)
    if generation is None:
        return None
    if await read_queue_depth(redis, worker_id) > 0:
        await release_gpu_hold(redis, worker_id, generation)
        return None
    return generation


async def renew_gpu_hold(redis: Redis, worker_id: str, generation: str) -> bool:
    return await gpu_hold_locks(redis).extend(worker_id, generation)


async def release_gpu_hold(redis: Redis, worker_id: str, generation: str) -> bool:
    return await gpu_hold_locks(redis).release(worker_id, generation)


async def release_orphaned_gpu_hold(redis: Redis, worker_id: str) -> None:
    """End the hold a previous process of this worker left, with the generation it holds.

    A replacement taken after the read is not ended: the release names the generation read.
    """
    state = await gpu_hold_locks(redis).state(worker_id)
    if state.liveness is Liveness.ALIVE and state.generation is not None:
        await release_gpu_hold(redis, worker_id, state.generation)


async def serve_acestep_lapses(redis: Redis) -> None:
    """Take the lapses of the ACE-Step workers' leases off their queue until cancelled.

    A lapse of this family has no effect, so taking it only clears its traces. An error that ends
    the serving is logged and not raised: the worker goes on without it.
    """
    try:
        await acestep_worker_leases(redis).serve_lapses(
            _take_lapse, every=LAPSE_SERVE_INTERVAL,
        )
    except Exception:
        log.exception("lapse_serving.failed")


async def _take_lapse(_lapse: Lapse) -> None:
    """Handle a lapse that nothing follows from."""


class HeartbeatPart(StrEnum):
    """What of the heartbeat a ``heartbeat.publish_failed`` line is about."""

    STATE = "state"
    LEASE_RENEWAL = "lease_renewal"
    LEASE_END = "lease_end"
    STATE_REMOVAL = "state_removal"


@contextmanager
def _failure_logged(part: HeartbeatPart) -> Iterator[None]:
    """Log a failure of one part of the heartbeat, so that it stops none of the others."""
    try:
        yield
    except Exception:
        log.warning("heartbeat.publish_failed", extra={"part": part}, exc_info=True)


StateProvider = Callable[[], Awaitable[dict[str, Any]]]


class HeartbeatLoop:
    def __init__(
        self,
        *,
        redis: Redis,
        worker_id: str,
        state_provider: StateProvider,
        interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> None:
        self._redis = redis
        self._worker_id = worker_id
        self._state_provider = state_provider
        self._interval = interval_seconds
        self._ttl = ttl_seconds
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def publish_once(self) -> None:
        """One tick: write the state key, then renew the worker's lease, or end it when the state
        does not say the GPU is healthy.

        A state write that fails raises before any lease call, so key and lease run out together.
        A failed lease call is logged and raises nothing.
        """
        state = await self._state_provider()
        state["last_heartbeat_at"] = datetime.now(timezone.utc).isoformat()
        key = worker_state_key(self._worker_id)
        await self._redis.set(key, json.dumps(state), ex=self._ttl)
        if state.get("gpu_healthy") is True:
            with _failure_logged(HeartbeatPart.LEASE_RENEWAL):
                await acestep_worker_leases(self._redis).renew(self._worker_id)
        else:
            await self._end_lease()

    async def _end_lease(self) -> None:
        """End the live lease under the worker's id, a previous process's too."""
        with _failure_logged(HeartbeatPart.LEASE_END):
            leases = acestep_worker_leases(self._redis)
            held = (await leases.state([self._worker_id]))[self._worker_id]
            if held.liveness is Liveness.ALIVE and held.generation is not None:
                await leases.end(self._worker_id, held.generation)

    async def clear_orphaned_queue(self) -> None:
        await self._redis.delete(admitted_key(self._worker_id))
        await release_orphaned_gpu_hold(self._redis, self._worker_id)

    async def _run(self) -> None:
        while not self._stop_event.is_set():
            with _failure_logged(HeartbeatPart.STATE):
                await self.publish_once()
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                continue

    def start(self) -> None:
        if self.is_running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            await settle_child_task(self._task)
            self._task = None

    async def shutdown(self) -> None:
        """Stop ticking, then end the lease and remove the state key.

        A failure of either is logged and raises nothing: both run out by themselves.
        """
        await self.stop()
        await self._end_lease()
        with _failure_logged(HeartbeatPart.STATE_REMOVAL):
            await self._redis.delete(worker_state_key(self._worker_id))
