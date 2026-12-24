"""Query functions for users, sessions, and the audit log.

webauth's Postgres store reads and writes the sessions; what is here is what the app asks itself.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from webauth.postgres import live_session_clause

from songmaker_cli.db.models import (
    AuditLog,
    ResourceEventCursor,
    User,
    sessions_table,
)
from songmaker_cli.theme_types import ThemeChoice
from songmaker_cli.timestamps import utcnow

if TYPE_CHECKING:
    from webauth.config import SessionLifetime
    from webauth.ports import AccountKind

log = logging.getLogger(__name__)


# ── Users ─────────────────────────────────────────────────────────


def get_user_by_username(session: Session, username: str) -> User | None:
    """The first account showing ``username``; display names are not unique."""
    return session.query(User).filter_by(username=username).order_by(User.created_at).first()


def list_user_ids(session: Session) -> list[str]:
    return list(session.execute(select(User.id).order_by(User.id)).scalars())


def get_user(session: Session, user_id: str) -> User | None:
    return session.query(User).filter_by(id=user_id).first()


def require_user(session: Session, user_id: str) -> User:
    """The account ``user_id``; raises ``NoResultFound`` when it does not exist."""
    return session.execute(select(User).where(User.id == user_id)).scalar_one()


def get_user_theme(session: Session, user_id: str) -> ThemeChoice:
    return ThemeChoice(session.execute(select(User.theme).where(User.id == user_id)).scalar_one())


def set_user_theme(session: Session, user_id: str, theme: ThemeChoice) -> None:
    session.execute(update(User).where(User.id == user_id).values(theme=theme))
    session.flush()


def create_user(
    session: Session, user_id: str, username: str, role: str, kind: AccountKind,
) -> User:
    user = User(id=user_id, username=username, role=role, kind=kind)
    session.add(user)
    session.flush()
    session.add(ResourceEventCursor(user_id=user.id))
    session.flush()
    log.info("user.created", extra={"sub": user_id, "role": role, "kind": kind})
    return user


def _existing_user(session: Session, user_id: str) -> User:
    user = get_user(session, user_id)
    if not user:
        raise ValueError(f"User not found: {user_id}")
    return user


def set_user_role(session: Session, user_id: str, role: str) -> User:
    user = _existing_user(session, user_id)
    user.role = role
    session.flush()
    return user


def set_user_kind(session: Session, user_id: str, kind: AccountKind) -> User:
    user = _existing_user(session, user_id)
    user.kind = kind
    session.flush()
    return user


# ── Sessions ──────────────────────────────────────────────────────


def lock_session_row(session: Session, session_key: str) -> bool:
    """Hold an existing session row until the transaction ends, so a reference to it cannot dangle.

    ``FOR KEY SHARE`` blocks a concurrent delete but not the ``expires_at``
    renewal, which a stronger lock would hold behind the whole cover admission.
    """
    return session.execute(
        select(sessions_table.c.id_hash)
        .where(sessions_table.c.id_hash == session_key)
        .with_for_update(key_share=True, read=True),
    ).first() is not None


def count_active_sessions(session: Session, lifetime: SessionLifetime) -> int:
    """How many sessions the session gate admits now."""
    return session.execute(
        select(func.count()).select_from(sessions_table)
        .where(live_session_clause(sessions_table, utcnow(), lifetime)),
    ).scalar_one()


# ── Audit log ─────────────────────────────────────────────────────


def record_audit(
    session: Session,
    user_id: str | None,
    action: str,
    resource_type: str,
    resource_id: str = "",
    detail: str = "",
) -> AuditLog:
    entry = AuditLog(
        user_id=user_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        detail=detail,
    )
    session.add(entry)
    session.flush()
    return entry


def delete_audit_entries_before(session: Session, cutoff: datetime) -> int:
    deleted = session.query(AuditLog).filter(AuditLog.created_at < cutoff).delete(
        synchronize_session=False,
    )
    session.flush()
    return deleted

