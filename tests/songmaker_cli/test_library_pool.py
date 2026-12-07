"""Tests for the library pool queue."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import event
from support.held_takes import CLAIM, STORE, TakeHeld, write_audio_stubs
from support.library_rows import (
    a_song,
    a_take,
    a_version,
    an_album,
    loose_album,
    loose_song,
    loose_take,
)
from support.object_store import an_unreachable_object_store
from support.query_counting import count_queries
from support.route_budget import queries_without_session_auth
from support.web_app import (
    make_authenticated_user,
    make_test_app,
    refusal_body,
    sign_in_as,
    web_client,
)

import songmaker_cli.constants as _consts
from songmaker_cli import audio_files, library_pool
from songmaker_cli.api_models import LibraryPoolSkipResponse
from songmaker_cli.db.models import Generation, Song, User
from songmaker_cli.db.queries.songs import list_songs
from songmaker_cli.library_pool import (
    check_library_pool_rate_limit,
    collect_library_pool_generations,
    generation_matches_pool,
    probe_audio_duration,
    shuffle_library_generations,
)


def test_probe_audio_duration_reports_what_audio_files_measures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """925_M1_D3 -- the stream builder asks audio_files for a take's length, so a
    measurement from that one owner is what the stream gets."""
    monkeypatch.setattr(audio_files, "read_audio_duration", lambda _path: 42.5)
    assert probe_audio_duration(tmp_path / "take.mp3") == 42.5


def test_queue_stream_rate_limiter_failure_is_503(monkeypatch) -> None:
    class BrokenLimiter:
        def is_allowed(self, _user_id, *, limit: int, window_seconds: int):
            raise RuntimeError("down")

    limiter = BrokenLimiter()
    monkeypatch.setattr(
        "songmaker_cli.library_pool.get_library_pool_limiter",
        lambda _request: limiter,
    )
    user = make_authenticated_user("owner-id", username="owner")

    with pytest.raises(HTTPException) as exc_info:
        check_library_pool_rate_limit(object(), user)

    assert exc_info.value.status_code == 503


def _seed_library_data(session) -> None:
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


def _write_library_audio_files(root: Path) -> None:
    """Write audio stubs for the non-archived, eligible generations only."""
    write_audio_stubs(
        root, "user-a/g1.mp3", "user-a/g1b.mp3", "user-a/g2.mp3", "user-b/g5.mp3",
    )


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_order_and_tracks(tmp_path: Path, pg_factory) -> None:
    """Spec: REQ-LISTENING-01 -- with Shuffle off, songs follow album and then track order."""
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={})

    assert resp.status_code == 200
    data = resp.json()
    # s3 (archived gen) and s4 (no gens) are skipped → only s1 and s2 appear
    assert [t["generation_id"] for t in data["takes"]] == ["g1b", "g2"]
    # album a1 comes before a2; within a1, track 1 before track 2
    assert data["takes"][0]["song_id"] == "s1"
    assert data["takes"][1]["song_id"] == "s2"
    assert data["skipped_complete"] is True


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_picks_picked_over_first(tmp_path, pg_factory) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={})

    assert resp.status_code == 200
    # s1 has both g1 (not picked) and g1b (picked); library must choose g1b
    s1_track = next(t for t in resp.json()["takes"] if t["song_id"] == "s1")
    assert s1_track["generation_id"] == "g1b"


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_excludes_archived_generations(tmp_path, pg_factory):
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={})

    assert resp.status_code == 200
    song_ids = [t["song_id"] for t in resp.json()["takes"]]
    assert "s3" not in song_ids  # s3's only gen is archived


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_skips_songs_without_playable_generations(
    tmp_path: Path,
    pg_factory,
) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={})

    assert resp.status_code == 200
    song_ids = [t["song_id"] for t in resp.json()["takes"]]
    assert "s4" not in song_ids  # s4 has no generations at all


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_rotation_via_start_generation_id(tmp_path, pg_factory):
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"start_generation_id": "g2"})

    assert resp.status_code == 200
    data = resp.json()
    # Rotation puts g2's song first; g1b's song wraps to the end
    assert [t["generation_id"] for t in data["takes"]] == ["g2", "g1b"]


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_start_take_is_the_clicked_generation(
    tmp_path: Path, pg_factory,
) -> None:
    """The selected take leads the pool even when another take is picked."""
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"start_generation_id": "g1"})

    assert resp.status_code == 200
    tracks = resp.json()["takes"]
    assert tracks[0]["song_id"] == "s1"
    assert tracks[0]["generation_id"] == "g1"
    assert [t["generation_id"] for t in tracks] == ["g1", "g1b", "g2"]


def _seed_library_with_escaping_take(session) -> None:
    _seed_library_data(session)
    session.get(Generation, "g2").mp3_path = "../outside.mp3"


def _library_answer(response) -> tuple[list[str], list[tuple[str, str]]]:
    data = response.json()
    taken = [t["generation_id"] for t in data["takes"]]
    skipped = [(s["generation_id"], s["reason"]) for s in data["skipped"]]
    return taken, skipped


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_scan_skips_a_take_escaping_the_audio_root_as_missing(
    tmp_path: Path, pg_factory,
) -> None:
    client, _ = make_test_app(
        tmp_path, factory=pg_factory, seed_db=_seed_library_with_escaping_take
    )
    _write_library_audio_files(tmp_path)
    (tmp_path / "outside.mp3").write_bytes(b"outside")
    sign_in_as(client, "usera")

    response = client.get("/api/library/pool-queue")

    assert response.status_code == 200
    taken, skipped = _library_answer(response)
    assert taken == ["g1b"]
    assert ("g2", "missing_file") in skipped


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_scan_refuses_a_start_take_escaping_the_audio_root(
    tmp_path: Path, pg_factory,
) -> None:
    client, _ = make_test_app(
        tmp_path, factory=pg_factory, seed_db=_seed_library_with_escaping_take
    )
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    response = client.get("/api/library/pool-queue", params={"start_generation_id": "g2"})

    assert response.status_code == 422
    assert response.json()["message"]["key"] == "libraryQueueRefusal.startUnplayable"


@pytest.mark.usefixtures("stub_library_pool_probe")
@pytest.mark.parametrize(
    "start_generation_id",
    [
        pytest.param("nonexistent-id", id="not-found"),
        pytest.param("g5", id="owned-by-other-user"),
    ],
)
def test_library_pool_queue_start_generation_id_without_access_returns_404(
    tmp_path: Path,
    pg_factory,
    start_generation_id: str,
) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get(
        "/api/library/pool-queue", params={"start_generation_id": start_generation_id},
    )

    assert resp.status_code == 404


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_archived_start_generation_returns_422(
    tmp_path: Path,
    pg_factory,
) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"start_generation_id": "g3"})

    assert resp.status_code == 422
    assert resp.json()["message"]["key"] == "libraryQueueRefusal.startUnplayable"


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_returns_one_more_than_track_limit(tmp_path, monkeypatch, pg_factory):
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_MAX_TRACKS", 1)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={})

    assert resp.status_code == 200
    data = resp.json()
    assert data["skipped_complete"] is True
    assert len(data["takes"]) == 2


def _seed_large_library(session, *, song_count: int) -> None:
    """One user, one album, ``song_count`` songs each with one playable take."""
    user = User(id="user-a", username="usera")
    session.add(user)
    session.flush()
    an_album(session, "a1", title="Big Album", artist="A", created_by=user.id)
    for i in range(song_count):
        song_id = f"s{i}"
        a_song(session, song_id, "a1", track_number=i)
        a_version(session, f"v{i}", song_id)
        a_take(session, f"g{i}", song_id, owner="user-a", version_id=f"v{i}", seed=i)


def _write_large_library_audio_files(root: Path, *, song_count: int) -> None:
    write_audio_stubs(root, *(f"user-a/g{i}.mp3" for i in range(song_count)))


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_query_count_is_constant_not_per_song(
    tmp_path: Path, pg_factory,
) -> None:
    """#340: resolve_library_pool_membership() must load every song's
    generations in one bulk query, not one lazy query per song."""
    song_count = 50
    client, factory = make_test_app(
        tmp_path,
        factory=pg_factory,
        seed_db=lambda s: _seed_large_library(s, song_count=song_count),
    )
    _write_large_library_audio_files(tmp_path, song_count=song_count)
    sign_in_as(client, "usera")

    with factory() as probe_session:
        engine = probe_session.get_bind()

    queries, handle = count_queries(engine)
    try:
        resp = client.get("/api/library/pool-queue?pool=all")
    finally:
        event.remove(engine, "before_cursor_execute", handle)

    queries = queries_without_session_auth(queries)
    assert resp.status_code == 200
    assert len(resp.json()["takes"]) == song_count
    generation_queries = [q for q in queries if "from generations" in q.lower()]
    assert len(generation_queries) == 1, (
        f"expected one bulk generations query regardless of song count, "
        f"got {len(generation_queries)} for {song_count} songs: {generation_queries}"
    )
    # Fixed budget for GET /api/library/pool-queue against this fixture: one
    # SELECT for the page of songs (+versions +album via joinedload), one
    # selectinload SELECT for all of their generations (+version +song
    # +album) -- never a query per song. Pinned as an exact count rather
    # than "< song_count" so a regression that adds one query per some
    # OTHER relationship (not caught by the generations-only assertion
    # above) still fails loudly instead of passing at 49 of 50.
    assert len(queries) == 2, (
        f"expected exactly 2 queries for GET /api/library/pool-queue against "
        f"{song_count} songs (page of songs + bulk generations selectinload), "
        f"got {len(queries)} total queries: {queries}"
    )


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_empty_playable_library_is_422(tmp_path, pg_factory):
    """Songs with only archived or missing generations make an honest 422, not an empty pool."""

    def seed_unplayable(session) -> None:
        _seed_library_data(session)
        from songmaker_cli.db.models import Generation

        for gen in session.query(Generation).filter(Generation.id.in_(["g1", "g1b", "g2"])):
            gen.is_archived = True
        session.flush()

    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=seed_unplayable)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={})

    assert resp.status_code == 422


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_cross_user_isolation(tmp_path: Path, pg_factory) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp_a = client.get("/api/library/pool-queue", params={})
    assert resp_a.status_code == 200
    gen_ids_a = {t["generation_id"] for t in resp_a.json()["takes"]}
    # User A's library contains only their own generations
    assert gen_ids_a == {"g1b", "g2"}

    client_b = web_client(client.app, cookies={})
    sign_in_as(client_b, "userb")

    resp_b = client_b.get("/api/library/pool-queue", params={})
    assert resp_b.status_code == 200
    gen_ids_b = {t["generation_id"] for t in resp_b.json()["takes"]}
    # User B's library contains only their own generation
    assert gen_ids_b == {"g5"}
    assert gen_ids_a.isdisjoint(gen_ids_b)


def _reverse_in_place(items: list) -> None:
    items.reverse()


def test_shuffle_library_generations_pins_start_and_mixes_rest() -> None:
    takes = [loose_take(gid, "s1", owner="owner") for gid in ("g-a", "g-b", "g-c", "g-d")]
    mixed = shuffle_library_generations(takes, "g-b", shuffle_seq=_reverse_in_place)
    assert [item.id for item in mixed] == ["g-b", "g-d", "g-c", "g-a"]


def test_shuffle_library_generations_deduplicates_generation_ids() -> None:
    takes = [loose_take(gid, "s1", owner="owner") for gid in ("g-a", "g-b", "g-a", "g-c")]
    mixed = shuffle_library_generations(takes, "g-b", shuffle_seq=_reverse_in_place)
    assert [item.id for item in mixed] == ["g-b", "g-c", "g-a"]


def test_shuffle_library_generations_without_start_mixes_the_full_pool() -> None:
    takes = [loose_take(gid, "s1", owner="owner") for gid in ("g-a", "g-b", "g-c")]
    mixed = shuffle_library_generations(takes, None, shuffle_seq=_reverse_in_place)
    assert [item.id for item in mixed] == ["g-c", "g-b", "g-a"]


def test_shuffle_library_generations_leaves_a_single_track_unchanged() -> None:
    takes = [loose_take("g-a", "s1", owner="owner"), loose_take("g-a", "s1", owner="owner")]
    mixed = shuffle_library_generations(takes, "g-a", shuffle_seq=_reverse_in_place)
    assert [item.id for item in mixed] == ["g-a"]


def _seed_library_shuffle_data(session) -> None:
    session.add(User(id="user-a", username="usera"))
    session.flush()
    an_album(session, "a1", title="Album", artist="A", created_by="user-a")
    for index in range(1, 5):
        a_song(session, f"s{index}", "a1", title=f"Song {index}", track_number=index,
               slug=f"song-{index}")
        a_version(session, f"v{index}", f"s{index}")
        a_take(session, f"g{index}", f"s{index}", owner="user-a", version_id=f"v{index}",
               seed=index, is_picked=True)


def _write_shuffle_audio_files(root: Path) -> None:
    write_audio_stubs(root, *(f"user-a/g{index}.mp3" for index in range(1, 5)))


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_without_shuffle_keeps_album_track_order(
    tmp_path: Path, pg_factory
) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_shuffle_data)
    _write_shuffle_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"shuffle": False})

    assert resp.status_code == 200
    assert [track["generation_id"] for track in resp.json()["takes"]] == [
        "g1",
        "g2",
        "g3",
        "g4",
    ]


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_shuffle_uses_injected_rng(tmp_path, monkeypatch, pg_factory) -> None:
    """Spec: REQ-LISTENING-02 -- Shuffle reorders the pool, keeps its takes and starts with the
    clicked take.
    """
    monkeypatch.setattr("songmaker_cli.library_pool.random.shuffle", _reverse_in_place)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_shuffle_data)
    _write_shuffle_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get(
        "/api/library/pool-queue", params={"shuffle": True, "start_generation_id": "g2"},
    )

    assert resp.status_code == 200
    assert [track["generation_id"] for track in resp.json()["takes"]] == [
        "g2",
        "g4",
        "g3",
        "g1",
    ]


@pytest.mark.usefixtures("stub_library_pool_probe")
@pytest.mark.parametrize(
    ("scan_limit", "max_tracks"),
    [
        pytest.param(2, 5, id="scan-limit-ends-the-scan"),
        pytest.param(10, 1, id="scan-ends-one-playable-take-past-the-track-limit"),
    ],
)
def test_library_pool_queue_scan_is_bounded_and_marks_unscanned_tail(
    tmp_path: Path, monkeypatch, pg_factory, scan_limit: int, max_tracks: int,
) -> None:
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_SCAN_LIMIT", scan_limit)
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_MAX_TRACKS", max_tracks)
    original_skip = library_pool.library_skip
    scanned: list[str] = []

    def recording_skip(ctx, generation):
        scanned.append(generation.id)
        return original_skip(ctx, generation)

    monkeypatch.setattr(library_pool, "library_skip", recording_skip)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_shuffle_data)
    _write_shuffle_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"shuffle": False})

    assert resp.status_code == 200
    assert scanned == ["g1", "g2"]
    assert [track["generation_id"] for track in resp.json()["takes"]] == [
        "g1",
        "g2",
    ]
    assert resp.json()["skipped_complete"] is False


def test_library_pool_queue_default_scan_limit_is_explicitly_partial(
    tmp_path: Path, monkeypatch, pg_factory
) -> None:
    assert library_pool.LIBRARY_POOL_SCAN_LIMIT == 1_000
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_shuffle_data)
    sign_in_as(client, "usera")
    album = loose_album("scan-album", title="Scan", artist="A", created_by="user-a")
    songs: list[Song] = []
    for index in range(1, 1_002):
        song = loose_song(
            f"scan-song-{index:04d}",
            album.id,
            title=f"Song {index}",
            track_number=index,
            album=album,
        )
        song.generations.append(
            loose_take(
                f"scan-gen-{index:04d}",
                song.id,
                owner="user-a",
                model_mode="turbo",
                is_picked=True,
            )
        )
        songs.append(song)

    scanned: list[str] = []

    def recording_skip(_ctx, generation):
        scanned.append(generation.id)
        if generation.id == "scan-gen-1001":
            return LibraryPoolSkipResponse(
                song_id=generation.song_id,
                generation_id=generation.id,
                reason="missing_file",
            )
        return None

    monkeypatch.setattr(library_pool, "LIBRARY_POOL_MAX_TRACKS", 1_500)
    monkeypatch.setattr(library_pool, "list_songs", lambda *_args, **_kwargs: songs)
    monkeypatch.setattr(library_pool, "library_skip", recording_skip)

    resp = client.get("/api/library/pool-queue", params={"shuffle": False})

    assert resp.status_code == 200
    assert len(scanned) == 1_000
    assert scanned[-1] == "scan-gen-1000"
    assert "scan-gen-1001" not in scanned
    assert len(resp.json()["takes"]) == 1_000
    assert resp.json()["skipped_complete"] is False
    assert resp.json()["skipped"] == []


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_shuffles_before_bounded_scan(tmp_path, monkeypatch, pg_factory) -> None:
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_SCAN_LIMIT", 1)
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_MAX_TRACKS", 5)
    monkeypatch.setattr(library_pool.random, "shuffle", _reverse_in_place)
    original_skip = library_pool.library_skip
    scanned: list[str] = []

    def recording_skip(ctx, generation):
        scanned.append(generation.id)
        return original_skip(ctx, generation)

    monkeypatch.setattr(library_pool, "library_skip", recording_skip)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_shuffle_data)
    _write_shuffle_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"shuffle": True})

    assert resp.status_code == 200
    assert scanned == ["g4"]
    assert [track["generation_id"] for track in resp.json()["takes"]] == ["g4"]
    assert resp.json()["skipped_complete"] is False


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_start_is_first_and_scanned_once_with_small_budget(
    tmp_path: Path, monkeypatch, pg_factory
) -> None:
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_SCAN_LIMIT", 1)
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_MAX_TRACKS", 5)
    original_skip = library_pool.library_skip
    scanned: list[str] = []

    def recording_skip(ctx, generation):
        scanned.append(generation.id)
        return original_skip(ctx, generation)

    monkeypatch.setattr(library_pool, "library_skip", recording_skip)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_shuffle_data)
    _write_shuffle_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get(
        "/api/library/pool-queue", params={"shuffle": False, "start_generation_id": "g4"},
    )

    assert resp.status_code == 200
    assert scanned == ["g4"]
    assert [track["generation_id"] for track in resp.json()["takes"]] == ["g4"]
    assert resp.json()["skipped_complete"] is False


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_unplayable_start_is_scanned_once_with_small_budget(
    tmp_path: Path, monkeypatch, pg_factory
) -> None:
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_SCAN_LIMIT", 1)
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_MAX_TRACKS", 5)
    original_skip = library_pool.library_skip
    scanned: list[str] = []

    def recording_skip(ctx, generation):
        scanned.append(generation.id)
        return original_skip(ctx, generation)

    monkeypatch.setattr(library_pool, "library_skip", recording_skip)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_shuffle_data)
    _write_shuffle_audio_files(tmp_path)
    (tmp_path / "audio" / "user-a" / "g4.mp3").unlink()
    sign_in_as(client, "usera")

    resp = client.get(
        "/api/library/pool-queue", params={"shuffle": False, "start_generation_id": "g4"},
    )

    assert resp.status_code == 422
    assert resp.json()["message"]["key"] == "libraryQueueRefusal.startUnplayable"
    assert scanned == ["g4"]


@pytest.mark.parametrize("pool", ["favorites", "keeps"])
@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_unknown_pool_is_422(
    tmp_path: Path, pg_factory, pool: str
) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"pool": pool})

    assert resp.status_code == 422


def test_generation_matches_pool_rules() -> None:
    picked = loose_take("p", "s", owner="o", mp3_path="p.mp3", is_picked=True, is_kept=False)
    kept = loose_take("k", "s", owner="o", mp3_path="k.mp3", is_picked=False, is_kept=True)
    both = loose_take("b", "s", owner="o", mp3_path="b.mp3", is_picked=True, is_kept=True)
    plain = loose_take("n", "s", owner="o", mp3_path="n.mp3", is_picked=False, is_kept=False)
    archived = loose_take("a", "s", owner="o", is_picked=True, is_kept=True, is_archived=True)

    assert generation_matches_pool(picked, "mix") is True
    assert generation_matches_pool(kept, "mix") is True
    assert generation_matches_pool(both, "mix") is True
    assert generation_matches_pool(plain, "mix") is False
    assert generation_matches_pool(archived, "mix") is False
    assert generation_matches_pool(picked, "picks") is True
    assert generation_matches_pool(kept, "picks") is False
    assert generation_matches_pool(plain, "all") is True
    assert generation_matches_pool(archived, "all") is False


def test_collect_library_pool_dedupes_pick_and_keep_and_pins_out_of_pool_start() -> None:
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    older = loose_take(
        "g-old",
        "s1",
        owner="o",
        is_picked=False,
        is_kept=False,
        created_at=t0,
    )
    both = loose_take(
        "g-both",
        "s1",
        owner="o",
        is_picked=True,
        is_kept=True,
        created_at=t0 + timedelta(days=2),
    )
    keep = loose_take(
        "g-keep",
        "s1",
        owner="o",
        is_picked=False,
        is_kept=True,
        created_at=t0 + timedelta(days=1),
    )
    song = loose_song("s1", "a1", title="One")
    song.generations = [older, both, keep]

    mixed = collect_library_pool_generations([song], "mix", older)
    assert [gen.id for gen in mixed] == ["g-old", "g-both", "g-keep"]

    mix_only = collect_library_pool_generations([song], "mix", None)
    assert [gen.id for gen in mix_only] == ["g-both", "g-keep"]


def _seed_library_pool_data(session) -> None:
    t0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
    session.add(User(id="user-a", username="usera"))
    session.flush()
    an_album(session, "a1", title="Alpha", artist="A", created_by="user-a")
    an_album(session, "a2", title="Beta", artist="A", created_by="user-a")
    a_song(session, "s1", "a1", title="One", slug="one")
    a_song(session, "s2", "a1", title="Two", track_number=2, slug="two")
    a_song(session, "s3", "a2", title="Three", slug="three")
    for index, song_id in enumerate(("s1", "s2", "s3"), start=1):
        a_version(session, f"v{index}", song_id)

    def take(take_id, song_id, version_id, number, seed, days, **flags):
        a_take(session, take_id, song_id, owner="user-a", version_id=version_id,
               generation_number=number, seed=seed, created_at=t0 + timedelta(days=days), **flags)

    take("g-old", "s1", "v1", 1, 1, 0)
    take("g-pick", "s1", "v1", 2, 2, 1, is_picked=True)
    take("g-keep-a", "s1", "v1", 3, 3, 2, is_kept=True)
    take("g-both", "s1", "v1", 4, 4, 3, is_picked=True, is_kept=True)
    take("g-arch", "s1", "v1", 5, 5, 4, is_picked=True, is_kept=True, is_archived=True)
    take("g-keep-b", "s2", "v2", 1, 6, 1, is_kept=True)
    take("g-missing", "s2", "v2", 2, 7, 2, is_kept=True)
    take("g-pick-b", "s3", "v3", 1, 8, 0, is_picked=True)


def _write_pool_audio_files(root: Path) -> None:
    write_audio_stubs(
        root,
        *(
            f"user-a/{name}.mp3"
            for name in (
                "g-old", "g-pick", "g-keep-a", "g-both", "g-arch", "g-keep-b", "g-pick-b",
            )
        ),
    )


@pytest.mark.parametrize(
    ("pool", "expected"),
    [
        ("mix", ["g-both", "g-keep-a", "g-pick", "g-keep-b", "g-pick-b"]),
        ("picks", ["g-both", "g-pick", "g-pick-b"]),
        ("all", ["g-both", "g-keep-a", "g-pick", "g-old", "g-keep-b", "g-pick-b"]),
    ],
)
@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_pool_sets(
    tmp_path: Path, pool: str, expected: list[str], pg_factory
) -> None:
    """Spec: REQ-LIBRARY-03, REQ-LIBRARY-04, REQ-LIBRARY-06, REQ-LIBRARY-07,
    REQ-LIBRARY-08, REQ-LISTENING-01 -- each pool holds exactly its takes: Mix lists a take that
    is both picked and kept once, no pool holds the archived or the missing-file take, one song
    contributes several takes, and a song's takes run from newest to oldest.
    """
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_pool_data)
    _write_pool_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"pool": pool})

    assert resp.status_code == 200
    assert [track["generation_id"] for track in resp.json()["takes"]] == expected


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_default_pool_is_mix(tmp_path: Path, pg_factory) -> None:
    """Spec: REQ-LIBRARY-07 -- a take whose audio file is missing is left out and reported."""
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_pool_data)
    _write_pool_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={})

    assert resp.status_code == 200
    assert [track["generation_id"] for track in resp.json()["takes"]] == [
        "g-both",
        "g-keep-a",
        "g-pick",
        "g-keep-b",
        "g-pick-b",
    ]
    assert resp.json()["skipped"] == [
        {"song_id": "s2", "generation_id": "g-missing", "reason": "missing_file"}
    ]


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_reports_every_unplayable_reason(tmp_path, pg_factory):
    """Spec: REQ-LISTENING-05, REQ-LIBRARY-07 -- a take with no audio path, a missing file or an
    unreadable file is reported with its own reason and is not queued.
    """
    def seed_with_unplayable(session) -> None:
        _seed_library_pool_data(session)
        a_take(session, "g-no-path", "s2", owner="user-a", version_id="v2", generation_number=3,
               seed=None, mp3_path="", is_kept=True)
        a_take(session, "g-directory", "s3", owner="user-a", version_id="v3", generation_number=2,
               seed=None, mp3_path="user-a/directory.mp3", is_picked=True)

    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=seed_with_unplayable)
    _write_pool_audio_files(tmp_path)
    (tmp_path / "audio" / "user-a" / "directory.mp3").mkdir()
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"pool": "all"})

    assert resp.status_code == 200
    assert resp.json()["skipped"] == [
        {"song_id": "s2", "generation_id": "g-no-path", "reason": "missing_path"},
        {"song_id": "s2", "generation_id": "g-missing", "reason": "missing_file"},
        {"song_id": "s3", "generation_id": "g-directory", "reason": "missing_file"},
    ]
    assert resp.json()["skipped_complete"] is True
    queued = {track["generation_id"] for track in resp.json()["takes"]}
    assert queued.isdisjoint({"g-no-path", "g-missing", "g-directory"})


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_out_of_pool_start_is_temporary(tmp_path, pg_factory):
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_pool_data)
    _write_pool_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get(
        "/api/library/pool-queue", params={"pool": "mix", "start_generation_id": "g-old"},
    )

    assert resp.status_code == 200
    assert [track["generation_id"] for track in resp.json()["takes"]] == [
        "g-old",
        "g-both",
        "g-keep-a",
        "g-pick",
        "g-keep-b",
        "g-pick-b",
    ]


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_matches_the_collected_generations(tmp_path, pg_factory):
    client, factory = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"pool": "mix"})

    assert resp.status_code == 200
    data = resp.json()
    assert data["pool"] == "mix"
    take_ids = [take["generation_id"] for take in data["takes"]]
    assert take_ids == ["g1b", "g2"]
    assert {take["song_id"] for take in data["takes"]} == {"s1", "s2"}
    assert all(take["mp3_path"] for take in data["takes"])

    with factory() as session:
        songs = list_songs(session, user_id="user-a", light=False)
        songs = sorted(songs, key=lambda song: (
            song.album.title if song.album is not None else "", song.track_number, song.id))
        collected = collect_library_pool_generations(songs, "mix", None)
    assert take_ids == [generation.id for generation in collected]


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_foreign_start_generation_answers_like_a_missing_one(
    tmp_path, pg_factory,
):
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")
    start = "/api/library/pool-queue?pool=mix&start_generation_id="
    foreign, missing = (client.get(start + take_id) for take_id in ("g5", "no-such-take"))

    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json() == refusal_body("generationRefusal.notFound")


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_empty_pool_is_422(tmp_path: Path, pg_factory) -> None:
    def seed_unplayable(session) -> None:
        _seed_library_data(session)
        from songmaker_cli.db.models import Generation

        for gen in session.query(Generation).filter(Generation.id.in_(["g1", "g1b", "g2"])):
            gen.is_archived = True
        session.flush()

    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=seed_unplayable)
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={"pool": "mix"})

    assert resp.status_code == 422
    assert resp.json()["detail"] == "No playable takes in pool 'mix'"


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_rate_limited(tmp_path: Path, monkeypatch, pg_factory) -> None:
    monkeypatch.setattr(_consts, "LIBRARY_POOL_RATE_LIMIT", 1)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    _write_library_audio_files(tmp_path)
    sign_in_as(client, "usera")

    first = client.get("/api/library/pool-queue", params={"pool": "mix"})
    second = client.get("/api/library/pool-queue", params={"pool": "mix"})

    assert first.status_code == 200
    assert second.status_code == 429
    assert second.json() == refusal_body("libraryQueueRefusal.tooManyRequests")
    assert second.headers["Retry-After"] == str(_consts.LIBRARY_POOL_RATE_WINDOW_SECONDS)


def test_library_pool_queue_rate_limiter_failure_is_503(tmp_path, monkeypatch, pg_factory) -> None:
    class BrokenLimiter:
        def is_allowed(self, _user_id, *, limit: int, window_seconds: int):
            raise RuntimeError("down")

    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    sign_in_as(client, "usera")
    monkeypatch.setattr(
        "songmaker_cli.library_pool.get_library_pool_limiter", lambda _request: BrokenLimiter(),
    )

    resp = client.get("/api/library/pool-queue", params={"pool": "mix"})

    assert resp.status_code == 503
    assert resp.json() == refusal_body("libraryQueueRefusal.limiterUnavailable")


def _pool_queue(client: TestClient) -> dict:
    response = client.get("/api/library/pool-queue", params={"pool": "all"})
    assert response.status_code == 200
    return response.json()


@pytest.mark.parametrize(
    ("held", "reason"),
    [
        pytest.param(TakeHeld("g0", None, mp3_path=""), "missing_path", id="missing-path"),
        pytest.param(TakeHeld("g0", None), "missing_file", id="held-nowhere"),
        pytest.param(
            TakeHeld("g0", STORE, duration=None), "unreadable_file", id="store-take-no-duration",
        ),
    ],
)
@pytest.mark.usefixtures("stub_library_pool_probe")
def test_a_take_the_pool_cannot_play_is_skipped_with_its_reason(
    held_library, held: TakeHeld, reason: str,
) -> None:
    answer = _pool_queue(held_library(held, TakeHeld("g1", STORE)))

    assert [(skip["generation_id"], skip["reason"]) for skip in answer["skipped"]] == [
        ("g0", reason),
    ]
    assert [track["generation_id"] for track in answer["takes"]] == ["g1"]


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_a_claim_take_the_probe_cannot_read_is_skipped_as_unreadable(
    held_library, monkeypatch: pytest.MonkeyPatch,
) -> None:
    def failing_probe(_path: Path) -> float:
        raise HTTPException(422, "unreadable")

    client = held_library(TakeHeld("g0", CLAIM), TakeHeld("g1", STORE))
    monkeypatch.setattr(library_pool, "probe_audio_duration", failing_probe)

    answer = _pool_queue(client)

    assert [(skip["generation_id"], skip["reason"]) for skip in answer["skipped"]] == [
        ("g0", "unreadable_file"),
    ]


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_a_claim_take_without_a_measured_duration_is_probed_not_skipped(held_library) -> None:
    answer = _pool_queue(held_library(TakeHeld("g0", CLAIM, duration=None)))

    assert answer["skipped"] == []
    assert [track["generation_id"] for track in answer["takes"]] == ["g0"]


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_the_pool_answers_503_not_from_the_claim_while_the_bucket_cannot_be_reached(
    held_library, monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = held_library(
        TakeHeld("g0", CLAIM), object_store=an_unreachable_object_store(monkeypatch),
    )

    response = client.get("/api/library/pool-queue", params={"pool": "all"})

    assert (response.status_code, response.json()) == (
        503, refusal_body("objectStoreRefusal.unavailable"),
    )


def test_library_pool_queue_names_the_scan_window_when_it_held_only_unplayable_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_factory,
) -> None:
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_SCAN_LIMIT", 1)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=_seed_library_data)
    sign_in_as(client, "usera")

    response = client.get("/api/library/pool-queue")

    assert response.status_code == 422
    assert response.json()["detail"] == "No playable takes in scanned library window"
