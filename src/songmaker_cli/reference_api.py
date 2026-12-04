"""Reference recording endpoints: the upload, its stored record and the owner's list."""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Annotated, Final, NoReturn

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.types import Receive, Scope, Send
from webauth.ports import AuthenticatedUser

from songmaker_cli.agent.mcp import Exclusion, ToolEffect, agent_tool, exclude_route
from songmaker_cli.api_helpers import can_access_album, reference_not_found
from songmaker_cli.api_models import (
    ReferenceCountdownShownRequest,
    ReferenceListResponse,
    ReferenceListRowResponse,
    ReferenceRecordingResponse,
    ReferenceUsageResponse,
    ReferenceUsesResponse,
    StatusResponse,
)
from songmaker_cli.app_context import AppContext, get_app_context, get_db_session
from songmaker_cli.audio_paths import stored_file_key
from songmaker_cli.auth_dependencies import get_current_user
from songmaker_cli.cleanup import DAILY_CLEANUP_HOUR_UTC
from songmaker_cli.constants import (
    AUDIO_MEDIA_TYPES,
    REFERENCE_AUDIO_EXTENSIONS,
    REFERENCE_AUDIO_MAX_BYTES,
    AuditAction,
    ResourceType,
)
from songmaker_cli.db.models import REFERENCE_FILENAME_MAX_LENGTH, ReferenceRecording
from songmaker_cli.db.queries.albums import get_album
from songmaker_cli.db.queries.auth import record_audit
from songmaker_cli.db.queries.reference_recordings import (
    ReferenceLinkCounts,
    ReferenceUses,
    acknowledge_countdown_shown,
    delete_reference_recording,
    get_countdown_publication,
    get_owned_reference_recording,
    keep_reference,
    list_owned_reference_recordings,
    owner_reference_usage,
    reference_link_counts,
    reference_uses,
    unkeep_reference,
)
from songmaker_cli.object_store import ObjectMissingError
from songmaker_cli.reference_audio import (
    ReferenceAudioQuotaExceeded,
    ReferenceAudioRejected,
    ReferenceAudioStorageError,
    RemovalOutcome,
    is_owner_storage_path,
    reference_deletes_at,
    remove_reference_file,
    resolve_owned_reference_audio,
    store_reference_audio,
)
from songmaker_cli.refusals import Refusal
from songmaker_cli.request_policies import API_CACHE_CONTROL
from songmaker_cli.settings import get_settings
from songmaker_cli.stored_files import audio_media_type, ranged_object_response
from songmaker_cli.stored_objects import delete_stored_file_object
from songmaker_cli.timestamps import utcnow

log = logging.getLogger(__name__)
router = APIRouter()

_CONTROL_CHARACTER: Final = re.compile(r"[\x00-\x1f]")


class OpenedFileResponse(FileResponse):
    """A file response whose ``stat_result`` the caller took from the open file.

    Starlette then never names the path in an error. A file that vanishes or becomes
    unreadable after the headers went out ends the body here, logging the kind only. This
    holds while uvicorn offers no ``pathsend``; an upgrade that adds it needs a re-check.
    """

    def __init__(
        self, path: Path, *, stat_result: os.stat_result, media_type: str | None,
    ) -> None:
        super().__init__(path, stat_result=stat_result, media_type=media_type)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except OSError as exc:
            log.error(  # NOSONAR(S8572) A traceback would name the path.
                "reference_audio_stream.failed", extra={"error_type": type(exc).__name__},
            )


_LIST_REFERENCES_DESCRIPTION = (
    "List the person's own reference recordings with their keep state and countdown."
)


@router.get(
    "/references",
    description=_LIST_REFERENCES_DESCRIPTION,
    openapi_extra=agent_tool(name="list_references", effect=ToolEffect.READ_ONLY),
)
def api_list_references(
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db_session)],
) -> ReferenceListResponse:
    recordings = list_owned_reference_recordings(session, user.id)
    counts = _link_counts_the_caller_reaches(
        session, user, reference_link_counts(session, [recording.id for recording in recordings]),
    )
    publication = get_countdown_publication(session)
    settings = get_settings()
    now = utcnow()
    items = [
        ReferenceListRowResponse.from_listed(
            recording, counts[recording.id],
            reference_deletes_at(
                recording.unused_since if counts[recording.id].is_unlinked else None,
                publication.published, now,
                settings.final_deletion_days, DAILY_CLEANUP_HOUR_UTC,
            ),
        )
        for recording in recordings
    ]
    return ReferenceListResponse(
        references=items,
        usage=ReferenceUsageResponse.from_orm(owner_reference_usage(session, user.id), settings),
        countdown_epoch=(
            publication.epoch if any(item.deletes_at is not None for item in items) else None
        ),
    )


@router.post(
    "/references/countdown-shown",
    status_code=204,
    responses={409: {"description": "The countdown epoch is no longer current"}},
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
def api_countdown_shown(
    body: ReferenceCountdownShownRequest,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db_session)],
) -> Response:
    if not acknowledge_countdown_shown(session, body.epoch, utcnow()):
        raise Refusal(409, "referenceRefusal.countdownStale")
    session.commit()
    return Response(status_code=204)


