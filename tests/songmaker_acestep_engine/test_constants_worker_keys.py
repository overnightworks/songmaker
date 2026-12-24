from __future__ import annotations

from collections.abc import Callable

import pytest

from songmaker_acestep_engine.constants import admitted_key, worker_state_key


@pytest.mark.parametrize(
    ("key_of", "worker_id", "expected"),
    [
        pytest.param(worker_state_key, "a", "songmaker:acestep:worker:a", id="state"),
        pytest.param(admitted_key, "b", "songmaker:acestep:admitted:b", id="admitted"),
        pytest.param(
            worker_state_key, "acestep-worker-0", "songmaker:acestep:worker:acestep-worker-0",
            id="state-of-a-compose-worker",
        ),
        pytest.param(
            admitted_key, "acestep-worker-0", "songmaker:acestep:admitted:acestep-worker-0",
            id="admitted-of-a-compose-worker",
        ),
    ],
)
def test_worker_key_is_the_persisted_wire_key(
    key_of: Callable[[str], str], worker_id: str, expected: str,
) -> None:
    assert key_of(worker_id) == expected
