"""Every Redis client signs in as the user its address names, with the password of the secret
file ``redis_password``, on a real Redis."""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import Callable
from functools import partial
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError
from pydantic_settings import BaseSettings
from redis import Redis
from redis.asyncio import Redis as AsyncRedis
from support.app_processes import (
    LOOPBACK,
    MUSIC_WORKER_COMMAND,
    READY_DEADLINE_SECONDS,
    SCORING_WORKER_COMMAND,
    ChildProcess,
    WebProcesses,
    environment_name,
    free_port,
    leased_owner_ids,
    poll_until,
)
from support.redis_server import CaseUser, refusal_of
from support.repository_root import REPOSITORY_ROOT

from songmaker_acestep_worker.__main__ import create_redis as create_gpu_worker_redis
from songmaker_acestep_worker.settings import WorkerSettings
from songmaker_cli.redis_client import create_async_redis, create_redis
from songmaker_cli.settings import RedisConnectionSettings, Settings

pytestmark = pytest.mark.integration

GPU_WORKER_COMMAND = ["-m", "songmaker_acestep_worker"]


@pytest.fixture(autouse=True)
def _no_password_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REDIS_PASSWORD", raising=False)


def _answer_to(client: Redis | AsyncRedis, *command: str) -> object:
    if isinstance(client, Redis):
        with client:
            return client.execute_command(*command)

    async def ask() -> object:
        async with client:
            return await client.execute_command(*command)

    return asyncio.run(ask())


def _who_signed_in(
    settings_class: type[BaseSettings], create_client: Callable, secrets_dir: Path,
) -> str:
    settings = settings_class(_secrets_dir=secrets_dir)
    client = create_client(settings.redis_url, settings.redis_password)
    answer = _answer_to(client, "ACL", "WHOAMI")
    return answer.decode() if isinstance(answer, bytes) else answer


every_client = pytest.mark.parametrize(
    ("role", "settings_class", "create_client"),
    [
        ("app", Settings, create_redis),
        ("app", Settings, create_async_redis),
        ("app", RedisConnectionSettings, create_async_redis),
        ("gpu-worker", WorkerSettings, create_gpu_worker_redis),
    ],
    ids=["web", "web-and-workers-asyncio", "readiness-probe", "gpu-worker"],
)


