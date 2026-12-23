"""The revision that moves the sessions into webauth's store, found by the key of their id."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import sessionmaker
from support.migration_chain import (
    BARE_JOB_ID,
    insert_bare_job,
    job_count,
    rows_in,
    seeded_then_upgraded,
)
from support.reference_link_migration import execute, seed_users
from support.web_app import hold_session_cookies, make_test_app
from webauth.config import installed_web_auth_config
from webauth.postgres import session_table, stored_key
from webauth.sessions import new_session_id
from webauth.testing import session_cookies

from songmaker_cli.db.models import Base

pytestmark = pytest.mark.integration

PREVIOUS_REVISION = "e9b4c1a7d352"
REVISION = "f1c7a9e4b2d8"


def _a_session_of_u1(**kept: str) -> dict[str, object]:
    """A row of the previous version's table, under an id webauth would mint."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    return {
        "id": new_session_id(), "user_id": "u1", "created_at": now,
        "expires_at": now + timedelta(days=7), "refresh_token": None, "id_token": None,
        "account_language": None, "account_theme": None, **kept,
    }


def _an_expired_session_of_u1() -> dict[str, object]:
    created_at = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(days=8)
    return {**_a_session_of_u1(), "created_at": created_at,
            "expires_at": created_at + timedelta(days=7)}


def _store_as_the_previous_version(engine: Engine, row: dict[str, object]) -> None:
    execute(
        engine,
        f"INSERT INTO user_sessions ({', '.join(row)}) "  # noqa: S608
        f"VALUES ({', '.join(f':{column}' for column in row)})",
        **row,
    )


def _upgraded_with(database, *rows: dict[str, object], job_of: dict | None = None) -> Engine:
    """The sessions stored at the previous revision, a job asked from ``job_of``, then upgraded."""

    def seed(engine: Engine) -> None:
        seed_users(engine)
        for row in rows:
            _store_as_the_previous_version(engine, row)
        if job_of is not None:
            insert_bare_job(engine, job_type="cover")
            execute(engine, "UPDATE jobs SET session_id = :id", id=job_of["id"])

    return seeded_then_upgraded(database, PREVIOUS_REVISION, REVISION, seed)


def _rows(engine: Engine, table: str) -> list[dict[str, object]]:
    with engine.connect() as connection:
        found = connection.execute(sa.text(f"SELECT * FROM {table}"))  # noqa: S608
        return [dict(row._mapping) for row in found]


def _browser_of(engine: Engine, tmp_path, session_id: str):
    client, _ = make_test_app(tmp_path, factory=sessionmaker(engine))
    hold_session_cookies(client, session_cookies(session_id, installed_web_auth_config(client.app)))
    return client


@pytest.mark.parametrize(
    "kept",
    [
        pytest.param(
            {"refresh_token": "a-refresh-token", "id_token": "an-id-token",
             "account_language": "de-AT", "account_theme": "dark"},
            id="with every optional column",
        ),
        pytest.param({}, id="with none of the optional columns"),
    ],
)
def test_a_session_from_before_is_found_under_its_stored_key_and_its_cookie_is_admitted(
    reference_link_database, tmp_path, kept: dict[str, str],
) -> None:
    before = _a_session_of_u1(**kept)

    engine = _upgraded_with(reference_link_database, before)

    session_id, account_id = before.pop("id"), before.pop("user_id")
    assert len(session_id) == 43
    assert _rows(engine, "sessions") == [
        {"id_hash": stored_key(session_id), "account_id": account_id, **before},
    ]
    assert _browser_of(engine, tmp_path, session_id).get("/api/auth/me").status_code == 200


def test_the_migrated_session_table_is_webauths(reference_link_database) -> None:
    engine = _upgraded_with(reference_link_database)
    webauths = sa.MetaData()
    users = sa.Table("users", webauths, sa.Column("id", sa.String(36), primary_key=True))
    session_table(webauths, users.c.id)

    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={
            "include_object": lambda _obj, name, kind, *_: kind != "table" or name == "sessions",
        })
        assert compare_metadata(context, webauths) == []


