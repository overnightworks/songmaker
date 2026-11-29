"""Stored audio files: a row's path as a bucket key, and the answer that serves a take.

A take is read from the bucket first and from the claim (the audio directory) when the bucket
holds no object of it. An unreachable bucket is never answered from the claim: it surfaces as
`ObjectStoreUnavailableError`, which the server answers 503. Calls block, so every route that
serves a take is a plain `def` that runs in a worker thread.
"""

from __future__ import annotations

from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Final, NoReturn

from fastapi import HTTPException
from fastapi.responses import FileResponse, Response, StreamingResponse

from songmaker_cli.audio_paths import (
    AudioFileNotFoundError,
    canonical_audio_path,
    require_canonical_audio_filename,
    resolve_audio_path,
)
from songmaker_cli.constants import AUDIO_FILE_NOT_FOUND, AUDIO_MEDIA_TYPES, HTTP_NOT_FOUND
from songmaker_cli.object_store import ObjectMissingError, ObjectRangeError

if TYPE_CHECKING:
    from songmaker_cli.app_context import AppContext
    from songmaker_cli.object_store import ObjectStore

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
