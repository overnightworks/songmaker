"""Saving a version's reference link and deleting the reference row serialize on the row."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest
from httpx import Response
from sqlalchemy import select
from support.postgres_lock_harness import (
    WAIT_SECONDS,
    CommitPause,
    in_thread,
    race,
    wrote_to_tables,
)
from support.reference_rows import a_reference
from support.web_app import make_test_app, refusal_body, sign_in_as

from songmaker_cli.db.models import Album, ReferenceRecording, Song, User, Version
from songmaker_cli.db.queries.songs import create_song
from songmaker_cli.timestamps import utcnow

pytestmark = pytest.mark.integration


OWNER = "u1"
REFERENCE_ID = "reference-1"
NOT_FOUND = refusal_body("songRefusal.referenceMissing")
IN_USE = refusal_body("referenceRefusal.inUse")


def _seed(session) -> None:
    session.add(User(id=OWNER, username="owner"))
    session.flush()
    session.add(Album(id="album-a", title="A", artist="A", created_by=OWNER))
    a_reference(
        session, OWNER, name="F.wav", reference_id=REFERENCE_ID, unused_since=utcnow(),
    )
    create_song(session, "Existing", "album-a", "existing", created_by=OWNER)


class _World:
    """The real routes on PostgreSQL: an owner with one song and one reference row."""

    def __init__(self, pg_factory, tmp_path: Path) -> None:
        self.pg_factory = pg_factory
        self.client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed)
        sign_in_as(self.client, "owner")
        with pg_factory() as session:
            self.song_id = session.query(Song).filter_by(slug="existing").one().id

    def attach(self, route: str) -> Response:
        if route == "create":
            return self.client.post("/api/songs", json={
                "title": "Fresh", "album_id": "album-a", "reference_recording_id": REFERENCE_ID,
            })
        return self.client.put(
            f"/api/songs/{self.song_id}", json={"reference_recording_id": REFERENCE_ID},
        )

    def delete_reference(self) -> Response:
        return self.client.delete(f"/api/references/{REFERENCE_ID}")

    def linked_keys(self) -> list[str | None]:
        with self.pg_factory() as session:
            return [version.reference_recording_id for version in session.query(Version)]

    def reference_rows(self) -> int:
        with self.pg_factory() as session:
            return session.query(ReferenceRecording).count()

    def unused_since(self) -> datetime | None:
        with self.pg_factory() as session:
            return session.get(ReferenceRecording, REFERENCE_ID).unused_since

    def titles(self) -> list[str]:
        with self.pg_factory() as session:
            return sorted(title for (title,) in session.query(Song.title))


@pytest.mark.parametrize("route", ["create", "update"])
def test_a_delete_waits_for_a_save_that_links_the_row_and_then_answers_in_use(
    pg_factory, tmp_path, route,
) -> None:
    world = _World(pg_factory, tmp_path)
    answers = race(pg_factory, lambda: world.attach(route), world.delete_reference)
    assert answers["first"].status_code == 200
    assert answers["second"].status_code == 409
    assert answers["second"].json() == IN_USE
    assert world.reference_rows() == 1
    assert REFERENCE_ID in world.linked_keys()
    assert world.unused_since() is None


@pytest.mark.parametrize("route", ["create", "update"])
def test_a_save_waits_for_a_delete_of_the_row_and_then_answers_not_found(
    pg_factory, tmp_path, route,
) -> None:
    world = _World(pg_factory, tmp_path)
    delete_pause = CommitPause(lambda session: wrote_to_tables(session, "reference_recordings"))
    answers = race(
        pg_factory, world.delete_reference, lambda: world.attach(route), delete_pause,
    )
    assert answers["first"].status_code == 204
    assert answers["second"].status_code == 404
    assert answers["second"].json() == NOT_FOUND
    assert world.reference_rows() == 0
    assert world.linked_keys() == [None]
    assert world.titles() == ["Existing"]


def test_a_save_that_sets_no_reference_does_not_wait_for_the_locked_row_its_version_carries(
    pg_factory, tmp_path,
) -> None:
    world = _World(pg_factory, tmp_path)
    with pg_factory() as session:
        a_reference(session, OWNER, name="C.wav", reference_id="carried")
        session.get(Song, world.song_id).latest_version.reference_recording_id = "carried"
        session.commit()
    answers: dict[str, Response] = {}
    save = in_thread(
        answers, "save",
        lambda: world.client.put(f"/api/songs/{world.song_id}", json={"prompt": "no reference"}),
    )
    with pg_factory() as holder:
        holder.execute(select(ReferenceRecording).with_for_update()).all()
        save.start()
        save.join(WAIT_SECONDS)
        finished_while_locked = not save.is_alive()
        holder.rollback()
    save.join(WAIT_SECONDS)
    assert finished_while_locked
    assert answers["save"].status_code == 200
    assert world.unused_since() is not None
