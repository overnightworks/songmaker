"""Regression coverage for issue #153 — library search finding real titles.

Pins the exact shape of the reported bug: an album and a song that share the
same title must both surface from GET /api/library/search, including when
the title contains non-ASCII (umlaut) characters and the query differs in
case from the stored title.

Also pins issue #236 — a QA exploration reported that searching an admin
account for "Thomas"/"für"/"42" found nothing for the album "42 — Für
Thomas", while other titles matched. That album belongs to a different
(non-admin) user; there is no tokenization, em-dash, or number-token defect
in `like_contains_pattern`/`title_matches`. Since #1128 an admin's search
covers every album the admin can open, so the tests below prove each of
those three query shapes matches for the title's owner and for an admin.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support.web_app import make_authenticated_user, make_router_app, make_router_ctx, web_client
from webauth.admission import AppRole
from webauth.ports import AuthenticatedUser

from songmaker_cli.constants import LIBRARY_ITEM_ALBUM, LIBRARY_ITEM_SONG
from songmaker_cli.db.models import Album, Song, User, Version

pytestmark = pytest.mark.integration


OWNER_ID = "owner"
ADMIN_ID = "admin"


def _client_with_title(
    tmp_path: Path,
    pg_factory,
    *,
    album_title: str,
    song_title: str,
    searcher: AuthenticatedUser | None = None,
) -> TestClient:
    with pg_factory() as session:
        session.add(User(
            id=OWNER_ID, username="owner", role="user",
        ))
        session.add(User(
            id=ADMIN_ID, username="admin", role=AppRole.ADMIN,
        ))
        session.flush()
        session.add(Album(
            id="album-1", title=album_title, artist="Artist",
            created_by=OWNER_ID, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ))
        session.add(Song(
            id="song-1", title=song_title, album_id="album-1", track_number=1,
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        ))
        session.add(Version(
            song_id="song-1", version_number=1, lyrics="lyrics", prompt="prompt",
        ))
        session.commit()

    app = make_router_app(
        make_router_ctx(tmp_path, db=pg_factory),
        user=searcher or make_authenticated_user(OWNER_ID, username="owner"),
    )
    return web_client(app)


def _hit_types(items: list[dict]) -> set[str]:
    return {item["type"] for item in items}


def test_search_finds_album_and_song_sharing_the_exact_title(tmp_path: Path, pg_factory) -> None:
    client = _client_with_title(
        tmp_path, pg_factory, album_title="Sommerlicht", song_title="Sommerlicht"
    )

    resp = client.get("/api/library/search", params={"q": "Sommerlicht"})

    assert resp.status_code == 200
    items = resp.json()["items"]
    assert _hit_types(items) == {LIBRARY_ITEM_ALBUM, LIBRARY_ITEM_SONG}


@pytest.mark.parametrize("query", ["Nächte", "nächte"])
def test_search_matches_umlaut_title(tmp_path: Path, query: str, pg_factory) -> None:
    client = _client_with_title(tmp_path, pg_factory, album_title="Nächte", song_title="Nächte")

    resp = client.get("/api/library/search", params={"q": query})

    assert resp.status_code == 200
    items = resp.json()["items"]
    assert _hit_types(items) == {LIBRARY_ITEM_ALBUM, LIBRARY_ITEM_SONG}


def test_search_matches_lowercase_query_against_capitalized_title(
    tmp_path: Path, pg_factory
) -> None:
    client = _client_with_title(
        tmp_path, pg_factory, album_title="Sommerlicht", song_title="Sommerlicht"
    )

    resp = client.get("/api/library/search", params={"q": "sommerlicht"})

    assert resp.status_code == 200
    items = resp.json()["items"]
    assert _hit_types(items) == {LIBRARY_ITEM_ALBUM, LIBRARY_ITEM_SONG}


ALBUM_236 = "42 — Für Thomas"
SONG_236 = "42 (Thomas, du Legende)"


@pytest.mark.parametrize(
    "query",
    ["Thomas", "thomas", "Für", "für", "42"],
    ids=["album-title-word", "album-title-word-lower", "word-after-em-dash",
         "word-after-em-dash-lower", "number-token"],
)
def test_search_finds_owners_em_dash_and_number_title(
    tmp_path: Path, query: str, pg_factory
) -> None:
    """Issue #236 categories, searched by the title's actual owner.

    Proves like_contains_pattern/title_matches has no defect for a leading
    number token or a word directly after an em dash — the two shapes named
    in the bug report as suspects.
    """
    client = _client_with_title(tmp_path, pg_factory, album_title=ALBUM_236, song_title=SONG_236)

    resp = client.get("/api/library/search", params={"q": query})

    assert resp.status_code == 200
    types = _hit_types(resp.json()["items"])
    assert LIBRARY_ITEM_ALBUM in types, f"query {query!r} did not find the album"


@pytest.mark.parametrize("query", ["Thomas", "Für", "42"])
def test_admin_search_finds_another_users_album(tmp_path: Path, query: str, pg_factory) -> None:
    admin = make_authenticated_user(ADMIN_ID, role=AppRole.ADMIN, username="admin")
    client = _client_with_title(
        tmp_path, pg_factory, album_title=ALBUM_236, song_title=SONG_236, searcher=admin,
    )

    resp = client.get("/api/library/search", params={"q": query})

    assert resp.status_code == 200
    assert LIBRARY_ITEM_ALBUM in _hit_types(resp.json()["items"])
