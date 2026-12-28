"""Helpers for PostgreSQL tests in which one writer is held mid-transaction while another waits."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest
from sqlalchemy import event, text
from sqlalchemy.orm import Session, sessionmaker

WAIT_SECONDS = 10

_BACKENDS_BLOCKED_BEHIND = text("""
    SELECT pid FROM pg_stat_activity
    WHERE datname = current_database() AND :holder = ANY(pg_blocking_pids(pid))
""")
_WAITS_ON_A_LOCK = text("SELECT wait_event_type = 'Lock' FROM pg_stat_activity WHERE pid = :pid")
_ADVISORY_WAITERS = text("""
    SELECT pid FROM pg_locks
    WHERE locktype = 'advisory' AND classid = 0 AND objid = :key AND objsubid = 1
      AND NOT granted AND pid = ANY(:waiters)
      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
""")


def wrote_to_tables(session: Session, *table_names: str) -> bool:
    """True once the session's transaction wrote a row of one of the tables."""
    return session.execute(text("""
        SELECT coalesce(bool_or(true), false)
        FROM pg_locks AS held JOIN pg_class AS locked_table ON locked_table.oid = held.relation
        WHERE held.pid = pg_backend_pid() AND held.granted AND held.mode = 'RowExclusiveLock'
          AND locked_table.relname = ANY(:table_names)
    """), {"table_names": list(table_names)}).scalar_one()


def after_the_take_locks(statement: str) -> bool:
    """True for the statement that locks takes, so a paused writer holds every take lock."""
    return "FROM generations" in statement and "FOR UPDATE" in statement


def after_the_playlist_lock(statement: str) -> bool:
    """True for the statement that locks a playlist row, so a paused writer holds its order."""
    return "FROM playlists" in statement and "FOR UPDATE" in statement


def wrote_song_data(session: Session) -> bool:
    """True once the session's transaction inserted, updated or deleted a song or a version."""
    return wrote_to_tables(session, "songs", "versions")


class WriterPause:
    """Holds one writer mid-transaction and names the backend that holds its locks."""

    def __init__(self) -> None:
        self.reached = threading.Event()
        self.release = threading.Event()
        self.backend_pid: int | None = None

    def install(self, pg_factory: sessionmaker[Session]) -> None:
        raise NotImplementedError

    def remove(self, pg_factory: sessionmaker[Session]) -> None:
        raise NotImplementedError

    def hold_backend(self, backend_pid: int) -> None:
        self.backend_pid = backend_pid
        self.reached.set()
        if not self.release.wait(WAIT_SECONDS):
            raise RuntimeError("The paused writer was never released")


class CommitPause(WriterPause):
    """Holds a writer at its pending commit.

    Installed as a ``before_commit`` listener: the first commit whose session satisfies
    ``at_commit`` is held until ``release`` is set. A writer that drives its own commit
    calls ``hold`` instead.
    """

    def __init__(self, at_commit: Callable[[Session], bool] = lambda _session: True) -> None:
        super().__init__()
        self.at_commit = at_commit

    def install(self, pg_factory: sessionmaker[Session]) -> None:
        event.listen(pg_factory, "before_commit", self)

    def remove(self, pg_factory: sessionmaker[Session]) -> None:
        event.remove(pg_factory, "before_commit", self)

    def hold(self, session: Session) -> None:
        self.hold_backend(session.execute(text("SELECT pg_backend_pid()")).scalar_one())

    def __call__(self, session: Session) -> None:
        if not self.reached.is_set() and self.at_commit(session):
            self.hold(session)


holding_a_generation_write = partial(
    CommitPause, lambda session: wrote_to_tables(session, "generations"),
)


class StatementPause(WriterPause):
    """Holds a writer right after the first statement whose SQL satisfies ``at_statement``.

    The writer keeps every lock that statement took and sends nothing further until
    ``release`` is set.
    """

    def __init__(self, at_statement: Callable[[str], bool]) -> None:
        super().__init__()
        self.at_statement = at_statement

    def install(self, pg_factory: sessionmaker[Session]) -> None:
        event.listen(pg_factory.kw["bind"], "after_cursor_execute", self)

    def remove(self, pg_factory: sessionmaker[Session]) -> None:
        event.remove(pg_factory.kw["bind"], "after_cursor_execute", self)

    def __call__(
        self, connection, cursor, statement, parameters, context, executemany,
    ) -> None:
        if self.reached.is_set() or not self.at_statement(statement):
            return
        with connection.connection.cursor() as own_cursor:
            own_cursor.execute("SELECT pg_backend_pid()")
            self.hold_backend(own_cursor.fetchone()[0])


