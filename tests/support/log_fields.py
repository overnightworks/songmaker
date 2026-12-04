"""Read the structured fields a log line carries beside its event name."""

import pytest


def logged_field_values(caplog: pytest.LogCaptureFixture, field: str) -> list[object]:
    """The value of `field` on every captured record that carries it, in order."""
    return [record.__dict__[field] for record in caplog.records if field in record.__dict__]


def logged_orphan_keys(caplog: pytest.LogCaptureFixture) -> set[str]:
    """Every bucket key a `stored_objects.orphaned` line names."""
    return {
        key
        for record in caplog.records
        if record.getMessage() == "stored_objects.orphaned"
        for key in record.__dict__["object_keys"]
    }
