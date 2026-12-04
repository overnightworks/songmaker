"""Stored files: a row's path as a bucket key, and what the web does with its files.

A take, cover, reference or voice sample is read from the bucket first and from the claim (the
audio directory) when the bucket holds no object of it. An unreachable bucket is never answered
from the claim: it surfaces as `ObjectStoreUnavailableError`, which the server answers 503.
Deleting one removes its files from both places. Calls block, so every caller runs them off the
event loop.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable, Iterable
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, NoReturn

from fastapi import HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse

from songmaker_cli.api_helpers import raise_cover_refusal
from songmaker_cli.audio_paths import (
    AudioFileNotFoundError,
    AudioPathRejectedError,
    canonical_audio_path,
    require_canonical_audio_filename,
    resolve_audio_path,
)
from songmaker_cli.constants import (
    AUDIO_FILE_NOT_FOUND,
    AUDIO_MEDIA_TYPES,
    COVER_NOT_FOUND,
    HTTP_NOT_FOUND,
)
from songmaker_cli.covers import (
    COVER_CACHE_CONTROL,
    COVER_RESPONSE_HEADERS,
    COVER_VARIANT_ORIGINAL,
    CoverKind,
    CoverRejectedError,
    cover_media_type,
    cover_object_directory,
    cover_object_path,
    remove_claim_cover_files,
    resolve_cover_file,
)
from songmaker_cli.db.queries.generations import delete_generation_files, generation_file_set
from songmaker_cli.object_store import ObjectMissingError, ObjectRangeError

if TYPE_CHECKING:
    from songmaker_cli.app_context import AppContext
    from songmaker_cli.db.models import Album, Playlist, Song
    from songmaker_cli.object_store import ObjectStore, StoredObject

log = logging.getLogger(__name__)

STORED_FILE_KEY_PREFIX: Final = "files/"
DEFAULT_AUDIO_MEDIA_TYPE: Final = "application/octet-stream"
# A take's file is written once under its name and never changes, so a browser
# may keep it for good; "private" forbids any shared cache (CDN, proxy) from
# holding one.
AUDIO_FILE_CACHE_CONTROL: Final = "private, max-age=31536000, immutable"
# A queue-stream snapshot expires within hours and its share can be revoked, so
# no cache may keep it past the request.
QUEUE_STREAM_AUDIO_CACHE_CONTROL: Final = "no-store"
RANGE_NOT_SATISFIABLE_DETAIL: Final = "Requested range not satisfiable"


def stored_file_key(relative_path: str) -> str:
    """The bucket key of a row's stored relative path; refuses a path that is not canonical."""
    require_canonical_audio_filename(relative_path)
    return f"{STORED_FILE_KEY_PREFIX}{relative_path}"


def ranged_object_response(
    store: ObjectStore,
    key: str,
    byte_range: str | None,
    *,
    media_type: str,
    cache_control: str,
) -> StreamingResponse:
    """Stream the object, the byte range of it a player asks for; raises `ObjectMissingError`."""
    try:
        audio = store.open(key, byte_range)
    except ObjectRangeError as exc:
        raise HTTPException(
            HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE, RANGE_NOT_SATISFIABLE_DETAIL,
        ) from exc  # unread: share
    headers = {
        "Cache-Control": cache_control,
        "Accept-Ranges": "bytes",
        "Content-Length": str(audio.length),
    }
    if audio.content_range is not None:
        headers["Content-Range"] = audio.content_range
    return StreamingResponse(
        audio.chunks(),
        status_code=HTTPStatus.OK if audio.content_range is None else HTTPStatus.PARTIAL_CONTENT,
        media_type=media_type,
        headers=headers,
    )


def raise_audio_file_http_error(
    error: AudioFileNotFoundError,
    *,
    public: bool,
) -> NoReturn:
    """Map a missing stored audio file at the caller's HTTP boundary."""
    detail = HTTP_NOT_FOUND if public else AUDIO_FILE_NOT_FOUND
    raise HTTPException(404, detail) from error  # unread: media


def audio_media_type(stored_path: str | Path) -> str:
    return AUDIO_MEDIA_TYPES.get(Path(stored_path).suffix, DEFAULT_AUDIO_MEDIA_TYPE)


