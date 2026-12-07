"""A job row stores its arguments as the typed payload of its type and reads them back."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from support.job_payload_cases import COVER, REPAINT, generate_payload

from songmaker_cli.job_payloads import ScorePayload


@pytest.mark.parametrize("change", [
    pytest.param(lambda: setattr(generate_payload(None), "count", 5), id="field"),
    pytest.param(
        lambda: setattr(generate_payload(REPAINT).task_params, "lyrics", "x"), id="task",
    ),
    pytest.param(
        lambda: setattr(generate_payload(COVER).task_params, "prompt", "x"), id="cover-task",
    ),
    pytest.param(
        lambda: ScorePayload(gen_id="take", scorers=["silence"]).scorers.append("clip"),
        id="scorers",
    ),
])
def test_a_payload_cannot_change_in_place(change) -> None:
    with pytest.raises((ValidationError, AttributeError)):
        change()
