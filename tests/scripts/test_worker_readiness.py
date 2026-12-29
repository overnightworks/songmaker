"""Behavioural test for the worker readiness probe, driven as the compose healthchecks run it."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import pytest
from support.readiness_probe import READINESS_VARIABLE, run_probe

from songmaker_cli.worker_readiness_file import pid_one_start_ticks, write_readiness_file

pytestmark = pytest.mark.integration

AHEAD_SECONDS = 3600


def _record_of_this_start(readiness_file: Path) -> None:
    write_readiness_file(readiness_file, pid_one_start_ticks(), time.monotonic() + AHEAD_SECONDS)


def _record_of_another_start(readiness_file: Path) -> None:
    write_readiness_file(
        readiness_file, f"{pid_one_start_ticks()}0", time.monotonic() + AHEAD_SECONDS,
    )


def _expired_record(readiness_file: Path) -> None:
    write_readiness_file(readiness_file, pid_one_start_ticks(), time.monotonic())


def _no_record(readiness_file: Path) -> None:
    pass


def _garbled_record(readiness_file: Path) -> None:
    readiness_file.write_text(f"{pid_one_start_ticks()} soon")


def _truncated_record(readiness_file: Path) -> None:
    readiness_file.write_text(pid_one_start_ticks())


@pytest.mark.parametrize(
    ("given", "exit_code"),
    [
        (_record_of_this_start, 0),
        (_record_of_another_start, 1),
        (_expired_record, 1),
        (_no_record, 1),
        (_garbled_record, 1),
        (_truncated_record, 1),
    ],
    ids=[
        "this start, deadline ahead",
        "another start, deadline ahead",
        "expired deadline",
        "missing file",
        "garbled deadline",
        "truncated file",
    ],
)
def test_the_probe_is_ready_only_on_an_unexpired_record_of_this_start(
    given: Callable[[Path], None], exit_code: int, readiness_file: Path,
) -> None:
    given(readiness_file)

    result = run_probe(readiness_file)

    assert result.returncode == exit_code, result.stderr


def test_the_probe_fails_naming_the_variable_that_is_unset() -> None:
    result = run_probe(None)

    assert result.returncode == 1
    assert READINESS_VARIABLE in result.stderr
