"""Song cover upload, serving, sharing, cleanup, and confinement."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session
from support.cover_refusals import (
    COVER_TOO_MANY_PIXELS,
    COVER_UNSUPPORTED_TYPE,
    COVER_VARIANT_UNKNOWN,
)
from support.image_files import jpeg_bytes, png_bytes, png_header
from support.log_fields import logged_events, logged_field_values
from support.web_app import authed_test_app, seed_user, web_client

from songmaker_cli.cleanup import run_cleanup_expired
from songmaker_cli.constants import (
    AUDIO_UPLOAD_BODY_MAX_BYTES,
    COVER_MAX_BYTES,
    COVER_UPLOAD_BODY_MAX_BYTES,
    COVER_VARIANT_CARD,
    JSON_REQUEST_BODY_MAX_BYTES,
)
from songmaker_cli.covers import (
    COVER_PNG_EXTENSION,
    COVER_VARIANT_ORIGINAL,
    SONG_COVER_DIRNAME,
    write_album_cover,
    write_song_cover,
)
from songmaker_cli.db.models import Album, Song, User
from songmaker_cli.db.queries.albums import soft_delete_album
from songmaker_cli.db.queries.songs import get_song, soft_delete_song
from songmaker_cli.request_policies import build_body_size_policy
from songmaker_cli.settings import get_settings

pytestmark = pytest.mark.integration


def _seed_owners(session) -> None:
    alice = seed_user(session, "alice", role="user")
    bob = seed_user(session, "bob", role="user")
    session.add(Album(id="alice-album", title="Alice Album", artist="Alice", created_by=alice.id))
    session.add(Album(id="bob-album", title="Bob Album", artist="Bob", created_by=bob.id))
    session.add(
        Song(
            id="alice-song", title="Alice Song", album_id="alice-album",
            track_number=1, slug="alice-song",
        ),
    )
    session.add(
        Song(
            id="bob-song", title="Bob Song", album_id="bob-album", track_number=1,
            slug="bob-song",
        ),
    )


@pytest.fixture
def alice_app(tmp_path: Path, pg_factory) -> tuple[TestClient, object]:
    return authed_test_app(tmp_path, pg_factory, "alice", _seed_owners)


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/api/songs/alice-song/cover", COVER_UPLOAD_BODY_MAX_BYTES),
        ("/api/songs/alice-song/cover/extra", JSON_REQUEST_BODY_MAX_BYTES),
        ("/api/songs//cover", JSON_REQUEST_BODY_MAX_BYTES),
    ],
)
def test_song_cover_upload_path_gets_the_cover_budget(path: str, expected: int) -> None:
    assert build_body_size_policy(get_settings()).max_bytes(path, "POST") == expected


def test_cover_budget_exceeds_the_cover_ceiling_and_differs_from_the_audio_budget() -> None:
    assert COVER_UPLOAD_BODY_MAX_BYTES > COVER_MAX_BYTES
    assert AUDIO_UPLOAD_BODY_MAX_BYTES != COVER_UPLOAD_BODY_MAX_BYTES


def test_upload_jpeg_and_png_song_cover_and_get_variants(
    alice_app: tuple[TestClient, object],
) -> None:
    client, _ = alice_app
    jpeg = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert jpeg.status_code == 200, jpeg.text
    data = jpeg.json()
    assert data["cover"]["card"].startswith("/api/songs/alice-song/cover?variant=card")
    assert data["cover"]["detail"].startswith("/api/songs/alice-song/cover?variant=detail")
    assert "/api/albums/" not in data["cover"]["card"]
    card = client.get(data["cover"]["card"])
    detail = client.get(data["cover"]["detail"])
    original = client.get("/api/songs/alice-song/cover?variant=original")
    assert card.status_code == 200
    assert card.headers["content-type"].startswith("image/jpeg")
    assert detail.status_code == 200
    assert original.status_code == 200
    png = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.png", png_bytes(), "image/png")},
    )
    assert png.status_code == 200, png.text
    original = client.get("/api/songs/alice-song/cover?variant=original")
    assert original.status_code == 200
    assert original.headers["content-type"].startswith("image/png")


def test_upload_rejects_svg_and_webp(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    svg = client.post(
        "/api/songs/alice-song/cover",
        files={
            "file": (
                "cover.svg",
                b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
                "image/svg+xml",
            ),
        },
    )
    assert svg.status_code == 422
    assert svg.json()["detail"] == COVER_UNSUPPORTED_TYPE
    webp = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.webp", b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp")},
    )
    assert webp.status_code == 422
    assert webp.json()["detail"] == COVER_UNSUPPORTED_TYPE


def test_upload_rejects_too_many_pixels(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    from songmaker_cli.covers import COVER_MAX_PIXELS

    resp = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("bomb.png", png_header(COVER_MAX_PIXELS + 1, 1), "image/png")},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == COVER_TOO_MANY_PIXELS
    assert resp.json()["message"] == {"key": "coverRefusal.tooManyPixels", "values": {}}


def test_foreign_song_cover_is_404(tmp_path: Path, pg_factory) -> None:
    client, _ = authed_test_app(tmp_path, pg_factory, "bob", _seed_owners)
    jpeg = jpeg_bytes()
    for method, path in (
        ("GET", "/api/songs/alice-song/cover"),
        ("POST", "/api/songs/alice-song/cover"),
        ("DELETE", "/api/songs/alice-song/cover"),
    ):
        if method == "POST":
            resp = client.post(path, files={"file": ("cover.jpg", jpeg, "image/jpeg")})
        elif method == "DELETE":
            resp = client.delete(path)
        else:
            resp = client.get(path)
        assert resp.status_code == 404, (method, resp.text)


def test_song_cover_json_is_own_urls_or_null_never_album(
    alice_app: tuple[TestClient, object],
) -> None:
    client, _ = alice_app
    album = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert album.status_code == 200, album.text
    assert album.json()["cover"] is not None
    song = client.get("/api/songs/alice-song")
    assert song.status_code == 200
    assert song.json()["cover"] is None
    listed = client.get("/api/songs?album_id=alice-album")
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert items[0]["cover"] is None
    assert client.get("/api/songs/alice-song/cover").status_code == 404
    uploaded = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.png", png_bytes(), "image/png")},
    )
    assert uploaded.status_code == 200
    cover = uploaded.json()["cover"]
    assert cover["card"].startswith("/api/songs/alice-song/cover")
    assert cover["detail"].startswith("/api/songs/alice-song/cover")
    assert "/api/albums/" not in cover["card"]
    assert "/api/albums/" not in cover["detail"]


def test_public_song_cover_404s_when_song_has_no_own_file(
    alice_app: tuple[TestClient, object],
) -> None:
    client, _ = alice_app
    album = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert album.status_code == 200
    shared = client.post("/api/songs/alice-song/share")
    assert shared.status_code == 200, shared.text
    slug = shared.json()["share_slug"]
    public = web_client(client.app, cookies={})
    body = public.get(f"/shared/song/{slug}")
    assert body.status_code == 200
    assert body.json()["cover"] is None
    assert public.get(f"/shared/song/{slug}/cover").status_code == 404
    uploaded = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.png", png_bytes(), "image/png")},
    )
    assert uploaded.status_code == 200
    owned_key = uploaded.json()["cover"]["card"].rsplit("v=", 1)[-1]
    public_json = public.get(f"/shared/song/{slug}")
    assert public_json.status_code == 200
    cover = public_json.json()["cover"]
    assert cover is not None
    assert cover["detail"].startswith(f"/shared/song/{slug}/cover")
    served = public.get(cover["detail"])
    assert served.status_code == 200
    assert served.headers["content-type"].startswith("image/jpeg")
    stale = public.get(f"/shared/song/{slug}/cover?variant=detail&v={owned_key}xxxx")
    assert stale.status_code == 404


def test_replace_404s_old_public_version(
    alice_app: tuple[TestClient, object], tmp_path: Path,
) -> None:
    client, _ = alice_app
    first = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.png", png_bytes(), "image/png")},
    )
    assert first.status_code == 200, first.text
    old_key = first.json()["cover"]["card"].rsplit("v=", 1)[-1]
    shared = client.post("/api/songs/alice-song/share")
    slug = shared.json()["share_slug"]
    public = web_client(client.app, cookies={})
    old_public = f"/shared/song/{slug}/cover?variant={COVER_VARIANT_CARD}&v={old_key}"
    assert public.get(old_public).status_code == 200
    song_dir = tmp_path / "audio" / SONG_COVER_DIRNAME / "alice-song"
    png_path = song_dir / f"{COVER_VARIANT_ORIGINAL}{COVER_PNG_EXTENSION}"
    assert png_path.is_file()
    second = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert second.status_code == 200, second.text
    new_key = second.json()["cover"]["card"].rsplit("v=", 1)[-1]
    assert new_key != old_key
    assert not png_path.exists()
    assert public.get(old_public).status_code == 404
    assert client.get(
        f"/api/songs/alice-song/cover?variant={COVER_VARIANT_CARD}&v={old_key}",
    ).status_code == 404
    fresh = client.get(second.json()["cover"]["card"])
    assert fresh.status_code == 200


def test_delete_song_cover_does_not_remove_album_cover(
    alice_app: tuple[TestClient, object], tmp_path: Path,
) -> None:
    client, _ = alice_app
    album = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert album.status_code == 200
    uploaded = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.png", png_bytes(), "image/png")},
    )
    assert uploaded.status_code == 200
    deleted = client.delete("/api/songs/alice-song/cover")
    assert deleted.status_code == 200
    assert deleted.json()["cover"] is None
    assert not (tmp_path / "audio" / SONG_COVER_DIRNAME / "alice-song").exists()
    assert client.get("/api/albums/alice-album/cover?variant=detail").status_code == 200


def test_unknown_variant_is_422(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    resp = client.get("/api/songs/alice-song/cover?variant=huge")
    assert resp.status_code == 422
    assert resp.json()["detail"] == COVER_VARIANT_UNKNOWN


def test_moving_song_does_not_move_cover_files(
    alice_app: tuple[TestClient, object], tmp_path: Path,
) -> None:
    client, factory = alice_app
    uploaded = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert uploaded.status_code == 200
    with factory() as session:
        other = Album(
            id="alice-other", title="Other", artist="Alice",
            created_by=session.query(User).filter_by(username="alice").one().id,
        )
        session.add(other)
        session.commit()
    moved = client.put("/api/songs/alice-song/album", json={"album_id": "alice-other"})
    assert moved.status_code == 200, moved.text
    song_dir = tmp_path / "audio" / SONG_COVER_DIRNAME / "alice-song"
    assert song_dir.is_dir()
    assert client.get("/api/songs/alice-song/cover?variant=detail").status_code == 200


def test_soft_delete_song_keeps_cover_files(
    alice_app: tuple[TestClient, object], tmp_path: Path,
) -> None:
    client, _ = alice_app
    uploaded = client.post(
        "/api/songs/alice-song/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert uploaded.status_code == 200
    song_dir = tmp_path / "audio" / SONG_COVER_DIRNAME / "alice-song"
    assert song_dir.is_dir()
    deleted = client.delete("/api/songs/alice-song")
    assert deleted.status_code == 200
    assert song_dir.is_dir()
    restored = client.post("/api/songs/alice-song/restore")
    assert restored.status_code == 200
    assert client.get("/api/songs/alice-song/cover?variant=detail").status_code == 200


@pytest.mark.parametrize("commit_fails", [False, True])
def test_cleanup_expired_unlinks_covers_and_logs_deletions_only_after_commit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
    commit_fails: bool, pg_factory,
) -> None:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    with pg_factory() as session:
        owner = seed_user(session, "alice")
        session.add(Album(id="expired-album", title="Expired", artist="A", created_by=owner.id))
        session.add(Album(id="live-album", title="Live", artist="A", created_by=owner.id))
        session.add(
            Song(
                id="expired-song", title="Expired", album_id="expired-album", track_number=1,
                slug="expired",
            ),
        )
        session.add(
            Song(
                id="orphan-song", title="Orphan", album_id="live-album", track_number=1,
                slug="orphan",
            ),
        )
        session.add(
            Song(
                id="live-song", title="Live", album_id="live-album", track_number=2, slug="live",
            ),
        )
        session.commit()

    write_album_cover(audio_dir, "expired-album", jpeg_bytes())
    write_album_cover(audio_dir, "live-album", png_bytes())
    write_song_cover(audio_dir, "expired-song", jpeg_bytes())
    write_song_cover(audio_dir, "orphan-song", png_bytes())
    write_song_cover(audio_dir, "live-song", jpeg_bytes())
    expired_album_dir = audio_dir / "covers" / "expired-album"
    live_album_dir = audio_dir / "covers" / "live-album"
    expired_song_dir = audio_dir / SONG_COVER_DIRNAME / "expired-song"
    orphan_dir = audio_dir / SONG_COVER_DIRNAME / "orphan-song"
    live_song_dir = audio_dir / SONG_COVER_DIRNAME / "live-song"

    past = datetime.now(timezone.utc) - timedelta(
        days=get_settings().final_deletion_days + 1,
    )
    with pg_factory() as session:
        soft_delete_album(session, "expired-album")
        album = session.query(Album).execution_options(include_deleted=True).filter_by(
            id="expired-album",
        ).one()
        album.deleted_at = past
        soft_delete_song(session, "orphan-song")
        orphan = get_song(session, "orphan-song", include_deleted_rows=True)
        assert orphan is not None
        orphan.deleted_at = past
        session.commit()

    if commit_fails:
        def failing_commit(self) -> None:
            raise RuntimeError("commit failed")

        monkeypatch.setattr(Session, "commit", failing_commit)
        with caplog.at_level(logging.INFO, logger="songmaker_cli.cleanup"):
            with pytest.raises(RuntimeError, match="commit failed"):
                run_cleanup_expired(pg_factory, audio_dir)
        assert logged_events(caplog, "songmaker_cli.cleanup") == []
        assert live_album_dir.is_dir()
        assert expired_album_dir.is_dir()
        return

    with caplog.at_level(logging.INFO, logger="songmaker_cli.cleanup"):
        album_count, song_count = run_cleanup_expired(pg_factory, audio_dir)
    assert album_count == 1
    assert song_count == 1
    assert logged_field_values(caplog, "album_id", event="album.purged") == ["expired-album"]
    assert logged_field_values(caplog, "song_id", event="orphan_song.purged") == ["orphan-song"]
    assert not expired_album_dir.exists()
    assert not expired_song_dir.exists()
    assert not orphan_dir.exists()
    assert live_album_dir.is_dir()
    assert live_song_dir.is_dir()