def wait_until_blocked_behind(
    pg_factory: sessionmaker[Session],
    holder_pid: int | None,
    *,
    advisory_key: int | None = None,
    timeout_seconds: float = WAIT_SECONDS,
) -> int:
    """Returns the backend that waits on a lock the holder's backend owns.

    ``advisory_key`` also requires that wait to be for that advisory lock.
    """
    deadline = time.monotonic() + timeout_seconds
    with pg_factory() as observer:
        while time.monotonic() < deadline:
            waiters = [
                pid for pid in observer.execute(
                    _BACKENDS_BLOCKED_BEHIND, {"holder": holder_pid},
                ).scalars()
            ]
            if advisory_key is not None and waiters:
                waiters = list(observer.execute(
                    _ADVISORY_WAITERS, {"key": advisory_key, "waiters": waiters},
                ).scalars())
            observer.rollback()
            if waiters:
                return waiters[0]
            time.sleep(0.02)
    pytest.fail("No writer ever waited behind the paused one")


def wait_until_waiting_on_a_lock(
    observer_factory: sessionmaker[Session], waiter_pid: int, driver: threading.Thread,
) -> None:
    """Returns once the backend waits on a lock or the thread driving it has ended."""
    deadline = time.monotonic() + WAIT_SECONDS
    with observer_factory() as observer:
        while driver.is_alive():
            waiting = observer.execute(_WAITS_ON_A_LOCK, {"pid": waiter_pid}).scalar()
            observer.rollback()
            if waiting:
                return
            if time.monotonic() >= deadline:
                pytest.fail(f"{driver.name} neither waited on a lock nor ended")
            time.sleep(0.02)


def in_thread(
    answers: dict[str, Any], name: str, call: Callable[[], Any],
) -> threading.Thread:
    """A daemon thread that stores what ``call`` returns, or raises, under ``name``."""
    def run() -> None:
        try:
            answers[name] = call()
        except BaseException as failure:
            answers[name] = failure

    return threading.Thread(target=run, name=name, daemon=True)


def stop_workers(
    pg_factory: sessionmaker[Session],
    threads: tuple[threading.Thread, ...],
    backend_pids: tuple[int | None, ...],
) -> list[str]:
    """Joins the threads, ends the database work of any that stay, names those still alive."""
    for thread in threads:
        if thread.ident is not None:
            thread.join(WAIT_SECONDS)
    if any(thread.is_alive() for thread in threads):
        with pg_factory() as observer:
            for pid in filter(None, backend_pids):
                observer.execute(text("SELECT pg_terminate_backend(:pid)"), {"pid": pid})
            observer.commit()
        for thread in threads:
            thread.join(WAIT_SECONDS)
    return [thread.name for thread in threads if thread.is_alive()]


def race(
    pg_factory: sessionmaker[Session],
    first: Callable[[], Any],
    second: Callable[[], Any],
    pause: WriterPause | None = None,
) -> dict[str, Any]:
    """Runs ``first`` until ``pause`` holds it, starts ``second``, requires that it waits
    behind the first, releases the first and returns both answers as ``{"first", "second"}``.

    Without a ``pause`` the first writer is held at its first commit that wrote.
    """
    pause = pause or CommitPause(wrote_song_data)
    answers: dict[str, Any] = {}
    threads = (in_thread(answers, "first", first), in_thread(answers, "second", second))
    waiter_pid = None
    pause.install(pg_factory)
    try:
        threads[0].start()
        assert pause.reached.wait(WAIT_SECONDS), "The first writer never reached its pause"
        threads[1].start()
        waiter_pid = wait_until_blocked_behind(pg_factory, pause.backend_pid)
        assert "second" not in answers
    finally:
        pause.release.set()
        stuck = stop_workers(pg_factory, threads, (pause.backend_pid, waiter_pid))
        pause.remove(pg_factory)
    assert not stuck, f"Writer threads never stopped: {', '.join(stuck)}"
    for answer in answers.values():
        if isinstance(answer, BaseException):
            raise answer
    return answers
