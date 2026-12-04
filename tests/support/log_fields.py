"""Read the structured fields a log line carries beside its event name."""

import pytest


def logged_field_values(caplog: pytest.LogCaptureFixture, field: str) -> list[object]:
    """The value of `field` on every captured record that carries it, in order."""
    return [record.__dict__[field] for record in caplog.records if field in record.__dict__]


def logged_events(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[dict[str, object]]:
    """Every record of `logger_name` as its event name under `event` plus its fields, in order."""
    return [
        {"event": record.getMessage(), **record.__dict__}
        for record in caplog.records
        if record.name == logger_name
    ]
