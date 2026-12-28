"""``alembic upgrade head`` outlasts an unanswered first connection and ends where none answers."""

from __future__ import annotations

import os
import socket
import subprocess
from contextlib import AbstractContextManager

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool
from support.alembic_process import ALEMBIC, alembic_upgrade
from support.postgres_lock_harness import wait_until_blocked_behind
from support.tcp_proxy import LOOPBACK, proxied_database

from songmaker_cli.constants import STORE_STARTUP_CONNECT_TIMEOUT_SECONDS
from songmaker_cli.db.engine import MIGRATION_LOCK_ID, require_database_at_head

pytestmark = pytest.mark.integration

# Far above what an upgrade needs and far below the driver's own connect limit of 130 s.
PROCESS_TIMEOUT_SECONDS = 60
WAIT_STARTED_LINE = "INFO  [songmaker_cli.db.engine] database_wait.started"
DATABASE_ANSWERED_LINE = "INFO  [songmaker_cli.db.engine] database.answered"
# What the migration needs none of.
SETTINGS_VARIABLES = (
    "POSTGRES_PASSWORD", "REDIS_URL", "SESSION_SECRET", "SONGMAKER_INTERNAL_TOKEN",
)
# The alembic command line with the start-up wait's bound taken from the first argument.
ALEMBIC_WITH_WAIT_BOUND = (
    "-c",
    "import sys; from alembic.config import main; from songmaker_cli.db import engine; "
    "engine.STORE_STARTUP_WAIT_SECONDS = int(sys.argv.pop(1)); main()",
)


def _alembic_upgrade(
    url: URL, *, program: tuple[str, ...] = ALEMBIC,
) -> AbstractContextManager[subprocess.Popen[str]]:
    without_settings = {
        name: value for name, value in os.environ.items() if name not in SETTINGS_VARIABLES
    }
    return alembic_upgrade(url, program=program, environment=without_settings)


def _exit_of(process: subprocess.Popen[str]) -> tuple[int, str]:
    output, _ = process.communicate(timeout=PROCESS_TIMEOUT_SECONDS)
    return process.returncode, output


def test_a_first_connection_without_an_answer_is_tried_again_and_the_wait_is_logged(
    empty_postgresql_url: URL,
) -> None:
    with proxied_database(empty_postgresql_url) as (proxy, url):
        proxy.leave_unanswered(1)
        with _alembic_upgrade(url) as process:
            status, errors = _exit_of(process)

    assert status == 0, errors
    # Whole lines: the wait carries neither the address nor the password of the database.
    wait_lines = [line for line in errors.splitlines() if "songmaker_cli.db.engine]" in line]
    assert wait_lines == [WAIT_STARTED_LINE, DATABASE_ANSWERED_LINE]
    require_database_at_head(empty_postgresql_url)


def test_the_migrations_own_connection_without_an_answer_ends_the_process(
    empty_postgresql_url: URL,
) -> None:
    with proxied_database(empty_postgresql_url) as (proxy, url):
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
    assert WAIT_STARTED_LINE in errors
    assert DATABASE_ANSWERED_LINE not in errors


def test_the_wait_for_the_migration_lock_has_no_limit(empty_postgresql_url: URL) -> None:
    lock = {"lock": MIGRATION_LOCK_ID}
    holder = create_engine(
        empty_postgresql_url, poolclass=NullPool, isolation_level="AUTOCOMMIT",
    )
    with holder.connect() as connection:
        connection.execute(text("SELECT pg_advisory_lock(:lock)"), lock)
        holder_pid = connection.scalar(text("SELECT pg_backend_pid()"))
        with _alembic_upgrade(empty_postgresql_url) as process:
            wait_until_blocked_behind(
                sessionmaker(holder), holder_pid, timeout_seconds=PROCESS_TIMEOUT_SECONDS,
            )
            with pytest.raises(subprocess.TimeoutExpired):
                process.wait(timeout=STORE_STARTUP_CONNECT_TIMEOUT_SECONDS + 1)
            connection.execute(text("SELECT pg_advisory_unlock(:lock)"), lock)
            status, errors = _exit_of(process)

    assert status == 0, errors
    require_database_at_head(empty_postgresql_url)
