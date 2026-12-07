"""The server's lifespan closes the held agent backend once nothing can use it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from support.web_app import make_app_context, make_fake_redis

from songmaker_cli.server import lifespan

pytestmark = pytest.mark.integration


def test_lifespan_closes_the_held_agent_backend_once_the_turns_and_loops_have_ended(
    tmp_path: Path, pg_factory,
) -> None:
    ended: list[str] = []
    backend = SimpleNamespace(aclose=AsyncMock(side_effect=lambda: ended.append("backend")))
    mock_app = MagicMock(**{"state.mcp_front": None, "state.agent_backend": backend})
    mock_app.state.ctx = make_app_context(
        db=pg_factory, audio_dir=tmp_path / "audio", data_dir=tmp_path / "data",
        redis=make_fake_redis(),
    )

    async def _turns_end(_within_seconds: float) -> None:
        ended.append("turns")

    async def _run() -> None:
        loop_started = asyncio.Event()

        async def _loop() -> None:
            loop_started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                ended.append("loop")
                raise

        loops = [("loop", asyncio.ensure_future(_loop()))]
        with (
            patch("songmaker_cli.server.start_background_loops", return_value=loops),
            patch("songmaker_cli.server.end_running_chat_turns", new=_turns_end),
        ):
            async with lifespan(mock_app):
                await asyncio.wait_for(loop_started.wait(), timeout=1)
                backend.aclose.assert_not_awaited()

    asyncio.run(_run())

    assert ended == ["turns", "loop", "backend"]
