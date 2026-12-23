"""The stored sessions a test arranges and reads, over an open database session.

A raw session id is what the browser's cookie holds. ``reference_of`` turns it into the key of
its stored session, which is what a job holds. ``store_session`` takes the raw id;
``read_session``, ``change_session`` and ``end_session`` take the key. No function reads a raw id
back from the store; ``a_session_id`` only mints one.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict, Unpack

from songmaker_cli.db.models import UserSession

if TYPE_CHECKING:
    from datetime import datetime

    from pydantic import SecretStr
    from sqlalchemy.orm import Query, Session, sessionmaker
    from webauth.ports import AccountTheme


@dataclass(frozen=True)
class StoredSession:
    key: str
    user_id: str
    created_at: datetime
    expires_at: datetime
    refresh_token: SecretStr | None
    id_token: SecretStr | None
    account_language: str | None
    account_theme: AccountTheme | None


class SessionChanges(TypedDict, total=False):
    created_at: datetime
    expires_at: datetime
    id_token: None
    account_language: str


_ATTRIBUTE_OF_CHANGE = {"id_token": "stored_id_token"}


def a_session_id() -> str:
    """An id for a test that stores a session itself; webauth mints the real ones at sign-in."""
    return f"session-{uuid.uuid4().hex}"


def reference_of(session_id: str) -> str:
    """The key of the session with this raw id: what a job holds and the other functions take."""
    return session_id


def store_session(
    session: Session,
    user_id: str,
    session_id: str,
    *,
    expires_at: datetime,
    created_at: datetime | None = None,
) -> None:
    row = UserSession(id=reference_of(session_id), user_id=user_id, expires_at=expires_at)
    if created_at is not None:
        row.created_at = created_at
    session.add(row)
    session.flush()


def read_session(session: Session, key: str) -> StoredSession | None:
    row = session.get(UserSession, key)
    return None if row is None else _as_stored_session(row)


def stored_sessions(session: Session, user_id: str | None = None) -> list[StoredSession]:
    """Every session, or those of ``user_id``."""
    return [_as_stored_session(row) for row in _session_rows(session, user_id)]


def sessions_in(factory: sessionmaker[Session]) -> list[StoredSession]:
    """Every session, read in a database session of its own."""
    with factory() as session:
        return stored_sessions(session)


def count_sessions(session: Session, user_id: str | None = None) -> int:
    return _session_rows(session, user_id).count()


def change_session(session: Session, key: str, **changes: Unpack[SessionChanges]) -> None:
    row = session.get(UserSession, key)
    for name, value in changes.items():
        setattr(row, _ATTRIBUTE_OF_CHANGE.get(name, name), value)
    session.flush()


def end_session(session: Session, key: str) -> None:
    session.query(UserSession).filter_by(id=key).delete()


def _session_rows(session: Session, user_id: str | None) -> Query[UserSession]:
    rows = session.query(UserSession)
    return rows if user_id is None else rows.filter_by(user_id=user_id)


def _as_stored_session(row: UserSession) -> StoredSession:
    return StoredSession(
        key=row.id,
        user_id=row.user_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        refresh_token=row.refresh_token,
        id_token=row.id_token,
        account_language=row.account_language,
        account_theme=row.account_theme,
    )
