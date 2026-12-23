"""The values a turn or a cover job carries its asking session's key in."""

from __future__ import annotations

from collections.abc import Callable

import pytest
from fastapi import FastAPI
from support.stored_sessions import a_session_id, reference_of

from songmaker_cli.agent.backend import TurnCaller
from songmaker_cli.agent.tools import CallingTurn
from songmaker_cli.cover_runner import CoverStart


@pytest.mark.parametrize(
    "carrying",
    [
        pytest.param(lambda key: TurnCaller(FastAPI(), key, None), id="turn-caller"),
        pytest.param(lambda key: CallingTurn(key, "job"), id="calling-turn"),
        pytest.param(lambda key: CoverStart("album", "data", None, key), id="cover-start"),
    ],
)
def test_the_asking_sessions_key_is_not_in_the_repr(carrying: Callable[[str], object]) -> None:
    key = reference_of(a_session_id())

    assert key not in repr(carrying(key))
