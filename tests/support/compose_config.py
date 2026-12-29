"""Compose as the tests read it: the real ``docker compose config`` and the files as data."""

from __future__ import annotations

import functools
import json
import os
import shlex
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

import pytest
import yaml
from support.repository_root import REPOSITORY_ROOT

COMPOSE_CONFIG_TIMEOUT_SECONDS: Final = 60
E2E_WORKFLOW = REPOSITORY_ROOT / ".github" / "workflows" / "e2e.yml"
SECRETS_WRITER = REPOSITORY_ROOT / "scripts" / "write_throwaway_secrets.sh"
SECRETS_WRITER_TIMEOUT_SECONDS: Final = 30


@functools.cache
def _require_docker_compose() -> None:
    if shutil.which("docker") is None:
        pytest.fail("docker is not on PATH; this test drives the real `docker compose config`")
    version = subprocess.run(
        ["docker", "compose", "version"],
        capture_output=True,
        text=True,
        timeout=COMPOSE_CONFIG_TIMEOUT_SECONDS,
        check=False,
    )
    if version.returncode != 0:
        pytest.fail(f"`docker compose` is unavailable: {version.stderr.strip()}")


def run_compose_config(
    compose_args: Sequence[str],
    config_args: Sequence[str],
    *,
    env_file: Path,
    environment: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    """Run the real ``docker compose config`` from the repository root.

    ``--env-file`` replaces the project's ``.env`` and the process environment is
    cleared down to PATH and HOME plus ``environment``, so neither the operator's
    file nor the test session's own environment reaches the rendering. ``config``
    needs only the Docker CLI's compose plugin, not a daemon.
    """
    _require_docker_compose()
    return subprocess.run(
        ["docker", "compose", "--env-file", str(env_file), *compose_args, "config", *config_args],
        cwd=REPOSITORY_ROOT,
        env={"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], **environment},
        capture_output=True,
        text=True,
        timeout=COMPOSE_CONFIG_TIMEOUT_SECONDS,
        check=False,
    )


class _ComposeLoader(yaml.SafeLoader):
    """Reads compose's merge tags (``!reset``, ``!override``) as their plain values."""


def _construct_compose_merge_tag(loader: yaml.SafeLoader, node: yaml.Node) -> object:
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node, deep=True)
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node, deep=True)
    return loader.construct_scalar(node)


for _compose_merge_tag in ("!reset", "!override"):
    _ComposeLoader.add_constructor(_compose_merge_tag, _construct_compose_merge_tag)


def read_compose_file(path: Path) -> dict[str, object]:
    """A Compose file as plain data, merge tags included."""
    loader = _ComposeLoader(path.read_text())
    try:
        compose = loader.get_single_data()
    finally:
        loader.dispose()
    assert isinstance(compose, dict)
    return compose


@functools.cache
def _e2e_workflow_environment() -> dict[str, str]:
    workflow = yaml.safe_load(E2E_WORKFLOW.read_text())
    return {name: str(value) for name, value in workflow["env"].items()}


def _e2e_workflow_compose_files() -> tuple[str, ...]:
    return tuple(shlex.split(_e2e_workflow_environment()["COMPOSE_FILES"]))


def _test_stacks() -> dict[str, tuple[str, ...]]:
    workflow_files = _e2e_workflow_compose_files()
    return {
        "e2e-workflow": workflow_files,
        "voices-e2e": (*workflow_files, "-f", "docker/docker-compose.e2e-voices.yml"),
    }


TEST_STACKS = _test_stacks()
# Stand-ins for what scripts/e2e_stack.sh env puts into e2e.yml's environment.
E2E_STACK_STAND_INS = {
    "SONGMAKER_SECRETS_DIR": "/scratch/songmaker-secrets",
    "KEYCLOAK_CLIENT_SECRET_FILE": "/scratch/keycloak-client-secret",
    "GATEWAY_KEY_FILE": "/scratch/gateway-key",
    "OIDC_ISSUER": "https://issuer.invalid",
}


def write_throwaway_secrets(directory: Path) -> subprocess.CompletedProcess[str]:
    """Run the stack's one writer of secret files; it prints the variables that name them."""
    return subprocess.run(
        [str(SECRETS_WRITER), str(directory)],
        capture_output=True,
        text=True,
        timeout=SECRETS_WRITER_TIMEOUT_SECONDS,
        check=True,
    )


def rendered_test_stack_services(
    compose_files: tuple[str, ...], operator_environment: tuple[tuple[str, str], ...] = (),
) -> dict[str, dict]:
    """The services of ``rendered_test_stack``."""
    return rendered_test_stack(compose_files, operator_environment)["services"]


@functools.cache
def rendered_test_stack(
    compose_files: tuple[str, ...], operator_environment: tuple[tuple[str, str], ...] = (),
) -> dict[str, dict]:
    """The test stack as Compose itself merges it, every profile active, under e2e.yml's env.

    ``operator_environment`` adds what an operator's ``.env`` would set on top of it.
    """
    rendered = run_compose_config(
        (*compose_files, "--profile", "*"),
        ("--format", "json"),
        env_file=Path(os.devnull),
        environment={
            **_e2e_workflow_environment(),
            **E2E_STACK_STAND_INS,
            **dict(operator_environment),
        },
    )
    assert rendered.returncode == 0, rendered.stderr
    return json.loads(rendered.stdout)
