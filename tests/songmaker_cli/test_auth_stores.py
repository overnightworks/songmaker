"""The database stores behind the `webauth` ports."""

from __future__ import annotations

import threading
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from support.stored_sessions import a_session_id
from webauth.ports import (
    AccountEvent,
    AccountEventKind,
    AccountKind,
    AccountTheme,
    AuditSink,
    SessionRecordStore,
    StoreUnavailableError,
    SubjectUserStore,
)
from webauth.postgres import SessionStoreError

from songmaker_cli.auth_stores import (
    DatabaseAuditSink,
    DatabaseSessionRecordStore,
    DatabaseSessionTransaction,
    DatabaseSignInTransaction,
    DatabaseSubjectUserStore,
)
from songmaker_cli.constants import AuditAction, ResourceType
from songmaker_cli.db.engine import connect_db
from songmaker_cli.db.models import AuditLog, ResourceEventCursor, User, UserSession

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
def sessions(session) -> SessionRecordStore:
    return DatabaseSessionRecordStore(session)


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


def test_a_session_is_stored_with_the_instants_it_is_given(accounts, sessions) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    created = datetime(2026, 10, 1, 8, 0, tzinfo=timezone.utc)
    expires = created + timedelta(days=7)

    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=created, expires_at=expires,
        refresh_token=None, id_token=None, account_language=None, account_theme=None,
    )
    loaded = sessions.load(record.id)

    assert loaded.user.username == "nina"
    assert loaded.created_at.replace(tzinfo=timezone.utc) == created
    assert loaded.expires_at.replace(tzinfo=timezone.utc) == expires


def test_a_session_without_a_refresh_token_answers_none(accounts, sessions) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
        refresh_token=None, id_token=None, account_language=None, account_theme=None,
    )

    assert sessions.load(record.id).refresh_token is None


def test_a_stored_refresh_token_is_returned_secret_and_kept_out_of_the_repr(
    accounts, sessions, session,
) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
        refresh_token=SecretStr("rt-one"), id_token=None, account_language=None, account_theme=None,
    )
    session.commit()
    session.expire_all()

    loaded = sessions.load(record.id)

    assert loaded.refresh_token.get_secret_value() == "rt-one"
    assert "rt-one" not in repr(loaded.refresh_token)


def test_a_failed_session_insert_raises_without_the_refresh_token_in_the_traceback(
    production_factory,
) -> None:
    with production_factory() as database_session:
        sessions = DatabaseSessionRecordStore(database_session)
        opened_at, expires_at = _later(0), _later()
        refresh_token = SecretStr("rt-in-a-failed-insert")

        with pytest.raises(IntegrityError) as failure:
            sessions.create(
                "no-such-account", session_id=a_session_id(), now=opened_at, expires_at=expires_at,
                refresh_token=refresh_token, id_token=None, account_language=None,
                account_theme=None,
            )

    formatted = "".join(traceback.format_exception(failure.value))
    assert "rt-in-a-failed-insert" not in formatted


def test_replacing_a_refresh_token_updates_only_an_existing_session(accounts, sessions) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
        refresh_token=SecretStr("rt-one"), id_token=None, account_language=None, account_theme=None,
    )

    assert sessions.replace_refresh_token(record.id, refresh_token=SecretStr("rt-two")) is True
    assert sessions.load(record.id).refresh_token.get_secret_value() == "rt-two"

    sessions.delete(record.id)

    assert sessions.replace_refresh_token(record.id, refresh_token=SecretStr("rt-three")) is False
    assert sessions.load(record.id) is None


def test_a_session_without_an_id_token_answers_none(accounts, sessions) -> None:
    """K1 (#1890): a row written without an ID token answers None."""
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
        refresh_token=None, id_token=None, account_language=None, account_theme=None,
    )

    assert sessions.load(record.id).id_token is None


