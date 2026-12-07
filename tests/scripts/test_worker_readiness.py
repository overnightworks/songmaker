"""Behavioural test for the worker readiness probe, driven as the compose healthchecks run it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "worker_readiness.py"
PROBE_SETTINGS = {
    "REDIS_URL": "redis://localhost:6379/0",
    "WORKER_READINESS_FILE": "/nonexistent/readiness",
}


@pytest.mark.parametrize("unset_setting", PROBE_SETTINGS)
def test_the_probe_fails_naming_the_setting_that_is_unset(unset_setting: str) -> None:
    environment = {key: value for key, value in os.environ.items() if key not in PROBE_SETTINGS}
    environment.update(
        {name: value for name, value in PROBE_SETTINGS.items() if name != unset_setting},
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )

    assert result.returncode != 0
    assert unset_setting in result.stderr