_LIST_REFERENCE_USES_DESCRIPTION = "List where one of the person's reference recordings is used."


@router.get(
    "/references/{reference_id}/uses",
    description=_LIST_REFERENCE_USES_DESCRIPTION,
    openapi_extra=agent_tool(name="list_reference_uses", effect=ToolEffect.READ_ONLY),
    responses={404: {"description": "Reference audio not found"}},
)
def api_reference_uses(
    reference_id: str,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db_session)],
) -> ReferenceUsesResponse:
    if get_owned_reference_recording(session, user.id, reference_id) is None:
        raise reference_not_found()
    uses = reference_uses(session, reference_id)
    return ReferenceUsesResponse.from_orm(_uses_in_albums_the_caller_reaches(session, user, uses))


def _link_counts_the_caller_reaches(
    session: Session, user: AuthenticatedUser, counts: dict[str, ReferenceLinkCounts],
) -> dict[str, ReferenceLinkCounts]:
    """The counts of the uses in albums the caller reaches; a reference nothing links keeps zero."""
    reached = {
        reference_id: _uses_in_albums_the_caller_reaches(
            session, user, reference_uses(session, reference_id),
        )
        for reference_id, count in counts.items()
        if not count.is_unlinked
    }
    return {
        reference_id: (
            ReferenceLinkCounts(
                versions=len(reached[reference_id].versions),
                takes=len(reached[reference_id].takes),
            )
            if reference_id in reached
            else count
        )
        for reference_id, count in counts.items()
    }


def _uses_in_albums_the_caller_reaches(
    session: Session, user: AuthenticatedUser, uses: ReferenceUses,
) -> ReferenceUses:
    """An admin may attach their own reference to another person's song in the browser."""
    reached_album_ids = {
        album_id
        for album_id in {use.album_id for use in (*uses.versions, *uses.takes)}
        if can_access_album(get_album(session, album_id, include_deleted_rows=True), user)
    }
    return ReferenceUses(
        versions=[use for use in uses.versions if use.album_id in reached_album_ids],
        takes=[use for use in uses.takes if use.album_id in reached_album_ids],
    )


@router.get(
    "/references/{reference_id}/audio",
    response_class=Response,
    responses={404: {"description": "Reference audio not found or not usable"}},
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
def api_reference_audio(
    reference_id: str,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db_session)],
    ctx: Annotated[AppContext, Depends(get_app_context)],
) -> Response:
    recording = get_owned_reference_recording(session, user.id, reference_id)
    if recording is None:
        raise HTTPException(404)  # unread: media
    storage_path = recording.storage_path
    recording_id = recording.id
    session.commit()  # end the transaction: the pooled connection must not outlive the transfer
    if not is_owner_storage_path(user.id, storage_path):
        _refuse_unusable_audio(recording_id, ReferenceAudioRejected())
    try:
        return ranged_object_response(
            ctx.object_store,
            stored_file_key(storage_path),
            request.headers.get("range"),
            media_type=audio_media_type(storage_path),
            cache_control=API_CACHE_CONTROL,
        )
    except ObjectMissingError:
        return _claim_reference_audio_response(ctx.audio_dir, user.id, recording_id, storage_path)


def _claim_reference_audio_response(
    audio_dir: Path, user_id: str, recording_id: str, storage_path: str,
) -> FileResponse:
    try:
        audio_path = resolve_owned_reference_audio(audio_dir, user_id, storage_path)
        # FileResponse opens after it sent headers, so an unreadable file is refused here.
        with audio_path.open("rb") as audio:
            audio.read(1)
            stat_result = os.fstat(audio.fileno())
    except (ReferenceAudioRejected, OSError) as exc:
        _refuse_unusable_audio(recording_id, exc)
    return OpenedFileResponse(
        audio_path, stat_result=stat_result, media_type=AUDIO_MEDIA_TYPES.get(audio_path.suffix),
    )


def _refuse_unusable_audio(recording_id: str, exc: Exception) -> NoReturn:
    log.error(  # NOSONAR(S8572) A traceback would carry the path, which this log never holds.
        "reference_audio.refused",
        extra={"reference_id": recording_id, "error_kind": type(exc).__name__},
    )
    raise HTTPException(404) from None  # unread: media


