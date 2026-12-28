"""``alembic upgrade head`` as a process of its own against a test database.

Alembic's ``context`` is a process-global proxy, so a test that runs the migration beside
something else, another upgrade included, runs it here.
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from sqlalchemy.engine import URL
from support.repository_root import REPOSITORY_ROOT

ALEMBIC = ("-m", "alembic")


@contextmanager
def alembic_upgrade(
    url: URL,
    *,
    program: tuple[str, ...] = ALEMBIC,
    environment: Mapping[str, str] = os.environ,
) -> Iterator[subprocess.Popen[str]]:
    """The running upgrade, its two output streams on ``stdout``; killed if still running."""
    process = subprocess.Popen(
        [sys.executable, *program, "upgrade", "head"],
        cwd=REPOSITORY_ROOT,
        env={**environment, "DATABASE_URL": url.render_as_string(hide_password=False)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        yield process
    finally:
        process.kill()
        process.communicate()
