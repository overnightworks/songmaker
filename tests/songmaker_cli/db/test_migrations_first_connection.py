"""``alembic upgrade head`` outlasts an unanswered first connection and ends where none answers."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool
from support.repository_root import REPOSITORY_ROOT
from support.tcp_proxy import LOOPBACK, TcpProxy, running

from songmaker_cli.constants import STORE_STARTUP_CONNECT_TIMEOUT_SECONDS
from songmaker_cli.db.engine import MIGRATION_LOCK_ID, require_database_at_head

pytestmark = pytest.mark.integration

# Far above what an upgrade needs and far below the driver's own connect limit of 130 s.
PROCESS_TIMEOUT_SECONDS = 60
LOCK_POLL_SECONDS = 0.05
# What the migration needs none of.
SETTINGS_VARIABLES = (
    "POSTGRES_PASSWORD", "REDIS_URL", "SESSION_SECRET", "SONGMAKER_INTERNAL_TOKEN",
)
ALEMBIC = ("-m", "alembic")
# The alembic command line with the start-up wait's bound taken from the first argument.
ALEMBIC_WITH_WAIT_BOUND = (
    "-c",
    "import sys; from alembic.config import main; from songmaker_cli.db import engine; "
    "engine.STORE_STARTUP_WAIT_SECONDS = int(sys.argv.pop(1)); main()",
)


@contextmanager
def _alembic_upgrade(
    url: URL, *, program: tuple[str, ...] = ALEMBIC,
) -> Iterator[subprocess.Popen[str]]:
    environment = {
        name: value for name, value in os.environ.items() if name not in SETTINGS_VARIABLES
    }
    environment["DATABASE_URL"] = url.render_as_string(hide_password=False)
    process = subprocess.Popen(
        [sys.executable, *program, "upgrade", "head"],
        cwd=REPOSITORY_ROOT,
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        yield process
    finally:
        process.kill()
        process.communicate()


def _exit_of(process: subprocess.Popen[str]) -> tuple[int, str]:
    _, errors = process.communicate(timeout=PROCESS_TIMEOUT_SECONDS)
    return process.returncode, errors


@contextmanager
def _proxied(url: URL) -> Iterator[tuple[TcpProxy, URL]]:
    with running(TcpProxy((url.host, url.port))) as proxy:
        yield proxy, url.set(host=LOOPBACK, port=proxy.port)


def test_a_first_connection_without_an_answer_is_tried_again(empty_postgresql_url: URL) -> None:
    with _proxied(empty_postgresql_url) as (proxy, url):
        proxy.leave_unanswered(1)
        with _alembic_upgrade(url) as process:
            status, errors = _exit_of(process)

    assert status == 0, errors
    require_database_at_head(empty_postgresql_url)


def test_the_migrations_own_connection_without_an_answer_ends_the_process(
    empty_postgresql_url: URL,
) -> None:
    with _proxied(empty_postgresql_url) as (proxy, url):
        proxy.leave_unanswered(2)
        with _alembic_upgrade(url) as process:
            status, errors = _exit_of(process)

    assert status != 0
    assert "connection timeout expired" in errors


def test_a_database_that_never_answers_ends_the_process_after_the_bound(
    empty_postgresql_url: URL,
) -> None:
    with socket.socket() as silent:
        silent.bind((LOOPBACK, 0))
        silent.listen()
        url = empty_postgresql_url.set(host=LOOPBACK, port=silent.getsockname()[1])
        with _alembic_upgrade(url, program=(*ALEMBIC_WITH_WAIT_BOUND, "0")) as process:
            status, errors = _exit_of(process)

    assert status != 0
    assert "connection timeout expired" in errors


def test_the_wait_for_the_migration_lock_has_no_limit(empty_postgresql_url: URL) -> None:
    lock = {"lock": MIGRATION_LOCK_ID}
    waiting = text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND NOT granted")
    holder = create_engine(
        empty_postgresql_url, poolclass=NullPool, isolation_level="AUTOCOMMIT",
    )
    with holder.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(:lock)"), lock)
        with _alembic_upgrade(empty_postgresql_url) as process:
            deadline = time.monotonic() + PROCESS_TIMEOUT_SECONDS
            while not connection.scalar(waiting):
                assert process.poll() is None and time.monotonic() < deadline
                time.sleep(LOCK_POLL_SECONDS)
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=STORE_STARTUP_CONNECT_TIMEOUT_SECONDS + 1)
            connection.execute(text("SELECT pg_advisory_unlock(:lock)"), lock)
            status, errors = _exit_of(process)

    assert status == 0, errors
    require_database_at_head(empty_postgresql_url)
