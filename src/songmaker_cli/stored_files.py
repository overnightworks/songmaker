"""Stored audio files: a row's path as a bucket key, and what the web does with a take's files.

A take is read from the bucket first and from the claim (the audio directory) when the bucket
holds no object of it. An unreachable bucket is never answered from the claim: it surfaces as
`ObjectStoreUnavailableError`, which the server answers 503. Deleting a take removes its files
from both places. Calls block, so every caller runs them off the event loop.
"""

from __future__ import annotations

import logging
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, NoReturn

from fastapi import HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse

from songmaker_cli.audio_paths import (
    AudioFileNotFoundError,
    AudioPathRejectedError,
    canonical_audio_path,
    require_canonical_audio_filename,
    resolve_audio_path,
)
from songmaker_cli.constants import AUDIO_FILE_NOT_FOUND, AUDIO_MEDIA_TYPES, HTTP_NOT_FOUND
from songmaker_cli.db.queries.generations import delete_generation_files, generation_file_set
from songmaker_cli.object_store import ObjectMissingError, ObjectRangeError

if TYPE_CHECKING:
    from songmaker_cli.app_context import AppContext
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


def _audio_media_type(stored_path: str | Path) -> str:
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
            media_type=_audio_media_type(stored_path),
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
        media_type=_audio_media_type(audio_path),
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


def _delete_take_objects(store: ObjectStore, paths: list[str]) -> None:
    keys: list[str] = []
    for relative_path in paths:
        try:
            keys.extend(stored_file_key(name) for name in generation_file_set(relative_path))
        except AudioPathRejectedError:
            log.warning("Path blocked in object delete: %s", relative_path)
    try:
        refused = store.delete(keys)
    except Exception:
        log.warning("Orphaned objects after delete: %s", keys, exc_info=True)
        return
    if refused:
        log.warning("Orphaned objects after delete: %s", refused)
