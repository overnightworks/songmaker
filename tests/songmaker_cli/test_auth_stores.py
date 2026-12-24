"""The account store, the audit sink and the transactions webauth runs songmaker's stores in."""

from __future__ import annotations

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.orm import sessionmaker
from support.stored_sessions import a_session_id, reference_of, stored_sessions
from webauth.ports import (
    AccountEvent,
    AccountEventKind,
    AccountKind,
    AuditSink,
    StoreUnavailableError,
    SubjectUserStore,
)
from webauth.postgres import SessionStoreError
from webauth.sessions import new_session_id

from songmaker_cli.auth_stores import (
    DatabaseAuditSink,
    DatabaseSessionTransaction,
    DatabaseSignInTransaction,
    DatabaseStoredKeyTransaction,
    DatabaseSubjectUserStore,
)
from songmaker_cli.constants import AuditAction, ResourceType
from songmaker_cli.db.engine import connect_db
from songmaker_cli.db.models import AuditLog, ResourceEventCursor, User

pytestmark = pytest.mark.integration


_SUBJECT = "7b3f0c1e-5d2a-4c88-9e51-0a1b2c3d4e5f"


@pytest.fixture
def session(pg_factory):
    with pg_factory() as db:
        yield db


@pytest.fixture
def production_factory_on(postgresql_url):
    """Builds session factories through the production engine setup.

    Every engine is disposed before the database's reset.
    """
    built = []

    def build(url):
        factory = connect_db(url)
        built.append(factory)
        return factory

    yield build
    for factory in built:
        factory.kw["bind"].dispose()


@pytest.fixture
def production_factory(production_factory_on, postgresql_url):
    return production_factory_on(postgresql_url)


@pytest.fixture
def accounts(session) -> SubjectUserStore:
    return DatabaseSubjectUserStore(session)


@pytest.fixture
def audit(session) -> AuditSink:
    return DatabaseAuditSink(session)


def _later(hours: int = 1) -> datetime:
    return datetime.now(timezone.utc) + timedelta(hours=hours)


def test_an_account_created_for_a_subject_has_the_subject_as_its_id(accounts, session) -> None:
    account = accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    session.commit()

    assert (account.id, account.username, account.role) == (_SUBJECT, "nina", "user")
    assert session.get(ResourceEventCursor, _SUBJECT) is not None


def test_two_accounts_may_show_the_same_username(accounts) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)

    other = accounts.create_for_subject("another-subject", "nina", "user", AccountKind.PERSON)

    assert other.username == "nina"


@pytest.mark.parametrize("lookalike", [_SUBJECT.upper(), f"{_SUBJECT} ", f" {_SUBJECT}"])
def test_an_account_is_found_by_its_exact_id_only(accounts, session, lookalike: str) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    session.commit()

    assert accounts.get(_SUBJECT) is not None
    assert accounts.get(lookalike) is None


def test_changing_a_role_returns_the_account_and_stays_in_the_callers_transaction(
    accounts, session,
) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    session.commit()

    assert accounts.set_role(_SUBJECT, "admin").role == "admin"
    session.rollback()

    assert accounts.get(_SUBJECT).role == "user"


def test_changing_the_role_of_an_unknown_account_raises(accounts) -> None:
    with pytest.raises(ValueError, match="User not found"):
        accounts.set_role("nobody", "admin")


@pytest.mark.parametrize("kind", list(AccountKind))
def test_an_account_stores_the_kind_it_is_created_with(accounts, session, kind) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", kind)
    session.commit()
    session.expire_all()

    assert accounts.get(_SUBJECT).kind == kind


def test_changing_a_kind_returns_the_account_and_stays_in_the_callers_transaction(
    accounts, session,
) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    session.commit()

    assert accounts.set_kind(_SUBJECT, AccountKind.AGENT).kind == AccountKind.AGENT
    session.rollback()

    assert accounts.get(_SUBJECT).kind == AccountKind.PERSON


def test_changing_the_kind_of_an_unknown_account_raises(accounts) -> None:
    with pytest.raises(ValueError, match="User not found"):
        accounts.set_kind("nobody", AccountKind.AGENT)


def _create_a_session(stores, session_id: str) -> None:
    stores.sessions.create(
        _SUBJECT, session_id=session_id, now=_later(0), expires_at=_later(),
        refresh_token=SecretStr("rt-in-a-refused-sign-in"),
        id_token=SecretStr("fake-id-token-in-a-refused-sign-in"),
        account_language=None, account_theme=None,
    )


def _store_the_same_id_twice(stores, session_id: str) -> None:
    _create_a_session(stores, session_id)
    _create_a_session(stores, session_id)


