"""A shared Redis server for wire-protocol integration tests, one database per xdist worker.

The server is the one `TEST_REDIS_URL` names: a service container in CI, the throwaway
container of `scripts/test_postgresql.sh` locally. A worker selects the database numbered
like its worker and flushes it before each case, so no case sees another's keys.
"""

import os
import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

import pytest
from redis import Redis
from tandem.testing import aged_epoch

from songmaker_cli.acestep_state import GPU_HOLD_KEY_PREFIX
from songmaker_cli.constants import REDIS_KEY_PREFIX

REDIS_SERVER_VARIABLE = "TEST_REDIS_URL"
WITHOUT_XDIST = "master"
XDIST_WORKER = re.compile(r"gw(\d+)")
CONNECT_TIMEOUT_SECONDS = 5


def configured_redis_url(environment: Mapping[str, str]) -> str:
    """The server URL the run is given; a run without one fails every Redis case."""
    url = environment.get(REDIS_SERVER_VARIABLE, "")
    if not url:
        pytest.fail(
            f"{REDIS_SERVER_VARIABLE} is not set: run Redis tests through "
            "scripts/test_postgresql.sh, which starts a disposable Redis.",
            pytrace=False,
        )
    return url


def database_number(worker_id: str, *, database_count: int) -> int:
    """The Redis database of an xdist worker; the run without xdist takes the first."""
    number = 0 if worker_id == WITHOUT_XDIST else int(XDIST_WORKER.fullmatch(worker_id)[1])
    if number >= database_count:
        pytest.fail(
            f"worker {worker_id} has no Redis database: the server at "
            f"{REDIS_SERVER_VARIABLE} has {database_count} databases; run fewer workers.",
            pytrace=False,
        )
    return number


@pytest.fixture(scope="session")
def redis_database_url(worker_id: str) -> str:
    """The URL of this worker's database on the configured server."""
    server_url = configured_redis_url(os.environ)
    with Redis.from_url(server_url, socket_connect_timeout=CONNECT_TIMEOUT_SECONDS) as server:
        database_count = int(server.config_get("databases")["databases"])
    number = database_number(worker_id, database_count=database_count)
    return urlunsplit(urlsplit(server_url)._replace(path=f"/{number}"))


@pytest.fixture
def redis_url(redis_database_url: str) -> str:
    """The worker's database URL, empty at the start of the case."""
    with Redis.from_url(redis_database_url) as database:
        database.flushdb()
    return redis_database_url


def aged_epochs() -> dict[str, int]:
    """The epochs of the app and of the GPU holds, for ``MSET``: dated as on a Redis that has
    run longer than any lock lasts."""
    return dict(
        aged_epoch(key_prefix=prefix) for prefix in (REDIS_KEY_PREFIX, GPU_HOLD_KEY_PREFIX)
    )


def settle_the_real_servers_epoch(redis_url: str) -> None:
    """Date the epochs as on a Redis that has run longer than any lock lasts."""
    with Redis.from_url(redis_url) as server:
        server.mset(aged_epochs())


def lose_everything(redis_url: str) -> None:
    """What a Redis restart does to the keys."""
    with Redis.from_url(redis_url) as server:
        server.flushdb()