def take_response(
    ctx: AppContext, stored_path: str, byte_range: str | None, *, public: bool,
) -> Response:
    """Serve a take: from the bucket, else from the claim.

    The caller has already decided that this person may hear the take. The path is refused
    unless canonical before the bucket is asked.
    """
    key = stored_file_key(stored_path)
    try:
        return ranged_object_response(
            ctx.object_store,
            key,
            byte_range,
            media_type=audio_media_type(stored_path),
            cache_control=AUDIO_FILE_CACHE_CONTROL,
        )
    except ObjectMissingError:
        return _claim_response(ctx.audio_dir, stored_path, public=public)


def _claim_path(audio_dir: Path, stored_path: str, *, public: bool) -> Path:
    """The claim's file; a public read also refuses a path that is a link to another name."""
    if not public:
        return resolve_audio_path(audio_dir, stored_path)
    audio_path = canonical_audio_path(audio_dir, stored_path)
    if not audio_path.is_file():
        raise AudioFileNotFoundError(stored_path)
    return audio_path


def _claim_response(audio_dir: Path, stored_path: str, *, public: bool) -> FileResponse:
    try:
        audio_path = _claim_path(audio_dir, stored_path, public=public)
    except AudioFileNotFoundError as exc:
        raise_audio_file_http_error(exc, public=public)
    return FileResponse(
        audio_path,
        media_type=audio_media_type(audio_path),
        headers={"Cache-Control": AUDIO_FILE_CACHE_CONTROL},
    )


def stored_take(ctx: AppContext, stored_path: str) -> StoredObject | None:
    """The bucket's object of the take, or None when the bucket holds none.

    An unreachable bucket raises `ObjectStoreUnavailableError`.
    """
    key = stored_file_key(stored_path)
    return next((found for found in ctx.object_store.list(key) if found.key == key), None)


def take_is_present(ctx: AppContext, stored_path: str) -> bool:
    """Whether the bucket or the claim holds the take's file.

    An unreachable bucket raises `ObjectStoreUnavailableError` and is never answered from the
    claim.
    """
    try:
        if stored_take(ctx, stored_path) is not None:
            return True
        resolve_audio_path(ctx.audio_dir, stored_path)
    except (AudioPathRejectedError, OSError):
        return False
    return True


def delete_take_files(audio_dir: Path, paths: list[str], *, store: ObjectStore | None) -> None:
    """Remove every file of each take from the claim and, given a store, from the bucket.

    The caller has committed the deletion of the rows first, so a file that cannot be removed
    stays as an orphan the log names; no row is left naming a file that is gone. `store=None`
    removes the claim files only, for a process that holds no store.
    """
    for relative_path in paths:
        try:
            delete_generation_files(audio_dir, relative_path)
        except Exception:
            log.warning("Orphaned file after delete: %s", relative_path)
    if store is not None:
        _delete_take_objects(store, paths)


def _object_keys(
    relative_path: str, names_of: Callable[[str], Iterable[str]] = lambda path: (path,),
) -> list[str]:
    """The bucket keys of the files `names_of` names for the path; none when it is refused."""
    try:
        return [stored_file_key(name) for name in names_of(relative_path)]
    except AudioPathRejectedError:
        log.warning("stored_file_object.delete_blocked", extra={"stored_path": relative_path})
        return []


def _delete_take_objects(store: ObjectStore, paths: list[str]) -> None:
    delete_stored_objects(
        store, [key for path in paths for key in _object_keys(path, generation_file_set)],
    )


def delete_stored_file_object(store: ObjectStore, relative_path: str) -> None:
    """Remove the object of one stored file, leaving an orphan the log names on a refusal."""
    delete_stored_objects(store, _object_keys(relative_path))


def delete_stored_objects(store: ObjectStore, keys: list[str]) -> None:
    """Remove the keys; one the store refuses, or a store that cannot answer, leaves orphans the
    log names, because the caller has committed its rows first."""
    try:
        refused = store.delete(keys)
    except Exception:
        log.warning("Orphaned objects after delete: %s", keys, exc_info=True)
        return
    if refused:
        log.warning("Orphaned objects after delete: %s", refused)


def fetch_stored_file(store: ObjectStore, stored_path: str, destination: Path) -> None:
    """Write the stored file's object to `destination`; raises `ObjectMissingError`.

    The destination is untouched when the bucket holds no object of the file.
    """
    body = store.open(stored_file_key(stored_path))
    with destination.open("wb") as local_file:
        for chunk in body.chunks():
            local_file.write(chunk)


