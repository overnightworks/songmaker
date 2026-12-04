"""A cover and a cover suggestion are read from and deleted in both the bucket and the claim."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from httpx import Response
from PIL import Image
from sqlalchemy.orm import Session, sessionmaker
from support.image_files import png_bytes
from support.library_rows import a_song, a_take, a_version, an_album
from support.object_store import an_unreachable_object_store
from support.web_app import make_test_app, seed_session, seed_user, web_client

from songmaker_cli.constants import ALBUM_COVER_SUGGESTIONS_DIRNAME
from songmaker_cli.cover_suggestions import suggestion_png_path
from songmaker_cli.covers import (
    ALBUM_COVERS,
    COVER_CACHE_CONTROL,
    COVER_FORMAT_JPEG,
    COVER_MEDIA_TYPE_JPEG,
    COVER_VARIANTS,
    PLAYLIST_COVERS,
    SONG_COVERS,
    CoverKind,
    cover_object_directory,
    cover_object_path,
    new_cover_key,
    resolve_cover_file,
    write_album_cover,
    write_playlist_cover,
    write_song_cover,
)
from songmaker_cli.db.models import (
    Album,
    AlbumCoverSuggestion,
    Job,
    Playlist,
    PlaylistEntry,
    Song,
)
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.object_store import ObjectStore
from songmaker_cli.stored_files import stored_file_key

OWNER_ID = "owner-id"
CLAIM = "claim"
BUCKET = "bucket"
STALE_COVER_KEY = "0ld.jpg"
SUGGESTION_ID = "s" * 36
PLACES = [(CLAIM,), (BUCKET,), (CLAIM, BUCKET)]
PLACES_IDS = ["claim", "bucket", "both"]
CLAIM_COLOR = (10, 200, 10)
BUCKET_COLOR = (200, 10, 10)
CLAIM_PICTURE = png_bytes(color=CLAIM_COLOR)
BUCKET_PICTURE = png_bytes(color=BUCKET_COLOR)


def _bucket_bytes(variant: str) -> bytes:
    return f"bucket {variant}".encode()


@dataclass(frozen=True)
class CoverCase:
    name: str
    kind: CoverKind
    entity_id: str
    row_model: type
    write_claim: Callable[[Path, str, bytes], str]


ALBUM = CoverCase("album", ALBUM_COVERS, "album", Album, write_album_cover)
SONG = CoverCase("song", SONG_COVERS, "s1", Song, write_song_cover)
PLAYLIST = CoverCase("playlist", PLAYLIST_COVERS, "pl1", Playlist, write_playlist_cover)


def _sibling_of(case: CoverCase) -> CoverCase:
    """Another owner of the same kind whose id extends the case's id."""
    return replace(case, entity_id=f"{case.entity_id}0")


@dataclass(frozen=True)
class CoverRoute:
    name: str
    case: CoverCase
    share_path: str | None
    cover_path: str
    """The cover's URL; `{slug}` is the share's slug."""


ROUTES = [
    CoverRoute("signed-in-album", ALBUM, None, "/api/albums/album/cover"),
    CoverRoute("signed-in-song", SONG, None, "/api/songs/s1/cover"),
    CoverRoute("signed-in-playlist", PLAYLIST, None, "/api/playlists/pl1/cover"),
    CoverRoute("shared-album", ALBUM, "/api/albums/album/share", "/shared/{slug}/cover"),
    CoverRoute("shared-song", SONG, "/api/songs/s1/share", "/shared/song/{slug}/cover"),
    CoverRoute(
        "shared-song-album", ALBUM, "/api/songs/s1/share", "/shared/song/{slug}/album-cover",
    ),
    CoverRoute(
        "shared-generation-album", ALBUM, "/api/generations/g1/share",
        "/shared/gen/{slug}/album-cover",
    ),
    CoverRoute(
        "shared-playlist", PLAYLIST, "/api/playlists/pl1/share", "/shared/playlist/{slug}/cover",
    ),
    CoverRoute(
        "shared-playlist-album", ALBUM, "/api/playlists/pl1/share",
        "/shared/playlist/{slug}/album-cover/album",
    ),
]
ROUTE_PARAMS = [pytest.param(route, id=route.name) for route in ROUTES]


