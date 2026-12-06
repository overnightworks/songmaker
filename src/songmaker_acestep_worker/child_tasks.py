from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger(__name__)


async def settle_child_task(child: asyncio.Task[Any]) -> None:
    """Wait until a child task has ended, however often the waiter is cancelled meanwhile.

    Each cancellation of the waiter reaches a still running child as if the waiter awaited it
    directly. The waiter's cancellation is re-raised only once the child has ended (a repeated
    cancellation settles the child again from inside the handler), so the waiter's cleanup never
    starts while the child runs. The child's own cancellation is accepted; its failure is raised, or
    logged when the waiter's cancellation takes precedence.
    """
    try:
        await asyncio.wait({child})
    except asyncio.CancelledError:
        if not child.done():
            child.cancel()
        try:
            await settle_child_task(child)
        except Exception as failure:
            log.error("child_task.failed_while_waiter_cancelled", exc_info=failure)
        raise
    if not child.cancelled():
        child.result()
