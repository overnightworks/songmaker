"""Version writes and version deletes on one song serialize on the song row (PostgreSQL)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from support.generation_job_world import worker_up
from support.postgres_lock_harness import CommitPause, race, wrote_to_tables
from support.reference_rows import a_reference
from support.web_app import make_authenticated_user, make_test_app, refusal_body, sign_in_as

from songmaker_cli.constants import REFERENCE_AUDIO_DIR
from songmaker_cli.cowriter.tool_bodies import tool_rename_song, tool_update_song_lyrics
from songmaker_cli.db.models import (
    Album,
    AvailableModel,
    Job,
    Song,
    User,
    Version,
)
from songmaker_cli.db.queries.songs import create_song, update_song

pytestmark = pytest.mark.integration


OWNER = "u1"
OWNER_USER = make_authenticated_user(OWNER, username="owner")
FILES = {name: f"{OWNER}/{REFERENCE_AUDIO_DIR}/{name}.wav" for name in "FGH"}
REFERENCES = {name: f"reference-{name}" for name in "FGH"}
EDITOR_LEGS = {
    "names reference G": {"reference_recording_id": REFERENCES["G"]},
    "names none": {"lyrics": "edited"},
}
EDITED = "edited"


def _seeded(references: list[str]):
    """Seed an owner and a song whose versions v1, v2, ... name ``references``."""
    def seed(session) -> None:
        session.add(User(id=OWNER, username="owner"))
        session.flush()
        for name in FILES:
            a_reference(
                session, OWNER, name=f"{name}.wav", reference_id=REFERENCES[name],
                storage_path=FILES[name],
            )
        session.merge(AvailableModel(id="sft", is_active=True))
        session.add(Album(id="album-a", title="A", artist="A", created_by=OWNER))
        session.flush()
        song = create_song(
            session, "Original", "album-a", "original", prompt="rock", created_by=OWNER,
            reference_recording_id=references[0],
        )
        for number, reference in enumerate(references[1:], start=2):
            update_song(
                session, song.id, lyrics=f"lyrics {number}", force_new_version=True,
                reference_recording_id=reference,
            )

    return seed


class _World:
    """One song on PostgreSQL, written through the editor's routes and the co-writer's tools."""

    def __init__(self, pg_factory, tmp_path: Path, references: list[str]) -> None:
        self.pg_factory = pg_factory
        self.client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seeded(references))
        sign_in_as(self.client, "owner")
        with pg_factory() as session:
            self.song_id = session.query(Song).one().id

    def edit(self, leg: str):
        return lambda: self.client.put(f"/api/songs/{self.song_id}", json=EDITOR_LEGS[leg])

    def delete_version(self, number: int):
        with self.pg_factory() as session:
            version_id = session.query(Version).filter_by(version_number=number).one().id
        return lambda: self.client.delete(f"/api/versions/{version_id}")

    def enqueue(self, number: int):
        with self.pg_factory() as session:
            version_id = session.query(Version).filter_by(version_number=number).one().id
        return lambda: self.client.post(
            f"/api/songs/{self.song_id}/generate",
            json={"count": 1, "model": "sft", "version_id": version_id},
        )

    def job_versions(self) -> list[str | None]:
        with self.pg_factory() as session:
            return [job.version_id for job in session.query(Job)]

    def cowrite(self, tool, *arguments: Any):
        def run() -> None:
            with self.pg_factory() as session:
                tool(session, OWNER_USER, self.song_id, *arguments)
                session.commit()

        return run

    def versions(self) -> dict[int, tuple[str, str | None]]:
        """Version number to its lyrics and the reference key it links."""
        with self.pg_factory() as session:
            return {
                version.version_number: (
                    version.lyrics, version.reference_recording_id,
                )
                for version in session.query(Version)
            }

    def title_and_slug(self) -> tuple[str, str]:
        with self.pg_factory() as session:
            song = session.query(Song).one()
            return song.title, song.slug


def _edited(leg: str, lyrics: str, reference: str) -> tuple[str, str]:
    """The lyrics and reference a version holds once the editor's leg applied to it in place."""
    return (EDITED, reference) if leg == "names none" else (lyrics, REFERENCES["G"])


@pytest.mark.parametrize("leg", list(EDITOR_LEGS))
def test_a_copy_forward_waits_for_an_in_place_save_and_carries_its_params(
    pg_factory, tmp_path, leg,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["F"]])
    race(pg_factory, world.edit(leg), world.cowrite(tool_update_song_lyrics, "co-written"))
    assert world.versions() == {
        1: _edited(leg, "", REFERENCES["F"]),
        2: ("co-written", _edited(leg, "", REFERENCES["F"])[1]),
    }


@pytest.mark.parametrize("leg", list(EDITOR_LEGS))
def test_an_in_place_save_waits_for_a_copy_forward_and_applies_to_the_new_version(
    pg_factory, tmp_path, leg,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["F"]])
    race(pg_factory, world.cowrite(tool_update_song_lyrics, "co-written"), world.edit(leg))
    assert world.versions() == {
        1: ("", REFERENCES["F"]), 2: _edited(leg, "co-written", REFERENCES["F"]),
    }