@dataclass(frozen=True)
class OfferedCover:
    """A shared view whose JSON offers a cover only when the cover's file exists."""

    name: str
    case: CoverCase
    share_path: str
    view_path: str
    field: str


OFFERED = [
    OfferedCover("album", ALBUM, "/api/albums/album/share", "/shared/{slug}", "cover"),
    OfferedCover("song", SONG, "/api/songs/s1/share", "/shared/song/{slug}", "cover"),
    OfferedCover(
        "song-album", ALBUM, "/api/songs/s1/share", "/shared/song/{slug}", "album_cover",
    ),
    OfferedCover(
        "generation-album", ALBUM, "/api/generations/g1/share", "/shared/gen/{slug}",
        "album_cover",
    ),
    OfferedCover(
        "playlist", PLAYLIST, "/api/playlists/pl1/share", "/shared/playlist/{slug}", "cover",
    ),
]
OFFERED_PARAMS = [pytest.param(view, id=view.name) for view in OFFERED]


def _seed_one_take_in_a_playlist(session: Session) -> None:
    seed_user(session, "owner", "admin", user_id=OWNER_ID)
    an_album(session, "album")
    an_album(session, _sibling_of(ALBUM).entity_id)
    a_song(session, "s1", "album", slug="song-one")
    a_song(session, _sibling_of(SONG).entity_id, "album", slug="song-sibling")
    a_version(session, "v1", "s1")
    a_take(session, "g1", "s1", owner=OWNER_ID, version_id="v1", mp3_path=f"{OWNER_ID}/g1.mp3",
           is_picked=True)
    session.add(Playlist(id="pl1", title="Playlist", created_by=OWNER_ID))
    session.add(Playlist(
        id=_sibling_of(PLAYLIST).entity_id, title="Sibling", slug="sibling", created_by=OWNER_ID,
    ))
    session.add(PlaylistEntry(id="pe1", playlist_id="pl1", generation_id="g1", position=1))


def _object_key(case: CoverCase, cover_key: str, variant: str) -> str:
    return stored_file_key(cover_object_path(case.kind, case.entity_id, cover_key, variant))


