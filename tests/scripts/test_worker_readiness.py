"""Behavioural test for the worker readiness probe, driven as the compose healthchecks run it."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
from support.redis_server import CaseUser, refusal_of

from songmaker_cli.redis_client import create_async_redis
from songmaker_cli.worker_liveness import owner_leases, pid_one_start_ticks, write_readiness_file

pytestmark = pytest.mark.integration

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "worker_readiness.py"
PROBE_SETTINGS = {
    "REDIS_URL": "redis://localhost:6379/0",
    "WORKER_READINESS_FILE": "/nonexistent/readiness",
}


@pytest.mark.parametrize("unset_setting", PROBE_SETTINGS)
def test_the_probe_fails_naming_the_setting_that_is_unset(unset_setting: str) -> None:
    environment = {key: value for key, value in os.environ.items() if key not in PROBE_SETTINGS}
    environment.update(
        {name: value for name, value in PROBE_SETTINGS.items() if name != unset_setting},
    )

    result = _probe(environment)

    assert result.returncode != 0
    assert unset_setting in result.stderr


def _probe(environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


@pytest.mark.parametrize("given", ["right", "wrong", "missing"])
def test_the_probe_is_ready_only_with_the_password_of_the_user_its_address_names(
    given: str, redis_user_of: Callable[..., CaseUser], redis_url: str, tmp_path: Path,
) -> None:
    user = redis_user_of("app")

    async def take_the_owner_lease() -> None:
        async with create_async_redis(redis_url) as redis:
            await owner_leases(redis).renew("worker-1")

    asyncio.run(take_the_owner_lease())
    readiness_file = tmp_path / "readiness"
    write_readiness_file(readiness_file, "worker-1", pid_one_start_ticks())
    passwords = user.passwords()
    environment = {
        **{key: value for key, value in os.environ.items() if key != "REDIS_PASSWORD"},
        "REDIS_URL": user.url,
        "WORKER_READINESS_FILE": str(readiness_file),
        **passwords.environment(given),
    }

    result = _probe(environment)

    output = result.stdout + result.stderr
    leaked = passwords.appear_in(output)
    assert not leaked
    if given == "right":
        assert result.returncode == 0, output
    else:
        assert result.returncode == 1, output
        assert refusal_of(user, passwords.sent(given)) in result.stderr
