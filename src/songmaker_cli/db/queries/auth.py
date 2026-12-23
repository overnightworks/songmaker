"""Query functions for users, sessions, and the audit log."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from sqlalchemy import Row, select, update
from sqlalchemy.orm import Session, joinedload

from songmaker_cli.db.models import (
    AuditLog,
    ResourceEventCursor,
    User,
    UserSession,
)
from songmaker_cli.theme_types import ThemeChoice
from songmaker_cli.timestamps import utcnow

if TYPE_CHECKING:
    from pydantic import SecretStr
    from webauth.ports import AccountKind, AccountTheme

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


def create_session(
    session: Session,
    user_id: str,
    expires_at: datetime,
    refresh_token: SecretStr | None = None,
    id_token: SecretStr | None = None,
    account_language: str | None = None,
    account_theme: AccountTheme | None = None,
    *,
    session_id: str,
) -> UserSession:
    user_session = UserSession(
        id=session_id,
        user_id=user_id,
        expires_at=expires_at,
        stored_refresh_token=None if refresh_token is None else refresh_token.get_secret_value(),
        stored_id_token=None if id_token is None else id_token.get_secret_value(),
        account_language=account_language,
        stored_account_theme=account_theme,
    )
    session.add(user_session)
    session.flush()
    return user_session


def get_session_with_user(session: Session, session_id: str) -> UserSession | None:
    return (
        session.query(UserSession)
        .options(joinedload(UserSession.user))
        .filter_by(id=session_id)
        .first()
    )


def lock_session_row(session: Session, session_id: str) -> bool:
    """Hold an existing session row until the transaction ends, so a reference to it cannot dangle.

    ``FOR KEY SHARE`` blocks a concurrent delete but not the ``expires_at``
    renewal, which a stronger lock would hold behind the whole cover admission.
    """
    return (
        session.query(UserSession.id)
        .filter_by(id=session_id)
        .with_for_update(key_share=True, read=True)
        .first()
    ) is not None


def renew_session(
    session: Session,
    session_id: str,
    *,
    expires_at: datetime,
) -> bool:
    """Renew an existing row without recreating a revoked session."""
    rowcount = session.query(UserSession).filter_by(id=session_id).update({
        UserSession.expires_at: expires_at,
    })
    return rowcount == 1


def replace_session_refresh_token(
    session: Session,
    session_id: str,
    refresh_token: SecretStr,
) -> bool:
    """Store the rotated token on an existing row; a deleted session stays deleted."""
    rowcount = session.query(UserSession).filter_by(id=session_id).update({
        UserSession.stored_refresh_token: refresh_token.get_secret_value(),
    })
    return rowcount == 1


def replace_session_account_theme(
    session: Session,
    session_id: str,
    account_theme: AccountTheme | None,
) -> bool:
    """Store the theme on an existing row; a deleted session stays deleted."""
    rowcount = session.query(UserSession).filter_by(id=session_id).update({
        UserSession.stored_account_theme: account_theme,
    })
    return rowcount == 1


def delete_session(session: Session, session_id: str) -> None:
    user_session = session.query(UserSession).filter_by(id=session_id).first()
    if user_session:
        session.delete(user_session)
        session.flush()


def count_active_sessions(session: Session) -> int:
    now = utcnow()
    return session.query(UserSession).filter(UserSession.expires_at > now).count()


def delete_user_sessions(session: Session, user_id: str) -> int:
    """Delete all sessions for a user. Returns count deleted."""
    count = session.query(UserSession).filter_by(user_id=user_id).delete()
    session.flush()
    return count


def session_summary_rows(
    session: Session, user_id: str
) -> list[Row[tuple[datetime, datetime, str | None, str | None, bool, bool]]]:
    """The user's sessions, oldest first: instants, language, theme and which tokens are held.

    The token columns are read only as ``IS NOT NULL``, so no token value leaves the database.
    """
    return list(
        session.execute(
            select(
                UserSession.created_at,
                UserSession.expires_at,
                UserSession.account_language,
                UserSession.stored_account_theme.label("account_theme"),
                UserSession.stored_refresh_token.is_not(None).label("holds_refresh_token"),
                UserSession.stored_id_token.is_not(None).label("holds_id_token"),
            )
            .where(UserSession.user_id == user_id)
            .order_by(UserSession.created_at, UserSession.id),
        ),
    )


def delete_expired_sessions(session: Session) -> int:
    now = utcnow()
    count = session.query(UserSession).filter(UserSession.expires_at <= now).delete()
    session.flush()
    return count


def prune_overflow_sessions(session: Session, user_id: str, keep_newest: int) -> None:
    """Delete all but the user's ``keep_newest`` newest sessions; ``0`` keeps none."""
    kept = (
        session.query(UserSession.id)
        .filter_by(user_id=user_id)
        .order_by(UserSession.created_at.desc(), UserSession.id.desc())
        .limit(keep_newest)
        .subquery()
    )
    session.query(UserSession).filter(
        UserSession.user_id == user_id, UserSession.id.not_in(select(kept.c.id)),
    ).delete(synchronize_session=False)
    session.flush()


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

