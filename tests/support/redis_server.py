"""A shared Redis server for wire-protocol integration tests, one database per xdist worker.

The server is the one `TEST_REDIS_URL` names: a service container in CI, the throwaway
container of `scripts/test_postgresql.sh` locally. A worker selects the database numbered
like its worker and flushes it before each case, so no case sees another's keys.
"""

import os
import re
import secrets
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from pydantic import SecretStr
from redis import Redis
from redis.exceptions import AuthenticationError
from support.repository_root import REPOSITORY_ROOT
from tandem.testing import aged_epoch

from songmaker_cli.acestep_state import GPU_HOLD_KEY_PREFIX
from songmaker_cli.constants import REDIS_KEY_PREFIX

REDIS_SERVER_VARIABLE = "TEST_REDIS_URL"
WITHOUT_XDIST = "master"
XDIST_WORKER = re.compile(r"gw(\d+)")
CONNECT_TIMEOUT_SECONDS = 5
RULES_FILE = REPOSITORY_ROOT / "docker" / "redis" / "users.acl"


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


def rules_by_user(users_file: Path = RULES_FILE) -> dict[str, list[str]]:
    """The rules of each line of a users file, by default ``docker/redis/users.acl``."""
    lines = (line.split() for line in users_file.read_text().splitlines())
    return {name: rules for _keyword, name, *rules in lines}


@dataclass(frozen=True)
class CaseUser:
    """A user of one case alone; ``url`` names it and holds no password, as ``REDIS_URL`` does."""

    name: str
    url: str
    password: SecretStr

    def passwords(self) -> CasePasswords:
        """What a case of this user may give a process: its password, a wrong one or none."""
        return CasePasswords(self.password, SecretStr(secrets.token_hex(16)))


@dataclass(frozen=True)
class CasePasswords:
    """The user's own password and one Redis does not know, by what a case gives a process."""

    right: SecretStr
    wrong: SecretStr

    def sent(self, given: str) -> str:
        """The password a process given ``right``, ``wrong`` or ``missing`` signs in with."""
        return {
            "right": self.right.get_secret_value(),
            "wrong": self.wrong.get_secret_value(),
            "missing": "",
        }[given]

    def environment(self, given: str) -> dict[str, str]:
        """What the process reads the password from; a missing one is no variable at all."""
        return {} if given == "missing" else {"REDIS_PASSWORD": self.sent(given)}

    def appear_in(self, output: str) -> bool:
        return any(
            password.get_secret_value() in output for password in (self.right, self.wrong)
        )


def refusal_of(user: CaseUser, password: str) -> str:
    """What Redis says to a client that signs in as the user with that password."""
    with Redis.from_url(user.url, password=password) as client:
        with pytest.raises(AuthenticationError) as refusal:
            client.ping()
    return str(refusal.value)


@pytest.fixture
def redis_admin(redis_url: str) -> Iterator[Redis]:
    """The test server's own user on the case's database, its epochs settled."""
    settle_the_real_servers_epoch(redis_url)
    with Redis.from_url(redis_url, decode_responses=True) as client:
        yield client


@pytest.fixture
def redis_user_of(redis_admin: Redis, redis_url: str) -> Iterator[Callable[..., CaseUser]]:
    """A user with the rules of one line of the file, removed after the case.

    The password, ``+select`` and any further rule are the test's: each test process has a
    database of its own.
    """
    names: list[str] = []

    def create(role: str, *further_rules: str) -> CaseUser:
        name, password = f"{role}-{secrets.token_hex(8)}", secrets.token_hex(16)
        names.append(name)
        redis_admin.execute_command(
            "ACL", "SETUSER", name, *rules_by_user()[role], f">{password}", "+select",
            *further_rules,
        )
        server = urlsplit(redis_url)
        named = server._replace(netloc=f"{name}@{server.hostname}:{server.port}")
        return CaseUser(name, urlunsplit(named), SecretStr(password))

    yield create
    for name in names:
        redis_admin.acl_deluser(name)
