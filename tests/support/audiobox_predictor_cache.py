"""A fixture that empties the AudioBox predictor cache for a test and again after it."""

from __future__ import annotations

import importlib
from collections.abc import Iterator

import pytest

from songmaker_cli.scoring import audiobox_aesthetics


@pytest.fixture
def empty_audiobox_predictor_cache() -> Iterator[None]:
    importlib.reload(audiobox_aesthetics)
    yield
    importlib.reload(audiobox_aesthetics)