@dataclass(frozen=True)
class World:
    owner: TestClient
    app_client: TestClient
    audio_dir: Path
    factory: sessionmaker[Session]
    store: ObjectStore

    def hold_cover(self, case: CoverCase, places: tuple[str, ...]) -> str:
        """Put the owner's cover in the places, name it on the row, and return its cover key."""
        if CLAIM in places:
            cover_key = case.write_claim(self.audio_dir, case.entity_id, CLAIM_PICTURE)
        else:
            cover_key = new_cover_key(COVER_FORMAT_JPEG)
        with self.factory() as session:
            session.get(case.row_model, case.entity_id).cover_key = cover_key
            session.commit()
        if BUCKET in places:
            for key in (cover_key, STALE_COVER_KEY):
                for variant in COVER_VARIANTS:
                    self.store.put_bytes(
                        _object_key(case, key, variant),
                        _bucket_bytes(variant),
                        content_type=COVER_MEDIA_TYPE_JPEG,
                    )
        return cover_key

    def files_left(self, case: CoverCase, cover_key: str) -> list[str]:
        """Every file of the owner's covers either place still holds."""
        in_claim = [
            f"{CLAIM}:{variant}" for variant in COVER_VARIANTS
            if self.claim_holds(case, cover_key, variant)
        ]
        in_bucket = [
            f"{BUCKET}:{key}:{variant}"
            for key in (cover_key, STALE_COVER_KEY)
            for variant in COVER_VARIANTS
            if self.store.exists(_object_key(case, key, variant))
        ]
        return in_claim + in_bucket

    def claim_holds(self, case: CoverCase, cover_key: str, variant: str) -> bool:
        try:
            resolve_cover_file(self.audio_dir, case.kind, case.entity_id, cover_key, variant)
        except FileNotFoundError:
            return False
        return True

    def cover_key_on_row(self, case: CoverCase) -> str | None:
        """The cover the owner's row names; none once the row is gone."""
        with self.factory() as session:
            row = session.get(case.row_model, case.entity_id)
            return None if row is None else row.cover_key

    def listener_to(self, route_share_path: str | None) -> tuple[TestClient, str | None]:
        """Who reads, and the slug of the share the owner made first, if the route is shared."""
        if route_share_path is None:
            return self.owner, None
        return self.app_client, self.owner.post(route_share_path).json()["share_slug"]

    def hold_suggestion(self, places: tuple[str, ...]) -> None:
        with self.factory() as session:
            job = Job(type=JobType.COVER, user_id=OWNER_ID, album_id="album",
                      status=JobStatus.COMPLETED)
            session.add(job)
            session.flush()
            stored_path = f"{ALBUM_COVER_SUGGESTIONS_DIRNAME}/album/{SUGGESTION_ID}.png"
            session.add(AlbumCoverSuggestion(
                id=SUGGESTION_ID, album_id="album", job_id=job.id, png_path=stored_path,
            ))
            session.commit()
        if CLAIM in places:
            claim_file = suggestion_png_path(self.audio_dir, "album", SUGGESTION_ID)
            claim_file.parent.mkdir(parents=True, exist_ok=True)
            claim_file.write_bytes(CLAIM_PICTURE)
        if BUCKET in places:
            self.store.put_bytes(
                stored_file_key(stored_path), BUCKET_PICTURE, content_type="image/png",
            )

    def suggestion_files_left(self) -> list[str]:
        stored_path = f"{ALBUM_COVER_SUGGESTIONS_DIRNAME}/album/{SUGGESTION_ID}.png"
        in_claim = suggestion_png_path(self.audio_dir, "album", SUGGESTION_ID).exists()
        in_bucket = self.store.exists(stored_file_key(stored_path))
        return [place for place, held in ((CLAIM, in_claim), (BUCKET, in_bucket)) if held]

    def suggestion_row_exists(self) -> bool:
        with self.factory() as session:
            return session.get(AlbumCoverSuggestion, SUGGESTION_ID) is not None


@pytest.fixture
def world_of(tmp_path: Path, pg_factory):
    def build(store: ObjectStore) -> World:
        owner, _ = make_test_app(
            tmp_path, seed_db=_seed_one_take_in_a_playlist, factory=pg_factory, object_store=store,
        )
        seed_session(owner, "owner")
        return World(
            owner, web_client(owner.app, cookies={}), tmp_path / "audio", pg_factory, store,
        )

    return build


