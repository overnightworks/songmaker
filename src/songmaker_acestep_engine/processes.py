"""The one place the web server and the audio engine start operating-system processes (ffmpeg, uv).

It lives in this package because every image installs it, the ACE-Step worker image included; the
three one-file scripts and the test support start their own processes.
Every caller passes an argument list: no shell reads it, and each caller keeps its own values
from starting with a dash.
"""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path


def run_process(
    argv: Sequence[str],
    *,
    input_bytes: bytes | None = None,
    timeout_seconds: float | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``argv`` to its end with its output captured."""
    return subprocess.run(
        argv,
        input=input_bytes,
        timeout=timeout_seconds,
        check=check,
        capture_output=True,
    )


def start_process_with_merged_output(
    argv: Sequence[str],
    *,
    environment: dict[str, str],
    working_directory: Path,
) -> subprocess.Popen[bytes]:
    """Start ``argv`` with its error stream folded into the stdout pipe the caller reads."""
    return subprocess.Popen(
        argv,
        env=environment,
        cwd=working_directory,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
