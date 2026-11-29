"""A take is served from the bucket, else from the claim, after the checks that come first."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support.library_rows import a_song, a_take, a_version, an_album
from support.object_store import (
    StalledStore,
    a_store_that_accepts_and_never_answers,
    an_unreachable_object_store,
    call_within_the_stalled_bound,
)
from support.web_app import make_test_app, seed_session, seed_user, web_client

from songmaker_cli.db.models import Playlist, PlaylistEntry
from songmaker_cli.object_store import TOTAL_ATTEMPTS, ObjectStore
from songmaker_cli.stored_files import AUDIO_FILE_CACHE_CONTROL, stored_file_key

OWNER_ID = "owner-id"
OTHER_ID = "other-id"
STORED_PATH = f"{OWNER_ID}/g1.mp3"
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
        session.add(PlaylistEntry(id="pe1", playlist_id="pl1", generation_id="g1", position=1))

    return seed


@dataclass(frozen=True)
class World:
    owner: TestClient
    app_client: TestClient
    audio_dir: Path

    def put_claim_file(self) -> None:
        claim_file = self.audio_dir / STORED_PATH
        claim_file.parent.mkdir(parents=True, exist_ok=True)
        claim_file.write_bytes(CLAIM_BYTES)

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
        seed_session(owner, "owner")
        return World(owner, web_client(owner.app, cookies={}), tmp_path / "audio")

    return build


def _put_bucket_object(store: ObjectStore) -> None:
    store.put_bytes(stored_file_key(STORED_PATH), BUCKET_BYTES, content_type="audio/mpeg")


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
    seed_session(other, "other")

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
