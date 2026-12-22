"""The migration that lets one unarchived conversation per person stand."""

from __future__ import annotations

import logging

import pytest
from alembic import command
from sqlalchemy import text
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from support.log_fields import logged_field_values
from support.migration_chain import seeded_then_upgraded
from support.reference_link_migration import execute, seed_users

pytestmark = pytest.mark.integration


PREVIOUS_REVISION = "d4b8e6a2c915"
ONE_ACTIVE_REVISION = "e3a7c1f5b928"
ARCHIVED_EARLIER = "2026-01-01T00:00:00Z"


def _insert_conversation(
    engine: Engine,
    conversation_id: str,
    user_id: str,
    created_at: str,
    archived_at: str | None = None,
) -> None:
    execute(
        engine,
        "INSERT INTO conversations (id, user_id, created_at, updated_at, archived_at) "
        "VALUES (:id, :user_id, CAST(:created_at AS timestamptz), "
        "CAST(:created_at AS timestamptz), CAST(:archived_at AS timestamptz))",
        id=conversation_id,
        user_id=user_id,
        created_at=created_at,
        archived_at=archived_at,
    )


def _seed_extra_active_rows(engine: Engine) -> None:
    seed_users(engine)
    _insert_conversation(engine, "u1-old", "u1", "2026-01-01T00:00:00Z")
    _insert_conversation(engine, "u1-newest", "u1", "2026-01-03T00:00:00Z")
    _insert_conversation(engine, "u1-middle", "u1", "2026-01-02T00:00:00Z")
    _insert_conversation(engine, "u1-archived", "u1", "2026-01-04T00:00:00Z", ARCHIVED_EARLIER)
    _insert_conversation(engine, "u2-tie-a", "u2", "2026-01-01T00:00:00Z")
    _insert_conversation(engine, "u2-tie-b", "u2", "2026-01-01T00:00:00Z")


def _archived_at_by_id(engine: Engine) -> dict[str, object]:
    with engine.connect() as connection:
        return dict(connection.execute(text("SELECT id, archived_at FROM conversations")).all())


def _unarchived_conversation_ids(engine: Engine) -> set[str]:
    return {id_ for id_, archived_at in _archived_at_by_id(engine).items() if archived_at is None}


def _upgraded_with_extra_active_rows(reference_link_database) -> Engine:
    return seeded_then_upgraded(
        reference_link_database, PREVIOUS_REVISION, ONE_ACTIVE_REVISION, _seed_extra_active_rows,
    )


def test_the_upgrade_keeps_the_newest_unarchived_conversation_of_each_person_and_ties_by_id(
    reference_link_database,
) -> None:
    engine = _upgraded_with_extra_active_rows(reference_link_database)

    assert _unarchived_conversation_ids(engine) == {"u1-newest", "u2-tie-b"}


def test_the_upgrade_archives_the_others_together_and_leaves_archived_rows_as_they_were(
    reference_link_database,
) -> None:
    stored = _archived_at_by_id(_upgraded_with_extra_active_rows(reference_link_database))

    archived_by_upgrade = {stored[id_] for id_ in ("u1-old", "u1-middle", "u2-tie-a")}
    assert len(archived_by_upgrade) == 1
    assert None not in archived_by_upgrade
    assert stored["u1-archived"].isoformat() == "2026-01-01T00:00:00+00:00"


def test_the_upgrade_logs_how_many_conversations_it_archived(
    reference_link_database, caplog,
) -> None:
    with caplog.at_level(logging.INFO, logger="alembic"):
        _upgraded_with_extra_active_rows(reference_link_database)

    assert logged_field_values(
        caplog, "conversation_count", event="conversations.archived_as_duplicates",
    ) == [3]


def test_a_second_unarchived_conversation_is_refused_after_the_upgrade(
    reference_link_database,
) -> None:
    engine = _upgraded_with_extra_active_rows(reference_link_database)

    with pytest.raises(IntegrityError):
        _insert_conversation(engine, "again", "u1", "2026-02-01T00:00:00Z")


def test_an_archived_conversation_beside_the_active_one_is_accepted_after_the_upgrade(
    reference_link_database,
) -> None:
    engine = _upgraded_with_extra_active_rows(reference_link_database)

    _insert_conversation(engine, "more-archived", "u1", "2026-02-01T00:00:00Z", ARCHIVED_EARLIER)

    assert "more-archived" in _archived_at_by_id(engine)


def test_the_downgrade_allows_a_second_unarchived_conversation_again_and_keeps_the_archive(
    reference_link_database,
) -> None:
    engine = _upgraded_with_extra_active_rows(reference_link_database)
    config = reference_link_database[0]

    command.downgrade(config, PREVIOUS_REVISION)
    _insert_conversation(engine, "again", "u1", "2026-02-01T00:00:00Z")

    assert _unarchived_conversation_ids(engine) == {"u1-newest", "u2-tie-b", "again"}
