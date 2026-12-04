from __future__ import annotations

import os
import shutil
import sys
import threading
from collections.abc import Callable, Mapping
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from logline import RequestLineMiddleware, configure
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import ExponentialBackoff
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from songmaker_acestep_engine.constants import MODEL_CONFIG_PATHS
from songmaker_acestep_worker.gpu_util import check_gpu_health, read_gpu_vram_stats
from songmaker_acestep_worker.heartbeat import HeartbeatLoop
from songmaker_acestep_worker.lora_training import default_train_lora_runner
from songmaker_acestep_worker.model_cache import ModelCache
from songmaker_acestep_worker.registry_client import RegistryClient, WorkerRegistration
from songmaker_acestep_worker.settings import WorkerSettings, get_worker_settings
from songmaker_acestep_worker.subprocess_runner import make_acestep_runner
from songmaker_acestep_worker.task_inputs import InputPool
from songmaker_acestep_worker.task_store import TaskStore
from songmaker_acestep_worker.wrapper import (
    WorkerDeps,
    build_state_payload,
    create_app,
    default_generate_runner,
)

SERVICE_NAME = "songmaker-acestep-worker"
# Bounds the wait for open responses once the server was asked to stop.
GRACEFUL_SHUTDOWN_SECONDS = 10
# A running take's polling thread outlives its cancelled coroutine and holds the interpreter
# open for the poll timeout, so a requested exit is forced after this long.
FORCED_EXIT_SECONDS = GRACEFUL_SHUTDOWN_SECONDS + 20.0
REDIS_RETRY_ATTEMPTS = 3
REDIS_SOCKET_TIMEOUT_SECONDS = 2.0

DEFAULT_MODEL_SIZES_GB: dict[str, float] = {
    "turbo": 6.0,
    "sft": 6.0,
    "xl-turbo": 12.0,
    "xl-sft": 12.0,
    "xl-base": 12.0,
}
# The 4B LM is about 8 GB of bf16 weights, plus the 1.13 GB KV floor and about
# 1.4 GB of CUDA context (docs/acestep.md); the smaller 1.7B LM only evicts sooner.
LM_DECLARED_SIZE_GB = 10.0


def declared_model_sizes(settings: WorkerSettings) -> dict[str, float]:
    lm_size_gb = LM_DECLARED_SIZE_GB if settings.acestep_init_llm else 0.0
    return {
        mode: DEFAULT_MODEL_SIZES_GB.get(mode, 6.0) + lm_size_gb for mode in MODEL_CONFIG_PATHS
    }


def prepare_local_root(root: Path, setting: str, apart_from: Mapping[str, Path]) -> Path:
    """Return an emptied container-local root; refuse one that overlaps a tree it must not touch."""
    resolved = root.resolve()
    for description, tree in apart_from.items():
        other = tree.resolve()
        if resolved.is_relative_to(other) or other.is_relative_to(resolved):
            raise ValueError(f"{setting} {root} must not overlap {description} {tree}")
    root.mkdir(parents=True, exist_ok=True)
    for entry in root.iterdir():
        if entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
        else:
            entry.unlink()
    return root


def create_redis(url: str) -> Redis:
    """The worker's client: it rides out a Redis restart, replays a command whose reply a lost
    connection took (redis-py 5.x retries only the errors named in ``retry_on_error``) and times
    out on a silent Redis, as tandem's locks require."""
    return Redis.from_url(
        url,
        decode_responses=False,
        retry=Retry(ExponentialBackoff(), REDIS_RETRY_ATTEMPTS),
        retry_on_error=[RedisConnectionError, RedisTimeoutError],
        socket_connect_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
    )