@pytest.mark.parametrize("length", [20, 8192])
def test_a_stored_id_token_is_returned_whole_secret_and_kept_out_of_the_repr(
    accounts, sessions, session, length: int,
) -> None:
    """K1 (#1890): the ID token lives in the row as a SecretStr, whole at 8192 characters."""
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    fake_token = "fake-id-token-" + "x" * (length - 14)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(), refresh_token=None,
        id_token=SecretStr(fake_token), account_language=None, account_theme=None,
    )
    session.commit()
    session.expire_all()

    loaded = sessions.load(record.id)

    assert loaded.id_token.get_secret_value() == fake_token
    assert "fake-id-token" not in repr(loaded.id_token)


@pytest.mark.parametrize("account_language", ["de-AT", None])
def test_a_session_returns_the_account_language_it_was_created_with(
    accounts, sessions, session, account_language: str | None,
) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(), refresh_token=None,
        id_token=None, account_language=account_language, account_theme=None,
    )
    session.commit()
    session.expire_all()

    assert sessions.load(record.id).account_language == account_language


def test_a_stored_theme_this_version_does_not_know_reads_as_no_choice(
    accounts, sessions, session,
) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
        refresh_token=None, id_token=None, account_language=None, account_theme=AccountTheme.DARK,
    )
    session.execute(text("UPDATE user_sessions SET account_theme = 'sepia'"))
    session.expire_all()

    (summary,) = sessions.summaries_for_user(_SUBJECT)

    assert (sessions.load(record.id).account_theme, summary.account_theme) == (None, None)


def test_renewal_and_refresh_rotation_leave_the_id_token_unchanged(accounts, sessions) -> None:
    """K1 (#1890): the ID token ends with its row, so renewal and rotation never touch it."""
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(1),
        refresh_token=SecretStr("rt-one"), id_token=SecretStr("fake-id-token"),
        account_language=None, account_theme=None,
    )

    sessions.touch(record.id, expires_at=_later(5))
    sessions.replace_refresh_token(record.id, refresh_token=SecretStr("rt-two"))

    assert sessions.load(record.id).id_token.get_secret_value() == "fake-id-token"


def test_a_failed_session_insert_raises_without_the_id_token_in_the_traceback(
    production_factory,
) -> None:
    """A failed insert leaks the ID token into no traceback."""
    with production_factory() as database_session:
        sessions = DatabaseSessionRecordStore(database_session)
        id_token = SecretStr("fake-id-token-in-a-failed-insert")
        creation_time = _later(0)
        expires_at = _later()

        with pytest.raises(IntegrityError) as failure:
            sessions.create(
                "no-such-account", session_id=a_session_id(), now=creation_time,
                expires_at=expires_at, refresh_token=None, id_token=id_token,
                account_language=None, account_theme=None,
            )

    assert "fake-id-token-in-a-failed-insert" not in "".join(
        traceback.format_exception(failure.value),
    )


def test_an_unknown_session_is_absent(sessions) -> None:
    assert sessions.load("missing") is None


def test_touching_a_session_writes_the_given_expiry(accounts, sessions) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    record = sessions.create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(1),
        refresh_token=None, id_token=None, account_language=None, account_theme=None,
    )
    renewed = _later(5)

    assert sessions.touch(record.id, expires_at=renewed) is True

    assert sessions.load(record.id).expires_at.replace(tzinfo=timezone.utc) == renewed


@pytest.mark.parametrize("removal", ["missing", "deleted", "revoked"])
def test_touch_does_not_recreate_an_absent_session(accounts, sessions, removal: str) -> None:
    """defect:#1590: stale records cannot resurrect missing or revoked rows."""
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    session_id = "missing"
    if removal != "missing":
        session_id = sessions.create(
            _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
            refresh_token=None, id_token=None, account_language=None, account_theme=None,
        ).id
        if removal == "deleted":
            sessions.delete(session_id)
        else:
            sessions.delete_for_user(_SUBJECT)

    assert sessions.touch(session_id, expires_at=_later()) is False
    assert sessions.load(session_id) is None


def test_deleting_an_unknown_session_is_not_an_error(sessions) -> None:
    sessions.delete("never-existed")


def test_deleting_a_users_sessions_removes_all_of_them(accounts, sessions, session) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    for _ in range(2):
        sessions.create(
            _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
            refresh_token=None, id_token=None, account_language=None, account_theme=None,
        )

    assert sessions.delete_for_user(_SUBJECT) == 2
    assert session.query(UserSession).count() == 0


