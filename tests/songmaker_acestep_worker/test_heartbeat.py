from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import fakeredis
import fakeredis.aioredis
import pytest
from redis.exceptions import NoPermissionError
from support.redis_server import aged_epochs
from support.wrapper_deps import settled_fake_redis
from tandem import Liveness

from songmaker_acestep_engine.constants import admitted_key, worker_state_key
from songmaker_acestep_engine.worker_redis import (
    GPU_HOLD_LASTS,
    acestep_worker_leases,
    gpu_hold_locks,
)
from songmaker_acestep_worker.heartbeat import HeartbeatLoop, reserve_gpu_hold

pytestmark = pytest.mark.integration


def _run(coro):
    return asyncio.run(coro)


def _make_loop(provider=None, interval=0.05, ttl=2):
    redis = settled_fake_redis()

    async def default_provider() -> dict[str, object]:
        return {"loaded": [{"mode": "sft", "size_gb": 0}], "queue_depth": 3}

    return HeartbeatLoop(
        redis=redis,
        worker_id="acestep-worker-0",
        state_provider=provider or default_provider,
        interval_seconds=interval,
        ttl_seconds=ttl,
    ), redis


def test_publish_once_writes_to_redis() -> None:
    async def go():
        loop, redis = _make_loop()
        await loop.publish_once()
        raw = await redis.get(worker_state_key("acestep-worker-0"))
        ttl = await redis.ttl(worker_state_key("acestep-worker-0"))
        return raw, ttl

    raw, ttl = _run(go())
    assert raw is not None
    payload = json.loads(raw)
    assert payload["loaded"] == [{"mode": "sft", "size_gb": 0}]
    assert "last_heartbeat_at" in payload
    assert 0 < ttl <= 2


def test_publish_once_does_not_renew_a_gpu_hold() -> None:
    async def go() -> tuple[str | None, timedelta | None]:
        loop, redis = _make_loop()
        await reserve_gpu_hold(redis, "acestep-worker-0")
        before = await gpu_hold_locks(redis).state("acestep-worker-0")
        await loop.publish_once()
        after = await gpu_hold_locks(redis).state("acestep-worker-0")
        assert before.remaining is not None
        assert after.remaining is not None
        return after.generation, before.remaining - after.remaining

    generation, renewed_by = _run(go())

    assert generation is not None
    assert renewed_by >= timedelta(0)
    assert renewed_by < GPU_HOLD_LASTS


def test_clear_orphaned_queue_ends_the_hold_of_a_previous_process() -> None:
    async def go():
        loop, redis = _make_loop()
        await redis.sadd(admitted_key("acestep-worker-0"), "job-1")
        previous_hold = await gpu_hold_locks(redis).acquire("acestep-worker-0")
        await loop.clear_orphaned_queue()
        return (
            previous_hold,
            await redis.scard(admitted_key("acestep-worker-0")),
            await gpu_hold_locks(redis).state("acestep-worker-0"),
        )

    previous_hold, depth, hold = _run(go())

    assert previous_hold is not None
    assert depth == 0
    assert hold.liveness is Liveness.GONE


class _ReplacingTheHoldAfterTheFirstScript(fakeredis.aioredis.FakeRedis):
    """A client whose hold is taken by another process once its first script has answered."""

    def __init__(self, *, server, replace_hold) -> None:
        super().__init__(server=server, decode_responses=False)
        self._replace_hold = replace_hold
        self._replaced = False

    async def evalsha(self, *args, **kwargs):
        reply = await super().evalsha(*args, **kwargs)
        if not self._replaced:
            self._replaced = True
            await self._replace_hold()
        return reply


def test_clear_orphaned_queue_leaves_a_hold_taken_after_its_state_read() -> None:
    worker_id = "acestep-worker-0"

    async def go():
        server = fakeredis.FakeServer()
        fakeredis.FakeRedis(server=server).mset(aged_epochs())
        other = fakeredis.aioredis.FakeRedis(server=server, decode_responses=False)
        previous = await gpu_hold_locks(other).acquire(worker_id)
        assert previous is not None
        replacement: list[str] = []

        async def replace_hold() -> None:
            assert await gpu_hold_locks(other).release(worker_id, previous)
            acquired = await gpu_hold_locks(other).acquire(worker_id)
            assert acquired is not None
            replacement.append(acquired)

        loop = HeartbeatLoop(
            redis=_ReplacingTheHoldAfterTheFirstScript(server=server, replace_hold=replace_hold),
            worker_id=worker_id,
            state_provider=_no_state,
        )
        await loop.clear_orphaned_queue()
        return replacement, await gpu_hold_locks(other).state(worker_id)

    replacement, hold = _run(go())

    assert hold.liveness is Liveness.ALIVE
    assert hold.generation == replacement[0]


