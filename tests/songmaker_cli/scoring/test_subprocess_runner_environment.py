"""The scorer child drops the secrets it inherits from its parent."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from support.scorer_child_environment import (
    REPORT_PATH_VARIABLE,
    child_main_reporting_environment,
)

from songmaker_acestep_engine.processes import SECRET_ENV_KEYS
from songmaker_cli.scoring.subprocess_runner import ShutdownRequest, spawn_scorer_child

pytestmark = pytest.mark.integration


_TEST_MARKER_KEY = "SONGMAKER_TEST_NON_SECRET_MARKER"


def test_scorer_child_drops_secret_env_keys_at_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """The scorer child inherits the full parent env at spawn (multiprocessing
    has no env= parameter), so child_main must scrub secrets itself, first
    thing. Spawns the child through ``spawn_scorer_child`` around the real
    child_main and reads the environment it leaves behind, so deleting the
    scrub call site fails this.
    """
    report = tmp_path / "environment.json"
    for key in SECRET_ENV_KEYS:
        monkeypatch.setenv(key, "leaked-secret-value")
    monkeypatch.setenv(_TEST_MARKER_KEY, "visible-non-secret")
    monkeypatch.setenv(REPORT_PATH_VARIABLE, str(report))

    child, parent_conn = spawn_scorer_child(target=child_main_reporting_environment)
    parent_conn.send(ShutdownRequest())
    child.join(timeout=10)
    parent_conn.close()

    present = set(json.loads(report.read_text()))
    assert present.isdisjoint(SECRET_ENV_KEYS)
    assert _TEST_MARKER_KEY in present
