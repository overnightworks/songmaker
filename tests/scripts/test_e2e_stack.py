"""A local browser run whose stack does not boot says why."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from support.repository_root import REPOSITORY_ROOT

STACK_SCRIPT = REPOSITORY_ROOT / "scripts" / "e2e_stack.sh"

# A compose whose app start fails like a crashed migration: the cause is only in `logs`.
FAKE_DOCKER = """#!/usr/bin/env bash
case " $* " in
    *" logs "*) echo "songmaker-migrate | CAUSE: column missing" ;;
    *" up "*songmaker-web*) echo 'service "songmaker-migrate" exit 3' >&2; exit 1 ;;
esac
"""


def test_a_failed_boot_prints_why_the_service_failed(tmp_path: Path) -> None:
    for name, body in (("docker", FAKE_DOCKER), ("probe-run", "#!/bin/sh\n")):
        (tmp_path / name).write_text(body)
        (tmp_path / name).chmod(0o755)

    completed = subprocess.run(
        ["bash", str(STACK_SCRIPT), "run", "true"],
        env={**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert completed.returncode != 0
    assert "CAUSE: column missing" in completed.stdout
