"""The two-user library the library pool's route cases read, and its audio stubs."""

from __future__ import annotations

from typing import TYPE_CHECKING

from support.held_takes import write_audio_stubs
from support.library_rows import a_song, a_take, a_version, an_album
from support.web_app import make_test_app, sign_in_as

from songmaker_cli.db.models import Generation, User

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi.testclient import TestClient


def seed_library_data(session) -> None:
    """Seed two users with albums + songs that exercise all library-stream cases.

    User A (user-a):
      Album a1 (track order: s1, s2):
        s1: gen g1 (not picked, non-archived), gen g1b (picked, non-archived)
            → library picks g1b (picked preferred)
        s2: gen g2 (kept, not picked, non-archived)
            → mix includes g2 as a keep
      Album a2 (track order: s3, s4):
        s3: gen g3 (not picked, IS archived)
            → no eligible generation → skipped
        s4: no generations
            → skipped

    User B (user-b):
      Album a3: s5 with gen g5 (picked, non-archived)
    """
    user_a = User(id="user-a", username="usera")
    user_b = User(id="user-b", username="userb")
    session.add_all([user_a, user_b])
    session.flush()

    an_album(session, "a1", title="First", artist="A", created_by="user-a")
    an_album(session, "a2", title="Second", artist="A", created_by="user-a")
    an_album(session, "a3", title="B Album", artist="B", created_by="user-b")
    a_song(session, "s1", "a1", title="One", slug="one")
    a_song(session, "s2", "a1", title="Two", track_number=2, slug="two")
    a_song(session, "s3", "a2", title="Three", slug="three")
    a_song(session, "s4", "a2", title="Four", track_number=2, slug="four")
    a_song(session, "s5", "a3", title="Five", slug="five")
    for version_id, song_id in (("v1", "s1"), ("v2", "s2"), ("v3", "s3"), ("v5", "s5")):
        a_version(session, version_id, song_id)

    # s1: non-picked gen first (by created_at desc: g1b > g1), g1b is picked
    a_take(session, "g1", "s1", owner="user-a", version_id="v1", seed=1)
    a_take(session, "g1b", "s1", owner="user-a", version_id="v1", generation_number=2, seed=2,
           is_picked=True)
    # s2: kept, not picked — mix includes it; picks does not
    a_take(session, "g2", "s2", owner="user-a", version_id="v2", seed=3, is_kept=True)
    # s3: single archived gen → song has no eligible generation
    a_take(session, "g3", "s3", owner="user-a", version_id="v3", seed=4, is_archived=True)
    # s4: no generations at all
    # s5 (user B)
    a_take(session, "g5", "s5", owner="user-b", version_id="v5", seed=5, is_picked=True)


def write_library_audio_files(root: Path) -> None:
    """Write audio stubs for the non-archived, eligible generations only."""
    write_audio_stubs(
        root, "user-a/g1.mp3", "user-a/g1b.mp3", "user-a/g2.mp3", "user-b/g5.mp3",
    )


def seed_library_with_only_archived_takes(session) -> None:
    """The two-user library with every take of user A archived."""
    seed_library_data(session)
    for generation in session.query(Generation).filter(Generation.id.in_(["g1", "g1b", "g2"])):
        generation.is_archived = True
    session.flush()


def signed_in_library_client(tmp_path: Path, pg_factory) -> TestClient:
    """User A, signed in, over the two-user library with its audio stubs written."""
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=seed_library_data)
    write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")
    return client
