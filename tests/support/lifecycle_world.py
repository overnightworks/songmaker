"""The app context the lifecycle tests run their loops and reapers against."""

from __future__ import annotations

from pathlib import Path

import pytest
from support.web_app import make_app_context, make_fake_redis

from songmaker_cli.app_context import AppContext


@pytest.fixture
def ctx(tmp_path: Path, pg_factory) -> AppContext:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()
    return make_app_context(
        db=pg_factory,
        audio_dir=audio_dir,
        data_dir=tmp_path / "data",
        redis=make_fake_redis(),
    )
