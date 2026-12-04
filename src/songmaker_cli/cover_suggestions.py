"""Cover-suggestion admission and filesystem ownership."""

from __future__ import annotations

import logging
import shutil
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final

from fastapi.responses import FileResponse, Response
from sqlalchemy.orm import Session

from songmaker_cli.api_helpers import Actor, can_access_album
from songmaker_cli.audio_paths import (
    AudioPathRejectedError,
    canonical_audio_path,
    confined_under,
    stored_file_key,
)
from songmaker_cli.constants import ALBUM_COVER_SUGGESTIONS_DIRNAME
from songmaker_cli.covers import COVER_CACHE_CONTROL, COVER_MEDIA_TYPE_PNG, COVER_RESPONSE_HEADERS
from songmaker_cli.db.advisory_locks import AdvisoryLock, lock_until_transaction_ends
from songmaker_cli.db.models import Job
from songmaker_cli.db.queries.albums import get_album
from songmaker_cli.db.queries.auth import lock_session_row
from songmaker_cli.db.queries.jobs import create_job, has_active_cover_job
from songmaker_cli.job_types import JobType
from songmaker_cli.object_store import ObjectMissingError
from songmaker_cli.stored_files import ranged_object_response
from songmaker_cli.stored_objects import delete_stored_objects
from songmaker_cli.words import SOURCE_LANGUAGE, text

if TYPE_CHECKING:
    from songmaker_cli.app_context import AppContext
    from songmaker_cli.object_store import ObjectStore

log = logging.getLogger(__name__)

SESSION_ENDED: Final = "Log in again to suggest covers."


class CoverSuggestionRequestError(Exception):
    """A request outcome the delivery surface maps to its own error protocol."""

    status_code: int


class CoverSuggestionAlbumNotFoundError(CoverSuggestionRequestError):
    status_code = 404

    def __init__(self) -> None:
        super().__init__(text(SOURCE_LANGUAGE, "albumRefusal.notFound"))


class CoverSuggestionAlreadyRunningError(CoverSuggestionRequestError):
    status_code = 409

    def __init__(self) -> None:
        super().__init__(text(SOURCE_LANGUAGE, "coverSuggestionRefusal.alreadyRunning"))


class CoverSuggestionSessionEndedError(CoverSuggestionRequestError):
    status_code = 401

    def __init__(self) -> None:
        super().__init__(SESSION_ENDED)


def request_cover_suggestions(
    session: Session, album_id: str, actor: Actor,
    *, session_id: str, require_owner: bool = False,
) -> Job:
    """Prepare one single-image cover job after enforcing the album's request contract.

    Earlier suggestions stay pending: each request adds one image beside them.

    The caller owns the transaction boundary and any delivery side effects.
    This keeps its callers from reimplementing access, conflict, and job-creation
    decisions.
    """
    album = get_album(session, album_id)
    if album is None or not can_access_album(album, actor, require_owner=require_owner):
        raise CoverSuggestionAlbumNotFoundError()

    lock_until_transaction_ends(session, AdvisoryLock.COVER_SUGGESTIONS)
    if has_active_cover_job(session, album.id):
        raise CoverSuggestionAlreadyRunningError()

    if not lock_session_row(session, session_id):
        raise CoverSuggestionSessionEndedError()

    return create_job(
        session, JobType.COVER, user_id=actor.id, album_id=album.id, session_id=session_id,
    )


def suggestion_png_path(audio_dir: Path, album_id: str, suggestion_id: str) -> Path:
    relative_path = _expected_relative_path(album_id, suggestion_id)

    return canonical_audio_path(audio_dir, relative_path)


def resolve_suggestion_png(
    audio_dir: Path, album_id: str, suggestion_id: str, stored_path: str,
) -> Path:
    _require_expected_path(album_id, suggestion_id, stored_path)
    path = canonical_audio_path(audio_dir, stored_path)
    if not path.is_file():
        raise FileNotFoundError(stored_path)
    return path


