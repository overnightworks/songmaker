"""Album API endpoints."""

from __future__ import annotations

import logging

from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError
from webauth.config import installed_web_auth_config
from webauth.dependencies import session_id_from_request
from webauth.ports import AuthenticatedUser

from songmaker_cli.agent.backend import TurnCaller, cover_admission
from songmaker_cli.agent.mcp import Exclusion, ToolEffect, agent_tool, exclude_route
from songmaker_cli.api_helpers import (
    Pagination,
    album_not_found,
    check_album_access,
    cover_file_response,
    owner_filter,
    page_has_more,
    parse_optional_search_query,
    raise_cover_refusal,
    unique_album_id,
)
from songmaker_cli.api_models import (
    AgentProblem,
    AlbumCreateRequest,
    AlbumResponse,
    AlbumUpdateRequest,
    CoverSuggestionRefusal,
    CoverSuggestionSelectionRequest,
    CoverSuggestionsResponse,
    JobResponse,
    LibrarySort,
    PaginatedResponse,
    ShareResponse,
    StatusResponse,
)
from songmaker_cli.api_models.cover_suggestions import (
    CoverSuggestionForbiddenBody,
    CoverSuggestionUnavailableBody,
)
from songmaker_cli.api_models.songs import ShareKind, UnplayableSongSummary, public_share_url
from songmaker_cli.app_context import AppContext, get_app_context, get_db_session
from songmaker_cli.audio_paths import AudioPathRejectedError
from songmaker_cli.auth_dependencies import get_current_user
from songmaker_cli.constants import (
    COVER_MAX_BYTES,
    COVER_VARIANT_DETAIL,
    COVER_VERSION_QUERY,
    AuditAction,
    ResourceType,
)
from songmaker_cli.cover_suggestions import (
    CoverSuggestionAlbumNotFoundError,
    CoverSuggestionAlreadyRunningError,
    CoverSuggestionRequestError,
    remove_cover_suggestion_files,
    request_cover_suggestions,
    resolve_suggestion_png,
)
from songmaker_cli.covers import (
    COVER_RESPONSE_HEADERS,
    CoverRejectedError,
    remove_album_cover_files,
    resolve_cover_file,
    write_album_cover,
)
from songmaker_cli.db.models import Album
from songmaker_cli.db.queries.albums import (
    album_ids_with_playable_take,
    archive_album,
    count_albums,
    count_picked_songs_by_album,
    count_songs_by_album,
    create_album,
    disable_album_sharing,
    enable_album_sharing,
    get_album,
    list_albums,
    restore_album,
    set_album_cover_key,
    soft_delete_album,
    unarchive_album,
    update_album,
)
from songmaker_cli.db.queries.auth import record_audit
from songmaker_cli.db.queries.cover_suggestions import (
    delete_named_cover_suggestions,
    get_album_cover_suggestion,
    list_album_cover_suggestions,
)
from songmaker_cli.db.queries.jobs import get_last_cover_job_for_album
from songmaker_cli.db.queries.sentinels import UNSET
from songmaker_cli.db.queries.sharing import songs_without_playable_take
from songmaker_cli.db.soft_delete import RestoreWindowExpiredError
from songmaker_cli.refusals import Refusal
from songmaker_cli.words import SOURCE_LANGUAGE, text

log = logging.getLogger(__name__)

router = APIRouter()


def _single_album_response(session: Session, album: Album) -> AlbumResponse:
    """Build an AlbumResponse for one album, fetching its counts fresh.

    Each aggregate call is scoped to a single-element id list -- the same
    aggregate query api_list_albums batches across a whole page, just
    invoked for one album instead of many.
    """
    picked_counts = count_picked_songs_by_album(session, [album.id])
    song_counts = count_songs_by_album(session, [album.id])
    playable_album_ids = album_ids_with_playable_take(session, [album.id])
    return AlbumResponse.from_orm(
        album,
        song_count=song_counts.get(album.id, 0),
        picked_count=picked_counts.get(album.id, 0),
        has_playable_take=album.id in playable_album_ids,
    )


