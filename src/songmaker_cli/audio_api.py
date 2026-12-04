"""The signed-in person's own audio file endpoint."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import Response
from webauth.admission import AppRole
from webauth.ports import AuthenticatedUser

from songmaker_cli.agent.mcp import Exclusion, exclude_route
from songmaker_cli.app_context import AppContext, get_app_context
from songmaker_cli.audio_paths import is_plain_path_component
from songmaker_cli.auth_dependencies import get_current_user
from songmaker_cli.constants import AUDIO_FILE_NOT_FOUND
from songmaker_cli.stored_files import take_response

router = APIRouter()


@router.get(
    "/audio/{owner_id}/{filename}",
    responses={404: {"description": "Audio file not found"}},
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
def get_audio(
    owner_id: str,
    filename: str,
    request: Request,
    user: Annotated[AuthenticatedUser, Depends(get_current_user)],
    ctx: Annotated[AppContext, Depends(get_app_context)],
) -> Response:
    if user.role != AppRole.ADMIN and owner_id != user.id:
        raise HTTPException(404, AUDIO_FILE_NOT_FOUND)  # unread: media
    if not is_plain_path_component(filename):
        raise HTTPException(404, AUDIO_FILE_NOT_FOUND)  # unread: media

    return take_response(
        ctx, f"{owner_id}/{filename}", request.headers.get("range"), public=False,
    )