def _fail_the_audit_write(stores, session_id: str) -> None:
    """The line names an actor no account has, which the database refuses."""
    _create_a_session(stores, session_id)
    stores.audit.account_event(AccountEvent(
        kind=AccountEventKind.USER_CREATED, actor_id="no-such-account", subject_id=_SUBJECT,
        role="user",
    ))


def _sign_in_up_to_the_failure(pg_factory, fail, session_id: str) -> None:
    with DatabaseSignInTransaction(pg_factory)() as stores:
        stores.accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
        fail(stores, session_id)


@pytest.mark.parametrize(
    "fail",
    [
        pytest.param(_store_the_same_id_twice, id="a session insert"),
        pytest.param(_fail_the_audit_write, id="the audit write"),
    ],
)
def test_a_sign_in_that_fails_keeps_nothing_and_names_no_id_key_or_token(pg_factory, fail) -> None:
    session_id = new_session_id()

    with pytest.raises(SessionStoreError) as failure:
        _sign_in_up_to_the_failure(pg_factory, fail, session_id)

    formatted = "".join(traceback.format_exception(failure.value))
    secrets = (session_id, reference_of(session_id), "rt-in-a-refused-sign-in",
               "fake-id-token-in-a-refused-sign-in")
    assert [secret for secret in secrets if secret in formatted] == []
    with pg_factory() as session:
        assert (session.query(User).count(), stored_sessions(session)) == (0, [])
        assert session.query(AuditLog).count() == 0


@pytest.mark.parametrize(
    ("kind", "action"),
    [
        (AccountEventKind.USER_CREATED, AuditAction.CREATE),
        (AccountEventKind.ROLE_CHANGED, AuditAction.UPDATE),
    ],
)
def test_account_events_become_audit_lines_without_a_person_behind_them(
    accounts, audit, session, kind: AccountEventKind, action: AuditAction,
) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    session.commit()

    audit.account_event(AccountEvent(kind=kind, actor_id=None, subject_id=_SUBJECT, role="admin"))

    entry = session.query(AuditLog).one()
    assert (entry.user_id, entry.action, entry.resource_type, entry.resource_id, entry.detail) == (
        None, action, ResourceType.USER, _SUBJECT, "role=admin",
    )
    session.rollback()
    assert session.query(AuditLog).count() == 0


def test_an_account_event_of_an_unknown_kind_raises_and_writes_no_audit_line(
    audit, session,
) -> None:
    event = AccountEvent(
        kind="kind-a-newer-library-adds", actor_id=None, subject_id=_SUBJECT, role="user",
    )

    with pytest.raises(ValueError):
        audit.account_event(event)

    assert session.query(AuditLog).count() == 0


@dataclass(frozen=True)
class _StoredRows:
    """Everything the auth stores can write, as the database holds it."""

    users: frozenset[str]
    audit_entries: frozenset[str]

    @classmethod
    def of(cls, session) -> _StoredRows:
        return cls(
            users=frozenset(row.id for row in session.query(User).all()),
            audit_entries=frozenset(row.id for row in session.query(AuditLog).all()),
        )


def test_a_kind_change_becomes_an_update_line_naming_both_kinds(audit, session) -> None:
    DatabaseSubjectUserStore(session).create_for_subject(
        _SUBJECT, "nina", "user", AccountKind.AGENT,
    )

    audit.account_event(AccountEvent(
        kind=AccountEventKind.KIND_CHANGED, actor_id=None, subject_id=_SUBJECT, role="user",
        account_kind=AccountKind.AGENT, previous_account_kind=AccountKind.PERSON,
    ))

    entry = session.query(AuditLog).one()
    assert (entry.user_id, entry.action, entry.resource_type, entry.resource_id, entry.detail) == (
        None, AuditAction.UPDATE, ResourceType.USER, _SUBJECT, "kind=person->agent",
    )


@pytest.mark.parametrize(
    "write",
    [
        pytest.param(
            lambda s: DatabaseSubjectUserStore(s).create_for_subject(
                "rob-subject", "rob", "user", AccountKind.PERSON,
            ),
            id="creating an account",
        ),
        pytest.param(
            lambda s: DatabaseAuditSink(s).account_event(AccountEvent(
                kind=AccountEventKind.USER_CREATED, actor_id=None, subject_id=_SUBJECT, role="user",
            )),
            id="auditing an account event",
        ),
    ],
)
def test_no_store_write_survives_the_endpoints_rollback(session, write) -> None:
    """The endpoint owns the transaction. A request that fails after the auth
    machinery wrote must leave the database exactly as it found it."""
    DatabaseSubjectUserStore(session).create_for_subject(
        _SUBJECT, "nina", "user", AccountKind.PERSON,
    )
    session.commit()
    before = _StoredRows.of(session)

    write(session)

    assert _StoredRows.of(session) != before
    session.rollback()
    assert _StoredRows.of(session) == before


