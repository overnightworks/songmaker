"""A fixture that empties the AudioBox predictor cache for a test and restores it after."""

from __future__ import annotations

import pytest

from songmaker_cli.scoring import audiobox_aesthetics


@pytest.fixture
def empty_audiobox_predictor_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audiobox_aesthetics, "_predictor", None)
    monkeypatch.setattr(audiobox_aesthetics, "_predictor_device", None)
