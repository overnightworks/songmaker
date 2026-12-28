"""The Redis state of an ACE-Step worker that the worker, the web and the jobs share."""

from __future__ import annotations

from collections.abc import Awaitable
from datetime import timedelta
from enum import Enum
from typing import Final, cast

from redis.asyncio import Redis
from tandem import Leases, Liveness, Locks

from songmaker_acestep_engine.constants import admitted_key

# A prefix of their own gives the GPU holds and the ACE-Step workers' leases their own tandem
# epoch, so the GPU worker's Redis user needs no key that the app's leases and locks share.
GPU_HOLD_KEY_PREFIX: Final = "songmaker-gpu"
GPU_HOLD_FAMILY: Final = "gpu"
GPU_HOLD_LASTS: Final = timedelta(seconds=15)
ACESTEP_LEASE_FAMILY: Final = "acestep-worker"
ACESTEP_LEASE_LASTS: Final = timedelta(seconds=15)
ACESTEP_LAPSE_CLAIM_FOR: Final = timedelta(seconds=30)


def gpu_hold_locks(pool: Redis) -> Locks:
    """The GPU holds of the workers, one lock per worker id; the worker takes and renews them."""
    return Locks(
        pool, key_prefix=GPU_HOLD_KEY_PREFIX, family=GPU_HOLD_FAMILY, lasts=GPU_HOLD_LASTS,
    )


def acestep_worker_leases(pool: Redis) -> Leases:
    """The leases of the ACE-Step workers, held by worker id; a healthy worker renews its own."""
    return Leases(
        pool,
        key_prefix=GPU_HOLD_KEY_PREFIX,
        family=ACESTEP_LEASE_FAMILY,
        lasts=ACESTEP_LEASE_LASTS,
        claim_for=ACESTEP_LAPSE_CLAIM_FOR,
    )


async def read_queue_depth(pool: Redis, worker_id: str) -> int:
    # redis-py types the asyncio set commands as both awaitable and plain.
    return await cast("Awaitable[int]", pool.scard(admitted_key(worker_id)))


class GpuHoldCause(Enum):
    """Why the GPU of a worker is closed to a generation: what songmaker knows of its hold."""

    LIVE = "live"
    UNSETTLED = "unsettled"


_CAUSE_OF_LIVENESS: Final[dict[Liveness, GpuHoldCause | None]] = {
    Liveness.ALIVE: GpuHoldCause.LIVE,
    Liveness.UNKNOWN: GpuHoldCause.UNSETTLED,
    Liveness.GONE: None,
}


async def gpu_hold_cause(pool: Redis, worker_id: str) -> GpuHoldCause | None:
    """Why no generation may run on the worker now, or ``None`` when its hold is gone and settled.

    A hold is unsettled for at most its span after a Redis restart, when a live one may have been
    lost.
    """
    state = await gpu_hold_locks(pool).state(worker_id)
    return _CAUSE_OF_LIVENESS[state.liveness]
