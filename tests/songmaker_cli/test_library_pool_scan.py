"""Tests for the library pool queue's scan window, track limit and shuffle."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import event
from support.held_takes import write_audio_stubs
from support.library_pool_seeds import (
    seed_library_data,
    seed_library_with_only_archived_takes,
    write_library_audio_files,
)
from support.library_rows import (
    a_song,
    a_take,
    a_version,
    an_album,
    loose_album,
    loose_song,
    loose_take,
)
from support.query_counting import count_queries
from support.route_budget import queries_without_session_auth
from support.web_app import make_test_app, sign_in_as, web_client

from songmaker_cli import library_pool
from songmaker_cli.api_models import LibraryPoolSkipResponse
from songmaker_cli.db.models import Song, User
from songmaker_cli.library_pool import shuffle_library_generations

pytestmark = pytest.mark.integration


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_returns_one_more_than_track_limit(tmp_path, monkeypatch, pg_factory):
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_MAX_TRACKS", 1)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=seed_library_data)
    write_library_audio_files(tmp_path)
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
    """resolve_library_pool_membership() must load every song's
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

    client, _ = make_test_app(
        tmp_path, factory=pg_factory, seed_db=seed_library_with_only_archived_takes,
    )
    sign_in_as(client, "usera")

    resp = client.get("/api/library/pool-queue", params={})

    assert resp.status_code == 422


@pytest.mark.usefixtures("stub_library_pool_probe")
def test_library_pool_queue_cross_user_isolation(tmp_path: Path, pg_factory) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=seed_library_data)
    write_library_audio_files(tmp_path)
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


def test_library_pool_queue_names_the_scan_window_when_it_held_only_unplayable_takes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_factory,
) -> None:
    monkeypatch.setattr(library_pool, "LIBRARY_POOL_SCAN_LIMIT", 1)
    client, _ = make_test_app(tmp_path, factory=pg_factory, seed_db=seed_library_data)
    sign_in_as(client, "usera")

    response = client.get("/api/library/pool-queue")

    assert response.status_code == 422
    assert response.json()["detail"] == "No playable takes in scanned library window"