def copy_take_file(ctx: AppContext, stored_path: str, destination: Path) -> None:
    """Copy the take's file to `destination`: from the bucket, else from the claim.

    An unreachable bucket raises `ObjectStoreUnavailableError` and is never answered from the
    claim; a take in neither place raises `AudioFileNotFoundError`.
    """
    try:
        fetch_stored_file(ctx.object_store, stored_path, destination)
    except ObjectMissingError:
        shutil.copyfile(resolve_audio_path(ctx.audio_dir, stored_path), destination)


def delete_voice_sample_file(audio_dir: Path, relative_path: str, store: ObjectStore) -> None:
    """Remove a voice sample's file from the claim and from the bucket.

    The caller has committed the sample row's deletion first, so a file that cannot be removed
    stays as an orphan the log names.
    """
    try:
        (audio_dir / relative_path).unlink(missing_ok=True)
    except OSError:
        log.warning("voice_sample_file.remove_failed", extra={"sample_path": relative_path})
    delete_stored_file_object(store, relative_path)


def cover_file_response(
    ctx: AppContext,
    kind: CoverKind,
    entity: Album | Song | Playlist,
    variant: str,
    version: str | None,
) -> Response:
    """Serve an entity's stored cover: from the bucket, else from the claim.

    The caller has already decided that this person may see the cover. An unreachable bucket is
    never answered from the claim.
    """
    if version is not None and version != entity.cover_key:
        raise HTTPException(404, COVER_NOT_FOUND)  # unread: media
    try:
        key = stored_file_key(cover_object_path(kind, entity.id, entity.cover_key, variant))
        return ranged_object_response(
            ctx.object_store,
            key,
            None,
            media_type=cover_media_type(variant, entity.cover_key or ""),
            cache_control=COVER_CACHE_CONTROL,
        )
    except CoverRejectedError as exc:
        raise_cover_refusal(exc)
    except ObjectMissingError:
        return _claim_cover_response(ctx.audio_dir, kind, entity, variant)
    except FileNotFoundError:
        raise HTTPException(404, COVER_NOT_FOUND)  # unread: media


def _claim_cover_response(
    audio_dir: Path, kind: CoverKind, entity: Album | Song | Playlist, variant: str,
) -> FileResponse:
    try:
        path = resolve_cover_file(audio_dir, kind, entity.id, entity.cover_key, variant)
    except FileNotFoundError:
        raise HTTPException(404, COVER_NOT_FOUND)  # unread: media
    return FileResponse(
        path,
        media_type=cover_media_type(variant, entity.cover_key or ""),
        headers=COVER_RESPONSE_HEADERS,
    )


def cover_file_exists(
    ctx: AppContext, kind: CoverKind, entity_id: str, cover_key: str | None,
) -> bool:
    """Whether the bucket or the claim holds the cover's original.

    An unreachable bucket raises `ObjectStoreUnavailableError` and is never answered from the
    claim.
    """
    try:
        path = cover_object_path(kind, entity_id, cover_key, COVER_VARIANT_ORIGINAL)
        if ctx.object_store.exists(stored_file_key(path)):
            return True
        return resolve_cover_file(
            ctx.audio_dir, kind, entity_id, cover_key, COVER_VARIANT_ORIGINAL,
        ).is_file()
    except (CoverRejectedError, OSError):
        return False


def remove_cover_files(
    audio_dir: Path, kind: CoverKind, entity_id: str, *, store: ObjectStore | None,
) -> None:
    """Remove every cover of the owner from the claim and, given a store, from the bucket.

    The caller has committed the row's change first, so an object that cannot be removed stays
    as an orphan the log names. `store=None` removes the claim files only, for a caller that has
    no store to pass (the music worker's expiry cron).
    """
    remove_claim_cover_files(audio_dir, kind, entity_id)
    if store is not None:
        _delete_cover_objects(store, kind, entity_id)


def _delete_cover_objects(store: ObjectStore, kind: CoverKind, entity_id: str) -> None:
    try:
        directory = cover_object_directory(kind, entity_id)
    except CoverRejectedError:
        return
    prefix = f"{stored_file_key(directory)}/"
    try:
        keys = [stored.key for stored in store.list(prefix)]
    except Exception:
        log.warning("Orphaned cover objects after delete under: %s", prefix, exc_info=True)
        return
    delete_stored_objects(store, keys)
