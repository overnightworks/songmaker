"""A process starts only on a database at head; concurrent `alembic upgrade head` runs serialise."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.exc import OperationalError
from support.alembic_process import alembic_upgrade
from support.postgresql import migration_head, upgrade_to_head
from support.tcp_proxy import proxied_database

from songmaker_cli.db.engine import DatabaseNotAtHeadError, init_db
from songmaker_cli.db.models import Base

pytestmark = pytest.mark.integration


BEHIND_REVISION = "ffffffffffff"
UPGRADE_TIMEOUT_SECONDS = 120
# Far above the start's connect limit and far below the driver's own of 130 s.
START_TIMEOUT_SECONDS = 60


def _stored_revisions(url: URL) -> list[str]:
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            rows = connection.execute(text("SELECT version_num FROM alembic_version"))
            return list(rows.scalars())
    finally:
        engine.dispose()


def _execute(url: URL, statement: str, **parameters: str) -> None:
    engine = create_engine(url)
    with engine.begin() as connection:
        connection.execute(text(statement), parameters)
    engine.dispose()


def test_two_concurrent_upgrades_on_an_empty_database_both_succeed_and_migrate_once(
    empty_postgresql_url: URL,
) -> None:
    # Like the init containers of two surge pods.
    with (
        alembic_upgrade(empty_postgresql_url) as first,
        alembic_upgrade(empty_postgresql_url) as second,
    ):
        upgrades = (first, second)
        outputs = [upgrade.communicate(timeout=UPGRADE_TIMEOUT_SECONDS)[0] for upgrade in upgrades]

    assert [upgrade.returncode for upgrade in upgrades] == [0, 0], outputs
    assert _stored_revisions(empty_postgresql_url) == [migration_head()]


def test_a_start_on_a_database_at_head_returns_a_session_factory(
    empty_postgresql_url: URL,
) -> None:
    upgrade_to_head(empty_postgresql_url)

    init_db(empty_postgresql_url).kw["bind"].dispose()


def test_a_start_whose_second_connection_gets_no_answer_ends_within_the_connect_limit(
    empty_postgresql_url: URL,
) -> None:
    upgrade_to_head(empty_postgresql_url)

    # The proxy closes before the executor joins, so a start still connecting is cut loose.
    with ThreadPoolExecutor() as starts, proxied_database(empty_postgresql_url) as (proxy, url):
        proxy.leave_unanswered(2)
        start = starts.submit(init_db, url)
        with pytest.raises(OperationalError, match="connection timeout expired"):
            start.result(timeout=START_TIMEOUT_SECONDS)


def test_a_start_on_a_database_behind_head_fails_naming_both_revisions_and_changes_nothing(
    empty_postgresql_url: URL,
) -> None:
    upgrade_to_head(empty_postgresql_url)
    _execute(
        empty_postgresql_url,
        "UPDATE alembic_version SET version_num = :revision",
        revision=BEHIND_REVISION,
    )

    with pytest.raises(DatabaseNotAtHeadError) as refusal:
        init_db(empty_postgresql_url)

    assert BEHIND_REVISION in str(refusal.value)
    assert migration_head() in str(refusal.value)
    assert _stored_revisions(empty_postgresql_url) == [BEHIND_REVISION]


def test_a_start_on_an_unversioned_database_with_tables_fails_and_stamps_nothing(
    empty_postgresql_url: URL,
) -> None:
    engine = create_engine(empty_postgresql_url)
    Base.metadata.create_all(engine)
    engine.dispose()

    with pytest.raises(DatabaseNotAtHeadError, match=migration_head()):
        init_db(empty_postgresql_url)

    engine = create_engine(empty_postgresql_url)
    try:
        with engine.connect() as connection:
            versioned = connection.execute(
                text("SELECT to_regclass('alembic_version')")
            ).scalar_one()
    finally:
        engine.dispose()
    assert versioned is None


def test_a_start_on_an_empty_database_fails(empty_postgresql_url: URL) -> None:
    with pytest.raises(DatabaseNotAtHeadError, match=migration_head()):
        init_db(empty_postgresql_url)