@pytest.mark.parametrize("keep_newest", [0, 1, 2])
def test_pruning_keeps_only_the_newest_sessions(accounts, sessions, keep_newest: int) -> None:
    accounts.create_for_subject(_SUBJECT, "nina", "user", AccountKind.PERSON)
    base = datetime.now(timezone.utc)
    created = [
        sessions.create(
            _SUBJECT, session_id=a_session_id(), now=base + timedelta(seconds=index),
            expires_at=_later(),
            refresh_token=None, id_token=None, account_language=None, account_theme=None,
        ).id
        for index in range(3)
    ]

    sessions.prune_overflow(_SUBJECT, keep_newest)

    survivors = [session_id for session_id in created if sessions.load(session_id) is not None]
    assert survivors == created[3 - keep_newest:]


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
    sessions: frozenset[str]
    audit_entries: frozenset[str]

    @classmethod
    def of(cls, session) -> _StoredRows:
        return cls(
            users=frozenset(row.id for row in session.query(User).all()),
            sessions=frozenset(row.id for row in session.query(UserSession).all()),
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
            lambda s: DatabaseSessionRecordStore(s).create(
                _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
                refresh_token=None, id_token=None, account_language=None, account_theme=None,
            ),
            id="creating a session",
        ),
        pytest.param(
            lambda s: DatabaseSessionRecordStore(s).delete_for_user(_SUBJECT),
            id="deleting a user's sessions",
        ),
        pytest.param(
            lambda s: DatabaseSessionRecordStore(s).prune_overflow(_SUBJECT, 0),
            id="pruning sessions",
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
    DatabaseSessionRecordStore(session).create(
        _SUBJECT, session_id=a_session_id(), now=_later(0), expires_at=_later(),
        refresh_token=None, id_token=None, account_language=None, account_theme=None,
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


def _load_in_the_session_transaction(factory) -> None:
    with DatabaseSessionTransaction(factory)() as sessions:
        sessions.load(a_session_id())


def _enter_the_sign_in_transaction(factory) -> None:
    with DatabaseSignInTransaction(factory)():
        pass


@pytest.mark.parametrize(
    "use",
    [
        pytest.param(
            _load_in_the_session_transaction, id="a store call of the session transaction",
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
        backend = sessions.session.execute(text("SELECT pg_backend_pid()")).scalar_one()
        with pg_factory() as other:
            other.execute(text("SELECT pg_terminate_backend(:backend)"), {"backend": backend})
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
    with DatabaseSessionTransaction(pg_factory)() as sessions:
        sessions.session.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        sessions.load(session_id)
        with pg_factory() as concurrent:
            DatabaseSessionRecordStore(concurrent).touch(session_id, expires_at=_later(2))
            concurrent.commit()
        sessions.touch(session_id, expires_at=_later(3))


def _store_two_sessions(pg_factory) -> tuple[str, str]:
    first, second = a_session_id(), a_session_id()
    with pg_factory() as setup:
        DatabaseSubjectUserStore(setup).create_for_subject(
            _SUBJECT, "nina", "user", AccountKind.PERSON,
        )
        for session_id in (first, second):
            DatabaseSessionRecordStore(setup).create(
                _SUBJECT, session_id=session_id, now=_later(0), expires_at=_later(),
                refresh_token=None, id_token=None, account_language=None, account_theme=None,
            )
        setup.commit()
    return first, second


def _fail_with_a_serialization_failure(pg_factory, first, second) -> None:
    _touch_after_a_concurrent_touch(pg_factory, first)


def _fail_with_a_deadlock(pg_factory, first, second) -> None:
    """Two transactions each touch one session and then the other's, so one is the victim."""
    both_hold_a_row = threading.Barrier(2)

    def touch_in_order(own_id: str, other_id: str) -> None:
        with DatabaseSessionTransaction(pg_factory)() as sessions:
            sessions.session.execute(text("SET LOCAL deadlock_timeout = '100ms'"))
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
