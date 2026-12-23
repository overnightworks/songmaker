"""Public share file endpoints: covers and audio."""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import Response
from sqlalchemy.orm import Session

from songmaker_cli.agent.mcp import Exclusion, exclude_route
from songmaker_cli.app_context import AppContext, get_app_context, get_db_session
from songmaker_cli.constants import (
    COVER_NOT_FOUND,
    COVER_VARIANT_DETAIL,
    COVER_VERSION_QUERY,
    HTTP_NOT_FOUND,
)
from songmaker_cli.covers import (
    ALBUM_COVERS,
    PLAYLIST_COVERS,
    SONG_COVERS,
    CoverKind,
)
from songmaker_cli.db.models import Album, Playlist, Song
from songmaker_cli.db.queries.albums import get_album_by_slug
from songmaker_cli.db.queries.generations import get_presented_generation
from songmaker_cli.db.queries.playlists import get_playlist_by_slug
from songmaker_cli.db.queries.sharing import (
    shared_album_take_stored_path,
    shared_playlist_take_stored_path,
    shared_song_take_stored_path,
)
from songmaker_cli.db.queries.songs import get_song_by_slug
from songmaker_cli.shared_access import (
    NOT_FOUND_DETAIL,
    check_shared_rate_limit,
    entry_album,
    generation_id_of_shared_audio_name,
)
from songmaker_cli.stored_files import (
    cover_file_response,
    take_response,
)

router = APIRouter()


def _presented_audio_response(
    request: Request,
    db: Session,
    ctx: AppContext,
    slug: str,
    filename: str,
    stored_path_of_presented_take: Callable[[Session, str, str], str | None],
) -> Response:
    """Serve the take a public share presents under an audio name."""
    check_shared_rate_limit(request)
    generation_id = generation_id_of_shared_audio_name(filename)
    stored_filename = (
        stored_path_of_presented_take(db, slug, generation_id) if generation_id else None
    )
    if stored_filename is None:
        raise HTTPException(404, HTTP_NOT_FOUND)  # unread: share
    return take_response(ctx, stored_filename, request.headers.get("range"), public=True)


def _shared_cover_response(
    request: Request,
    resolve_entity: Callable[[], Album | Song | Playlist | None],
    ctx: AppContext,
    variant: str,
    version: str | None,
    kind: CoverKind = ALBUM_COVERS,
) -> Response:
    check_shared_rate_limit(request)
    entity = resolve_entity()
    if entity is None:
        raise HTTPException(404, NOT_FOUND_DETAIL)  # unread: share
    return cover_file_response(ctx, kind, entity, variant, version)


@router.get(
    "/shared/{slug}/cover",
    responses={404: {"description": "Shared album or cover not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_album_cover(
    slug: str,
    request: Request,
    variant: str = Query(COVER_VARIANT_DETAIL),
    v: str | None = Query(None, alias=COVER_VERSION_QUERY),
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    return _shared_cover_response(
        request, lambda: get_album_by_slug(db, slug), ctx, variant, v,
    )


@router.get(
    "/shared/{slug}/audio/{filename:path}",
    responses={404: {"description": "Shared audio file not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_audio(
    slug: str,
    filename: str,
    request: Request,
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    return _presented_audio_response(
        request, db, ctx, slug, filename, shared_album_take_stored_path,
    )


@router.get(
    "/shared/song/{slug}/album-cover",
    responses={404: {"description": "Shared song, album, or cover not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_song_album_cover(
    slug: str,
    request: Request,
    variant: str = Query(COVER_VARIANT_DETAIL),
    v: str | None = Query(None, alias=COVER_VERSION_QUERY),
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    def resolve_album() -> Album | None:
        song = get_song_by_slug(db, slug)
        return song.album if song else None

    return _shared_cover_response(request, resolve_album, ctx, variant, v)


@router.get(
    "/shared/song/{slug}/cover",
    responses={404: {"description": "Shared song or cover not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_song_cover(
    slug: str,
    request: Request,
    variant: str = Query(COVER_VARIANT_DETAIL),
    v: str | None = Query(None, alias=COVER_VERSION_QUERY),
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    return _shared_cover_response(
        request, lambda: get_song_by_slug(db, slug), ctx, variant, v, SONG_COVERS,
    )


@router.get(
    "/shared/song/{slug}/audio/{filename:path}",
    responses={404: {"description": "Shared audio file not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_song_audio(
    slug: str,
    filename: str,
    request: Request,
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    return _presented_audio_response(
        request, db, ctx, slug, filename, shared_song_take_stored_path,
    )


@router.get(
    "/shared/gen/{slug}/album-cover",
    responses={404: {"description": "Shared generation, album, or cover not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_generation_album_cover(
    slug: str,
    request: Request,
    variant: str = Query(COVER_VARIANT_DETAIL),
    v: str | None = Query(None, alias=COVER_VERSION_QUERY),
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    def resolve_album() -> Album | None:
        generation = get_presented_generation(db, slug)
        return generation.song.album if generation else None

    return _shared_cover_response(request, resolve_album, ctx, variant, v)


@router.get(
    "/shared/gen/{slug}/audio/{filename:path}",
    responses={404: {"description": "Shared audio file not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_gen_audio(
    slug: str,
    filename: str,
    request: Request,
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    check_shared_rate_limit(request)
    gen = get_presented_generation(db, slug)
    if not gen or generation_id_of_shared_audio_name(filename) != gen.id:
        raise HTTPException(404, HTTP_NOT_FOUND)  # unread: share
    return take_response(ctx, gen.mp3_path, request.headers.get("range"), public=True)


@router.get(
    "/shared/playlist/{slug}/cover",
    responses={404: {"description": "Shared playlist or cover not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_playlist_cover(
    slug: str,
    request: Request,
    variant: str = Query(COVER_VARIANT_DETAIL),
    v: str | None = Query(None, alias=COVER_VERSION_QUERY),
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    return _shared_cover_response(
        request, lambda: get_playlist_by_slug(db, slug), ctx, variant, v, PLAYLIST_COVERS,
    )


@router.get(
    "/shared/playlist/{slug}/album-cover/{album_id}",
    responses={404: {"description": "Shared playlist, album, or cover not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_playlist_album_cover(
    slug: str,
    album_id: str,
    request: Request,
    variant: str = Query(COVER_VARIANT_DETAIL),
    v: str | None = Query(None, alias=COVER_VERSION_QUERY),
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    def resolve_album() -> Album:
        playlist = get_playlist_by_slug(db, slug)
        if not playlist:
            raise HTTPException(404, NOT_FOUND_DETAIL)  # unread: share
        album = next((
            album
            for entry in playlist.entries
            if (album := entry_album(entry)) is not None and album.id == album_id
        ), None)
        if album is None:
            raise HTTPException(404, COVER_NOT_FOUND)  # unread: share
        return album

    return _shared_cover_response(request, resolve_album, ctx, variant, v)


@router.get(
    "/shared/playlist/{slug}/audio/{filename:path}",
    responses={404: {"description": "Shared audio file not found"}},
    openapi_extra=exclude_route(Exclusion.PUBLIC_VIEW),
)
def get_shared_playlist_audio(
    slug: str,
    filename: str,
    request: Request,
    db: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    return _presented_audio_response(
        request, db, ctx, slug, filename, shared_playlist_take_stored_path,
    )
