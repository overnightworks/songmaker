"""What a child started by ``songmaker_acestep_engine.processes`` inherits."""

from __future__ import annotations

import json
import sys

import pytest

from songmaker_acestep_engine.processes import SECRET_ENV_KEYS, run_process

pytestmark = pytest.mark.integration

_KNOWN_SECRET_NAMES = frozenset({
    "ANTHROPIC_API_KEY",
    "XAI_API_KEY",
    "OPENAI_API_KEY",
    "SESSION_SECRET",
    "SONGMAKER_INTERNAL_TOKEN",
    "SONGMAKER_MONITORING_TOKEN",
    "DATABASE_URL",
    "REDIS_URL",
    "REDIS_PASSWORD",
    "POSTGRES_USER",
    "POSTGRES_PASSWORD",
    "HF_TOKEN",
})


def test_the_secret_list_holds_every_known_secret_name() -> None:
    assert SECRET_ENV_KEYS == _KNOWN_SECRET_NAMES


def test_a_child_of_run_process_inherits_path_and_no_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in _KNOWN_SECRET_NAMES:
        monkeypatch.setenv(name, "leaked-value")

    child = run_process(
        [sys.executable, "-c", "import json, os; print(json.dumps(list(os.environ)))"],
    )

    inherited = set(json.loads(child.stdout))
    assert inherited & _KNOWN_SECRET_NAMES == set()
    assert "PATH" in inherited