def test_jobs_and_sessions_differ_from_the_models_only_in_the_emptied_column(
    reference_link_database,
) -> None:
    engine = _upgraded_with(reference_link_database)

    with engine.connect() as connection:
        context = MigrationContext.configure(connection, opts={
            "include_object": lambda _obj, name, kind, *_: (
                kind != "table" or name in {"jobs", "sessions"}
            ),
        })
        differences = compare_metadata(context, Base.metadata)

    assert [(kind, table, column.name) for kind, _, table, column in differences] == [
        ("remove_column", "jobs", "session_id"),
    ]


def test_no_column_of_sessions_or_jobs_holds_a_raw_id_after_the_move(
    reference_link_database,
) -> None:
    stored = _a_session_of_u1()

    engine = _upgraded_with(reference_link_database, stored, job_of=stored)

    holding = sa.text("SELECT count(*) FROM sessions AS s WHERE position(:raw in s::text) > 0 "
                      "UNION ALL "
                      "SELECT count(*) FROM jobs AS j WHERE position(:raw in j::text) > 0")
    with engine.connect() as connection:
        assert connection.execute(holding, {"raw": stored["id"]}).scalars().all() == [0, 0]
        assert connection.execute(sa.text("SELECT session_key FROM jobs")).scalar_one() == (
            stored_key(stored["id"])
        )


def _schema_of(engine: Engine, *tables: str) -> dict[str, object]:
    inspector = inspect(engine)
    return {
        table: {
            "columns": {
                column["name"]: (str(column["type"]), column["nullable"], column["default"])
                for column in inspector.get_columns(table)
            },
            "primary key": inspector.get_pk_constraint(table),
            "foreign keys": sorted(inspector.get_foreign_keys(table), key=lambda k: k["name"]),
            "indexes": sorted(inspector.get_indexes(table), key=lambda i: i["name"]),
        }
        for table in tables
    }


def test_the_downgrade_restores_an_empty_old_table_keeps_the_job_and_admits_no_old_cookie(
    reference_link_database, tmp_path,
) -> None:
    config, engine = reference_link_database
    command.upgrade(config, PREVIOUS_REVISION)
    previous_schema = _schema_of(engine, "user_sessions", "jobs")
    stored = _a_session_of_u1()
    _upgraded_with(reference_link_database, stored, job_of=stored)

    command.downgrade(config, PREVIOUS_REVISION)

    assert _schema_of(engine, "user_sessions", "jobs") == previous_schema
    assert "sessions" not in inspect(engine).get_table_names()
    assert (rows_in(engine, "user_sessions"), job_count(engine)) == (0, 1)
    command.upgrade(config, REVISION)
    assert _browser_of(engine, tmp_path, stored["id"]).get("/api/auth/me").status_code == 401


def test_the_start_sweeps_the_migrated_session_past_its_lifetime_and_keeps_the_live_one(
    reference_link_database, tmp_path,
) -> None:
    live, expired = _a_session_of_u1(), _an_expired_session_of_u1()
    engine = _upgraded_with(reference_link_database, live, expired)
    browser = _browser_of(engine, tmp_path, expired["id"])
    assert browser.get("/api/auth/me").status_code == 401

    with browser:
        pass

    assert [row["id_hash"] for row in _rows(engine, "sessions")] == [stored_key(live["id"])]


def test_a_worker_of_the_previous_version_finishes_its_job_across_the_move(
    reference_link_database,
) -> None:
    """The driver prepares a statement on the server after five runs on one connection."""
    config, engine = reference_link_database
    command.upgrade(config, PREVIOUS_REVISION)
    seed_users(engine)
    stored = _a_session_of_u1()
    _store_as_the_previous_version(engine, stored)
    insert_bare_job(engine, status="running")
    execute(engine, "UPDATE jobs SET session_id = :id", id=stored["id"])
    jobs = sa.table(
        "jobs", *(sa.column(column["name"]) for column in inspect(engine).get_columns("jobs")),
    )
    load = sa.select(jobs).where(jobs.c.id == BARE_JOB_ID)

    with engine.connect() as worker:
        for _ in range(6):
            worker.execute(load).one()
            worker.commit()
        command.upgrade(config, REVISION)
        worker.execute(load).one()
        worker.execute(
            sa.update(jobs).where(jobs.c.id == BARE_JOB_ID)
            .values(status="completed", completed_at=sa.func.now(), session_id=None),
        )
        worker.commit()

    [job] = _rows(engine, "jobs")
    assert (job["status"], job["session_id"]) == ("completed", None)
