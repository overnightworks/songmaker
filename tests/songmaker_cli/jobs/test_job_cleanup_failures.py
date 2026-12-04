"""A cleanup or heartbeat that fails is logged and never stops the job that ran it."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

import pytest

from songmaker_cli.jobs._runtime import touch_heartbeat
from songmaker_cli.jobs.generation import cleanup_orphaned_files
from songmaker_cli.jobs.lora_training import (
    clear_completed_training_model_mode,
    completed_training_mode_path,
)


def _clean_a_stuck_orphaned_file(tmp_path: Path) -> None:
    (tmp_path / "stuck").mkdir()
    cleanup_orphaned_files(tmp_path, "stuck")


def _clear_a_stuck_training_mode_record(tmp_path: Path) -> None:
    completed_training_mode_path(tmp_path, "u1", "l1").mkdir(parents=True)
    clear_completed_training_model_mode(tmp_path, "u1", "l1")


def _touch_the_heartbeat_of_an_unreachable_database(_tmp_path: Path) -> None:
    def unreachable_database():
        raise ConnectionError("database unreachable")

    touch_heartbeat(unreachable_database, "j1")


@pytest.mark.parametrize(
    "failing_step",
    [
        pytest.param(_clean_a_stuck_orphaned_file, id="orphaned-file-that-cannot-be-removed"),
        pytest.param(
            _clear_a_stuck_training_mode_record, id="training-mode-record-that-cannot-be-removed",
        ),
        pytest.param(
            _touch_the_heartbeat_of_an_unreachable_database, id="heartbeat-without-database",
        ),
    ],
)
def test_a_failed_cleanup_or_heartbeat_is_logged_as_a_problem_and_does_not_raise(
    failing_step: Callable[[Path], None], tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        failing_step(tmp_path)

    assert [record for record in caplog.records if record.levelno >= logging.WARNING]
