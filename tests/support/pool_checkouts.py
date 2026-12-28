"""How many pooled database connections are checked out while a file answer is sent."""

from __future__ import annotations

from types import ModuleType

import pytest
from sqlalchemy.engine import Engine


def record_checkouts_when_sending(
    monkeypatch: pytest.MonkeyPatch, module: ModuleType, response_class_name: str, engine: Engine,
) -> list[int]:
    """Replace the module's file response class; each send adds the checked-out count."""
    checked_out_when_sending: list[int] = []

    class RecordingResponse(getattr(module, response_class_name)):
        async def __call__(self, scope, receive, send) -> None:
            checked_out_when_sending.append(engine.pool.checkedout())
            await super().__call__(scope, receive, send)

    monkeypatch.setattr(module, response_class_name, RecordingResponse)
    return checked_out_when_sending
