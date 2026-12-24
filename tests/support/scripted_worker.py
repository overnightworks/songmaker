"""Workers whose job run is the test's own: claim, limit, cut and job line stay the real ones."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from pathlib import Path

from songmaker_cli.job_payloads import JobPayload
from songmaker_cli.music_worker import MusicWorker
from songmaker_cli.scoring_worker import ScoringWorker
from songmaker_cli.worker_base import WorkerBase


class ScriptedJobRun(WorkerBase):
    """Mixed into a worker: the work of a claimed job is ``script``, or nothing without one."""

    def __init__(
        self, script: Callable[[], Awaitable[None]] | None = None, *, readiness_file: Path,
    ) -> None:
        super().__init__(readiness_file=readiness_file)
        self.payload_runs = 0
        self.script = script

    async def run_job(self, job_id: str, payload: JobPayload | None) -> None:
        self.payload_runs += 1
        if self.script is not None:
            await self.script()


class ScriptedScoringWorker(ScriptedJobRun, ScoringWorker):
    pass


class ScriptedMusicWorker(ScriptedJobRun, MusicWorker):
    pass