@every_client
def test_a_client_signs_in_with_the_password_file_as_the_user_its_address_names(
    role: str,
    settings_class: type[BaseSettings],
    create_client: Callable,
    redis_user_of: Callable[..., CaseUser],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    user = redis_user_of(role, "+acl|whoami")
    monkeypatch.setenv("REDIS_URL", user.url)
    (tmp_path / "redis_password").write_text(f"{user.password.get_secret_value()}\n")

    assert _who_signed_in(settings_class, create_client, tmp_path) == user.name


@every_client
def test_without_a_password_file_an_open_redis_answers_the_client(
    role: str,
    settings_class: type[BaseSettings],
    create_client: Callable,
    redis_url: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("REDIS_URL", redis_url)

    assert _who_signed_in(settings_class, create_client, tmp_path) == "default"


def test_a_refused_setting_does_not_show_the_password_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # Short, as a longer input dict is cut in the middle.
    password = secrets.token_hex(4)
    monkeypatch.delenv("REDIS_URL")
    (tmp_path / "redis_password").write_text(password)

    with pytest.raises(ValidationError, match="redis_url") as refusal:
        RedisConnectionSettings(_secrets_dir=tmp_path)

    leaked = password in str(refusal.value)
    assert not leaked


def _launch_web(
    cluster: WebProcesses, environment: dict[str, str], redis_admin: Redis, root: Path,
) -> tuple[ChildProcess, Callable[[], bool]]:
    web = cluster.launch_web("web", environment=environment)
    return web, partial(_answers, f"{web.url}/health", 200)


def _launch_queue_worker(
    command: list[str],
    cluster: WebProcesses,
    environment: dict[str, str],
    redis_admin: Redis,
    root: Path,
) -> tuple[ChildProcess, Callable[[], bool]]:
    worker = cluster.launch_worker("worker", command, environment=environment)
    return worker, lambda: bool(leased_owner_ids(redis_admin))


def _launch_gpu_worker(
    cluster: WebProcesses, environment: dict[str, str], redis_admin: Redis, root: Path,
) -> tuple[ChildProcess, Callable[[], bool]]:
    port = free_port()
    directories = ("audio_output_dir", "input_pool_dir", "shared_audio_root",
                   "acestep_checkpoint_dir")
    worker = cluster.launch_worker(
        "gpu-worker",
        GPU_WORKER_COMMAND,
        environment={
            **environment,
            **{
                environment_name(WorkerSettings, field): str(root / f"gpu-{field}")
                for field in directories
            },
            environment_name(WorkerSettings, "worker_id"): "gpu-worker-0",
            environment_name(WorkerSettings, "worker_port"): str(port),
        },
    )
    # A host without a GPU answers 503; any answer says the start is over.
    return worker, partial(_answers, f"http://{LOOPBACK}:{port}/health", None)


def _launch_fake_training_worker(
    cluster: WebProcesses, environment: dict[str, str], redis_admin: Redis, root: Path,
) -> tuple[ChildProcess, Callable[[], bool]]:
    """The GPU worker the Voices stack runs in place of the real one."""
    port = free_port()
    internal_token = root / "internal-token"
    internal_token.write_text(secrets.token_hex(16))
    worker = cluster.launch_worker(
        "fake-training-worker",
        [str(REPOSITORY_ROOT / "tests" / "support" / "fake_training_worker.py")],
        environment={
            **environment,
            "SONGMAKER_INTERNAL_TOKEN_FILE": str(internal_token),
            "AUDIO_OUTPUT_DIR": str(root / "fake-worker-output"),
            "CONTROL_PLANE_URL": "",
            "WORKER_PORT": str(port),
        },
    )
    return worker, partial(_answers, f"http://{LOOPBACK}:{port}/health", None)


def _answers(url: str, status: int | None) -> bool:
    try:
        answer = httpx.get(url, timeout=2.0)
    except httpx.TransportError:
        return False
    return status is None or answer.status_code == status


@pytest.mark.parametrize("given", ["right", "wrong", "missing"])
@pytest.mark.parametrize(
    ("role", "launch"),
    [
        ("app", _launch_web),
        ("app", partial(_launch_queue_worker, MUSIC_WORKER_COMMAND)),
        ("app", partial(_launch_queue_worker, SCORING_WORKER_COMMAND)),
        ("gpu-worker", _launch_gpu_worker),
        ("gpu-worker", _launch_fake_training_worker),
    ],
    ids=["web", "music-worker", "scoring-worker", "gpu-worker", "fake-training-worker"],
)
def test_a_start_comes_up_only_with_the_password_of_the_user_its_address_names(
    role: str,
    launch: Callable,
    given: str,
    web_cluster,
    redis_user_of: Callable[..., CaseUser],
    redis_admin: Redis,
    tmp_path: Path,
) -> None:
    cluster, _factory = web_cluster
    user = redis_user_of(role)
    passwords = user.passwords()

    process, is_up = launch(
        cluster,
        {"REDIS_URL": user.url, **passwords.environment(given)},
        redis_admin,
        tmp_path,
    )

    came_up = poll_until(
        lambda: process.process.poll() is not None or is_up(),
        deadline_seconds=READY_DEADLINE_SECONDS,
    )
    assert came_up, process.name
    exit_code = process.process.poll()
    output = process.log_text()
    leaked = passwords.appear_in(output)
    assert not leaked
    if given == "right":
        assert exit_code is None, output
    else:
        assert exit_code not in (None, 0), output
        assert refusal_of(user, passwords.sent(given)) in output