@pytest.mark.parametrize("route", ROUTE_PARAMS)
def test_a_cover_with_objects_is_served_from_the_bucket_in_every_variant(
    route: CoverRoute, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    cover_key = world.hold_cover(route.case, (CLAIM, BUCKET))
    client, slug = world.listener_to(route.share_path)

    for variant in COVER_VARIANTS:
        response = client.get(
            route.cover_path.format(slug=slug), params={"variant": variant, "v": cover_key},
        )

        assert response.status_code == 200
        assert response.content == _bucket_bytes(variant)
        assert response.headers["Cache-Control"] == COVER_CACHE_CONTROL


@pytest.mark.parametrize("route", ROUTE_PARAMS)
def test_a_cover_without_objects_is_served_from_the_claim(
    route: CoverRoute, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    cover_key = world.hold_cover(route.case, (CLAIM,))
    client, slug = world.listener_to(route.share_path)

    response = client.get(route.cover_path.format(slug=slug), params={"v": cover_key})

    assert response.status_code == 200
    assert response.content not in {_bucket_bytes(variant) for variant in COVER_VARIANTS}
    assert response.headers["Cache-Control"] == COVER_CACHE_CONTROL


@pytest.mark.parametrize("route", ROUTE_PARAMS)
def test_a_cover_in_neither_place_is_not_found(
    route: CoverRoute, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    cover_key = world.hold_cover(route.case, ())
    client, slug = world.listener_to(route.share_path)

    response = client.get(route.cover_path.format(slug=slug), params={"v": cover_key})

    assert response.status_code == 404


@pytest.mark.parametrize("route", ROUTE_PARAMS)
def test_an_unreachable_store_answers_a_cover_503_not_from_the_claim(
    route: CoverRoute, world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    cover_key = world.hold_cover(route.case, (CLAIM,))
    client, slug = world.listener_to(route.share_path)

    response = client.get(route.cover_path.format(slug=slug), params={"v": cover_key})

    assert response.status_code == 503


@pytest.mark.parametrize("route", ROUTE_PARAMS)
def test_a_cover_version_the_row_does_not_name_is_not_found_in_both_places(
    route: CoverRoute, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_cover(route.case, (CLAIM, BUCKET))
    client, slug = world.listener_to(route.share_path)

    response = client.get(route.cover_path.format(slug=slug), params={"v": STALE_COVER_KEY})

    assert response.status_code == 404


@pytest.mark.parametrize("places", PLACES, ids=PLACES_IDS)
@pytest.mark.parametrize("view", OFFERED_PARAMS)
def test_a_shared_view_offers_a_cover_held_in_either_place(
    view: OfferedCover, places: tuple[str, ...], world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_cover(view.case, places)
    client, slug = world.listener_to(view.share_path)

    shared = client.get(view.view_path.format(slug=slug))

    assert shared.status_code == 200
    assert shared.json()[view.field] is not None


@pytest.mark.parametrize("view", OFFERED_PARAMS)
def test_a_shared_view_offers_no_cover_held_in_neither_place(
    view: OfferedCover, world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_cover(view.case, ())
    client, slug = world.listener_to(view.share_path)

    shared = client.get(view.view_path.format(slug=slug))

    assert shared.status_code == 200
    assert shared.json()[view.field] is None


def test_a_shared_view_is_answered_503_when_the_store_cannot_say_whether_it_holds_the_cover(
    world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    world.hold_cover(ALBUM, (CLAIM,))
    client, slug = world.listener_to("/api/albums/album/share")

    assert client.get(f"/shared/{slug}").status_code == 503


def _remove_album_cover(client: TestClient) -> Response:
    return client.delete("/api/albums/album/cover")


def _remove_song_cover(client: TestClient) -> Response:
    return client.delete("/api/songs/s1/cover")


def _remove_playlist_cover(client: TestClient) -> Response:
    return client.delete("/api/playlists/pl1/cover")


def _delete_playlist(client: TestClient) -> Response:
    return client.delete("/api/playlists/pl1")


REMOVE_ROUTES = [
    pytest.param(ALBUM, _remove_album_cover, id="album-cover"),
    pytest.param(SONG, _remove_song_cover, id="song-cover"),
    pytest.param(PLAYLIST, _remove_playlist_cover, id="playlist-cover"),
    pytest.param(PLAYLIST, _delete_playlist, id="playlist-delete"),
]


@pytest.mark.parametrize(("case", "remove"), REMOVE_ROUTES)
@pytest.mark.parametrize("places", PLACES, ids=PLACES_IDS)
def test_removing_a_cover_clears_every_place_that_holds_it(
    case: CoverCase,
    remove: Callable[[TestClient], Response],
    places: tuple[str, ...],
    world_of,
    object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    cover_key = world.hold_cover(case, places)

    response = remove(world.owner)

    assert response.status_code == 200
    assert world.files_left(case, cover_key) == []


@pytest.mark.parametrize(("case", "remove"), REMOVE_ROUTES)
def test_removing_a_cover_leaves_the_covers_of_other_owners(
    case: CoverCase,
    remove: Callable[[TestClient], Response],
    world_of,
    object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    other = _sibling_of(case)
    kept_cover_key = world.hold_cover(other, (CLAIM, BUCKET))
    world.hold_cover(case, (CLAIM, BUCKET))
    held_before = world.files_left(other, kept_cover_key)

    remove(world.owner)

    assert world.files_left(other, kept_cover_key) == held_before


@pytest.mark.parametrize(("case", "remove"), REMOVE_ROUTES)
def test_an_unreachable_store_leaves_the_removal_done_the_claim_clean_and_the_orphan_logged(
    case: CoverCase,
    remove: Callable[[TestClient], Response],
    world_of,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    cover_key = world.hold_cover(case, (CLAIM,))

    with caplog.at_level(logging.WARNING):
        response = remove(world.owner)

    orphan_prefix = stored_file_key(cover_object_directory(case.kind, case.entity_id))
    logged = "\n".join(
        record.getMessage() for record in caplog.records if record.levelno == logging.WARNING
    )
    assert response.status_code == 200
    assert not any(world.claim_holds(case, cover_key, variant) for variant in COVER_VARIANTS)
    assert world.cover_key_on_row(case) is None
    assert orphan_prefix in logged


SUGGESTION_URL = f"/api/albums/album/cover-suggestions/{SUGGESTION_ID}"


@pytest.mark.parametrize("places", PLACES, ids=PLACES_IDS)
def test_a_suggestion_is_served_from_the_bucket_else_from_the_claim(
    places: tuple[str, ...], world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_suggestion(places)

    response = world.owner.get(SUGGESTION_URL)

    assert response.status_code == 200
    assert response.headers["Content-Type"] == "image/png"
    assert response.content == (BUCKET_PICTURE if BUCKET in places else CLAIM_PICTURE)


def test_a_suggestion_in_neither_place_is_not_found(world_of, object_store: ObjectStore) -> None:
    world = world_of(object_store)
    world.hold_suggestion(())

    assert world.owner.get(SUGGESTION_URL).status_code == 404


def test_an_unreachable_store_answers_a_suggestion_503_not_from_the_claim(
    world_of, monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = world_of(an_unreachable_object_store(monkeypatch))
    world.hold_suggestion((CLAIM,))

    assert world.owner.get(SUGGESTION_URL).status_code == 503


@pytest.mark.parametrize("places", PLACES, ids=PLACES_IDS)
def test_a_suggestion_is_promoted_to_the_cover_from_the_bucket_else_from_the_claim(
    places: tuple[str, ...], world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_suggestion(places)

    response = world.owner.put("/api/albums/album/cover", json={"suggestion_id": SUGGESTION_ID})

    assert response.status_code == 200
    original = world.owner.get("/api/albums/album/cover", params={"variant": "original"})
    promoted = Image.open(BytesIO(original.content)).convert("RGB").getpixel((0, 0))
    assert promoted == (BUCKET_COLOR if BUCKET in places else CLAIM_COLOR)


def test_a_suggestion_in_neither_place_is_not_promoted(
    world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_suggestion(())

    response = world.owner.put("/api/albums/album/cover", json={"suggestion_id": SUGGESTION_ID})

    assert response.status_code == 404


@pytest.mark.parametrize("places", PLACES, ids=PLACES_IDS)
def test_discarding_a_suggestion_removes_its_row_and_its_file_from_every_place(
    places: tuple[str, ...], world_of, object_store: ObjectStore,
) -> None:
    world = world_of(object_store)
    world.hold_suggestion(places)

    response = world.owner.delete(
        "/api/albums/album/cover-suggestions", params={"suggestion_id": SUGGESTION_ID},
    )

    assert response.status_code == 200
    assert not world.suggestion_row_exists()
    assert world.suggestion_files_left() == []
