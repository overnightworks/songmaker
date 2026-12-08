"""Whether a take holds a mode of the ACE-Step worker's model cache."""

from __future__ import annotations

from songmaker_acestep_worker.model_cache import CapacityError, ModelCache


async def is_in_use(cache: ModelCache, mode: str) -> bool:
    """Whether a take holds ``mode``, observed by trying to evict it.

    An unused mode is evicted and then reloaded (and re-pinned if it was pinned), which runs the
    unloader and the loader and moves the mode to the end of the LRU order; assert on loader or
    unloader counts and on eviction order before calling this, never after.
    """
    was_pinned = mode in cache.snapshot().pinned
    try:
        evicted = await cache.evict(mode)
    except CapacityError:
        return True
    if evicted:
        await cache.load(mode)
        if was_pinned:
            await cache.pin(mode)
    return False
