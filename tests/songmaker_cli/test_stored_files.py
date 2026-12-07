"""A take is served, checked and deleted in both places: the bucket and the claim."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from sqlalchemy.orm import Session, sessionmaker
from support.library_rows import a_song, a_take, a_version, an_album
from support.log_fields import logged_field_values, logged_orphan_keys
from support.object_store import (
    StalledStore,
    a_store_that_accepts_and_never_answers,
    a_store_that_refuses_every_call,
    a_store_that_refuses_keys_inside_an_answered_delete,
    an_unreachable_object_store,
    call_within_the_stalled_bound,
)
from support.web_app import make_test_app, seed_user, sign_in_as, web_client

from songmaker_cli.audio_paths import stored_file_key
from songmaker_cli.cleanup import run_generation_retention
from songmaker_cli.db.models import Generation, Playlist, PlaylistEntry
from songmaker_cli.object_store import TOTAL_ATTEMPTS, ObjectStore
from songmaker_cli.stored_files import AUDIO_FILE_CACHE_CONTROL
from songmaker_cli.stored_objects import ObjectRemoval, delete_stored_file_object

pytestmark = pytest.mark.integration


OWNER_ID = "owner-id"
OTHER_ID = "other-id"
STORED_PATH = f"{OWNER_ID}/g1.mp3"
TAKE_FILE_NAMES = ("g1.mp3", "g1.wav")
CLAIM = "claim"
BUCKET = "bucket"
AUDIO_TYPE = "audio/mpeg"
LONG_AGO = timedelta(days=3650)
CLAIM_BYTES = b"claim" * 40
BUCKET_BYTES = bytes(range(200))


STORED_PATH_URL = f"/audio/{STORED_PATH}"


@dataclass(frozen=True)
class TakeRoute:
    name: str
    share_path: str | None
    audio_path: str
    """The take's audio URL; `{slug}` is the share's slug."""
    unpresented_path: str | None
    """An audio URL on the same share that names a take the share does not present."""


SIGNED_IN = TakeRoute("signed-in", None, STORED_PATH_URL, None)
SHARED = [
    TakeRoute(
        name, share_path, f"{audio_prefix}/audio/g1.mp3", f"{audio_prefix}/audio/g9.mp3",
    )
    for name, share_path, audio_prefix in [
        ("album", "/api/albums/album/share", "/shared/{slug}"),
        ("song", "/api/songs/s1/share", "/shared/song/{slug}"),
        ("generation", "/api/generations/g1/share", "/shared/gen/{slug}"),
        ("playlist", "/api/playlists/pl1/share", "/shared/playlist/{slug}"),
    ]
]
ROUTES = [pytest.param(route, id=route.name) for route in [SIGNED_IN, *SHARED]]
SHARED_ROUTES = [pytest.param(route, id=route.name) for route in SHARED]


def _seed_one_take_of(mp3_path: str | None):
    def seed(session) -> None:
        seed_user(session, "owner", "admin", user_id=OWNER_ID)
        seed_user(session, "other", user_id=OTHER_ID)
        an_album(session, "album")
        a_song(session, "s1", "album", slug="song-one")
        a_version(session, "v1", "s1")
        a_take(session, "g1", "s1", owner=OWNER_ID, version_id="v1", mp3_path=mp3_path,
               is_picked=True)
        session.add(Playlist(id="pl1", title="Playlist"))
        session.add(Playlist(id="pl2", title="Empty playlist", slug="empty", created_by=OWNER_ID))
        session.add(PlaylistEntry(id="pe1", playlist_id="pl1", generation_id="g1", position=1))

    return seed


@dataclass(frozen=True)
class World:
    owner: TestClient
    app_client: TestClient
    audio_dir: Path
    factory: sessionmaker[Session]

    def put_claim_file(self, name: str = TAKE_FILE_NAMES[0]) -> None:
        claim_file = self.audio_dir / OWNER_ID / name
        claim_file.parent.mkdir(parents=True, exist_ok=True)
        claim_file.write_bytes(CLAIM_BYTES)

    def hold_take_files(self, store: ObjectStore, places: tuple[str, ...]) -> None:
        for name in TAKE_FILE_NAMES:
            if CLAIM in places:
                self.put_claim_file(name)
            if BUCKET in places:
                store.put_bytes(
                    stored_file_key(f"{OWNER_ID}/{name}"), BUCKET_BYTES, content_type=AUDIO_TYPE,
                )

    def files_left(self, store: ObjectStore) -> list[str]:
        """Every file of the take either place still holds."""
        names = [f"{OWNER_ID}/{name}" for name in TAKE_FILE_NAMES]
        in_claim = [name for name in names if (self.audio_dir / name).exists()]
        in_bucket = [name for name in names if store.exists(stored_file_key(name))]
        return in_claim + in_bucket

    def take_row_exists(self) -> bool:
        with self.factory() as session:
            return session.get(Generation, "g1") is not None

    def age_take_into_final_deletion(self) -> None:
        with self.factory() as session:
            take = session.get(Generation, "g1")
            take.is_picked = False
            take.is_archived = True
            take.archived_at = datetime.now(timezone.utc) - LONG_AGO
            take.created_at = take.archived_at
            session.commit()

    def listener_to(self, route: TakeRoute) -> tuple[TestClient, str]:
        """Who reads the route, and its audio URL, sharing the take first when it is shared."""
        if route.share_path is None:
            return self.owner, route.audio_path
        slug = self.owner.post(route.share_path).json()["share_slug"]
        return self.app_client, route.audio_path.format(slug=slug)


@pytest.fixture
def world_of(tmp_path: Path, pg_factory):
    def build(store: ObjectStore, *, mp3_path: str | None = STORED_PATH) -> World:
        owner, _ = make_test_app(
            tmp_path, seed_db=_seed_one_take_of(mp3_path), factory=pg_factory, object_store=store,
        )
        sign_in_as(owner, "owner")
        return World(owner, web_client(owner.app, cookies={}), tmp_path / "audio", pg_factory)

    return build


def _put_bucket_object(store: ObjectStore) -> None:
    store.put_bytes(stored_file_key(STORED_PATH), BUCKET_BYTES, content_type=AUDIO_TYPE)


@pytest.mark.parametrize("route", ROUTES)
def test_a_take_whose_object_exists_is_served_from_the_bucket(
    route: TakeRoute, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.put_claim_file()
    _put_bucket_object(object_store)
    client, url = world.listener_to(route)

    response = client.get(url)

    assert response.status_code == 200
    assert response.content == BUCKET_BYTES
    assert response.headers["Content-Type"] == "audio/mpeg"
    assert response.headers["Cache-Control"] == AUDIO_FILE_CACHE_CONTROL


@pytest.mark.parametrize("route", ROUTES)
def test_a_range_of_a_take_in_the_bucket_is_answered_206_and_a_range_beyond_it_416(
    route: TakeRoute, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    _put_bucket_object(object_store)
    client, url = world.listener_to(route)

    partial = client.get(url, headers={"Range": "bytes=2-5"})
    beyond = client.get(url, headers={"Range": "bytes=5000-6000"})

    assert partial.status_code == 206
    assert partial.headers["Content-Range"] == f"bytes 2-5/{len(BUCKET_BYTES)}"
    assert partial.content == BUCKET_BYTES[2:6]
    assert beyond.status_code == 416


@pytest.mark.parametrize("route", ROUTES)
def test_a_take_without_an_object_is_served_from_the_claim(
    route: TakeRoute, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.put_claim_file()
    client, url = world.listener_to(route)

    response = client.get(url)

    assert response.status_code == 200
    assert response.content == CLAIM_BYTES
    assert response.headers["Cache-Control"] == AUDIO_FILE_CACHE_CONTROL


@pytest.mark.parametrize("route", ROUTES)
def test_a_take_with_neither_object_nor_file_is_not_found(
    route: TakeRoute, world_of, object_store: ObjectStore,
) -> None:
    client, url = world_of(object_store).listener_to(route)

    assert client.get(url).status_code == 404


@pytest.mark.parametrize("route", SHARED_ROUTES)
def test_a_claim_that_links_to_another_persons_file_is_not_served_publicly(
    route: TakeRoute, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    others_file = world.audio_dir / OTHER_ID / "secret.mp3"
    others_file.parent.mkdir(parents=True)
    others_file.write_bytes(CLAIM_BYTES)
    link = world.audio_dir / STORED_PATH
    link.parent.mkdir(parents=True)
    link.symlink_to(others_file)
    client, url = world.listener_to(route)

    assert client.get(url).status_code == 404


@pytest.mark.parametrize("route", ROUTES)
def test_an_unreachable_store_is_answered_503_not_from_the_claim(
    route: TakeRoute, world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    world.put_claim_file()
    client, url = world.listener_to(route)

    assert client.get(url).status_code == 503


@pytest.mark.parametrize("route", ROUTES)
def test_a_store_that_never_answers_is_answered_503_within_its_bound(
    route: TakeRoute, world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    with a_store_that_accepts_and_never_answers(monkeypatch) as stalled:
        world = world_of(stalled.store)
        world.put_claim_file()
        client, url = world.listener_to(route)

        response = call_within_the_stalled_bound(lambda: client.get(url))

        assert response.status_code == 503
        assert stalled.request_count() == TOTAL_ATTEMPTS


def test_a_request_that_needs_no_store_is_answered_while_a_take_waits_on_a_stalled_store(
    world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_read_seconds = 20
    with a_store_that_accepts_and_never_answers(
        monkeypatch, read_timeout_seconds=long_read_seconds,
    ) as stalled:
        world = world_of(stalled.store)
        take_statuses: list[int] = []
        with world.owner:
            waiting = threading.Thread(
                target=lambda: take_statuses.append(world.owner.get(STORED_PATH_URL).status_code),
            )
            waiting.start()
            _wait_until_requested(stalled)

            page = world.owner.get("/")
            take_statuses_with_page_answered = list(take_statuses)
            stalled.released.set()
            waiting.join()

    assert page.status_code == 200
    assert take_statuses_with_page_answered == []
    assert take_statuses == [503]


def _wait_until_requested(stalled: StalledStore) -> None:
    store_was_reached = stalled.requested.wait(timeout=30)
    assert store_was_reached


def test_a_person_who_may_not_hear_a_take_is_answered_404_before_the_store_is_asked(
    world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    other = web_client(world.owner.app, cookies={})
    sign_in_as(other, "other")

    assert other.get(STORED_PATH_URL).status_code == 404


@pytest.mark.parametrize("route", SHARED_ROUTES)
def test_a_take_a_share_does_not_present_is_answered_404_before_the_store_is_asked(
    route: TakeRoute, world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    slug = world.owner.post(route.share_path).json()["share_slug"]

    response = world.app_client.get(route.unpresented_path.format(slug=slug))

    assert response.status_code == 404


@pytest.mark.parametrize("route", SHARED_ROUTES)
@pytest.mark.parametrize(
    "stored_path",
    [
        pytest.param(f"{OWNER_ID}/../{OWNER_ID}/g1.mp3", id="parent-segment"),
        pytest.param(f"/{OWNER_ID}/g1.mp3", id="absolute"),
        pytest.param(f"{OWNER_ID}//g1.mp3", id="doubled-slash"),
    ],
)
def test_a_stored_path_that_is_not_canonical_is_answered_404_before_the_store_is_asked(
    route: TakeRoute, stored_path: str, world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch), mp3_path=stored_path)
    client, url = world.listener_to(route)

    assert client.get(url).status_code == 404


HELD_IN = [
    pytest.param((CLAIM,), True, id="claim"),
    pytest.param((BUCKET,), True, id="bucket"),
    pytest.param((CLAIM, BUCKET), True, id="both"),
    pytest.param((), False, id="neither"),
]


@pytest.mark.parametrize(("places", "is_playable"), HELD_IN)
def test_a_song_joins_a_playlist_when_its_take_is_held_in_either_place(
    places: tuple[str, ...], is_playable: bool, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_take_files(object_store, places)

    response = world.owner.post("/api/playlists/pl2/entries/song", json={"song_id": "s1"})

    assert response.status_code == (200 if is_playable else 400)


@pytest.mark.parametrize(("places", "is_playable"), HELD_IN)
def test_an_album_adds_the_takes_held_in_either_place_to_a_playlist(
    places: tuple[str, ...], is_playable: bool, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_take_files(object_store, places)

    response = world.owner.post("/api/playlists/pl2/entries/album", json={"album_id": "album"})

    assert response.json()["added_count"] == int(is_playable)


def test_a_playlist_check_is_answered_503_not_from_the_claim_when_the_store_is_unreachable(
    world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    world.put_claim_file()

    response = world.owner.post("/api/playlists/pl2/entries/song", json={"song_id": "s1"})

    assert response.status_code == 503


def _delete_take(client: TestClient) -> Response:
    return client.delete("/api/generations/g1")


def _bulk_delete_takes(client: TestClient) -> Response:
    return client.post("/api/generations/bulk-delete", json={"generation_ids": ["g1"]})


def _delete_version_with_takes(client: TestClient) -> Response:
    return client.delete("/api/versions/v1", params={"delete_generations": "true"})


def _run_retention(client: TestClient) -> Response:
    return client.post("/api/admin/generation-retention/run")


DELETE_ROUTES = [
    pytest.param(_delete_take, id="take"),
    pytest.param(_bulk_delete_takes, id="bulk-take"),
    pytest.param(_delete_version_with_takes, id="version-with-takes"),
    pytest.param(_run_retention, id="admin-retention-run"),
]


@pytest.mark.parametrize("delete", DELETE_ROUTES)
@pytest.mark.parametrize("places", [(CLAIM,), (BUCKET,), (CLAIM, BUCKET)])
def test_deleting_a_take_removes_its_files_from_every_place_that_holds_them(
    delete: Callable[[TestClient], Response],
    places: tuple[str, ...],
    world_of,
    object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_take_files(object_store, places)
    world.age_take_into_final_deletion()

    response = delete(world.owner)

    assert response.status_code == 200
    assert not world.take_row_exists()
    assert world.files_left(object_store) == []


def test_the_retention_preview_deletes_no_file_in_either_place(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_take_files(object_store, (CLAIM, BUCKET))
    world.age_take_into_final_deletion()

    preview = world.owner.get("/api/admin/generation-retention/preview")

    assert preview.json()["deleted_ids"] == ["g1"]
    assert world.take_row_exists()
    assert len(world.files_left(object_store)) == 2 * len(TAKE_FILE_NAMES)


def test_a_retention_run_without_a_store_removes_the_claim_files_only(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_take_files(object_store, (CLAIM, BUCKET))
    world.age_take_into_final_deletion()

    report = run_generation_retention(world.factory, world.audio_dir, store=None)

    assert report.deleted_ids == ["g1"]
    assert not world.take_row_exists()
    assert world.files_left(object_store) == [
        f"{OWNER_ID}/{name}" for name in TAKE_FILE_NAMES
    ]


@pytest.mark.parametrize("delete", DELETE_ROUTES)
def test_a_store_that_cannot_be_reached_leaves_the_claim_clean_and_the_orphan_logged(
    delete: Callable[[TestClient], Response],
    world_of,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    world.put_claim_file()
    world.age_take_into_final_deletion()

    with caplog.at_level(logging.WARNING):
        response = delete(world.owner)

    assert response.status_code == 200
    assert not world.take_row_exists()
    assert not (world.audio_dir / STORED_PATH).exists()
    assert logged_orphan_keys(caplog)
    assert len([r for r in caplog.records if r.exc_info]) == 1


REFUSING_STORES = [
    pytest.param(lambda monkeypatch, keys: a_store_that_refuses_every_call(monkeypatch),
                 id="call-refused-whole"),
    pytest.param(a_store_that_refuses_keys_inside_an_answered_delete,
                 id="keys-refused-inside-an-answered-call"),
]


@pytest.mark.parametrize("delete", DELETE_ROUTES)
@pytest.mark.parametrize("refusing_store", REFUSING_STORES)
def test_a_store_that_refuses_the_delete_leaves_the_claim_clean_and_every_orphan_logged(
    delete: Callable[[TestClient], Response],
    refusing_store: Callable[[pytest.MonkeyPatch, list[str]], AbstractContextManager[ObjectStore]],
    world_of,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    keys = [stored_file_key(f"{OWNER_ID}/{name}") for name in TAKE_FILE_NAMES]
    with refusing_store(monkeypatch, keys) as store:
        world = world_of(store)
        world.hold_take_files(store, (CLAIM,))
        world.age_take_into_final_deletion()

        with caplog.at_level(logging.WARNING):
            response = delete(world.owner)

    assert response.status_code == 200
    assert not world.take_row_exists()
    assert not (world.audio_dir / STORED_PATH).exists()
    assert set(keys) <= logged_orphan_keys(caplog)


def test_a_stored_path_that_is_not_canonical_deletes_no_object_and_is_logged(
    object_store: ObjectStore, caplog: pytest.LogCaptureFixture,
) -> None:
    kept_key = stored_file_key(STORED_PATH)
    object_store.put_bytes(kept_key, BUCKET_BYTES, content_type=AUDIO_TYPE)
    blocked_path = f"{OWNER_ID}/../{OWNER_ID}/g1.mp3"

    with caplog.at_level(logging.WARNING):
        outcome = delete_stored_file_object(object_store, blocked_path)

    assert outcome is ObjectRemoval.BLOCKED
    assert object_store.exists(kept_key)
    assert logged_field_values(caplog, "stored_path") == [blocked_path]
