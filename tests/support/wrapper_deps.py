"""Fakes for the ACE-Step worker wrapper's dependencies and its internal-token headers."""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import fakeredis
import fakeredis.aioredis
from redis.asyncio import Redis
from redis.exceptions import NoPermissionError
from support.redis_server import aged_epochs
from tandem import LeaseState

from songmaker_acestep_engine.models import AceStepConfig
from songmaker_acestep_engine.worker_redis import acestep_worker_leases, gpu_hold_locks
from songmaker_acestep_worker.heartbeat import HeartbeatLoop, reserve_gpu_hold
from songmaker_acestep_worker.lora_training import TrainingUploads
from songmaker_acestep_worker.model_cache import LoadedModel, ModelCache, VramReader
from songmaker_acestep_worker.models import GenerationTaskResult
from songmaker_acestep_worker.task_inputs import InputPool, InputRef, InputSuffix
from songmaker_acestep_worker.task_store import TaskStore
from songmaker_acestep_worker.wrapper import WorkerDeps, build_state_payload

INTERNAL_TOKEN_HEADER = "X-Internal-Token"
INTERNAL_TOKEN = "test-internal-token"
INTERNAL_HEADERS = {INTERNAL_TOKEN_HEADER: INTERNAL_TOKEN}


def run(coro):
    return asyncio.run(coro)


def http_scope(
    path: str, *, method: str = "GET", query_string: bytes = b"", spec_version: str = "2.0",
) -> dict:
    """A raw ASGI HTTP scope for the worker app, carrying the internal-token headers."""
    return {
        "type": "http", "asgi": {"version": "3.0", "spec_version": spec_version},
        "http_version": "1.1", "method": method,
        "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query_string,
        "root_path": "", "server": ("worker", 80), "client": ("music", 1),
        "headers": [(b"host", b"worker"), *(
            (name.lower().encode(), value.encode()) for name, value in INTERNAL_HEADERS.items()
        )],
    }


def _settled_server() -> fakeredis.FakeServer:
    server = fakeredis.FakeServer()
    fakeredis.FakeRedis(server=server).mset(aged_epochs())
    return server


def settled_fake_redis() -> fakeredis.aioredis.FakeRedis:
    """A worker's Redis that has run longer than a GPU hold lasts, as it finds it in operation."""
    return fakeredis.aioredis.FakeRedis(server=_settled_server(), decode_responses=False)


class RefusingRedis(fakeredis.aioredis.FakeRedis):
    """A settled worker's Redis that refuses the commands named in ``refused``."""

    def __init__(self) -> None:
        super().__init__(server=_settled_server(), decode_responses=False)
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


def make_deps(
    tmp_path: Path,
    *,
    vram_reader: VramReader | None = None,
    model_sizes: dict[str, float] | None = None,
    model_loader: Callable[[str], Awaitable[LoadedModel]] | None = None,
    redis: fakeredis.aioredis.FakeRedis | None = None,
) -> tuple[WorkerDeps, fakeredis.aioredis.FakeRedis]:
    redis = settled_fake_redis() if redis is None else redis
    loaded_log: list[str] = []

    async def loader(mode: str) -> LoadedModel:
        loaded_log.append(mode)
        return LoadedModel(mode=mode, handle=f"handle-{mode}", port=8101)

    async def unloader(_: LoadedModel) -> None:
        return None

    cache = ModelCache(
        vram_budget_gb=24.0,
        model_sizes=model_sizes if model_sizes is not None else {"sft": 6.0, "xl-sft": 12.0},
        loader=model_loader or loader,
        unloader=unloader,
        vram_reader=vram_reader,
    )
    task_store = TaskStore()

    async def fake_generate_runner(
        store: TaskStore,
        task_id: str,
        *,
        mode: str,
        config: AceStepConfig,
        port: int,
        audio_output_dir: Path,
    ) -> None:
        await store.mark_running(task_id)
        await store.complete(task_id, GenerationTaskResult(mode=mode, seed=42))

    deps = WorkerDeps(
        worker_id="acestep-worker-0",
        cache=cache,
        task_store=task_store,
        heartbeat=HeartbeatLoop(
            redis=redis,
            worker_id="acestep-worker-0",
            state_provider=lambda: build_state_payload(deps),
        ),
        redis=redis,
        registry_client=None,
        registration=None,
        checkpoint_dir=tmp_path,
        audio_output_dir=tmp_path / "audio",
        internal_token=INTERNAL_TOKEN,
        generate_runner=fake_generate_runner,
    )
    return deps, redis


async def gpu_hold_generation(redis: fakeredis.aioredis.FakeRedis, worker_id: str) -> str | None:
    """The generation of the worker's live GPU hold, or None when none is held."""
    return (await gpu_hold_locks(redis).state(worker_id)).generation


async def acestep_lease(redis: Redis, worker_id: str) -> LeaseState:
    """What the lease of the ACE-Step worker says of it now."""
    return (await acestep_worker_leases(redis).state([worker_id]))[worker_id]


def gpu_reporting_heartbeat(
    redis: Redis, worker_id: str, gpu: Mapping[str, object],
) -> HeartbeatLoop:
    """A heartbeat whose published state is what ``gpu`` holds at each tick."""

    async def state() -> dict[str, object]:
        return dict(gpu)

    return HeartbeatLoop(redis=redis, worker_id=worker_id, state_provider=state)


def failed_heartbeat_parts(records: Iterable[logging.LogRecord]) -> list[str]:
    """What of the heartbeat each of its logged failures names, in their order."""
    return [
        record.__dict__["part"]
        for record in records
        if record.getMessage() == "heartbeat.publish_failed"
    ]


async def reserved_gpu_hold(redis: fakeredis.aioredis.FakeRedis, worker_id: str) -> str:
    """The generation of a new GPU hold on the worker; the reserve must have succeeded."""
    generation = await reserve_gpu_hold(redis, worker_id)
    assert generation
    return generation


def training_runner_environment(tmp_path: Path) -> dict[str, Any]:
    """What the wrapper hands the training runner besides the task and its request."""
    uploads = TrainingUploads(pool=InputPool(tmp_path / "inputs"), result_dir=tmp_path / "results")
    return {
        "port": 8001,
        "checkpoint_dir": tmp_path / "safe-root",
        "training_workspace_dirname": "training",
        "uploads": uploads,
    }


def input_ref(content: bytes, suffix: InputSuffix = InputSuffix.WAV) -> InputRef:
    return InputRef(sha256=hashlib.sha256(content).hexdigest(), suffix=suffix)


def pool_files(pool: InputPool) -> list[str]:
    return sorted(entry.name for entry in pool.root.iterdir()) if pool.root.exists() else []