def suggestion_png_response(
    ctx: AppContext, album_id: str, suggestion_id: str, stored_path: str,
) -> Response:
    """Serve a suggestion: from the bucket, else from the claim.

    An unreachable bucket is never answered from the claim.
    """
    _require_expected_path(album_id, suggestion_id, stored_path)
    try:
        return ranged_object_response(
            ctx.object_store,
            stored_file_key(stored_path),
            None,
            media_type=COVER_MEDIA_TYPE_PNG,
            cache_control=COVER_CACHE_CONTROL,
        )
    except ObjectMissingError:
        return FileResponse(
            resolve_suggestion_png(ctx.audio_dir, album_id, suggestion_id, stored_path),
            media_type=COVER_MEDIA_TYPE_PNG,
            headers=COVER_RESPONSE_HEADERS,
        )


def read_suggestion_png(
    ctx: AppContext, album_id: str, suggestion_id: str, stored_path: str,
) -> bytes:
    """The suggestion's bytes: from the bucket, else from the claim."""
    _require_expected_path(album_id, suggestion_id, stored_path)
    try:
        return ctx.object_store.get_bytes(stored_file_key(stored_path))
    except ObjectMissingError:
        return resolve_suggestion_png(
            ctx.audio_dir, album_id, suggestion_id, stored_path,
        ).read_bytes()


def remove_cover_suggestion_files(
    audio_dir: Path, paths: list[str], *, store: ObjectStore | None,
) -> None:
    """Remove each suggestion's png from the claim and, given a store, from the bucket.

    The caller has committed the rows' deletion first, so an object the store cannot remove
    stays as an orphan the log names. `store=None` removes the claim files only, for a caller
    whose suggestion files only the claim holds.
    """
    keys: list[str] = []
    root = (audio_dir / ALBUM_COVER_SUGGESTIONS_DIRNAME).resolve()
    for stored_path in paths:
        try:
            path = canonical_audio_path(audio_dir, stored_path)
        except AudioPathRejectedError:
            log.warning("Cover suggestion path traversal denied: %r", stored_path)
            continue
        if confined_under(root, path) is None or path.suffix != ".png":
            log.warning("Cover suggestion path outside suggestion root: %r", stored_path)
            continue
        if path.is_file():
            path.unlink()
        _remove_empty_parents(path.parent, root)
        keys.append(stored_file_key(stored_path))
    if store is not None:
        delete_stored_objects(store, keys)


def remove_album_cover_suggestion_files(audio_dir: Path, album_id: str) -> None:
    try:
        path = suggestion_png_path(audio_dir, album_id, "placeholder").parent
    except AudioPathRejectedError:
        log.warning("Cover suggestion album traversal denied: %r", album_id)
        return
    root = (audio_dir / ALBUM_COVER_SUGGESTIONS_DIRNAME).resolve()
    confined = confined_under(root, path)
    if confined is not None and confined.is_dir():
        shutil.rmtree(confined)


def _require_expected_path(album_id: str, suggestion_id: str, stored_path: str) -> None:
    if stored_path != _expected_relative_path(album_id, suggestion_id):
        raise FileNotFoundError(stored_path)


def _expected_relative_path(album_id: str, suggestion_id: str) -> str:
    relative_path = PurePosixPath(
        ALBUM_COVER_SUGGESTIONS_DIRNAME, album_id, f"{suggestion_id}.png",
    )
    if (
        len(relative_path.parts) != 3
        or relative_path.parts[0] != ALBUM_COVER_SUGGESTIONS_DIRNAME
        or ".." in relative_path.parts
        or relative_path.as_posix().startswith("/")
    ):
        raise AudioPathRejectedError("cover suggestion path is not a direct child of its album")
    return relative_path.as_posix()


def _remove_empty_parents(path: Path, root: Path) -> None:
    while path != root and path.is_relative_to(root):
        try:
            path.rmdir()
        except OSError:
            return
        path = path.parent
