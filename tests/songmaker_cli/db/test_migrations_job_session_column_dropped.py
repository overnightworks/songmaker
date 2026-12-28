"""The revision that drops ``jobs.session_id``, which holds nothing since the sessions moved."""

from __future__ import annotations

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.runtime.migration import MigrationContext
from sqlalchemy.engine import Engine
from support.migration_chain import (
    BARE_JOB_ID,
    column_names,
    differences_from,
    insert_bare_job,
    job_count,
    schema_of,
    stored_rows,
    stored_values,
)
from support.reference_link_migration import execute, seed_users

from songmaker_cli.db.models import Base

pytestmark = pytest.mark.integration

BEFORE_THE_MOVE = "e9b4c1a7d352"
PREVIOUS_REVISION = "f1c7a9e4b2d8"
REVISION = "a2d6f0c4b8e1"
COLUMN = "session_id"
SESSION_KEY = "stored-key-of-the-asking-session"


def _a_job_asked_from_a_session(engine: Engine) -> None:
    """A running cover job of the previous version, which names its session by the stored key."""
    seed_users(engine)
    execute(
        engine,
        "INSERT INTO sessions (id_hash, account_id, created_at, expires_at) "
        "VALUES (:key, 'u1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + INTERVAL '7 days')",
        key=SESSION_KEY,
    )
    insert_bare_job(engine, job_type="cover", status="running")
    execute(engine, "UPDATE jobs SET session_key = :key", key=SESSION_KEY)


@pytest.fixture
def at_the_previous_revision(reference_link_database):
    config, engine = reference_link_database
    command.upgrade(config, PREVIOUS_REVISION)
    _a_job_asked_from_a_session(engine)
    return config, engine


def _current_revision(engine: Engine) -> str | None:
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def test_the_column_goes_and_the_job_keeps_its_session_key(at_the_previous_revision) -> None:
    config, engine = at_the_previous_revision

    command.upgrade(config, REVISION)

    assert COLUMN not in column_names(engine, "jobs")
    assert stored_values(engine, "jobs", "session_key") == {BARE_JOB_ID: SESSION_KEY}


def test_a_held_value_stops_the_step_with_the_count_of_its_rows_and_changes_nothing(
    at_the_previous_revision,
) -> None:
    config, engine = at_the_previous_revision
    value = "a-value-nobody-expected"
    execute(engine, "UPDATE jobs SET session_id = :value", value=value)
    for job_id, held in (("second", value), ("third", None)):
        execute(
            engine,
            "INSERT INTO jobs (id, type, status, progress, session_id, heartbeat_at, started_at) "
            "VALUES (:id, 'cover', 'queued', 0, :held, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
            id=job_id, held=held,
        )
    before = (schema_of(engine, "jobs"), stored_rows(engine, "jobs"))

    with pytest.raises(RuntimeError, match=r"^2 job\(s\)") as refusal:
        command.upgrade(config, REVISION)

    assert value not in str(refusal.value)
    assert (schema_of(engine, "jobs"), stored_rows(engine, "jobs")) == before
    assert _current_revision(engine) == PREVIOUS_REVISION


def test_the_downgrade_restores_the_column_as_the_move_leaves_it(
    at_the_previous_revision,
) -> None:
    config, engine = at_the_previous_revision
    left_by_the_move = schema_of(engine, "jobs", "sessions")
    command.upgrade(config, REVISION)

    command.downgrade(config, PREVIOUS_REVISION)

    assert schema_of(engine, "jobs", "sessions") == left_by_the_move
    assert stored_values(engine, "jobs", COLUMN) == {BARE_JOB_ID: None}
    assert stored_values(engine, "jobs", "session_key") == {BARE_JOB_ID: SESSION_KEY}


def test_the_chain_goes_down_past_the_move_and_up_again_and_keeps_the_job(
    reference_link_database,
) -> None:
    config, engine = reference_link_database
    command.upgrade(config, BEFORE_THE_MOVE)
    before_the_move = schema_of(engine, "user_sessions", "jobs")
    seed_users(engine)
    insert_bare_job(engine)
    command.upgrade(config, REVISION)

    command.downgrade(config, BEFORE_THE_MOVE)

    assert schema_of(engine, "user_sessions", "jobs") == before_the_move
    command.upgrade(config, REVISION)
    assert COLUMN not in column_names(engine, "jobs")
    assert job_count(engine) == 1


def test_at_head_the_jobs_and_sessions_tables_are_those_of_the_models(
    reference_link_database,
) -> None:
    config, engine = reference_link_database

    command.upgrade(config, "head")

    assert differences_from(engine, Base.metadata, "jobs", "sessions") == []


def test_a_worker_of_the_previous_version_finishes_its_job_across_the_step(
    at_the_previous_revision,
) -> None:
    """The previous version names every column of ``jobs`` but the dropped one, and the driver
    prepares a statement on the server after five runs on one connection."""
    config, engine = at_the_previous_revision
    jobs = sa.table("jobs", *map(sa.column, column_names(engine, "jobs") - {COLUMN}))
    load = sa.select(jobs).where(jobs.c.id == BARE_JOB_ID)
    write = sa.update(jobs).where(jobs.c.id == BARE_JOB_ID).values(
        status=sa.bindparam("new_status"), session_key=sa.bindparam("new_key"),
    )

    with engine.connect() as worker:
        for _ in range(6):
            worker.execute(load).one()
            worker.execute(write, {"new_status": "running", "new_key": SESSION_KEY})
            worker.commit()
        command.upgrade(config, REVISION)
        worker.execute(load).one()
        worker.execute(write, {"new_status": "completed", "new_key": None})
        worker.commit()

    [job] = stored_rows(engine, "jobs")
    assert (job["status"], job["session_key"]) == ("completed", None)
