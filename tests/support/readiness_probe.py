"""The readiness script, run as a worker's healthchecks run it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from support.app_processes import environment_name

from songmaker_cli.worker_liveness import WorkerReadinessSettings

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "worker_readiness.py"
READINESS_VARIABLE = environment_name(WorkerReadinessSettings, "worker_readiness_file")


def run_probe(readiness_file: Path | None) -> subprocess.CompletedProcess[str]:
    """Probe for ``readiness_file``, or with its variable unset when there is none."""
    environment = {key: value for key, value in os.environ.items() if key != READINESS_VARIABLE}
    if readiness_file is not None:
        environment[READINESS_VARIABLE] = str(readiness_file)
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
