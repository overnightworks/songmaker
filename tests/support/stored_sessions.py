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

from pydantic import SecretStr
from sqlalchemy import Select, delete, func, insert, select, update
from webauth.ports import AccountTheme
from webauth.postgres import stored_key

from songmaker_cli.db.models import sessions_table
from songmaker_cli.timestamps import utcnow

if TYPE_CHECKING:
    from datetime import datetime

    from sqlalchemy import Row
    from sqlalchemy.orm import Session, sessionmaker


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


def a_session_id() -> str:
    """An id for a test that stores a session itself; webauth mints the real ones at sign-in."""
    return f"session-{uuid.uuid4().hex}"


def reference_of(session_id: str) -> str:
    """The key of the session with this raw id: what a job holds and the other functions take."""
    return stored_key(session_id)


def store_session(
    session: Session,
    user_id: str,
    session_id: str,
    *,
    expires_at: datetime,
    created_at: datetime | None = None,
) -> None:
    session.flush()
    session.execute(insert(sessions_table).values(
        id_hash=reference_of(session_id),
        account_id=user_id,
        created_at=utcnow() if created_at is None else created_at,
        expires_at=expires_at,
    ))


def read_session(session: Session, key: str) -> StoredSession | None:
    row = session.execute(
        select(sessions_table).where(sessions_table.c.id_hash == key),
    ).one_or_none()
    return None if row is None else _as_stored_session(row)


def stored_sessions(session: Session, user_id: str | None = None) -> list[StoredSession]:
    """Every session, or those of ``user_id``."""
    rows = _of_user(select(sessions_table), user_id)
    return [_as_stored_session(row) for row in session.execute(rows)]


def sessions_in(factory: sessionmaker[Session]) -> list[StoredSession]:
    """Every session, read in a database session of its own."""
    with factory() as session:
        return stored_sessions(session)


def count_sessions(session: Session, user_id: str | None = None) -> int:
    rows = _of_user(select(func.count()).select_from(sessions_table), user_id)
    return session.execute(rows).scalar_one()


def change_session(session: Session, key: str, **changes: Unpack[SessionChanges]) -> None:
    session.execute(
        update(sessions_table).where(sessions_table.c.id_hash == key).values(**changes),
    )


def end_session(session: Session, key: str) -> None:
    session.execute(delete(sessions_table).where(sessions_table.c.id_hash == key))


def _of_user(rows: Select, user_id: str | None) -> Select:
    return rows if user_id is None else rows.where(sessions_table.c.account_id == user_id)


def _secret(token: str | None) -> SecretStr | None:
    return None if token is None else SecretStr(token)


def _as_stored_session(row: Row) -> StoredSession:
    return StoredSession(
        key=row.id_hash,
        user_id=row.account_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        refresh_token=_secret(row.refresh_token),
        id_token=_secret(row.id_token),
        account_language=row.account_language,
        account_theme=AccountTheme.read(row.account_theme),
    )
