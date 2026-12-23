"""The users of ``docker/redis/users.acl`` on a real Redis: what each may do and is refused.

The server is shared by every test process, so each case sets the rules of one line under a
user name of its own and reads ACL LOG for that name only.
"""

from __future__ import annotations

import asyncio
import json
import secrets
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from typing import NamedTuple
from urllib.parse import urlsplit, urlunsplit

import pytest
from redis import Redis as SyncRedis
from redis.asyncio import Redis
from redis.exceptions import NoPermissionError
from support.redis_server import settle_the_real_servers_epoch
from support.repository_root import REPOSITORY_ROOT
from support.wrapper_deps import make_deps
from tandem import Liveness, Script, StoreError, wake_channel
from webauth.rate_limit import RedisRateLimitBackend

from songmaker_acestep_worker.__main__ import create_redis
from songmaker_acestep_worker.heartbeat import (
    HeartbeatLoop,
    admitted_key,
    gpu_hold_blocks_generation,
    gpu_hold_matches,
    gpu_hold_remaining_seconds,
    read_queue_depth,
    release_gpu_hold,
    renew_gpu_hold,
    reserve_gpu_hold,
    worker_state_key,
)
from songmaker_acestep_worker.lm_failure import (
    LM_FAILURE_EXIT_CODE,
    leave_if_lm_failed,
    lm_failure_key,
    retry_failed_load,
)
from songmaker_acestep_worker.subprocess_runner import LmInitFailedError
from songmaker_cli.acestep_state import admit_generation, download_key, download_locks
from songmaker_cli.constants import REDIS_KEY_PREFIX, REDIS_RL_IP_PREFIX
from songmaker_cli.cron_schedule import cron_deadlines
from songmaker_cli.job_queue import JobQueue, app_wake_channel
from songmaker_cli.redis_client import create_async_redis
from songmaker_cli.worker_liveness import owner_leases

pytestmark = pytest.mark.integration

RULES_FILE = REPOSITORY_ROOT / "docker" / "redis" / "users.acl"
WORKER = "acestep-worker-0"


def _rules_by_user() -> dict[str, list[str]]:
    lines = (line.split() for line in RULES_FILE.read_text().splitlines())
    return {name: rules for _keyword, name, *rules in lines}


class CaseUser(NamedTuple):
    """A user of this case alone, and the URL that signs in as it."""

    name: str
    url: str


@pytest.fixture
def admin(redis_url: str) -> Iterator[SyncRedis]:
    """The test server's own user on the case's database, its epochs settled."""
    settle_the_real_servers_epoch(redis_url)
    with SyncRedis.from_url(redis_url, decode_responses=True) as client:
        yield client


@pytest.fixture
def user_of(admin: SyncRedis, redis_url: str) -> Iterator[Callable[[str], CaseUser]]:
    """A user with the rules of one line of the file, removed after the case.

    The password and ``+select`` are the test's: each test process has a database of its own.
    """
    names: list[str] = []

    def create(role: str) -> CaseUser:
        name, password = f"{role}-{secrets.token_hex(8)}", secrets.token_hex(16)
        names.append(name)
        admin.execute_command(
            "ACL", "SETUSER", name, *_rules_by_user()[role], f">{password}", "+select",
        )
        server = urlsplit(redis_url)
        signed_in = server._replace(netloc=f"{name}:{password}@{server.hostname}:{server.port}")
        return CaseUser(name, urlunsplit(signed_in))

    yield create
    for name in names:
        admin.acl_deluser(name)


def _refusals(admin: SyncRedis, user: CaseUser) -> set[tuple[str, str, str]]:
    """What ACL LOG holds for the user: why, from where and what was refused."""
    length = int(admin.config_get("acllog-max-len")["acllog-max-len"])
    return {
        (entry["reason"], entry["context"], entry["object"])
        for entry in admin.acl_log(count=length)
        if entry["username"] == user.name
    }


