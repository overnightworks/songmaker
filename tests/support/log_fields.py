"""Read the structured fields a log line carries beside its event name."""

import logging

import pytest


def logged_field_values(
    caplog: pytest.LogCaptureFixture, field: str, *, event: str | None = None,
) -> list[object]:
    """The value of `field` on every captured record that carries it, in order; with `event`,
    only on the lines of that event."""
    return [
        record.__dict__[field]
        for record in caplog.records
        if field in record.__dict__ and (event is None or record.getMessage() == event)
    ]


def logged_orphan_keys(caplog: pytest.LogCaptureFixture) -> set[str]:
    """Every bucket key a `stored_objects.orphaned` line names."""
    return {
        record.__dict__["object_key"]
        for record in caplog.records
        if record.getMessage() == "stored_objects.orphaned"
    }


def logged_text(record: logging.LogRecord) -> str:
    """Every value a captured record carries, its event name and structured fields included."""
    return " ".join(str(value) for value in record.__dict__.values())


def logged_events(caplog: pytest.LogCaptureFixture, logger_name: str) -> list[dict[str, object]]:
    """Every record of `logger_name` as its event name under `event` plus its fields, in order."""
    return [
        {"event": record.getMessage(), **record.__dict__}
        for record in caplog.records
        if record.name == logger_name
    ]
