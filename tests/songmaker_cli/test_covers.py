"""Cover decoding, writing, resolving and removal for every kind of cover."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image
from support.cover_escape import (
    SIBLING_DIRECTORY,
    assert_escape_markers_survive,
    cover_escape_layout,
    unsafe_cover_id,
)
from support.image_files import jpeg_bytes, png_bytes, png_header
from support.log_fields import logged_field_values

from songmaker_cli.constants import COVER_MAX_BYTES, COVER_VARIANT_CARD, COVER_VARIANT_DETAIL
from songmaker_cli.covers import (
    ALBUM_COVERS,
    COVER_DIRNAME,
    COVER_JPEG_EXTENSION,
    COVER_JPEG_MAGIC,
    COVER_KEY_PNG,
    COVER_MAX_PIXELS,
    COVER_OLD_DIRNAME_SUFFIX,
    COVER_PNG_EXTENSION,
    COVER_STAGING_DIRNAME_SUFFIX,
    COVER_VARIANT_ORIGINAL,
    SONG_COVER_DIRNAME,
    SONG_COVERS,
    CoverKind,
    CoverRejectedError,
    CoverRejection,
    decode_cover_image,
    remove_claim_cover_files,
    resolve_cover_file,
    write_album_cover,
    write_song_cover,
)

UNSAFE_COVER_IDS = ("", ".", "..", SIBLING_DIRECTORY, "a/b")


@dataclass(frozen=True)
class CoverCase:
    """One kind of cover with its writer, an entity id and the directory of another kind."""

    kind: CoverKind
    entity_id: str
    write: Callable[[Path, str, bytes], str]
    invalid_id: CoverRejection
    other_dirname: str


COVER_CASES = pytest.mark.parametrize(
    "case",
    [
        CoverCase(
            ALBUM_COVERS, "alice-album", write_album_cover,
            CoverRejection.INVALID_ALBUM_ID, SONG_COVER_DIRNAME,
        ),
        CoverCase(
            SONG_COVERS, "alice-song", write_song_cover,
            CoverRejection.INVALID_SONG_ID, COVER_DIRNAME,
        ),
    ],
    ids=["album", "song"],
)


def _jpeg_with_orientation(orientation: int) -> bytes:
    img = Image.new("RGB", (20, 10), (255, 0, 0))
    img.putpixel((0, 0), (0, 0, 255))
    exif = img.getexif()
    exif[274] = orientation
    buf = BytesIO()
    img.save(buf, format="JPEG", exif=exif)
    return buf.getvalue()


def test_decode_rejects_svg_and_webp() -> None:
    with pytest.raises(CoverRejectedError) as rejected:
        decode_cover_image(b'<svg xmlns="http://www.w3.org/2000/svg"></svg>')
    assert rejected.value.reason == CoverRejection.UNSUPPORTED_TYPE
    with pytest.raises(CoverRejectedError) as rejected:
        decode_cover_image(b"RIFF\x00\x00\x00\x00WEBPVP8 ")
    assert rejected.value.reason == CoverRejection.UNSUPPORTED_TYPE


def test_decode_rejects_oversize_bytes() -> None:
    payload = COVER_JPEG_MAGIC + b"\x00" * COVER_MAX_BYTES
    with pytest.raises(CoverRejectedError) as rejected:
        decode_cover_image(payload)
    assert rejected.value.reason == CoverRejection.TOO_LARGE


def test_decode_rejects_image_bomb() -> None:
    width = COVER_MAX_PIXELS + 1
    payload = png_header(width, 1)
    with pytest.raises(CoverRejectedError) as rejected:
        decode_cover_image(payload)
    assert rejected.value.reason == CoverRejection.TOO_MANY_PIXELS


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        pytest.param(b"", CoverRejection.UNREADABLE, id="empty-payload"),
        pytest.param(png_header(0, 1), CoverRejection.UNREADABLE, id="zero-width-header"),
        pytest.param(png_header(1, 0), CoverRejection.UNREADABLE, id="zero-height-header"),
        pytest.param(
            png_header(COVER_MAX_PIXELS * 9, 1), CoverRejection.TOO_MANY_PIXELS,
            id="header-past-pillows-own-bomb-limit",
        ),
        pytest.param(png_bytes()[:-30], CoverRejection.UNREADABLE, id="truncated-png"),
    ],
)
def test_decode_rejects_unreadable_or_oversized_headers(
    payload: bytes, reason: CoverRejection,
) -> None:
    with pytest.raises(CoverRejectedError) as rejected:
        decode_cover_image(payload)
    assert rejected.value.reason == reason


@pytest.mark.parametrize(
    ("mode", "decoded_mode"), [("P", "RGB"), ("LA", "RGBA"), ("I;16", "RGB")],
)
def test_decode_turns_other_png_modes_into_rgb_or_rgba(mode: str, decoded_mode: str) -> None:
    source = BytesIO()
    Image.new(mode, (4, 4)).save(source, format="PNG")
    image, fmt = decode_cover_image(source.getvalue())
    assert fmt == "png"
    assert image.mode == decoded_mode
    image.save(BytesIO(), format="PNG")


def test_decode_applies_exif_orientation_and_strips_it() -> None:
    image, fmt = decode_cover_image(_jpeg_with_orientation(6))
    assert fmt == "jpeg"
    assert image.size == (10, 20)
    assert image.getexif().get(274) in (None, 1)


@COVER_CASES
def test_write_cover_creates_original_and_derivatives(case: CoverCase, tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    cover_key = case.write(audio_dir, case.entity_id, png_bytes())
    assert cover_key.endswith(f".{COVER_KEY_PNG}")
    entity_dir = audio_dir / case.kind.dirname / case.entity_id
    assert (entity_dir / f"{COVER_VARIANT_ORIGINAL}{COVER_PNG_EXTENSION}").is_file()
    assert (entity_dir / f"{COVER_VARIANT_CARD}{COVER_JPEG_EXTENSION}").is_file()
    assert (entity_dir / f"{COVER_VARIANT_DETAIL}{COVER_JPEG_EXTENSION}").is_file()
    assert not (audio_dir / case.other_dirname / case.entity_id).exists()


@COVER_CASES
@pytest.mark.parametrize("unsafe_id", UNSAFE_COVER_IDS)
def test_write_cover_rejects_unsafe_ids(case: CoverCase, tmp_path: Path, unsafe_id: str) -> None:
    audio_dir, marker, sibling_marker, legit = cover_escape_layout(
        tmp_path, Path(case.kind.dirname) / case.entity_id,
    )
    entity_id = unsafe_cover_id(unsafe_id, sibling_marker)
    image = png_bytes()
    with pytest.raises(CoverRejectedError) as rejected:
        case.write(audio_dir, entity_id, image)
    assert rejected.value.reason == case.invalid_id
    assert_escape_markers_survive(audio_dir, marker, sibling_marker, legit)


@COVER_CASES
@pytest.mark.parametrize("unsafe_id", UNSAFE_COVER_IDS)
def test_remove_cover_files_rejects_unsafe_ids(
    case: CoverCase, tmp_path: Path, unsafe_id: str,
) -> None:
    audio_dir, marker, sibling_marker, legit = cover_escape_layout(
        tmp_path, Path(case.kind.dirname) / case.entity_id,
    )
    entity_id = unsafe_cover_id(unsafe_id, sibling_marker)
    remove_claim_cover_files(audio_dir, case.kind, entity_id)
    assert_escape_markers_survive(audio_dir, marker, sibling_marker, legit)


@COVER_CASES
def test_remove_cover_files_does_not_rmtree_audio_dir(case: CoverCase, tmp_path: Path) -> None:
    audio_dir, marker, sibling_marker, legit = cover_escape_layout(
        tmp_path, Path(case.kind.dirname) / case.entity_id,
    )
    nested = audio_dir / "other"
    nested.mkdir()
    (nested / "file.txt").write_text("keep")
    remove_claim_cover_files(audio_dir, case.kind, "..")
    assert_escape_markers_survive(audio_dir, marker, sibling_marker, legit)
    assert (nested / "file.txt").read_text() == "keep"


@COVER_CASES
@pytest.mark.parametrize("unsafe_id", UNSAFE_COVER_IDS)
def test_resolve_cover_file_rejects_unsafe_ids(
    case: CoverCase, tmp_path: Path, unsafe_id: str,
) -> None:
    audio_dir, marker, sibling_marker, legit = cover_escape_layout(
        tmp_path, Path(case.kind.dirname) / case.entity_id,
    )
    entity_id = unsafe_cover_id(unsafe_id, sibling_marker)
    with pytest.raises(FileNotFoundError):
        resolve_cover_file(
            audio_dir, case.kind, entity_id, "deadbeef.png", COVER_VARIANT_ORIGINAL,
        )
    assert_escape_markers_survive(audio_dir, marker, sibling_marker, legit)


@COVER_CASES
def test_write_cover_restores_live_dir_if_publish_rename_fails(
    case: CoverCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_dir = tmp_path / "audio"
    first_key = case.write(audio_dir, case.entity_id, png_bytes())
    entity_dir = audio_dir / case.kind.dirname / case.entity_id
    original = (entity_dir / f"{COVER_VARIANT_ORIGINAL}{COVER_PNG_EXTENSION}").read_bytes()
    real_rename = Path.rename

    def rename_fails_staging_publish(self: Path, target: Path | str) -> Path:
        target_path = Path(target)
        if self.name.endswith(COVER_STAGING_DIRNAME_SUFFIX) and target_path.name == case.entity_id:
            raise OSError("simulated publish failure")
        return real_rename(self, target)

    monkeypatch.setattr(Path, "rename", rename_fails_staging_publish)
    image = jpeg_bytes()
    with pytest.raises(OSError, match="simulated publish failure"):
        case.write(audio_dir, case.entity_id, image)
    assert entity_dir.is_dir()
    assert (entity_dir / f"{COVER_VARIANT_ORIGINAL}{COVER_PNG_EXTENSION}").read_bytes() == original
    served = resolve_cover_file(
        audio_dir, case.kind, case.entity_id, first_key, COVER_VARIANT_ORIGINAL,
    )
    assert served.is_file()


@COVER_CASES
def test_write_cover_restores_orphaned_old_before_replace(
    case: CoverCase, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    audio_dir = tmp_path / "audio"
    case.write(audio_dir, case.entity_id, png_bytes())
    covers = audio_dir / case.kind.dirname
    final = covers / case.entity_id
    old = covers / f".{case.entity_id}{COVER_OLD_DIRNAME_SUFFIX}"
    original = (final / f"{COVER_VARIANT_ORIGINAL}{COVER_PNG_EXTENSION}").read_bytes()
    final.rename(old)

    def boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("simulated save failure")

    monkeypatch.setattr("songmaker_cli.covers.save_variants", boom)
    image = jpeg_bytes()
    with pytest.raises(OSError, match="simulated save failure"):
        case.write(audio_dir, case.entity_id, image)
    assert final.is_dir()
    assert (final / f"{COVER_VARIANT_ORIGINAL}{COVER_PNG_EXTENSION}").read_bytes() == original


@COVER_CASES
def test_write_cover_replaces_when_leftover_old_exists(case: CoverCase, tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    case.write(audio_dir, case.entity_id, png_bytes())
    covers = audio_dir / case.kind.dirname
    final = covers / case.entity_id
    old = covers / f".{case.entity_id}{COVER_OLD_DIRNAME_SUFFIX}"
    old.mkdir()
    (old / "stale.txt").write_text("stale")
    assert final.is_dir()
    assert old.is_dir()
    cover_key = case.write(audio_dir, case.entity_id, jpeg_bytes())
    assert not old.exists()
    served = resolve_cover_file(
        audio_dir, case.kind, case.entity_id, cover_key, COVER_VARIANT_ORIGINAL,
    )
    assert served.is_file()
    assert served.name == f"{COVER_VARIANT_ORIGINAL}{COVER_JPEG_EXTENSION}"


def test_write_album_cover_leaves_foreign_staging_dir(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    covers = audio_dir / COVER_DIRNAME
    foreign_uuid = covers / f".alice-album.deadbeef{COVER_STAGING_DIRNAME_SUFFIX}"
    foreign_plain = covers / f".alice-album{COVER_STAGING_DIRNAME_SUFFIX}"
    foreign_uuid.mkdir(parents=True)
    foreign_plain.mkdir(parents=True)
    (foreign_uuid / "keep.txt").write_text("keep")
    (foreign_plain / "keep.txt").write_text("keep")
    write_album_cover(audio_dir, "alice-album", png_bytes())
    assert (foreign_uuid / "keep.txt").read_text() == "keep"
    assert (foreign_plain / "keep.txt").read_text() == "keep"
    assert (covers / "alice-album").is_dir()


def test_remove_album_cover_files_removes_live_old_and_staging(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    write_album_cover(audio_dir, "alice-album", png_bytes())
    write_album_cover(audio_dir, "live-album", jpeg_bytes())
    covers = audio_dir / COVER_DIRNAME
    old = covers / f".alice-album{COVER_OLD_DIRNAME_SUFFIX}"
    leftover_uuid = covers / f".alice-album.deadbeef{COVER_STAGING_DIRNAME_SUFFIX}"
    leftover_plain = covers / f".alice-album{COVER_STAGING_DIRNAME_SUFFIX}"
    old.mkdir()
    leftover_uuid.mkdir()
    leftover_plain.mkdir()
    (old / "x").write_text("x")
    remove_claim_cover_files(audio_dir, ALBUM_COVERS, "alice-album")
    assert not (covers / "alice-album").exists()
    assert not old.exists()
    assert not leftover_uuid.exists()
    assert not leftover_plain.exists()
    assert (covers / "live-album").is_dir()


def test_remove_song_cover_files_logs_its_category_without_the_rejected_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    audio_dir, marker, sibling_marker, legit = cover_escape_layout(
        tmp_path, Path(SONG_COVER_DIRNAME) / "alice-song",
    )
    rejected_id = "private-user-content/song"

    with caplog.at_level("WARNING", logger="songmaker_cli.covers"):
        remove_claim_cover_files(audio_dir, SONG_COVERS, rejected_id)

    assert_escape_markers_survive(audio_dir, marker, sibling_marker, legit)
    assert rejected_id not in caplog.text
    assert "song-covers" in logged_field_values(caplog, "kind")
