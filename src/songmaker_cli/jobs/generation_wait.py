"""The wait of a generation the GPU hold puts back in its queue names why it waits."""

from __future__ import annotations

from typing import Final

from sqlalchemy.orm import Session, sessionmaker

from songmaker_acestep_engine.worker_redis import GpuHoldCause
from songmaker_cli.words import Message, message

from ._runtime import defer_job
from .generation_request import GenerationJobRequest

WAIT_REASON_OF_HOLD: Final[dict[GpuHoldCause, Message]] = {
    GpuHoldCause.LIVE: message["jobWait.voiceTraining"](),
    GpuHoldCause.UNSETTLED: message["jobWait.gpuStateUnsettled"](),
}


def requeue_generation(
    request: GenerationJobRequest, db_factory: sessionmaker[Session], cause: GpuHoldCause,
) -> None:
    """Put the job back in its queue for one poll of the GPU hold, with the takes still missing."""
    defer_job(db_factory, request.job_id, WAIT_REASON_OF_HOLD[cause], request.payload())
