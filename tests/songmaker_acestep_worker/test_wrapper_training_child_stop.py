"""After a LoRA training the worker stops that mode's child before it releases the GPU hold."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TypeVar

import fakeredis.aioredis
import httpx
import pytest
from redis.asyncio import Redis
from support.model_cache_use import is_in_use
from support.wrapper_deps import reserved_gpu_hold, settled_fake_redis

from songmaker_acestep_engine.constants import MODE_NOT_LOADED_DETAIL
from songmaker_acestep_worker.heartbeat import HeartbeatLoop, gpu_hold_locks
from songmaker_acestep_worker.model_cache import LoadedModel, ModelCache
from songmaker_acestep_worker.models import (
    GenerationTaskResult,
    TrainLoraRequest,
    TrainLoraTaskResult,
)
from songmaker_acestep_worker.subprocess_runner import SubprocessHandle, make_acestep_runner
from songmaker_acestep_worker.task_store import TaskStore
from songmaker_acestep_worker.wrapper import (
    TrainLoraResources,
    WorkerDeps,
    build_state_payload,
    create_app,
    create_gpu_hold_handover_task,
    renew_gpu_hold_until_done,
    run_train_lora_with_cleanup,
)

pytestmark = pytest.mark.integration


_HEADERS = {"X-Internal-Token": "test-internal-token"}
_GENERATE_BODY = {"mode": "sft", "config": {"prompt": "test", "lyrics": ""}}
_HANG_GUARD_SECONDS = 5
_HOLD_DETAIL = "GPU is held for LoRA training"

_T = TypeVar("_T")
Unloader = Callable[[LoadedModel], Awaitable[None]]
TrainingRunner = Callable[..., Awaitable[None]]


async def _training_succeeds(store: TaskStore, task_id: str, **_: object) -> None:
    await store.mark_running(task_id)
    await store.complete(task_id, TrainLoraTaskResult(mode="sft", adapter_dir="/adapter"))


async def _training_fails(store: TaskStore, task_id: str, **_: object) -> None:
    await store.mark_running(task_id)
    await store.fail(task_id, "training blew up")


async def _training_runs_until_cancelled(store: TaskStore, task_id: str, **_: object) -> None:
    await store.mark_running(task_id)
    await asyncio.Event().wait()


async def _generation_completes(store: TaskStore, task_id: str, **_: object) -> None:
    await store.mark_running(task_id)
    await store.complete(task_id, GenerationTaskResult(mode="sft", seed=1))


@dataclass(frozen=True)
class _GpuHold:
    redis: Redis
    worker_id: str

    async def exists(self) -> bool:
        return (await gpu_hold_locks(self.redis).state(self.worker_id)).generation is not None

    async def lapse(self) -> None:
        await self.redis.zrem(gpu_hold_locks(self.redis).keys.expiry, self.worker_id)


@dataclass
class _Worker:
    deps: WorkerDeps
    children: list[SubprocessHandle] = field(default_factory=list)
    hold_existed_when_child_stopped: list[bool] = field(default_factory=list)
    task_id: str = ""
    hold_token: str = ""

    @property
    def redis(self) -> Redis:
        return self.deps.redis

    async def hold_exists(self) -> bool:
        return await _GpuHold(self.redis, self.deps.worker_id).exists()

    def app_client(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=create_app(self.deps))
        return httpx.AsyncClient(transport=transport, base_url="http://worker", headers=_HEADERS)

    async def start_training(self, runner: TrainingRunner, mode: str = "sft") -> asyncio.Task[None]:
        deps = self.deps
        loaded = await deps.cache.acquire_for_use(mode)
        token = await reserved_gpu_hold(self.redis, deps.worker_id)
        self.hold_token = token
        task_id = await create_gpu_hold_handover_task(deps, token, train_epochs=1)
        assert task_id is not None
        renew_task = asyncio.create_task(
            renew_gpu_hold_until_done(self.redis, deps.worker_id, token)
        )
        request = TrainLoraRequest.model_construct(mode=mode, hold_token=token)
        resources = TrainLoraResources(loaded=loaded, renew_task=renew_task, task_id=task_id)
        self.task_id = task_id
        return asyncio.create_task(
            run_train_lora_with_cleanup(deps, request, request, runner, resources)
        )

    async def train(self, runner: TrainingRunner, mode: str = "sft") -> None:
        await (await self.start_training(runner, mode))

    async def assert_everything_released(self, mode: str = "sft") -> None:
        assert not await self.hold_exists()
        assert not await is_in_use(self.deps.cache, mode)
        assert self.hold_token not in self.deps.gpu_hold_handover_tokens
        assert mode not in self.deps.cache.loaded_modes()


def _worker_deps(
    cache: ModelCache, redis: fakeredis.aioredis.FakeRedis, tmp_path: Path, worker_id: str
) -> WorkerDeps:
    deps = WorkerDeps(
        worker_id=worker_id,
        cache=cache,
        task_store=TaskStore(),
        heartbeat=HeartbeatLoop(
            redis=redis,
            worker_id=worker_id,
            state_provider=lambda: build_state_payload(deps),
        ),
        redis=redis,
        registry_client=None,
        registration=None,
        checkpoint_dir=tmp_path,
        audio_output_dir=tmp_path / "audio",
        internal_token="test-internal-token",
        generate_runner=_generation_completes,
    )
    return deps


@pytest.fixture
def make_worker(
    tmp_path: Path, fake_uv, free_port: Callable[[], int]
) -> Iterator[Callable[..., _Worker]]:
    started: list[SubprocessHandle] = []

    def make(
        *,
        unloader_wrapper: Callable[[_GpuHold, Unloader], Unloader] | None = None,
        init_llm: bool = True,
    ) -> _Worker:
        redis = settled_fake_redis()
        _, production_unloader = make_acestep_runner(
            checkpoint_dir=tmp_path, base_port=free_port(), vram_budget_gb=24.0
        )
        body = fake_uv.health(llm_initialized=init_llm)
        children: list[SubprocessHandle] = []
        worker_id = "acestep-worker-0"
        hold = _GpuHold(redis, worker_id)
        hold_existed_when_child_stopped: list[bool] = []

        async def observing(model: LoadedModel) -> None:
            hold_existed_when_child_stopped.append(await hold.exists())
            await production_unloader(model)

        async def loader(mode: str) -> LoadedModel:
            handle = await asyncio.to_thread(fake_uv.start, body, mode=mode, init_llm=init_llm)
            children.append(handle)
            started.append(handle)
            return LoadedModel(mode=mode, handle=handle, port=handle.port)

        cache = ModelCache(
            vram_budget_gb=24.0,
            model_sizes={"sft": 6.0, "turbo": 6.0},
            loader=loader,
            unloader=unloader_wrapper(hold, observing) if unloader_wrapper else observing,
        )
        deps = _worker_deps(cache, redis, tmp_path, worker_id)
        return _Worker(
            deps=deps,
            children=children,
            hold_existed_when_child_stopped=hold_existed_when_child_stopped,
        )

    yield make
    for handle in started:
        handle.process.kill()
        handle.process.wait()


async def _within(awaitable: Awaitable[_T]) -> _T:
    return await asyncio.wait_for(awaitable, timeout=_HANG_GUARD_SECONDS)


async def _run_pending_tasks() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def _alive(handle: SubprocessHandle) -> bool:
    return handle.process.poll() is None


@pytest.mark.parametrize(
    ("runner", "state"),
    [
        pytest.param(_training_succeeds, "done", id="success"),
        pytest.param(_training_fails, "error", id="failure"),
    ],
)
def test_training_stops_the_child_before_the_hold_is_released(
    make_worker, runner: TrainingRunner, state: str
) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        await worker.train(runner)

        assert worker.hold_existed_when_child_stopped == [True]
        assert not _alive(worker.children[0])
        await worker.assert_everything_released()
        snapshot = await worker.deps.task_store.get(worker.task_id)
        assert snapshot is not None
        assert snapshot.state == state

    asyncio.run(scenario())


def test_cancelled_training_stops_the_child_before_the_hold_is_released(make_worker) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        owner = await worker.start_training(_training_runs_until_cancelled)
        await asyncio.sleep(0)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

        assert worker.hold_existed_when_child_stopped == [True]
        assert not _alive(worker.children[0])
        await worker.assert_everything_released()
        snapshot = await worker.deps.task_store.get(worker.task_id)
        assert snapshot is not None
        assert snapshot.state == "running"

    asyncio.run(scenario())


def test_cancel_request_stops_the_training_and_a_generation_is_admitted(make_worker) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        started = asyncio.Event()

        async def training(store: TaskStore, task_id: str, **_: object) -> None:
            try:
                started.set()
                await _training_runs_until_cancelled(store, task_id)
            except asyncio.CancelledError:
                await store.fail(task_id, "cancelled")
                raise

        owner = await worker.start_training(training)
        await _within(started.wait())
        async with worker.app_client() as client:
            answer = await client.post(f"/tasks/{worker.task_id}/cancel")
            await _within(owner)
            assert (await client.post("/load_model", json={"mode": "sft"})).status_code == 200
            admitted = await client.post("/generate", json=_GENERATE_BODY)

        assert (answer.status_code, admitted.status_code) == (204, 200)
        assert worker.hold_existed_when_child_stopped == [True]
        assert not _alive(worker.children[0])
        assert not await worker.hold_exists()
        snapshot = await worker.deps.task_store.get(worker.task_id)
        assert snapshot is not None
        assert (snapshot.state, snapshot.error) == ("error", "cancelled")
        await worker.deps.cache.evict_all()

    asyncio.run(scenario())


def test_cancel_request_before_the_training_runs_still_releases_everything(make_worker) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        owner = await worker.start_training(_training_runs_until_cancelled)
        async with worker.app_client() as client:
            await worker.deps.task_store.request_cancel(worker.task_id)
            await _within(owner)
            assert (await client.get(f"/tasks/{worker.task_id}")).status_code == 200

        await worker.assert_everything_released()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("runner", "state"),
    [
        pytest.param(_training_succeeds, "done", id="succeeded"),
        pytest.param(_training_fails, "error", id="failed"),
    ],
)
def test_cancel_request_does_not_disturb_a_training_that_ended(
    make_worker, runner: TrainingRunner, state: str
) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        ended = asyncio.Event()
        clearing = asyncio.Event()
        cleared = asyncio.Event()

        async def training_still_clearing_up(store: TaskStore, task_id: str, **_: object) -> None:
            await runner(store, task_id)
            ended.set()
            await clearing.wait()
            cleared.set()

        owner = await worker.start_training(training_still_clearing_up)
        await _within(ended.wait())
        before = await worker.deps.task_store.get(worker.task_id)
        async with worker.app_client() as client:
            answer = await client.post(f"/tasks/{worker.task_id}/cancel")
        await _run_pending_tasks()
        clearing.set()
        await _within(owner)

        assert answer.status_code == 204
        assert cleared.is_set()
        after = await worker.deps.task_store.get(worker.task_id)
        assert after == before
        assert after is not None
        assert after.state == state

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("task", "status"),
    [
        pytest.param("generate", 409, id="a-generation"),
        pytest.param("download", 409, id="a-download"),
        pytest.param(None, 404, id="an-unknown-task"),
    ],
)
def test_cancel_request_takes_only_a_training(make_worker, task, status: int) -> None:
    async def scenario() -> None:
        worker = make_worker()
        store = worker.deps.task_store
        task_id = "no-such-task" if task is None else await store.create(task)
        async with worker.app_client() as client:
            answer = await client.post(f"/tasks/{task_id}/cancel")
        assert answer.status_code == status

    asyncio.run(scenario())


def test_next_take_after_a_training_reloads_a_fresh_child(make_worker) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        await worker.train(_training_succeeds)

        async with worker.app_client() as client:
            refused = await client.post("/generate", json=_GENERATE_BODY)
            assert refused.status_code == 409
            assert refused.json()["detail"] == MODE_NOT_LOADED_DETAIL.format(mode="sft")
            assert (await client.post("/load_model", json={"mode": "sft"})).status_code == 200
            admitted = await client.post("/generate", json=_GENERATE_BODY)

        assert admitted.status_code == 200
        assert len(worker.children) == 2
        assert worker.children[0].process.pid != worker.children[1].process.pid
        assert _alive(worker.children[1])
        await worker.deps.cache.evict_all()

    asyncio.run(scenario())


def test_training_stops_the_child_the_same_way_with_the_lm_off(make_worker) -> None:
    async def scenario() -> None:
        worker = make_worker(init_llm=False)
        await worker.deps.cache.load("sft")
        await worker.train(_training_succeeds)

        assert worker.hold_existed_when_child_stopped == [True]
        assert not _alive(worker.children[0])
        await worker.assert_everything_released()

    asyncio.run(scenario())


def test_failing_stop_still_releases_everything_and_is_logged(
    make_worker, caplog: pytest.LogCaptureFixture
) -> None:

    def failing_wrapper(_hold: _GpuHold, observing: Unloader) -> Unloader:
        async def unloader(model: LoadedModel) -> None:
            await observing(model)
            raise RuntimeError("child would not stop")

        return unloader

    async def scenario() -> None:
        worker = make_worker(unloader_wrapper=failing_wrapper)
        await worker.deps.cache.load("sft")
        await worker.deps.cache.pin("sft")
        with pytest.raises(RuntimeError, match="child would not stop"):
            await worker.train(_training_succeeds)

        assert worker.hold_existed_when_child_stopped == [True]
        await worker.assert_everything_released()
        assert worker.deps.cache.snapshot().pinned == ("sft",)

    with caplog.at_level("ERROR"):
        asyncio.run(scenario())
    assert "child would not stop" in caplog.text


def test_training_cancelled_while_the_child_stops_still_releases_everything(make_worker) -> None:
    async def scenario() -> None:
        stopping = asyncio.Event()

        def blocking_wrapper(_hold: _GpuHold, observing: Unloader) -> Unloader:
            async def unloader(model: LoadedModel) -> None:
                await observing(model)
                stopping.set()
                await asyncio.Event().wait()

            return unloader

        worker = make_worker(unloader_wrapper=blocking_wrapper)
        await worker.deps.cache.load("sft")
        owner = await worker.start_training(_training_succeeds)
        await _within(stopping.wait())
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

        await worker.assert_everything_released()

    asyncio.run(scenario())


def test_use_above_one_leaves_the_child_running_and_is_logged(
    make_worker, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        await worker.deps.cache.acquire_for_use("sft")
        await worker.train(_training_succeeds)

        assert worker.hold_existed_when_child_stopped == []
        assert _alive(worker.children[0])
        assert await is_in_use(worker.deps.cache, "sft")
        assert not await worker.hold_exists()
        await worker.deps.cache.evict_all()

    with caplog.at_level("WARNING"):
        asyncio.run(scenario())
    assert any(
        r.name == "songmaker_acestep_worker.model_cache" and r.levelname == "WARNING"
        for r in caplog.records
    )


def test_training_leaves_another_loaded_mode_running(make_worker) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        await worker.deps.cache.load("turbo")
        await worker.deps.cache.acquire_for_use("turbo")
        await worker.train(_training_succeeds)

        assert worker.deps.cache.loaded_modes() == ["turbo"]
        assert await is_in_use(worker.deps.cache, "turbo")
        assert _alive(worker.children[1])
        await worker.deps.cache.evict_all()

    asyncio.run(scenario())


def test_pinned_mode_is_pinned_again_when_the_next_take_reloads_it(make_worker) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        await worker.deps.cache.pin("sft")
        await worker.train(_training_succeeds)

        assert worker.deps.cache.loaded_modes() == []
        assert worker.deps.cache.snapshot().pinned == ("sft",)
        await worker.deps.cache.load("sft")
        assert worker.deps.cache.snapshot().pinned == ("sft",)
        await worker.deps.cache.evict_all()

    asyncio.run(scenario())


def test_cleanup_after_the_shutdown_evicted_everything_raises_nothing(make_worker) -> None:
    async def scenario() -> None:
        worker = make_worker()
        await worker.deps.cache.load("sft")
        owner = await worker.start_training(_training_runs_until_cancelled)
        await asyncio.sleep(0)
        await worker.deps.cache.evict_all()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await owner

        await worker.assert_everything_released()

    asyncio.run(scenario())


@pytest.mark.parametrize("hold_lapses", [False, True], ids=["hold-stands", "hold-lapsed"])
def test_take_during_the_stop_never_reaches_the_old_child(make_worker, hold_lapses: bool) -> None:
    holder: dict[str, asyncio.Event] = {}

    def gated_wrapper(hold: _GpuHold, observing: Unloader) -> Unloader:
        async def unloader(model: LoadedModel) -> None:
            await observing(model)
            if hold_lapses:
                await hold.lapse()
            holder["stopping"].set()
            await _within(holder["proceed"].wait())

        return unloader

    async def scenario() -> None:
        holder["stopping"], holder["proceed"] = asyncio.Event(), asyncio.Event()
        worker = make_worker(unloader_wrapper=gated_wrapper)
        await worker.deps.cache.load("sft")
        owner = await worker.start_training(_training_succeeds)
        await _within(holder["stopping"].wait())

        async with worker.app_client() as client:
            take = asyncio.create_task(client.post("/generate", json=_GENERATE_BODY))
            if hold_lapses:
                await _run_pending_tasks()
                assert not take.done()
                holder["proceed"].set()
                response = await _within(take)
            else:
                response = await _within(take)
                holder["proceed"].set()
        await owner

        assert response.status_code == 409
        expected = MODE_NOT_LOADED_DETAIL.format(mode="sft") if hold_lapses else _HOLD_DETAIL
        assert response.json()["detail"] == expected

    asyncio.run(scenario())