def test_a_copy_forward_waits_for_a_version_delete_and_carries_the_remaining_params(
    pg_factory, tmp_path,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["H"], REFERENCES["F"]])
    answers = race(
        pg_factory, world.delete_version(2), world.cowrite(tool_update_song_lyrics, "co-written"),
    )
    assert answers["first"].status_code == 200
    assert world.versions() == {1: ("", REFERENCES["H"]), 2: ("co-written", REFERENCES["H"])}


def test_a_version_delete_waits_for_a_copy_forward_and_leaves_the_new_version(
    pg_factory, tmp_path,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["H"], REFERENCES["F"]])
    answers = race(
        pg_factory, world.cowrite(tool_update_song_lyrics, "co-written"), world.delete_version(2),
    )
    assert answers["second"].status_code == 200
    assert world.versions() == {1: ("", REFERENCES["H"]), 3: ("co-written", REFERENCES["F"])}


@pytest.mark.parametrize("rename_first", [True, False], ids=["rename first", "update first"])
@pytest.mark.parametrize("leg", list(EDITOR_LEGS))
def test_a_rename_keeps_its_title_and_slug_against_an_editor_save_in_both_orders(
    pg_factory, tmp_path, leg, rename_first,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["F"]])
    rename = world.cowrite(tool_rename_song, "Renamed")
    editor = world.edit(leg)
    race(pg_factory, *((rename, editor) if rename_first else (editor, rename)))
    assert world.title_and_slug() == ("Renamed", "renamed")
    edited = _edited(leg, "", REFERENCES["F"])
    assert world.versions() == {1: ("", REFERENCES["F"]) if rename_first else edited, 2: edited}


def test_a_second_delete_of_one_version_waits_and_then_answers_not_found(
    pg_factory, tmp_path,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["H"], REFERENCES["F"]])
    answers = race(pg_factory, world.delete_version(2), world.delete_version(2))
    assert answers["first"].status_code == 200
    assert answers["second"].status_code == 404
    assert answers["second"].json() == refusal_body("versionRefusal.notFound")
    assert world.versions() == {1: ("", REFERENCES["H"])}


def test_an_enqueue_waits_for_a_version_delete_and_answers_404_without_a_job(
    pg_factory, tmp_path,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["H"], REFERENCES["F"]])
    with worker_up(world.client):
        answers = race(pg_factory, world.delete_version(2), world.enqueue(2))
    assert answers["first"].status_code == 200
    assert answers["second"].status_code == 404
    assert answers["second"].json() == refusal_body("versionRefusal.notFound")
    assert world.job_versions() == []
    assert world.versions() == {1: ("", REFERENCES["H"])}


def test_a_version_delete_waits_for_an_enqueue_and_answers_409(pg_factory, tmp_path) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["H"], REFERENCES["F"]])
    enqueue_written = CommitPause(lambda session: wrote_to_tables(session, "jobs"))
    with worker_up(world.client):
        answers = race(
            pg_factory, world.enqueue(2), world.delete_version(2), pause=enqueue_written,
        )
    assert answers["first"].status_code == 200
    assert answers["second"].status_code == 409
    assert set(world.versions()) == {1, 2}
    [version_id] = world.job_versions()
    with pg_factory() as session:
        assert session.get(Version, version_id).version_number == 2


@pytest.mark.parametrize("leg", list(EDITOR_LEGS))
def test_r1_an_editor_save_waits_for_an_enqueue_and_makes_the_next_version(
    pg_factory, tmp_path, leg,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["F"], REFERENCES["H"]])
    enqueue_written = CommitPause(lambda session: wrote_to_tables(session, "jobs"))
    with worker_up(world.client):
        answers = race(
            pg_factory, world.enqueue(2), world.edit(leg), pause=enqueue_written,
        )
    assert answers["first"].status_code == 200
    assert answers["second"].status_code == 200
    assert world.versions() == {
        1: ("", REFERENCES["F"]),
        2: ("lyrics 2", REFERENCES["H"]),
        3: _edited(leg, "lyrics 2", REFERENCES["H"]),
    }
    [version_id] = world.job_versions()
    with pg_factory() as session:
        assert session.get(Version, version_id).version_number == 2


@pytest.mark.parametrize("leg", list(EDITOR_LEGS))
def test_r2_an_enqueue_waits_for_an_editor_save_and_renders_the_saved_version(
    pg_factory, tmp_path, leg,
) -> None:
    world = _World(pg_factory, tmp_path, [REFERENCES["F"], REFERENCES["H"]])
    with worker_up(world.client):
        answers = race(pg_factory, world.edit(leg), world.enqueue(2))
    assert answers["first"].status_code == 200
    assert answers["second"].status_code == 200
    assert world.versions() == {
        1: ("", REFERENCES["F"]), 2: _edited(leg, "lyrics 2", REFERENCES["H"]),
    }
    [version_id] = world.job_versions()
    with pg_factory() as session:
        assert session.get(Version, version_id).version_number == 2
