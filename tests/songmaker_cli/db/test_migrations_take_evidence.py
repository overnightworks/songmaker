"""The migration that adds the evidence record of a take."""

from __future__ import annotations

import importlib

import pytest
from alembic import command
from sqlalchemy import inspect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from support.migration_chain import rows_in, seeded_then_upgraded
from support.reference_link_migration import execute, insert_evidence_record, seed_a_take

pytestmark = pytest.mark.integration


MIGRATION = importlib.import_module(
    "songmaker_cli.db.migrations.versions.c9e3a71d52b4_takes_get_an_evidence_record"
)
TABLE = "take_evidence"
TAKE = "take-1"
RECORD = "record"


def _seed_a_take(engine: Engine) -> None:
    seed_a_take(engine, TAKE)


def _insert_record(engine: Engine, generation_id: str = TAKE) -> None:
    insert_evidence_record(engine, RECORD, generation_id)


@pytest.fixture
def upgraded(reference_link_database) -> Engine:
    return seeded_then_upgraded(
        reference_link_database, MIGRATION.down_revision, MIGRATION.revision, _seed_a_take,
    )


def test_upgrade_keeps_the_existing_take_and_gives_it_no_record(upgraded: Engine) -> None:
    assert (rows_in(upgraded, "generations"), rows_in(upgraded, TABLE)) == (1, 0)


def test_a_record_goes_with_its_take(upgraded: Engine) -> None:
    _insert_record(upgraded)

    execute(upgraded, "DELETE FROM generations WHERE id = :id", id=TAKE)

    assert rows_in(upgraded, TABLE) == 0


def test_a_record_of_a_take_that_does_not_exist_is_refused(upgraded: Engine) -> None:
    with pytest.raises(IntegrityError):
        _insert_record(upgraded, generation_id="no-such-take")


def test_a_take_may_have_more_than_one_record(upgraded: Engine) -> None:
    _insert_record(upgraded)
    execute(
        upgraded,
        "INSERT INTO take_evidence (id, generation_id, raw_sha256, master_sha256, mp3_sha256, "
        "recipe_document, recipe_sha256, created_at) SELECT 'second', generation_id, raw_sha256, "
        "master_sha256, mp3_sha256, recipe_document, recipe_sha256, created_at FROM take_evidence",
    )

    assert rows_in(upgraded, TABLE) == 2


def test_downgrade_drops_the_table_and_keeps_the_take(
    reference_link_database, upgraded: Engine,
) -> None:
    config, _ = reference_link_database

    command.downgrade(config, MIGRATION.down_revision)

    assert (TABLE in inspect(upgraded).get_table_names(), rows_in(upgraded, "generations")) == (
        False, 1,
    )
