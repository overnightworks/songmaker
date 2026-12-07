"""A heartbeat that fails is logged and never stops the job that ran it."""

from __future__ import annotations

import logging

import pytest
from support.log_fields import logged_field_values

from songmaker_cli.jobs._runtime import touch_heartbeat

pytestmark = pytest.mark.integration


def test_a_heartbeat_without_database_is_logged_as_an_error_and_does_not_raise(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def unreachable_database():
        raise ConnectionError("database unreachable")

    with caplog.at_level(logging.WARNING):
        touch_heartbeat(unreachable_database, "j1")

    assert [(record.getMessage(), record.levelname) for record in caplog.records] == [
        ("job_heartbeat.failed", "ERROR"),
    ]
    assert logged_field_values(caplog, "job_id") == ["j1"]
