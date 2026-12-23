"""songmaker's implementations of the `webauth` store ports.

The account store and the audit sink wrap the query functions of `db/queries/auth.py` and carry
their caller's session; neither commits. The sessions are webauth's own Postgres store, and the
transactions here are the ones it runs in: each opens a database session, hands its connection to
the store and commits on a clean exit.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING

from webauth.ports import (
    AccountEventKind,
    AuditSink,
    SignInStores,
    SubjectUserStore,
)
from webauth.postgres import (
    PostgresSessionStore,
    PostgresStoredKeySessions,
    database_errors_as_store_errors,
    sign_in_entry,
)

from songmaker_cli.constants import AuditAction, ResourceType
from songmaker_cli.db.advisory_locks import AdvisoryLock
from songmaker_cli.db.models import USERNAME_MAX_LENGTH, sessions_table
from songmaker_cli.db.queries.auth import (
    create_user,
    get_user,
    record_audit,
    set_user_kind,
    set_user_role,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session, sessionmaker
    from webauth.ports import AccountEvent, AccountKind

    from songmaker_cli.db.models import User


@dataclass(frozen=True)
class DatabaseSubjectUserStore(SubjectUserStore):
    """Accounts keyed by the issuer's subject; the account id is that subject."""

    session: Session

    def get(self, user_id: str) -> User | None:
        return get_user(self.session, user_id)

    def create_for_subject(
        self, subject: str, username: str, role: str, kind: AccountKind,
    ) -> User:
        """The username is display text and may be longer than the column holds."""
        return create_user(self.session, subject, username[:USERNAME_MAX_LENGTH], role, kind)

    def set_role(self, user_id: str, role: str) -> User:
        return set_user_role(self.session, user_id, role)

    def set_kind(self, user_id: str, kind: AccountKind) -> User:
        return set_user_kind(self.session, user_id, kind)


@contextmanager
def _rows_in_a_transaction[Rows: (PostgresSessionStore, PostgresStoredKeySessions)](
    factory: sessionmaker[Session], rows: type[Rows],
) -> Iterator[Rows]:
    with database_errors_as_store_errors(), factory.begin() as session:
        yield rows(session.connection(), DatabaseSubjectUserStore(session), sessions_table)


@dataclass(frozen=True)
class DatabaseSessionTransaction:
    """The short transaction webauth wraps around its session-store calls.

    Each entry opens its own database session and commits on a clean exit; an exception rolls it
    back. A rotated refresh token is therefore durable before the library hands out a token. A
    database that cannot be reached raises webauth's `StoreUnavailableError` from the entry, the
    store calls and the commit; every other database error raises its `SessionStoreError`.
    """

    factory: sessionmaker[Session]

    def __call__(self) -> AbstractContextManager[PostgresSessionStore]:
        return _rows_in_a_transaction(self.factory, PostgresSessionStore)


@dataclass(frozen=True)
class DatabaseStoredKeyTransaction:
    """`DatabaseSessionTransaction` for work that holds a session's stored key and no id.

    It reads the groups of the session that asked: for a co-writer turn, a click check and a
    cover job.
    """

    factory: sessionmaker[Session]

    def __call__(self) -> AbstractContextManager[PostgresStoredKeySessions]:
        return _rows_in_a_transaction(self.factory, PostgresStoredKeySessions)


@dataclass(frozen=True)
class DatabaseAuditSink(AuditSink):
    session: Session

    def account_event(self, event: AccountEvent) -> None:
        detail = f"role={event.role}"
        match event.kind:
            case AccountEventKind.USER_CREATED:
                action = AuditAction.CREATE
            case AccountEventKind.ROLE_CHANGED:
                action = AuditAction.UPDATE
            case AccountEventKind.KIND_CHANGED:
                action = AuditAction.UPDATE
                detail = f"kind={event.previous_account_kind}->{event.account_kind}"
            case AccountEventKind.BACKCHANNEL_LOGOUT:
                record_audit(
                    self.session, event.actor_id, AuditAction.DELETE, ResourceType.SESSION,
                    event.subject_id, "back-channel logout",
                )
                return
            case _:
                raise ValueError(f"Unsupported account event: {event.kind}")
        record_audit(
            self.session, event.actor_id, action, ResourceType.USER, event.subject_id, detail,
        )


@dataclass(frozen=True)
class DatabaseSignInTransaction:
    """The serialized context around one sign-in entry.

    Each entry opens its own database session and takes the user-management lock; a clean exit
    commits; an exception rolls back, so a failed entry (a deletion followed by a failing audit
    write) persists nothing. Accounts, session and audit write over the one connection, and the
    audit lines are written as the last step before the commit. A database that cannot be reached
    raises webauth's `StoreUnavailableError` from the entry, the store calls and the commit; every
    other database error raises its `SessionStoreError`.
    """

    factory: sessionmaker[Session]

    @contextmanager
    def __call__(self) -> Iterator[SignInStores]:
        with database_errors_as_store_errors(), self.factory.begin() as session, sign_in_entry(
            session.connection(),
            advisory_lock_key=int(AdvisoryLock.USER_MANAGEMENT),
            accounts=DatabaseSubjectUserStore(session),
            audit=DatabaseAuditSink(session),
            sessions_table=sessions_table,
        ) as stores:
            yield stores
