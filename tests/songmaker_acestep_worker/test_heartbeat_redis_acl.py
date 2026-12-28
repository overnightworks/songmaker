"""The users of ``docker/redis/users.acl`` on a real Redis: what each may do and is refused.

The server is shared by every test process, so each case sets the rules of one line under a
user name of its own and reads ACL LOG for that name only.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
from pydantic import SecretStr
from redis import Redis as SyncRedis
from redis.asyncio import Redis
from redis.exceptions import NoPermissionError
from support.redis_server import CaseUser, rules_by_user
from support.wrapper_deps import make_deps
from tandem import Liveness, Script, StoreError, wake_channel
from tandem.keys import lapse_keys
from webauth.rate_limit import RedisRateLimitBackend

from songmaker_acestep_engine.constants import admitted_key, lm_failure_key, worker_state_key
from songmaker_acestep_engine.worker_redis import (
    ACESTEP_LEASE_FAMILY,
    GPU_HOLD_KEY_PREFIX,
    acestep_worker_leases,
    gpu_hold_cause,
    read_queue_depth,
)
from songmaker_acestep_worker.__main__ import create_redis
from songmaker_acestep_worker.heartbeat import (
    HeartbeatLoop,
    gpu_hold_matches,
    gpu_hold_remaining_seconds,
    release_gpu_hold,
    renew_gpu_hold,
    reserve_gpu_hold,
    serve_acestep_lapses,
)
from songmaker_acestep_worker.lm_failure import (
    LM_FAILURE_EXIT_CODE,
    leave_if_lm_failed,
    retry_failed_load,
)
from songmaker_acestep_worker.subprocess_runner import LmInitFailedError
from songmaker_cli.acestep_state import admit_generation, download_key, download_locks
from songmaker_cli.constants import REDIS_KEY_PREFIX, REDIS_RL_IP_PREFIX
from songmaker_cli.cron_schedule import cron_deadlines
from songmaker_cli.job_types import WorkerLivenessSignal
from songmaker_cli.job_queue import JobQueue, app_wake_channel
from songmaker_cli.redis_client import create_async_redis
from songmaker_cli.worker_liveness import owner_leases, worker_kind_leases

pytestmark = pytest.mark.integration

WORKER = "acestep-worker-0"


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
    create_client: Callable[[str, SecretStr], Redis],
    scenario: Callable[[Redis], Awaitable[T]],
) -> T:
    async def run() -> T:
        client = create_client(user.url, user.password)
        try:
            return await scenario(client)
        finally:
            await client.aclose()

    return asyncio.run(run())


def _heartbeat_loop(redis: Redis, gpu: dict[str, object] | None = None) -> HeartbeatLoop:
    """A loop whose GPU health is what ``gpu`` says at each tick; healthy when not given."""
    reported = {"gpu_healthy": True} if gpu is None else gpu

    async def state() -> dict[str, object]:
        return dict(reported)

    return HeartbeatLoop(redis=redis, worker_id=WORKER, state_provider=state)


async def _lease_liveness(redis: Redis) -> Liveness:
    return (await acestep_worker_leases(redis).state([WORKER]))[WORKER].liveness


async def _heartbeat_until_shutdown(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    loop = _heartbeat_loop(redis)
    await loop.publish_once()
    await loop.publish_once()
    assert json.loads(admin.get(worker_state_key(WORKER)))["gpu_healthy"] is True
    assert await _lease_liveness(redis) is Liveness.ALIVE
    await loop.shutdown()
    assert not admin.exists(worker_state_key(WORKER))
    assert await _lease_liveness(redis) is Liveness.GONE


async def _broken_gpu_tick(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    gpu = {"gpu_healthy": True}
    loop = _heartbeat_loop(redis, gpu)
    await loop.publish_once()
    gpu["gpu_healthy"] = False
    await loop.publish_once()
    assert await _lease_liveness(redis) is Liveness.GONE


async def _lapse_serving(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    lapses = lapse_keys(GPU_HOLD_KEY_PREFIX, ACESTEP_LEASE_FAMILY)
    leases = acestep_worker_leases(redis)
    ended = await leases.renew(WORKER)
    assert await leases.end(WORKER, ended.generation)
    assert admin.exists(lapses.due)
    serving = asyncio.create_task(serve_acestep_lapses(redis))
    try:
        async with asyncio.timeout(5):
            while admin.exists(lapses.due, lapses.claimed, lapses.claim):
                await asyncio.sleep(0.01)
    finally:
        serving.cancel()
        await asyncio.wait([serving])


async def _start_clean_up(redis: Redis, admin: SyncRedis, tmp_path: Path) -> None:
    assert await reserve_gpu_hold(redis, WORKER) is not None
    admin.sadd(admitted_key(WORKER), "job-1")
    await _heartbeat_loop(redis).clear_orphaned_queue()
    assert not admin.exists(admitted_key(WORKER))
    assert await gpu_hold_cause(redis, WORKER) is None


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
    assert await gpu_hold_cause(redis, WORKER) is not None
    assert await gpu_hold_remaining_seconds(redis, WORKER) is not None
    assert await renew_gpu_hold(redis, WORKER, generation)
    assert await release_gpu_hold(redis, WORKER, generation)
    assert await gpu_hold_cause(redis, WORKER) is None


@pytest.mark.parametrize(
    "use",
    [
        _heartbeat_until_shutdown,
        _broken_gpu_tick,
        _lapse_serving,
        _start_clean_up,
        _queue_depth,
        _lm_failure,
        _gpu_hold,
    ],
    ids=[
        "heartbeat",
        "broken-gpu",
        "lapse-serving",
        "start-clean-up",
        "queue-depth",
        "lm-failure",
        "gpu-hold",
    ],
)
def test_the_gpu_worker_is_allowed_what_the_worker_does(
    use: Callable[[Redis, SyncRedis, Path], Awaitable[None]],
    redis_user_of: Callable[..., CaseUser],
    redis_admin: SyncRedis,
    tmp_path: Path,
) -> None:
    user = redis_user_of("gpu-worker")

    _run_as(user, create_redis, lambda redis: use(redis, redis_admin, tmp_path))

    assert _refusals(redis_admin, user) == set()


def test_the_gpu_worker_gets_a_script_loaded_that_redis_does_not_know(
    redis_user_of: Callable[..., CaseUser], redis_admin: SyncRedis,
) -> None:
    user = redis_user_of("gpu-worker")

    async def scenario(redis: Redis) -> object:
        return await Script(redis, f"return '{user.name}'").run([], [])

    assert _run_as(user, create_redis, scenario) == user.name.encode()
    assert _refusals(redis_admin, user) == set()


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
        lambda app, admin: (
            worker_kind_leases(app, WorkerLivenessSignal.MUSIC).keys.expiry,
            worker_kind_leases(app, WorkerLivenessSignal.MUSIC).keys.generation,
        ),
    ],
    ids=[
        "owner-lease",
        "app-epoch",
        "cron-deadline",
        "download-lock",
        "rate-limit",
        "music-worker-lease",
    ],
)
def test_the_gpu_worker_is_refused_reading_and_writing_the_apps_keys(
    keys_of: Callable[[Redis, SyncRedis], tuple[str, ...]],
    redis_user_of: Callable[..., CaseUser],
    redis_admin: SyncRedis,
    redis_url: str,
) -> None:
    user = redis_user_of("gpu-worker")
    keys = keys_of(create_async_redis(redis_url), redis_admin)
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

    assert _refusals(redis_admin, user) == {
        ("key", context, key) for context in ("toplevel", "lua") for key in keys
    }


def _lease_rule(redis_url: str) -> str:
    """The rule of the GPU worker's line that opens the keys of the ACE-Step workers' leases."""
    key = acestep_worker_leases(create_async_redis(redis_url)).keys.expiry
    (rule,) = [
        rule
        for rule in rules_by_user()["gpu-worker"]
        if rule.startswith("~") and fnmatchcase(key, rule[1:])
    ]
    return rule


def _user_without(rule: str, redis_user_of: Callable[..., CaseUser]) -> CaseUser:
    """A GPU worker with every key rule of its line but ``rule``."""
    other_keys = [
        kept for kept in rules_by_user()["gpu-worker"] if kept.startswith("~") and kept != rule
    ]
    return redis_user_of("gpu-worker", "resetkeys", *other_keys)


def test_a_gpu_worker_without_the_lease_rule_starts_ticks_and_shuts_down(
    redis_user_of: Callable[..., CaseUser],
    redis_admin: SyncRedis,
    redis_url: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user = _user_without(_lease_rule(redis_url), redis_user_of)
    lease_expiry = acestep_worker_leases(create_async_redis(redis_url)).keys.expiry

    async def scenario(redis: Redis) -> None:
        loop = _heartbeat_loop(redis)
        await loop.clear_orphaned_queue()
        for _tick in range(2):
            await loop.publish_once()
            assert redis_admin.exists(worker_state_key(WORKER))
        assert not redis_admin.exists(lease_expiry)
        await loop.shutdown()
        assert not redis_admin.exists(worker_state_key(WORKER))

    with caplog.at_level(logging.WARNING):
        _run_as(user, create_redis, scenario)

    assert [
        record.__dict__["part"]
        for record in caplog.records
        if record.message == "heartbeat.publish_failed"
    ] == ["lease_renewal", "lease_renewal", "lease_end"]


def test_a_running_gpu_worker_holds_the_lease_at_the_tick_after_its_rules_gain_it(
    redis_user_of: Callable[..., CaseUser], redis_admin: SyncRedis, redis_url: str,
) -> None:
    rule = _lease_rule(redis_url)
    user = _user_without(rule, redis_user_of)

    async def scenario(redis: Redis) -> None:
        loop = _heartbeat_loop(redis)
        await loop.publish_once()
        assert not redis_admin.exists(acestep_worker_leases(redis).keys.expiry)
        redis_admin.execute_command("ACL", "SETUSER", user.name, rule)
        await loop.publish_once()
        assert await _lease_liveness(redis) is Liveness.ALIVE

    _run_as(user, create_redis, scenario)


def test_the_gpu_worker_is_refused_a_wake(
    redis_user_of: Callable[..., CaseUser], redis_admin: SyncRedis,
) -> None:
    user = redis_user_of("gpu-worker")

    async def scenario(redis: Redis) -> None:
        channel, address = app_wake_channel(redis), wake_channel(REDIS_KEY_PREFIX)
        forge = Script(redis, "return redis.call('PUBLISH', ARGV[1], 'forged')")
        with pytest.raises(StoreError):
            await channel.publish(JobQueue.MUSIC)
        with pytest.raises(StoreError):
            await forge.run([], [address])

    _run_as(user, create_redis, scenario)

    assert _refusals(redis_admin, user) == {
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
    redis_user_of: Callable[..., CaseUser],
    redis_admin: SyncRedis,
) -> None:
    answer = redis_admin.acl_dryrun(redis_user_of(role).name, *command)

    assert "no permissions to run" in answer


def test_the_app_takes_a_lease_sends_a_wake_and_admits_a_job(
    redis_user_of: Callable[..., CaseUser], redis_admin: SyncRedis,
) -> None:
    user = redis_user_of("app")

    async def scenario(redis: Redis) -> None:
        await owner_leases(redis).renew("web-1")
        assert (await owner_leases(redis).state(["web-1"]))["web-1"].liveness is Liveness.ALIVE
        await app_wake_channel(redis).publish(JobQueue.MUSIC)
        assert await admit_generation(redis, WORKER, "job-1") is None

    _run_as(user, create_async_redis, scenario)

    assert redis_admin.smembers(admitted_key(WORKER)) == {"job-1"}
    assert _refusals(redis_admin, user) == set()


def test_the_rules_file_opens_no_way_in_without_a_password() -> None:
    rules = rules_by_user()

    assert set(rules) == {"gpu-worker", "app"}
    assert not [
        rule
        for line in rules.values()
        for rule in line
        if rule == "nopass" or rule.startswith((">", "#"))
    ]