@pytest.fixture
def unreachable_factory(production_factory_on, postgresql_url, refused_port):
    return production_factory_on(postgresql_url.set(host="127.0.0.1", port=refused_port))


def _load_in(transaction) -> None:
    with transaction() as sessions:
        sessions.load(a_session_id())


def _enter_the_sign_in_transaction(factory) -> None:
    with DatabaseSignInTransaction(factory)():
        pass


@pytest.mark.parametrize(
    "use",
    [
        pytest.param(
            lambda factory: _load_in(DatabaseSessionTransaction(factory)),
            id="a store call of the session transaction",
        ),
        pytest.param(
            lambda factory: _load_in(DatabaseStoredKeyTransaction(factory)),
            id="a store call of the stored-key transaction",
        ),
        pytest.param(_enter_the_sign_in_transaction, id="entering the sign-in transaction"),
    ],
)
def test_an_unreachable_database_raises_store_unavailable(unreachable_factory, use) -> None:
    with pytest.raises(StoreUnavailableError):
        use(unreachable_factory)


def _store_call_after_the_loss(sessions) -> None:
    sessions.load(a_session_id())


def _nothing_after_the_loss(sessions) -> None:
    """The block ends, so the commit meets the lost connection."""


def _lose_the_connection_in(pg_factory, transaction_on, sessions_of, after_the_loss) -> None:
    with transaction_on(pg_factory)() as opened:
        sessions = sessions_of(opened)
        sessions.load(a_session_id())
        with pg_factory() as other:
            other.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = current_database() AND pid <> pg_backend_pid()",
            ))
        after_the_loss(sessions)


@pytest.mark.parametrize(
    "after_the_loss",
    [
        pytest.param(_store_call_after_the_loss, id="a store call"),
        pytest.param(_nothing_after_the_loss, id="the commit"),
    ],
)
@pytest.mark.parametrize(
    "transaction_on, sessions_of",
    [
        pytest.param(
            DatabaseSessionTransaction, lambda opened: opened, id="session transaction",
        ),
        pytest.param(
            DatabaseSignInTransaction, lambda opened: opened.sessions, id="sign-in transaction",
        ),
    ],
)
def test_a_connection_lost_inside_a_transaction_raises_store_unavailable(
    pg_factory, transaction_on, sessions_of, after_the_loss,
) -> None:
    with pytest.raises(StoreUnavailableError):
        _lose_the_connection_in(pg_factory, transaction_on, sessions_of, after_the_loss)


def _touch_after_a_concurrent_touch(pg_factory, session_id) -> None:
    repeatable_read = sessionmaker(
        pg_factory.kw["bind"].execution_options(isolation_level="REPEATABLE READ"),
    )
    with DatabaseSessionTransaction(repeatable_read)() as sessions:
        sessions.load(session_id)
        with DatabaseSessionTransaction(pg_factory)() as concurrent:
            concurrent.touch(session_id, expires_at=_later(2))
        sessions.touch(session_id, expires_at=_later(3))


def _store_two_sessions(pg_factory) -> tuple[str, str]:
    first, second = a_session_id(), a_session_id()
    with DatabaseSignInTransaction(pg_factory)() as stores:
        stores.accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
        for session_id in (first, second):
            stores.sessions.create(
                _SUBJECT, session_id=session_id, now=_later(0), expires_at=_later(),
                refresh_token=None, id_token=None, account_language=None, account_theme=None,
            )
    return first, second


def _fail_with_a_serialization_failure(pg_factory, first, second) -> None:
    _touch_after_a_concurrent_touch(pg_factory, first)


def _fail_with_a_deadlock(pg_factory, first, second) -> None:
    """Two transactions each touch one session and then the other's, so one is the victim."""
    both_hold_a_row = threading.Barrier(2)

    def touch_in_order(own_id: str, other_id: str) -> None:
        with DatabaseSessionTransaction(pg_factory)() as sessions:
            sessions.touch(own_id, expires_at=_later(2))
            both_hold_a_row.wait()
            sessions.touch(other_id, expires_at=_later(3))

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(touch_in_order, first, second),
                    pool.submit(touch_in_order, second, first)]
    for outcome in outcomes:
        outcome.result()


@pytest.mark.parametrize(
    "fail",
    [
        pytest.param(_fail_with_a_serialization_failure, id="a serialization failure"),
        pytest.param(_fail_with_a_deadlock, id="a deadlock"),
    ],
)
def test_a_database_conflict_inside_a_transaction_stays_a_session_store_error(
    pg_factory, fail,
) -> None:
    """Webauth's `StoreUnavailableError` is for an unreachable database only."""
    first, second = _store_two_sessions(pg_factory)

    with pytest.raises(SessionStoreError):
        fail(pg_factory, first, second)
