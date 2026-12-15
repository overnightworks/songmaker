"""The countdown row on PostgreSQL: the migrated schema has it; a late acknowledgement is moot."""

from __future__ import annotations

import threading
from datetime import datetime, timezone

import pytest
from sqlalchemy import text
from support.postgres_lock_harness import wait_until_blocked_behind

from songmaker_cli.constants import SETTING_REFERENCE_COUNTDOWN_VISIBLE_SINCE
from songmaker_cli.db.queries.reference_recordings import (
    acknowledge_countdown_shown,
    get_countdown_publication,
)

pytestmark = pytest.mark.integration


FIRST_SHOWN = datetime(2026, 11, 7, 10, 0, tzinfo=timezone.utc)
LATER_SHOWN = datetime(2026, 11, 7, 10, 5, tzinfo=timezone.utc)
WAIT_BOUND_SECONDS = 30


def _count_countdown_rows(session) -> int:
    return session.execute(
        text("SELECT count(*) FROM rate_limit_settings WHERE setting_key = :key"),
        {"key": SETTING_REFERENCE_COUNTDOWN_VISIBLE_SINCE},
    ).scalar_one()


def test_the_migrated_test_database_has_exactly_one_countdown_row(pg_factory) -> None:
    with pg_factory() as session:
        assert _count_countdown_rows(session) == 1


def test_two_concurrent_acknowledgements_write_once_and_both_succeed(pg_factory) -> None:
    with pg_factory() as first:
        epoch = get_countdown_publication(first).epoch
        results: list[bool] = []

        def second_acknowledgement() -> None:
            with pg_factory() as second:
                results.append(acknowledge_countdown_shown(second, epoch, LATER_SHOWN))
                second.commit()

        assert acknowledge_countdown_shown(first, epoch, FIRST_SHOWN)
        waiting = threading.Thread(target=second_acknowledgement, daemon=True)
        waiting.start()
        try:
            wait_until_blocked_behind(
                pg_factory, first.execute(text("SELECT pg_backend_pid()")).scalar_one(),
            )
        finally:
            first.commit()
            waiting.join(WAIT_BOUND_SECONDS)
        assert not waiting.is_alive(), "the second acknowledgement did not finish"

        assert results == [True]
        assert get_countdown_publication(first).published == FIRST_SHOWN
        first.rollback()