async def _no_state() -> dict[str, object]:
    return {}


def test_start_stop_cycles() -> None:
    async def go():
        loop, redis = _make_loop(interval=0.05)
        loop.start()
        await asyncio.sleep(0.12)
        running = loop.is_running
        await loop.stop()
        not_running = loop.is_running
        raw = await redis.get(worker_state_key("acestep-worker-0"))
        return running, not_running, raw

    running, not_running, raw = _run(go())
    assert running
    assert not not_running
    assert raw is not None


def test_start_idempotent() -> None:
    async def go():
        loop, _ = _make_loop()
        loop.start()
        first_task = loop._task
        loop.start()
        second_task = loop._task
        await loop.stop()
        return first_task, second_task

    first, second = _run(go())
    assert first is second


def test_shutdown_deletes_state_key() -> None:
    async def go():
        loop, redis = _make_loop()
        await loop.publish_once()
        await loop.shutdown()
        return await redis.get(worker_state_key("acestep-worker-0"))

    assert _run(go()) is None


def test_publish_failure_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    async def go():
        async def bad_provider() -> dict[str, object]:
            raise RuntimeError("provider died")

        loop, _ = _make_loop(provider=bad_provider, interval=0.05)
        loop.start()
        await asyncio.sleep(0.08)
        await loop.stop()

    _run(go())
    assert "state" in _failed_parts(caplog)


def test_stop_without_start_is_safe() -> None:
    async def go():
        loop, _ = _make_loop()
        await loop.stop()

    _run(go())


def test_stop_handles_externally_cancelled_task() -> None:
    async def go():
        loop, _ = _make_loop()
        loop.start()
        await asyncio.sleep(0)
        assert loop._task is not None
        loop._task.cancel()
        await loop.stop()

    _run(go())


def test_stop_ends_cancelled_when_cancelled_while_waiting_for_the_loop() -> None:
    """defect:#1509 -- cancelling stop() while it waited for the loop was swallowed."""

    async def go():
        publishing = asyncio.Event()
        finish_publishing = asyncio.Event()

        async def slow_provider() -> dict[str, object]:
            publishing.set()
            await finish_publishing.wait()
            return {}

        loop, _ = _make_loop(provider=slow_provider)
        loop.start()
        await publishing.wait()
        stopping = asyncio.create_task(loop.stop())
        await asyncio.sleep(0)
        stopping.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stopping
        finish_publishing.set()
        await loop.stop()
        return loop.is_running

    assert not _run(go())


WORKER = "acestep-worker-0"
HEALTHY = {"gpu_healthy": True}
BROKEN = {"gpu_healthy": False}


def _failed_parts(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.__dict__["part"]
        for record in caplog.records
        if record.message == "heartbeat.publish_failed"
    ]


def _gpu_loop(redis, gpu: dict[str, object]) -> HeartbeatLoop:
    """A loop whose GPU health is what ``gpu`` says at each tick."""

    async def state() -> dict[str, object]:
        return dict(gpu)

    return HeartbeatLoop(redis=redis, worker_id=WORKER, state_provider=state)


async def _lease(redis):
    return (await acestep_worker_leases(redis).state([WORKER]))[WORKER]


def test_healthy_ticks_hold_the_lease_under_one_generation() -> None:
    async def go():
        redis = settled_fake_redis()
        loop = _gpu_loop(redis, HEALTHY)
        await loop.publish_once()
        first = await _lease(redis)
        await loop.publish_once()
        return first, await _lease(redis)

    first, second = _run(go())

    assert first.liveness is Liveness.ALIVE
    assert second.liveness is Liveness.ALIVE
    assert second.generation == first.generation


@pytest.mark.parametrize("broken", [BROKEN, {}], ids=["unhealthy", "health-not-said"])
def test_a_broken_gpu_ends_the_lease_in_its_tick_and_recovery_starts_a_new_one(
    broken: dict[str, object],
) -> None:
    async def go():
        redis = settled_fake_redis()
        gpu = dict(HEALTHY)
        loop = _gpu_loop(redis, gpu)
        seen = []
        for reported in (HEALTHY, broken, broken, HEALTHY):
            gpu.clear()
            gpu.update(reported)
            await loop.publish_once()
            seen.append((await _lease(redis), await redis.exists(worker_state_key(WORKER))))
        return seen

    seen = _run(go())

    assert [lease.liveness for lease, _ in seen] == [
        Liveness.ALIVE, Liveness.GONE, Liveness.GONE, Liveness.ALIVE,
    ]
    assert seen[3][0].generation != seen[0][0].generation
    assert [state_key for _, state_key in seen] == [1, 1, 1, 1]


