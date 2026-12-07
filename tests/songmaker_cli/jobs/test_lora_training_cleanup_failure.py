"""A cleanup of a training's mode record that fails is logged and never stops the job."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from songmaker_cli.jobs.lora_training import (
    clear_completed_training_model_mode,
    completed_training_mode_path,
)

pytestmark = pytest.mark.integration


def test_a_training_mode_record_that_cannot_be_removed_is_logged_as_an_error_and_does_not_raise(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    completed_training_mode_path(tmp_path, "u1", "l1").mkdir(parents=True)

    with caplog.at_level(logging.WARNING):
        clear_completed_training_model_mode(tmp_path, "u1", "l1")

    assert [(record.getMessage(), record.levelname) for record in caplog.records] == [
        ("lora_training_mode_record.remove_failed", "ERROR"),
    ]
