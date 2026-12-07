"""A cleanup of a generation's leftover file that fails is logged and never stops the job."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from songmaker_cli.jobs.take_persistence import cleanup_orphaned_files

pytestmark = pytest.mark.integration


def test_an_orphaned_file_that_cannot_be_removed_is_logged_as_a_warning_and_does_not_raise(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    (tmp_path / "stuck").mkdir()

    with caplog.at_level(logging.WARNING):
        cleanup_orphaned_files(tmp_path, "stuck")

    assert [(record.getMessage(), record.levelname) for record in caplog.records] == [
        ("orphaned_file.clean_failed", "WARNING"),
    ]
