"""songmaker's names for the library's auth dependencies.

The session gate (`request_policies.build_session_gate`) decides before routing whether a request
needs a session, and `current_user` returns the account the gate admitted; only a path the gate
opens leaves it to decide by itself, which no route that reads the person is. A stream endpoint
calls it directly, before it opens the session its stream reads from, because a yield dependency
would hold a pooled connection for the whole stream.
"""

from __future__ import annotations

from fastapi import Depends, Request
from webauth.config import installed_web_auth_config
from webauth.dependencies import admin_user, current_user, session_id_from_request
from webauth.middleware import is_resource_admission
from webauth.ports import AuthenticatedUser
from webauth.postgres import stored_key

from songmaker_cli.refusals import Refusal

get_current_user = current_user
require_admin = admin_user


def asking_session_key(request: Request) -> str | None:
    """The key the asking browser session's row is found by; None without a session cookie."""
    session_id = session_id_from_request(request, installed_web_auth_config(request.app))
    return None if session_id is None else stored_key(session_id)


def require_sharing_caller(
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> AuthenticatedUser:
    """Refuse a person's own agent a public share; a session, a hal token and an agent pass."""
    if is_resource_admission(request) and user.agent is None:
        raise Refusal(403, "shareRefusal.personsAgent")
    return user