def build_deps(settings: WorkerSettings | None = None) -> WorkerDeps:
    settings = settings or get_worker_settings()
    worker_id = settings.worker_id
    checkpoint_dir = Path(settings.acestep_checkpoint_dir)
    shared_audio_root = Path(settings.shared_audio_root)
    shared = {"the shared audio root": shared_audio_root}
    audio_dir = prepare_local_root(Path(settings.audio_output_dir), "audio_output_dir", shared)
    input_pool = InputPool(
        prepare_local_root(
            Path(settings.input_pool_dir),
            "input_pool_dir",
            {**shared, "audio_output_dir": audio_dir},
        ),
        settings.input_max_bytes,
        settings.input_pool_max_bytes,
    )

    redis_client = create_redis(settings.redis_url)

    def log_sink(line: str) -> None:
        cache.set_loading_log_line(line)

    loader, unloader = make_acestep_runner(
        checkpoint_dir=checkpoint_dir,
        base_port=settings.acestep_inner_port,
        vram_budget_gb=settings.vram_budget_gb,
        gpu_id=settings.gpu_id,
        on_log_line=log_sink,
    )
    cache = ModelCache(
        vram_budget_gb=settings.vram_budget_gb,
        model_sizes=declared_model_sizes(settings),
        loader=loader,
        unloader=unloader,
        vram_reader=lambda: read_gpu_vram_stats(settings.gpu_id or 0),
    )
    task_store = TaskStore()

    deps = WorkerDeps(
        worker_id=worker_id,
        cache=cache,
        task_store=task_store,
        heartbeat=None,  # type: ignore[arg-type]
        redis=redis_client,
        registry_client=None,
        registration=None,
        checkpoint_dir=checkpoint_dir,
        audio_output_dir=audio_dir,
        internal_token=settings.songmaker_internal_token.get_secret_value(),
        shared_audio_root=shared_audio_root,
        training_workspace_dirname=settings.acestep_training_workspace_dirname,
        generate_runner=default_generate_runner,
        train_lora_runner=default_train_lora_runner,
        gpu_health_checker=lambda: check_gpu_health(settings.gpu_id or 0),
        input_pool=input_pool,
    )

    deps.heartbeat = HeartbeatLoop(
        redis=redis_client,
        worker_id=worker_id,
        state_provider=lambda: build_state_payload(deps),
    )

    if settings.control_plane_url:
        attach_control_plane_registration(deps, settings, settings.control_plane_url)

    return deps


def attach_control_plane_registration(
    deps: WorkerDeps, settings: WorkerSettings, control_plane_url: str,
) -> None:
    deps.registry_client = RegistryClient(
        control_plane_url=control_plane_url,
        internal_token=settings.songmaker_internal_token.get_secret_value(),
    )
    deps.registration = WorkerRegistration(
        worker_id=settings.worker_id,
        host=settings.worker_host or settings.worker_id,
        port=settings.worker_port,
        gpu_id=settings.gpu_id,
        vram_total_gb=settings.vram_budget_gb,
    )


def build_app(deps: WorkerDeps) -> FastAPI:
    """The worker's app as it is served: every request writes a request line in its trace."""
    app = create_app(deps)
    app.add_middleware(RequestLineMiddleware)
    return app


def serve(
    deps: WorkerDeps,
    host: str,
    port: int,
    *,
    force_exit: Callable[[int], object] = os._exit,
    forced_exit_seconds: float = FORCED_EXIT_SECONDS,
) -> int:
    """Run the server until it stops; returns the exit code the process owes.

    A start that fails exits through uvicorn's `SystemExit(STARTUP_FAILURE)` instead of returning.
    A requested exit that the shutdown does not finish within `forced_exit_seconds` ends the
    process through `force_exit`, so a running take cannot delay the restart.
    """
    server = uvicorn.Server(
        uvicorn.Config(
            build_app(deps),
            host=host,
            port=port,
            log_config=None,
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
        )
    )
    exit_codes: list[int] = []
    watchdogs: list[threading.Timer] = []

    def request_shutdown(exit_code: int) -> None:
        # A signal would make uvicorn re-raise it after the shutdown and lose the exit code.
        exit_codes.append(exit_code)
        server.should_exit = True
        watchdog = threading.Timer(forced_exit_seconds, force_exit, args=(exit_code,))
        watchdog.daemon = True
        watchdogs.append(watchdog)
        watchdog.start()

    deps.request_shutdown = request_shutdown
    try:
        server.run()
    finally:
        # Once run() has returned no executor thread is left to hold the process.
        for watchdog in watchdogs:
            watchdog.cancel()
    return exit_codes[0] if exit_codes else 0


def main(serve_deps: Callable[[WorkerDeps, str, int], int] = serve) -> None:
    settings = get_worker_settings()
    configure(SERVICE_NAME)
    exit_code = serve_deps(build_deps(settings), settings.worker_bind_host, settings.worker_port)
    if exit_code:
        sys.exit(exit_code)


if __name__ == "__main__":  # pragma: no cover
    main()
