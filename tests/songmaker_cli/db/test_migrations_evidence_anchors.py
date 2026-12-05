"""The migration that adds the day anchors of the evidence records."""

from __future__ import annotations

import importlib

import pytest
import sqlalchemy as sa
from alembic import command
from sqlalchemy import inspect
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError
from support.migration_chain import seeded_then_upgraded
from support.reference_link_migration import execute

MIGRATION = importlib.import_module(
    "songmaker_cli.db.migrations.versions.d4b8e6a2c915_each_day_of_evidence_is_anchored"
)
ANCHOR_TABLES = ("evidence_anchors", "evidence_anchor_proofs", "take_evidence_anchors")
DAY = "2026-12-03"
DIGEST = "0" * 64


def _seed_a_record(engine: Engine) -> None:
    execute(
        engine,
        "INSERT INTO albums (id, title, artist, subtitle, year, colors, created_at) "
        "VALUES ('album', 'A', 'B', '', 0, '{}', CURRENT_TIMESTAMP)",
    )
    execute(
        engine,
        "INSERT INTO songs (id, title, album_id, vocal_language, track_number, created_at, "
        "updated_at, slug) VALUES ('song', 'S', 'album', '', 1, CURRENT_TIMESTAMP, "
        "CURRENT_TIMESTAMP, 's')",
    )
    execute(
        engine,
        "INSERT INTO generations (id, song_id, generation_number, mp3_path, status, "
        "is_archived, is_picked, is_kept, model_mode, created_at, is_shared) "
        "VALUES ('take', 'song', 1, 'take', 'completed', :off, :off, :off, 'sft', "
        "CURRENT_TIMESTAMP, :off)",
        off=False,
    )
    execute(
        engine,
        "INSERT INTO take_evidence (id, generation_id, raw_sha256, master_sha256, mp3_sha256, "
        "recipe_document, recipe_sha256, created_at) VALUES ('record', 'take', :digest, "
        ":digest, :digest, '{}', :digest, CURRENT_TIMESTAMP)",
        digest=DIGEST,
    )


def _stamp_the_day(engine: Engine) -> None:
    execute(
        engine,
        "INSERT INTO evidence_anchors (day, root_sha256, leaf_sha256s, created_at) "
        "VALUES (:day, :digest, '[]', CURRENT_TIMESTAMP)",
        day=DAY,
        digest=DIGEST,
    )


def _link_the_record(engine: Engine) -> None:
    execute(
        engine,
        "INSERT INTO take_evidence_anchors (evidence_id, day) VALUES ('record', :day)",
        day=DAY,
    )


def _rows_in(engine: Engine, table: str) -> int:
    with engine.connect() as connection:
        return connection.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar_one()


@pytest.fixture
def upgraded(reference_link_database) -> Engine:
    return seeded_then_upgraded(
        reference_link_database, MIGRATION.down_revision, MIGRATION.revision, _seed_a_record,
    )


def test_upgrade_keeps_the_existing_record_and_links_nothing(upgraded: Engine) -> None:
    assert _rows_in(upgraded, "take_evidence") == 1
    assert [_rows_in(upgraded, table) for table in ANCHOR_TABLES] == [0, 0, 0]


def test_a_second_anchor_for_a_day_is_refused(upgraded: Engine) -> None:
    _stamp_the_day(upgraded)

    with pytest.raises(IntegrityError):
        _stamp_the_day(upgraded)


def test_a_link_goes_with_its_record_and_the_day_stays(upgraded: Engine) -> None:
    _stamp_the_day(upgraded)
    _link_the_record(upgraded)

    execute(upgraded, "DELETE FROM take_evidence WHERE id = 'record'")

    assert _rows_in(upgraded, "evidence_anchors") == 1
    assert _rows_in(upgraded, "take_evidence_anchors") == 0


def test_a_link_to_a_day_that_was_not_stamped_is_refused(upgraded: Engine) -> None:
    with pytest.raises(IntegrityError):
        _link_the_record(upgraded)


def test_downgrade_refuses_once_a_day_is_stamped(reference_link_database, upgraded: Engine) -> None:
    config, _ = reference_link_database
    _stamp_the_day(upgraded)

    with pytest.raises(RuntimeError, match="restore a backup instead"):
        command.downgrade(config, MIGRATION.down_revision)

    assert _rows_in(upgraded, "evidence_anchors") == 1


def test_downgrade_drops_the_empty_tables_and_keeps_the_record(
    reference_link_database, upgraded: Engine,
) -> None:
    config, _ = reference_link_database

    command.downgrade(config, MIGRATION.down_revision)

    remaining = set(inspect(upgraded).get_table_names())
    assert (remaining.isdisjoint(ANCHOR_TABLES), _rows_in(upgraded, "take_evidence")) == (True, 1)
