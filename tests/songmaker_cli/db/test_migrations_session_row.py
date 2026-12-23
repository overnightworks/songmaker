"""The migrations that let the session row keep what the account says at sign-in."""

from __future__ import annotations

import importlib
from types import ModuleType

import pytest
from alembic import command
from sqlalchemy import inspect
from sqlalchemy.orm import sessionmaker
from support.migration_chain import column_names, seeded_then_upgraded, stored_values
from support.reference_link_migration import execute, seed_users
from support.web_app import hold_session_cookies, make_test_app
from webauth.config import installed_web_auth_config
from webauth.testing import session_cookies

pytestmark = pytest.mark.integration

ACCOUNT_LANGUAGE = importlib.import_module(
    "songmaker_cli.db.migrations.versions.c4e8a2d6f913_session_row_keeps_the_account_language",
)
ACCOUNT_THEME = importlib.import_module(
    "songmaker_cli.db.migrations.versions.e9b4c1a7d352_session_row_keeps_the_account_theme",
)


COLUMN_MIGRATIONS = pytest.mark.parametrize(
    ("migration", "column"),
    [
        pytest.param(ACCOUNT_LANGUAGE, "account_language", id="account language"),
        pytest.param(ACCOUNT_THEME, "account_theme", id="account theme"),
    ],
)


def _insert_session_row(engine) -> None:
    seed_users(engine)
    execute(
        engine,
        "INSERT INTO user_sessions (id, user_id, created_at, expires_at) "
        "VALUES ('s1', 'u1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP + INTERVAL '7 days')",
    )


@COLUMN_MIGRATIONS
def test_upgrade_adds_a_nullable_column_and_a_session_from_before_reads_none(
    reference_link_database, migration: ModuleType, column: str,
) -> None:
    engine = seeded_then_upgraded(
        reference_link_database, migration.down_revision, migration.revision, _insert_session_row,
    )

    stored = next(c for c in inspect(engine).get_columns("user_sessions") if c["name"] == column)
    assert (stored["nullable"], stored["default"]) == (True, None)
    assert stored_values(engine, "user_sessions", column) == {"s1": None}


@COLUMN_MIGRATIONS
def test_downgrade_drops_the_column_and_keeps_the_sessions(
    reference_link_database, migration: ModuleType, column: str,
) -> None:
    config, _ = reference_link_database
    engine = seeded_then_upgraded(
        reference_link_database, migration.down_revision, migration.revision, _insert_session_row,
    )

    command.downgrade(config, migration.down_revision)

    assert column not in column_names(engine, "user_sessions")
    assert stored_values(engine, "user_sessions", "user_id") == {"s1": "u1"}


def test_a_session_stored_before_the_theme_column_still_answers(
    reference_link_database, tmp_path,
) -> None:
    engine = seeded_then_upgraded(
        reference_link_database, ACCOUNT_THEME.down_revision, "head", _insert_session_row,
    )
    client, _ = make_test_app(tmp_path, factory=sessionmaker(engine))
    hold_session_cookies(client, session_cookies("s1", installed_web_auth_config(client.app)))

    response = client.get("/api/auth/me")

    assert response.status_code == 200