@router.delete(
    "/references/{reference_id}",
    status_code=204,
    responses={
        404: {"description": "Reference audio not found"},
        409: {"description": "Reference audio is in use"},
        500: {"description": "Reference audio storage could not be checked"},
    },
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
def api_delete_reference(
    reference_id: str,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db_session)],
    ctx: Annotated[AppContext, Depends(get_app_context)],
) -> Response:
    recording = get_owned_reference_recording(session, user.id, reference_id, lock=True)
    if recording is None:
        raise reference_not_found()
    recording_id = recording.id
    if not is_owner_storage_path(user.id, recording.storage_path):
        log.error(
            "reference.kept",
            extra={"reference_id": recording_id, "sub": user.id, "reason": "corrupt_path"},
        )
        raise Refusal(500, "referenceRefusal.storage")
    try:
        storage_path = delete_reference_recording(session, recording)
    except IntegrityError:
        session.rollback()
        log.info(
            "reference.kept",
            extra={"reference_id": recording_id, "sub": user.id, "reason": "in_use"},
        )
        raise Refusal(409, "referenceRefusal.inUse") from None
    record_audit(session, user.id, AuditAction.DELETE, ResourceType.REFERENCE, recording_id)
    session.commit()
    object_outcome = delete_stored_file_object(ctx.object_store, storage_path)
    file_outcome = remove_reference_file(ctx.audio_dir, user.id, storage_path)
    log.log(
        logging.WARNING if file_outcome is RemovalOutcome.FAILED else logging.INFO,
        "reference.deleted",
        extra={
            "reference_id": recording_id,
            "sub": user.id,
            "object_outcome": object_outcome.value,
            "file_outcome": file_outcome.value,
        },
    )
    return Response(status_code=204)


def _toggle_keep(
    reference_id: str, user: AuthenticatedUser, session: Session,
    action: Callable[[Session, str, str], ReferenceRecording | None],
) -> StatusResponse:
    if action(session, user.id, reference_id) is None:
        raise reference_not_found()
    session.commit()
    return StatusResponse()


_KEEP_REFERENCE_DESCRIPTION = (
    "Protect one of the person's own reference recordings from deletion after its countdown."
)


@router.post(
    "/references/{reference_id}/keep",
    description=_KEEP_REFERENCE_DESCRIPTION,
    openapi_extra=agent_tool(name="keep_reference", effect=ToolEffect.SIDE_EFFECTING),
    responses={404: {"description": "Reference audio not found"}},
)
def api_keep_reference(
    reference_id: str,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db_session)],
) -> StatusResponse:
    return _toggle_keep(reference_id, user, session, keep_reference)


_UNKEEP_REFERENCE_DESCRIPTION = (
    "Stop protecting one of the person's own reference recordings from cleanup. "
    "If no song uses it, it is deleted after its countdown."
)


@router.post(
    "/references/{reference_id}/unkeep",
    description=_UNKEEP_REFERENCE_DESCRIPTION,
    openapi_extra=agent_tool(name="unkeep_reference", effect=ToolEffect.SIDE_EFFECTING),
    responses={404: {"description": "Reference audio not found"}},
)
def api_unkeep_reference(
    reference_id: str,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    session: Annotated[Session, Depends(get_db_session)],
) -> StatusResponse:
    return _toggle_keep(reference_id, user, session, unkeep_reference)


@router.post(
    "/references",
    responses={
        400: {"description": "Reference audio upload is invalid"},
        409: {"description": "Reference audio storage limit reached"},
        500: {"description": "Reference audio storage could not be checked"},
    },
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
async def api_upload_reference(
    file: UploadFile,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    ctx: Annotated[AppContext, Depends(get_app_context)],
) -> ReferenceRecordingResponse:
    if not file.filename:
        raise Refusal(400, "referenceRefusal.noFilename")

    original_filename = Path(file.filename).name
    if _CONTROL_CHARACTER.search(original_filename):
        raise Refusal(400, "referenceRefusal.filenameInvalid")
    if len(original_filename) > REFERENCE_FILENAME_MAX_LENGTH:
        raise Refusal(
            400, "referenceRefusal.filenameTooLong", max=str(REFERENCE_FILENAME_MAX_LENGTH),
        )
    ext = Path(original_filename).suffix.lower()
    if ext not in REFERENCE_AUDIO_EXTENSIONS:
        accepted = ", ".join(sorted(REFERENCE_AUDIO_EXTENSIONS))
        raise Refusal(400, "referenceRefusal.formatUnsupported", extension=ext, accepted=accepted)

    content = await file.read()
    if len(content) > REFERENCE_AUDIO_MAX_BYTES:
        max_mb = REFERENCE_AUDIO_MAX_BYTES // 1024 // 1024
        raise Refusal(400, "referenceRefusal.fileTooLarge", max=str(max_mb))
    if len(content) < 100:
        raise Refusal(400, "referenceRefusal.fileTooSmall")

    try:
        stored = await run_in_threadpool(
            store_reference_audio,
            ctx.db,
            ctx.audio_dir,
            user.id,
            ext,
            content,
            get_settings(),
            original_filename,
        )
    except ReferenceAudioQuotaExceeded as exc:
        raise Refusal(409, "referenceRefusal.quotaReached") from exc
    except ReferenceAudioStorageError as exc:
        raise Refusal(500, "referenceRefusal.storage") from exc

    return await run_in_threadpool(_stored_reference_response, ctx, user.id, stored.id)


def _stored_reference_response(
    ctx: AppContext, user_id: str, recording_id: str,
) -> ReferenceRecordingResponse:
    with ctx.db() as session:
        recording = get_owned_reference_recording(session, user_id, recording_id)
        return ReferenceRecordingResponse.from_orm(
            recording, ReferenceLinkCounts(versions=0, takes=0),
        )
