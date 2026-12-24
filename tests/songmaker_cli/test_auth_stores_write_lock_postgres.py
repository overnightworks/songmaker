"""The user-management lock on PostgreSQL, taken by both real routes."""

from __future__ import annotations

import threading
from collections.abc import Callable

import pytest
from httpx import Response
from sqlalchemy import event
from support.issuer_slot import Person, a_fake_issuer
from support.oidc_world import World
from support.postgres_lock_harness import (
    WAIT_SECONDS,
    CommitPause,
    in_thread,
    stop_workers,
    wait_until_blocked_behind,
    wrote_to_tables,
)
from support.stored_sessions import count_sessions
from support.web_app import make_test_app, web_client

from songmaker_cli.db.advisory_locks import AdvisoryLock
from songmaker_cli.db.models import User
from songmaker_cli.request_policies import SIGN_IN_PATHS

pytestmark = pytest.mark.integration


def test_a_back_channel_logout_waits_for_a_pending_sign_in_and_ends_its_new_session(
    pg_factory, tmp_path,
) -> None:
    """Cell 7: both real routes on PostgreSQL; the callback holds the lock through its commit."""
    subject = "6f1d2c3b-aaaa-4bbb-8ccc-0123456789ab"
    client, _ = make_test_app(tmp_path, factory=pg_factory)
    world = World(client, pg_factory, a_fake_issuer())
    world.issuer.serve(client.app)
    started = world.start()
    realm = web_client(client.app, cookies={})
    answers: dict[str, Response | BaseException] = {}
    person = Person(subject, "felix")
    callback = in_thread(answers, "callback", lambda: world.callback(person, started))
    logout = in_thread(answers, "logout", lambda: realm.post(
        SIGN_IN_PATHS.backchannel_logout_path,
        data={"logout_token": world.issuer.logout_token(subject)},
    ))
    pause = CommitPause(lambda session: wrote_to_tables(session, "sessions"))
    logout_pid = None
    event.listen(pg_factory, "before_commit", pause)
    try:
        callback.start()
        assert pause.reached.wait(WAIT_SECONDS), "The sign-in callback never reached its commit"
        logout.start()
        logout_pid = wait_until_blocked_behind(
            pg_factory, pause.backend_pid, advisory_key=AdvisoryLock.USER_MANAGEMENT,
        )
        assert "logout" not in answers
    finally:
        pause.release.set()
        stuck = stop_workers(pg_factory, (callback, logout), (pause.backend_pid, logout_pid))
        event.remove(pg_factory, "before_commit", pause)
        if stuck:
            pytest.fail(f"Route threads never stopped: {', '.join(stuck)}")

    assert answers["callback"].status_code == 303
    assert answers["logout"].status_code == 200
    with pg_factory() as session:
        assert session.get(User, subject) is not None
        assert count_sessions(session, subject) == 0


def test_two_first_sign_ins_of_one_person_at_once_leave_one_account_and_two_sessions(
    oidc_world: World,
) -> None:
    person = Person("8a2b4c6d-aaaa-4bbb-8ccc-0123456789ab", "felix")
    browsers = [oidc_world.in_a_new_browser() for _ in range(2)]
    started = [browser.start() for browser in browsers]
    start_together = threading.Barrier(2)
    answers: dict[str, object] = {}

    def sign_in_of(browser: World, start: Response) -> Callable[[], Response]:
        def sign_in() -> Response:
            start_together.wait()
            return browser.callback(person, start)

        return sign_in

    threads = [
        in_thread(answers, f"browser {number}", sign_in_of(browser, start))
        for number, (browser, start) in enumerate(zip(browsers, started, strict=True))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(WAIT_SECONDS)

    assert [answer.status_code for answer in answers.values()] == [303, 303]
    assert [user[0] for user in oidc_world.users()] == [person.subject]
    assert oidc_world.session_count() == 2