def _run_as[T](
    user: CaseUser,
    create_client: Callable[[str], Redis],
    scenario: Callable[[Redis], Awaitable[T]],
) -> T:
    async def run() -> T:
        client = create_client(user.url)
        try:
            return await scenario(client)
        finally:
            await client.aclose()

    return asyncio.run(run())


def _heartbeat_loop(redis: Redis) -> HeartbeatLoop:
    async def state() -> dict[str, object]:
        return {"gpu_healthy": True}

    return HeartbeatLoop(redis=redis, worker_id=WORKER, state_provider=state)


async def _heartbeat_until_shutdown(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    loop = _heartbeat_loop(redis)
    await loop.publish_once()
    assert json.loads(admin.get(worker_state_key(WORKER)))["gpu_healthy"] is True
    await loop.shutdown()
    assert not admin.exists(worker_state_key(WORKER))


async def _start_clean_up(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    assert await reserve_gpu_hold(redis, WORKER) is not None
    admin.sadd(admitted_key(WORKER), "job-1")
    await _heartbeat_loop(redis).clear_orphaned_queue()
    assert not admin.exists(admitted_key(WORKER))
    assert not await gpu_hold_blocks_generation(redis, WORKER)


async def _queue_depth(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    admin.sadd(admitted_key(WORKER), "job-1", "job-2")
    assert await read_queue_depth(redis, WORKER) == 2


async def _lm_failure(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    deps, _fake_redis = make_deps(tmp_path)
    exit_codes: list[int] = []
    deps.redis, deps.request_shutdown = redis, exit_codes.append
    await leave_if_lm_failed(deps, "sft", LmInitFailedError("the LM did not come up"))
    assert (admin.get(lm_failure_key(WORKER)), exit_codes) == ("sft", [LM_FAILURE_EXIT_CODE])
    await retry_failed_load(deps)
    assert not admin.exists(lm_failure_key(WORKER))


async def _gpu_hold(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    generation = await reserve_gpu_hold(redis, WORKER)
    assert generation is not None
    assert await gpu_hold_matches(redis, WORKER, generation)
    assert await gpu_hold_blocks_generation(redis, WORKER)
    assert await gpu_hold_remaining_seconds(redis, WORKER) is not None
    assert await renew_gpu_hold(redis, WORKER, generation)
    assert await release_gpu_hold(redis, WORKER, generation)
    assert not await gpu_hold_blocks_generation(redis, WORKER)


@pytest.mark.parametrize(
    "use",
    [_heartbeat_until_shutdown, _start_clean_up, _queue_depth, _lm_failure, _gpu_hold],
    ids=["heartbeat", "start-clean-up", "queue-depth", "lm-failure", "gpu-hold"],
)
def test_the_gpu_worker_is_allowed_what_the_worker_does(
    use: Callable[[Redis, SyncRedis, Path], Awaitable[None]],
    user_of: Callable[[str], CaseUser],
    admin: SyncRedis,
    tmp_path: Path,
) -> None:
    user = user_of("gpu-worker")

    _run_as(user, create_redis, lambda redis: use(redis, admin, tmp_path))

    assert _refusals(admin, user) == set()


def test_the_gpu_worker_gets_a_script_loaded_that_redis_does_not_know(
    user_of: Callable[[str], CaseUser], admin: SyncRedis,
) -> None:
    user = user_of("gpu-worker")

    async def scenario(redis: Redis) -> object:
        return await Script(redis, f"return '{user.name}'").run([], [])

    assert _run_as(user, create_redis, scenario) == user.name.encode()
    assert _refusals(admin, user) == set()


def _rate_limit_keys(app: Redis, admin: SyncRedis) -> tuple[str, ...]:
    RedisRateLimitBackend(admin, REDIS_RL_IP_PREFIX).is_allowed(
        "203.0.113.1", limit=1, window_seconds=60,
    )
    return tuple(admin.scan_iter(f"{REDIS_RL_IP_PREFIX}:*"))


@pytest.mark.parametrize(
    "keys_of",
    [
        lambda app, admin: (owner_leases(app).keys.expiry, owner_leases(app).keys.generation),
        lambda app, admin: (owner_leases(app).keys.epoch,),
        lambda app, admin: (
            cron_deadlines(app).keys.due,
            cron_deadlines(app).keys.claimed,
            cron_deadlines(app).keys.claim,
        ),
        lambda app, admin: (
            download_locks(app).keys.expiry,
            download_locks(app).keys.generation,
            download_key("sft"),
        ),
        _rate_limit_keys,
    ],
    ids=["owner-lease", "app-epoch", "cron-deadline", "download-lock", "rate-limit"],
)
def test_the_gpu_worker_is_refused_reading_and_writing_the_apps_keys(
    keys_of: Callable[[Redis, SyncRedis], tuple[str, ...]],
    user_of: Callable[[str], CaseUser],
    admin: SyncRedis,
    redis_url: str,
) -> None:
    user = user_of("gpu-worker")
    keys = keys_of(create_async_redis(redis_url), admin)
    assert keys

    async def scenario(redis: Redis) -> None:
        forge = Script(redis, "return redis.call('SET', ARGV[1], 'forged')")
        for key in keys:
            with pytest.raises(NoPermissionError):
                await redis.get(key)
            with pytest.raises(NoPermissionError):
                await redis.set(key, "forged")
            with pytest.raises(StoreError):
                await forge.run([], [key])

    _run_as(user, create_redis, scenario)

    assert _refusals(admin, user) == {
        ("key", context, key) for context in ("toplevel", "lua") for key in keys
    }


def test_the_gpu_worker_is_refused_a_wake(
    user_of: Callable[[str], CaseUser], admin: SyncRedis,
) -> None:
    user = user_of("gpu-worker")

    async def scenario(redis: Redis) -> None:
        channel, address = app_wake_channel(redis), wake_channel(REDIS_KEY_PREFIX)
        forge = Script(redis, "return redis.call('PUBLISH', ARGV[1], 'forged')")
        with pytest.raises(StoreError):
            await channel.publish(JobQueue.MUSIC)
        with pytest.raises(StoreError):
            await forge.run([], [address])

    _run_as(user, create_redis, scenario)

    assert _refusals(admin, user) == {
        ("command", "toplevel", "publish"), ("command", "lua", "publish"),
    }


@pytest.mark.parametrize("role", ["gpu-worker", "app"])
@pytest.mark.parametrize(
    "command",
    [
        ("CONFIG", "SET", "maxmemory", "0"),
        ("ACL", "SETUSER", "intruder"),
        ("FLUSHALL",),
        ("KEYS", "*"),
        ("MONITOR",),
        ("SHUTDOWN",),
    ],
    ids=["config-set", "acl-setuser", "flushall", "keys", "monitor", "shutdown"],
)
def test_no_user_may_administer_redis(
    command: tuple[str, ...],
    role: str,
    user_of: Callable[[str], CaseUser],
    admin: SyncRedis,
) -> None:
    answer = admin.acl_dryrun(user_of(role).name, *command)

    assert "no permissions to run" in answer


def test_the_app_takes_a_lease_sends_a_wake_and_admits_a_job(
    user_of: Callable[[str], CaseUser], admin: SyncRedis,
) -> None:
    user = user_of("app")

    async def scenario(redis: Redis) -> None:
        await owner_leases(redis).renew("web-1")
        assert (await owner_leases(redis).state(["web-1"]))["web-1"].liveness is Liveness.ALIVE
        await app_wake_channel(redis).publish(JobQueue.MUSIC)
        assert await admit_generation(redis, WORKER, "job-1") is None

    _run_as(user, create_async_redis, scenario)

    assert admin.smembers(admitted_key(WORKER)) == {"job-1"}
    assert _refusals(admin, user) == set()


def test_the_rules_file_opens_no_way_in_without_a_password() -> None:
    rules = _rules_by_user()

    assert set(rules) == {"gpu-worker", "app"}
    assert not [
        rule
        for line in rules.values()
        for rule in line
        if rule == "nopass" or rule.startswith((">", "#"))
    ]