@router.get(
    "/albums",
    description=(
        "List the person's own albums, one page at a time, with how many songs each "
        "holds. Filter by a search text q; offset and limit page through the result."
    ),
    openapi_extra=agent_tool(name="list_albums", effect=ToolEffect.READ_ONLY),
)
def api_list_albums(
    page: Pagination,
    q: str | None = Query(None),
    sort: LibrarySort | None = Query(None),
    archived: bool = Query(False),
    owned: bool = Query(False),
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> PaginatedResponse[AlbumResponse]:
    query = parse_optional_search_query(q)
    uid = owner_filter(user, require_owner=owned)
    total = count_albums(session, user_id=uid, q=query, archived=archived)
    albums = list_albums(
        session, user_id=uid, offset=page.offset, limit=page.limit,
        q=query, sort=sort, archived=archived,
    )
    picked_counts = count_picked_songs_by_album(session, [a.id for a in albums])
    song_counts = count_songs_by_album(session, [a.id for a in albums])
    playable_album_ids = album_ids_with_playable_take(session, [a.id for a in albums])
    items = [
        AlbumResponse.from_orm(
            a,
            song_count=song_counts.get(a.id, 0),
            picked_count=picked_counts.get(a.id, 0),
            has_playable_take=a.id in playable_album_ids,
        )
        for a in albums
    ]
    return PaginatedResponse(
        items=items,
        total=total, offset=page.offset, limit=page.limit,
        has_more=page_has_more(offset=page.offset, fetched=len(items), total=total),
    )


_GET_ALBUM_DESCRIPTION = (
    "Read one of the person's own albums with its title, artist, song count and share link "
    "if it is shared."
)


@router.get(
    "/albums/{album_id}",
    description=_GET_ALBUM_DESCRIPTION,
    openapi_extra=agent_tool(name="get_album", effect=ToolEffect.READ_ONLY),
)
def api_get_album(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> AlbumResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    return _single_album_response(session, album)


@router.post(
    "/albums",
    description=(
        "Create an album owned by the person. The title is required; the artist is "
        "optional. Songs are added with create_song."
    ),
    openapi_extra=agent_tool(name="create_album", effect=ToolEffect.SIDE_EFFECTING),
    responses={
        409: {"description": "Album ID already exists"},
        422: {"description": "Album title is required"},
    },
)
def api_create_album(
    data: AlbumCreateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> AlbumResponse:
    title = data.title.strip()
    if not title:
        raise Refusal(422, "albumRefusal.titleRequired")
    album_id = unique_album_id(session, title)
    try:
        album = create_album(
            session, album_id, title,
            artist=data.artist,
            created_by=user.id,
        )
        record_audit(session, user.id, AuditAction.CREATE, ResourceType.ALBUM, album_id)
        session.commit()
    except IntegrityError:
        session.rollback()
        raise Refusal(409, "albumRefusal.idConflict", title=title)
    return AlbumResponse.from_orm(album, song_count=0, picked_count=0)


@router.put(
    "/albums/{album_id}",
    description="Change an own album's title, subtitle or year; a field left out stays as it is.",
    responses={
        404: {"description": text(SOURCE_LANGUAGE, "albumRefusal.notFound")},
        422: {"description": "Album title is required"},
    },
    openapi_extra=agent_tool(name="update_album", effect=ToolEffect.SIDE_EFFECTING),
)
def api_update_album(
    album_id: str, req: AlbumUpdateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> AlbumResponse:
    """Update album title, subtitle, and/or year.

    Each field is independently optional: a field absent from the request
    body is left unchanged, letting the header commit one edited field at a
    time (as EditableTitle already does for title). A request with no
    fields at all is a no-op -- no audit row, no commit.
    """
    album = get_album(session, album_id)
    check_album_access(album, user)
    fields_set = req.model_fields_set
    if not fields_set:
        return _single_album_response(session, album)

    title: str | None = None
    if "title" in fields_set:
        title = req.title.strip() if req.title else ""
        if not title:
            raise Refusal(422, "albumRefusal.titleRequired")

    subtitle = (req.subtitle or "").strip() if "subtitle" in fields_set else UNSET
    if "year" in fields_set:
        year = str(req.year) if req.year is not None else ""
    else:
        year = UNSET

    try:
        album = update_album(session, album_id, title=title, subtitle=subtitle, year=year)
    except ValueError:
        raise Refusal(404, "albumRefusal.notFound")
    record_audit(session, user.id, AuditAction.UPDATE, ResourceType.ALBUM, album_id)
    session.commit()
    return _single_album_response(session, album)


_DELETE_ALBUM_DESCRIPTION = (
    "Move one of the person's own albums and its songs to the trash. "
    "The album can be restored within the restore window; after it the album is gone."
)


@router.delete(
    "/albums/{album_id}",
    description=_DELETE_ALBUM_DESCRIPTION,
    openapi_extra=agent_tool(name="delete_album", effect=ToolEffect.SIDE_EFFECTING),
)
def api_delete_album(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> StatusResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    soft_delete_album(session, album_id)
    record_audit(session, user.id, AuditAction.DELETE, ResourceType.ALBUM, album_id)
    session.commit()
    return StatusResponse()


_RESTORE_ALBUM_DESCRIPTION = (
    "Bring one of the person's own deleted albums back, within the restore window."
)


@router.post(
    "/albums/{album_id}/restore",
    description=_RESTORE_ALBUM_DESCRIPTION,
    openapi_extra=agent_tool(name="restore_album", effect=ToolEffect.SIDE_EFFECTING),
    responses={410: {"description": "Album restore window has expired"}},
)
def api_restore_album(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> AlbumResponse:
    album = get_album(session, album_id, include_deleted_rows=True)
    check_album_access(album, user)
    try:
        restored = restore_album(session, album_id)
    except RestoreWindowExpiredError as exc:
        raise Refusal(
            410, "albumRefusal.restoreWindowPassed",
            id=exc.row_id, days=str(exc.days_ago), window=str(exc.window_days),
        ) from exc
    record_audit(session, user.id, AuditAction.RESTORE, ResourceType.ALBUM, album_id)
    session.commit()
    return _single_album_response(session, restored)


_ARCHIVE_ALBUM_DESCRIPTION = (
    "Hide one of the person's own albums from the default library, search and mix. Songs and "
    "share links stay; unarchive_album undoes it."
)


@router.post(
    "/albums/{album_id}/archive",
    description=_ARCHIVE_ALBUM_DESCRIPTION,
    openapi_extra=agent_tool(name="archive_album", effect=ToolEffect.SIDE_EFFECTING),
)
def api_archive_album(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> AlbumResponse:
    """Hide the album from the default library, search, and mix/pool.

    A visibility flag, not a soft-delete: songs and any existing share
    links stay intact (see get_album_by_slug) and the album remains
    reachable directly by ID until unarchive_album reverses it.
    """
    album = get_album(session, album_id)
    check_album_access(album, user)
    album = archive_album(session, album_id)
    record_audit(session, user.id, AuditAction.ARCHIVE, ResourceType.ALBUM, album_id)
    session.commit()
    return _single_album_response(session, album)


_UNARCHIVE_ALBUM_DESCRIPTION = "Show one of the person's own archived albums in the library again."


@router.post(
    "/albums/{album_id}/unarchive",
    description=_UNARCHIVE_ALBUM_DESCRIPTION,
    openapi_extra=agent_tool(name="unarchive_album", effect=ToolEffect.SIDE_EFFECTING),
)
def api_unarchive_album(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> AlbumResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    album = unarchive_album(session, album_id)
    record_audit(session, user.id, AuditAction.UNARCHIVE, ResourceType.ALBUM, album_id)
    session.commit()
    return _single_album_response(session, album)


@router.post("/albums/{album_id}/share", openapi_extra=exclude_route(Exclusion.SHARING))
def api_share_album(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> ShareResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    try:
        album = enable_album_sharing(session, album_id)
    except ValueError as exc:
        raise album_not_found() from exc
    missing = songs_without_playable_take(session, album_id)
    record_audit(session, user.id, AuditAction.SHARE, ResourceType.ALBUM, album_id)
    share_url = public_share_url(ShareKind.ALBUM, album.share_slug)
    session.commit()
    try:
        share_slug = album.share_slug
    except ObjectDeletedError as exc:
        raise album_not_found() from exc
    return ShareResponse(
        share_url=share_url,
        share_slug=share_slug,
        songs_without_playable_take=[
            UnplayableSongSummary(id=song.id, title=song.title) for song in missing
        ],
    )


_UNSHARE_ALBUM_DESCRIPTION = (
    "End the share of one of the person's own albums. "
    "Its public link stops working for good, and sharing the album again makes a new link."
)


@router.delete(
    "/albums/{album_id}/share",
    description=_UNSHARE_ALBUM_DESCRIPTION,
    openapi_extra=agent_tool(name="unshare_album", effect=ToolEffect.SIDE_EFFECTING),
)
def api_unshare_album(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> StatusResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    try:
        disable_album_sharing(session, album_id)
    except ValueError as exc:
        raise album_not_found() from exc
    record_audit(session, user.id, AuditAction.UNSHARE, ResourceType.ALBUM, album_id)
    session.commit()
    return StatusResponse()

@router.get(
    "/albums/{album_id}/cover",
    responses={404: {"description": "Album or cover not found"}},
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
async def api_get_album_cover(
    album_id: str,
    variant: str = Query(COVER_VARIANT_DETAIL),
    v: str | None = Query(None, alias=COVER_VERSION_QUERY),
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> FileResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    return cover_file_response(resolve_cover_file, ctx.audio_dir, album, variant, v)


@router.post("/albums/{album_id}/cover", openapi_extra=exclude_route(Exclusion.BROWSER_ONLY))
async def api_upload_album_cover(
    album_id: str,
    file: UploadFile,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> AlbumResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    payload = await file.read(COVER_MAX_BYTES + 1)
    try:
        cover_key = write_album_cover(ctx.audio_dir, album.id, payload)
    except CoverRejectedError as exc:
        raise_cover_refusal(exc)
    album = set_album_cover_key(session, album.id, cover_key)
    record_audit(session, user.id, AuditAction.UPDATE, ResourceType.ALBUM, album.id)
    session.commit()
    return _single_album_response(session, album)


@router.post(
    "/albums/{album_id}/cover-suggestions",
    responses={
        401: {"description": "The asking session has ended"},
        403: {
            "description": "A browser login is needed, or the account may not suggest covers",
            "model": CoverSuggestionForbiddenBody,
        },
        404: {"description": text(SOURCE_LANGUAGE, "albumRefusal.notFound")},
        409: {"description": "Cover suggestions are already running"},
        503: {
            "description": "Cover suggestions are unavailable",
            "model": CoverSuggestionUnavailableBody,
        },
    },
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
def api_create_cover_suggestions(
    album_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> JobResponse:
    session.commit()
    session_id = session_id_from_request(request, installed_web_auth_config(request.app))
    if session_id is None:
        raise Refusal(403, "coverSuggestionRefusal.browserLogin")
    # The route is sync, so its database work stays off the event loop; the library's call is async.
    refusal = from_thread.run(cover_admission, TurnCaller(request.app, session_id, user))
    if refusal is not None:
        raise HTTPException(  # unread: token
            503 if refusal.problem is AgentProblem.UNAVAILABLE else 403,
            CoverSuggestionRefusal(problem=refusal.problem).model_dump(),
        )
    try:
        job = request_cover_suggestions(session, album_id, user, session_id=session_id)
        record_audit(session, user.id, AuditAction.GENERATE, ResourceType.ALBUM, job.album_id)
        session.commit()
    except CoverSuggestionAlreadyRunningError as exc:
        session.rollback()
        raise Refusal(409, "coverSuggestionRefusal.alreadyRunning") from exc
    except CoverSuggestionAlbumNotFoundError as exc:
        session.rollback()
        raise Refusal(404, "albumRefusal.notFound") from exc
    except CoverSuggestionRequestError as exc:
        session.rollback()
        raise HTTPException(exc.status_code, str(exc)) from exc  # unread: session
    return JobResponse.from_orm(job)


_LIST_COVER_SUGGESTIONS_DESCRIPTION = (
    "List the cover suggestions already made for one of the person's own albums."
)


@router.get(
    "/albums/{album_id}/cover-suggestions",
    description=_LIST_COVER_SUGGESTIONS_DESCRIPTION,
    openapi_extra=agent_tool(name="list_cover_suggestions", effect=ToolEffect.READ_ONLY),
)
def api_list_cover_suggestions(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> CoverSuggestionsResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    return CoverSuggestionsResponse.from_orm(
        job=get_last_cover_job_for_album(session, album.id),
        suggestions=list_album_cover_suggestions(session, album.id),
    )


def cover_suggestion_not_found() -> Refusal:
    return Refusal(404, "coverSuggestionRefusal.notFound")


@router.get(
    "/albums/{album_id}/cover-suggestions/{suggestion_id}",
    responses={404: {"description": "Album or cover suggestion not found"}},
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
def api_get_cover_suggestion(
    album_id: str,
    suggestion_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> FileResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    suggestion = get_album_cover_suggestion(session, album.id, suggestion_id)
    if suggestion is None:
        raise cover_suggestion_not_found()
    try:
        path = resolve_suggestion_png(ctx.audio_dir, album.id, suggestion.id, suggestion.png_path)
    except (FileNotFoundError, AudioPathRejectedError):
        raise cover_suggestion_not_found() from None
    return FileResponse(path, media_type="image/png", headers=COVER_RESPONSE_HEADERS)


@router.put(
    "/albums/{album_id}/cover",
    responses={
        404: {"description": "Album or cover suggestion not found"},
        413: {"description": text(SOURCE_LANGUAGE, "coverRefusal.tooLarge")},
        422: {"description": "Cover suggestion cannot be used"},
    },
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
def api_select_album_cover_suggestion(
    album_id: str,
    data: CoverSuggestionSelectionRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> AlbumResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    suggestion = get_album_cover_suggestion(session, album.id, data.suggestion_id)
    if suggestion is None:
        raise cover_suggestion_not_found()
    try:
        payload = resolve_suggestion_png(
            ctx.audio_dir, album.id, suggestion.id, suggestion.png_path,
        ).read_bytes()
        cover_key = write_album_cover(
            ctx.audio_dir, album.id, payload, ai_generated=True,
        )
    except (FileNotFoundError, AudioPathRejectedError):
        raise cover_suggestion_not_found() from None
    except CoverRejectedError as exc:
        raise_cover_refusal(exc)
    album = set_album_cover_key(session, album.id, cover_key)
    record_audit(session, user.id, AuditAction.UPDATE, ResourceType.ALBUM, album.id)
    session.commit()
    return _single_album_response(session, album)


@router.delete(
    "/albums/{album_id}/cover-suggestions",
    responses={422: {"description": "Nothing named to discard"}},
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
def api_delete_cover_suggestions(
    album_id: str,
    suggestion_id: list[str] = Query(default_factory=list),
    job_id: list[str] = Query(default_factory=list),
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> StatusResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    # A discard names what it releases, so a suggestion asked for after it --
    # on this device or another -- is never deleted with it.
    if not suggestion_id and not job_id:
        raise Refusal(422, "coverSuggestionRefusal.nothingNamed")
    paths = delete_named_cover_suggestions(session, album.id, suggestion_id, job_id)
    session.commit()
    remove_cover_suggestion_files(ctx.audio_dir, paths)
    return StatusResponse()


@router.delete("/albums/{album_id}/cover", openapi_extra=exclude_route(Exclusion.FINAL_DELETION))
def api_delete_album_cover(
    album_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> AlbumResponse:
    album = get_album(session, album_id)
    check_album_access(album, user)
    album = set_album_cover_key(session, album.id, None)
    record_audit(session, user.id, AuditAction.UPDATE, ResourceType.ALBUM, album.id)
    session.commit()
    remove_album_cover_files(ctx.audio_dir, album.id)
    return _single_album_response(session, album)