@pytest.mark.parametrize(
    ("gpu", "goes_on"), [(HEALTHY, True), (BROKEN, False)], ids=["healthy", "broken"],
)
def test_a_restarted_worker_goes_on_with_its_predecessors_lease_only_when_healthy(
    gpu: dict[str, object], goes_on: bool,
) -> None:
    async def go():
        redis = settled_fake_redis()
        await _gpu_loop(redis, HEALTHY).publish_once()
        predecessor = await _lease(redis)
        successor = _gpu_loop(redis, gpu)
        await successor.clear_orphaned_queue()
        await successor.publish_once()
        return predecessor, await _lease(redis)

    predecessor, lease = _run(go())

    assert predecessor.liveness is Liveness.ALIVE
    if goes_on:
        assert lease.generation == predecessor.generation
    else:
        assert lease.liveness is Liveness.GONE


class _Refusing(fakeredis.aioredis.FakeRedis):
    """A client Redis refuses the commands named in ``refused``."""

    def __init__(self) -> None:
        server = fakeredis.FakeServer()
        fakeredis.FakeRedis(server=server).mset(aged_epochs())
        super().__init__(server=server, decode_responses=False)
        self.refused: set[str] = set()

    async def set(self, *args, **kwargs):
        self._refuse("set")
        return await super().set(*args, **kwargs)

    async def delete(self, *args, **kwargs):
        self._refuse("delete")
        return await super().delete(*args, **kwargs)

    async def evalsha(self, *args, **kwargs):
        self._refuse("evalsha")
        return await super().evalsha(*args, **kwargs)

    def _refuse(self, command: str) -> None:
        if command in self.refused:
            raise NoPermissionError(command)


def test_a_tick_whose_state_write_failed_makes_no_lease_call() -> None:
    async def go():
        redis = _Refusing()
        redis.refused = {"set"}
        with pytest.raises(NoPermissionError):
            await _gpu_loop(redis, HEALTHY).publish_once()
        redis.refused = set()
        return await _lease(redis)

    assert _run(go()).liveness is Liveness.GONE


async def _refuse_the_lease_scripts(redis: _Refusing) -> None:
    redis.refused = {"evalsha"}


async def _garble_the_generation(redis: _Refusing) -> None:
    keys = acestep_worker_leases(redis).keys
    seconds, _ = await redis.time()
    await redis.zadd(keys.expiry, {WORKER: (seconds + 60) * 1000})
    await redis.hset(keys.generation, WORKER, b"\xff")


@pytest.mark.parametrize(
    "fail_the_lease", [_refuse_the_lease_scripts, _garble_the_generation],
    ids=["refused", "undecodable"],
)
@pytest.mark.parametrize(
    ("gpu", "part"), [(HEALTHY, "lease_renewal"), (BROKEN, "lease_end")],
    ids=["healthy", "broken"],
)
def test_a_failed_lease_call_stops_neither_the_tick_nor_the_shutdown(
    fail_the_lease,
    gpu: dict[str, object],
    part: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def go():
        redis = _Refusing()
        await fail_the_lease(redis)
        loop = _gpu_loop(redis, gpu)
        await loop.publish_once()
        published = await redis.exists(worker_state_key(WORKER))
        await loop.shutdown()
        return published, await redis.exists(worker_state_key(WORKER))

    published, left = _run(go())

    assert (published, left) == (1, 0)
    assert _failed_parts(caplog) == [part, "lease_end"]


def test_shutdown_ends_the_lease() -> None:
    async def go():
        redis = settled_fake_redis()
        loop = _gpu_loop(redis, HEALTHY)
        await loop.publish_once()
        held = await _lease(redis)
        await loop.shutdown()
        return held, await _lease(redis)

    held, left = _run(go())

    assert (held.liveness, left.liveness) == (Liveness.ALIVE, Liveness.GONE)


def test_shutdown_survives_a_refused_removal_of_the_state_key(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def go():
        redis = _Refusing()
        loop = _gpu_loop(redis, HEALTHY)
        await loop.publish_once()
        redis.refused = {"delete"}
        await loop.shutdown()
        return await _lease(redis)

    assert _run(go()).liveness is Liveness.GONE
    assert _failed_parts(caplog) == ["state_removal"]
