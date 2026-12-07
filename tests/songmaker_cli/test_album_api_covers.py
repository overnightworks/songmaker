"""Album cover upload, serving, sharing, and validation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from support.cover_refusals import (
    COVER_TOO_MANY_PIXELS,
    COVER_UNSUPPORTED_TYPE,
    COVER_VARIANT_UNKNOWN,
)
from support.image_files import jpeg_bytes, png_bytes, png_header
from support.web_app import authed_test_app, seed_user, web_client

from songmaker_cli.cleanup import run_cleanup_expired
from songmaker_cli.constants import (
    COVER_MAX_BYTES,
    COVER_UPLOAD_BODY_MAX_BYTES,
    COVER_VARIANT_CARD,
    JSON_REQUEST_BODY_MAX_BYTES,
)
from songmaker_cli.covers import (
    COVER_DIRNAME,
    COVER_JPEG_EXTENSION,
    COVER_JPEG_MAGIC,
    COVER_MAX_PIXELS,
    COVER_PNG_EXTENSION,
    COVER_VARIANT_ORIGINAL,
    write_album_cover,
)
from songmaker_cli.db.models import Album
from songmaker_cli.db.queries.albums import get_album, soft_delete_album
from songmaker_cli.request_policies import build_body_size_policy
from songmaker_cli.settings import get_settings

pytestmark = pytest.mark.integration


def _seed_owners(session) -> None:
    alice = seed_user(session, "alice", role="user")
    bob = seed_user(session, "bob", role="user")
    session.add(Album(id="alice-album", title="Alice Album", artist="Alice", created_by=alice.id))
    session.add(Album(id="bob-album", title="Bob Album", artist="Bob", created_by=bob.id))


@pytest.fixture
def alice_app(tmp_path: Path, pg_factory) -> tuple[TestClient, object]:
    return authed_test_app(tmp_path, pg_factory, "alice", _seed_owners)


def test_only_the_album_cover_post_route_gets_the_cover_budget() -> None:
    policy = build_body_size_policy(get_settings())

    assert policy.max_bytes("/api/albums/alice-album/cover", "POST") == COVER_UPLOAD_BODY_MAX_BYTES
    assert policy.max_bytes("/api/albums/alice-album/cover", "PUT") == JSON_REQUEST_BODY_MAX_BYTES
    assert (
        policy.max_bytes("/api/albums/alice-album/cover/extra", "POST")
        == JSON_REQUEST_BODY_MAX_BYTES
    )
    assert policy.max_bytes("/api/albums//cover", "POST") == JSON_REQUEST_BODY_MAX_BYTES
    assert COVER_UPLOAD_BODY_MAX_BYTES > JSON_REQUEST_BODY_MAX_BYTES
    assert COVER_UPLOAD_BODY_MAX_BYTES > COVER_MAX_BYTES


def test_upload_jpeg_cover_and_get_variants(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    resp = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["cover"]["card"].startswith("/api/albums/alice-album/cover?variant=card")
    assert data["cover"]["detail"].startswith("/api/albums/alice-album/cover?variant=detail")
    card = client.get(data["cover"]["card"])
    detail = client.get(data["cover"]["detail"])
    original = client.get("/api/albums/alice-album/cover?variant=original")
    assert card.status_code == 200
    assert card.headers["content-type"].startswith("image/jpeg")
    assert detail.status_code == 200
    assert original.status_code == 200
    assert original.headers["content-type"].startswith("image/jpeg")


@pytest.mark.parametrize("make_payload", [png_bytes, jpeg_bytes])
def test_uploaded_cover_does_not_carry_the_ai_mark(
    alice_app: tuple[TestClient, object], tmp_path: Path, make_payload,
) -> None:
    client, _ = alice_app
    uploaded = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover", make_payload(), "application/octet-stream")},
    )

    assert uploaded.status_code == 200, uploaded.text
    published = list((tmp_path / "audio" / COVER_DIRNAME / "alice-album").iterdir())
    assert len(published) == 3
    for path in published:
        with Image.open(path) as image:
            assert "xmp" not in image.info
            assert "XML:com.adobe.xmp" not in image.info


def test_upload_rejects_svg(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    resp = client.post(
        "/api/albums/alice-album/cover",
        files={
            "file": (
                "cover.svg",
                b"<svg xmlns='http://www.w3.org/2000/svg'></svg>",
                "image/svg+xml",
            ),
        },
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == COVER_UNSUPPORTED_TYPE


def test_upload_rejects_too_many_pixels(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    resp = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("bomb.png", png_header(COVER_MAX_PIXELS + 1, 1), "image/png")},
    )
    assert resp.status_code == 422
    assert resp.json()["detail"] == COVER_TOO_MANY_PIXELS
    assert resp.json()["message"] == {"key": "coverRefusal.tooManyPixels", "values": {}}


def test_upload_rejects_oversize_file(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    payload = COVER_JPEG_MAGIC + b"\x00" * COVER_MAX_BYTES
    resp = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("huge.jpg", payload, "image/jpeg")},
    )
    assert resp.status_code in {413, 422}


def test_foreign_album_cover_is_404(tmp_path: Path, pg_factory) -> None:
    client, _ = authed_test_app(tmp_path, pg_factory, "bob", _seed_owners)
    jpeg = jpeg_bytes()
    for method, path in (
        ("GET", "/api/albums/alice-album/cover"),
        ("POST", "/api/albums/alice-album/cover"),
        ("DELETE", "/api/albums/alice-album/cover"),
    ):
        if method == "POST":
            resp = client.post(path, files={"file": ("cover.jpg", jpeg, "image/jpeg")})
        elif method == "DELETE":
            resp = client.delete(path)
        else:
            resp = client.get(path)
        assert resp.status_code == 404, (method, resp.text)


def test_replace_unlinks_previous_original(
    alice_app: tuple[TestClient, object], tmp_path: Path,
) -> None:
    client, _ = alice_app
    first = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.png", png_bytes(), "image/png")},
    )
    assert first.status_code == 200, first.text
    old_key = first.json()["cover"]["card"].rsplit("v=", 1)[-1]
    album_dir = tmp_path / "audio" / COVER_DIRNAME / "alice-album"
    png_path = album_dir / f"{COVER_VARIANT_ORIGINAL}{COVER_PNG_EXTENSION}"
    assert png_path.is_file()
    second = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert second.status_code == 200, second.text
    new_key = second.json()["cover"]["card"].rsplit("v=", 1)[-1]
    assert new_key != old_key
    assert not png_path.exists()
    jpg_path = album_dir / f"{COVER_VARIANT_ORIGINAL}{COVER_JPEG_EXTENSION}"
    assert jpg_path.is_file()
    stale = client.get(f"/api/albums/alice-album/cover?variant={COVER_VARIANT_CARD}&v={old_key}")
    assert stale.status_code == 404
    fresh = client.get(second.json()["cover"]["card"])
    assert fresh.status_code == 200


def test_delete_cover_unlinks_files(alice_app: tuple[TestClient, object], tmp_path: Path) -> None:
    client, _ = alice_app
    uploaded = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert uploaded.status_code == 200
    cover_url = uploaded.json()["cover"]["detail"]
    deleted = client.delete("/api/albums/alice-album/cover")
    assert deleted.status_code == 200
    assert deleted.json()["cover"] is None
    album_dir = tmp_path / "audio" / COVER_DIRNAME / "alice-album"
    assert not album_dir.exists()
    assert client.get(cover_url).status_code == 404


def test_unknown_variant_is_422(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    resp = client.get("/api/albums/alice-album/cover?variant=huge")
    assert resp.status_code == 422
    assert resp.json()["detail"] == COVER_VARIANT_UNKNOWN


def test_missing_cover_file_get_is_404_and_public_json_omits_cover(
    alice_app: tuple[TestClient, object],
) -> None:
    client, factory = alice_app
    uploaded = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert uploaded.status_code == 200
    with factory() as session:
        album = session.query(Album).filter_by(id="alice-album").one()
        album_dir = Path(client.app.state.ctx.audio_dir) / COVER_DIRNAME / "alice-album"
        for child in album_dir.iterdir():
            child.unlink()
        album_dir.rmdir()
        cover_key = album.cover_key
    owned = client.get("/api/albums/alice-album")
    assert owned.status_code == 200
    assert owned.json()["cover"] is not None
    assert client.get(owned.json()["cover"]["detail"]).status_code == 404
    shared = client.post("/api/albums/alice-album/share")
    slug = shared.json()["share_slug"]
    public = web_client(client.app, cookies={})
    public_json = public.get(f"/shared/{slug}")
    assert public_json.status_code == 200
    assert public_json.json()["cover"] is None
    assert public.get(f"/shared/{slug}/cover?v={cover_key}").status_code == 404


def test_public_cover_follows_share_gate(alice_app: tuple[TestClient, object]) -> None:
    client, _ = alice_app
    uploaded = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert uploaded.status_code == 200
    shared = client.post("/api/albums/alice-album/share")
    slug = shared.json()["share_slug"]
    public = web_client(client.app, cookies={})
    body = public.get(f"/shared/{slug}")
    assert body.status_code == 200
    cover = body.json()["cover"]
    assert cover["detail"].startswith(f"/shared/{slug}/cover")
    served = public.get(cover["detail"])
    assert served.status_code == 200
    assert served.headers["content-type"].startswith("image/jpeg")
    client.delete("/api/albums/alice-album/share")
    assert public.get(f"/shared/{slug}").status_code == 404
    assert public.get(cover["detail"]).status_code == 404


def test_soft_delete_album_keeps_cover_files(
    alice_app: tuple[TestClient, object], tmp_path: Path,
) -> None:
    client, _ = alice_app
    uploaded = client.post(
        "/api/albums/alice-album/cover",
        files={"file": ("cover.jpg", jpeg_bytes(), "image/jpeg")},
    )
    assert uploaded.status_code == 200
    album_dir = tmp_path / "audio" / COVER_DIRNAME / "alice-album"
    assert album_dir.is_dir()
    deleted = client.delete("/api/albums/alice-album")
    assert deleted.status_code == 200
    assert album_dir.is_dir()
    restored = client.post("/api/albums/alice-album/restore")
    assert restored.status_code == 200
    assert client.get("/api/albums/alice-album/cover?variant=detail").status_code == 200


def test_cleanup_expired_removes_album_cover_files(tmp_path: Path, pg_factory) -> None:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    with pg_factory() as session:
        owner = seed_user(session, "alice")
        session.add(Album(id="expired-album", title="Expired", artist="A", created_by=owner.id))
        session.add(Album(id="live-album", title="Live", artist="A", created_by=owner.id))
        session.commit()

    write_album_cover(audio_dir, "expired-album", jpeg_bytes())
    write_album_cover(audio_dir, "live-album", png_bytes())
    expired_dir = audio_dir / COVER_DIRNAME / "expired-album"
    live_dir = audio_dir / COVER_DIRNAME / "live-album"
    assert expired_dir.is_dir()
    assert live_dir.is_dir()

    with pg_factory() as session:
        soft_delete_album(session, "expired-album")
        album = get_album(session, "expired-album", include_deleted_rows=True)
        assert album is not None
        album.deleted_at = datetime.now(timezone.utc) - timedelta(
            days=get_settings().final_deletion_days + 1,
        )
        session.commit()

    album_count, song_count = run_cleanup_expired(pg_factory, audio_dir)
    assert album_count == 1
    assert song_count == 0
    assert not expired_dir.exists()
    assert live_dir.is_dir()


