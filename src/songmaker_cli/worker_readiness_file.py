"""The record a worker keeps of its readiness, and how its probe judges it.

The probe runs every few seconds on a machine that may be busy, so this module imports the
standard library alone.

The record holds PID 1's start ticks and a deadline on the monotonic clock, which every
process of a container shares and no wall-clock step moves. A container that restarts gets a
new PID 1, so a record an earlier start left behind never counts.
"""

from __future__ import annotations

import os
from pathlib import Path

READINESS_FILE_VARIABLE = "WORKER_READINESS_FILE"
PID_ONE_STAT_FILE = Path("/proc/1/stat")
_START_TICKS_FIELD = 22
_FIELDS_BEFORE_COMMAND_END = 2


def pid_one_start_ticks(stat_file: Path = PID_ONE_STAT_FILE) -> str:
    """When PID 1 started, in clock ticks after the machine booted: field 22 of its stat file.

    The command name (field 2) may hold spaces and parentheses; the fields after it follow its
    last closing parenthesis.
    """
    after_command = stat_file.read_text().rpartition(")")[2].split()
    return after_command[_START_TICKS_FIELD - _FIELDS_BEFORE_COMMAND_END - 1]


def write_readiness_file(readiness_file: Path, start_ticks: str, deadline: float) -> None:
    """Record that this start is ready until ``deadline``, in one atomic write."""
    pending = readiness_file.with_name(f"{readiness_file.name}.{os.getpid()}.pending")
    pending.write_text(f"{start_ticks} {deadline}")
    os.replace(pending, readiness_file)


def readiness_file_says_ready(readiness_file: Path, start_ticks: str, now: float) -> bool:
    """Whether the record is this start's and ``now`` is before its deadline.

    A missing or unreadable record is not ready.
    """
    try:
        written_ticks, deadline = readiness_file.read_text().split()
        return written_ticks == start_ticks and now < float(deadline)
    except (OSError, ValueError):
        return False
