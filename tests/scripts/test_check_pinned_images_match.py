"""Tests for ``scripts/check_pinned_images_match.py``."""

from __future__ import annotations

import textwrap
import urllib.error
from pathlib import Path

import check_pinned_images_match as checker
import pytest

POSTGRES_PIN = "postgres:16.15-alpine@sha256:" + "a" * 64
REDIS_PIN = "redis:7.4.12-alpine@sha256:" + "c" * 64
DRIFTED_POSTGRES_PIN = "postgres:16.16-alpine@sha256:" + "b" * 64
DRIFTED_REDIS_PIN = "redis:7.4.13-alpine@sha256:" + "d" * 64
GARAGE_PIN = "dxflrs/garage:v2.5.0@sha256:" + "1" * 64
DRIFTED_GARAGE_PIN = "dxflrs/garage:v2.6.0@sha256:" + "2" * 64


def _write_compose(
    directory: Path,
    postgres_image: str | None,
    redis_image: str | None,
    garage_image: str | None = GARAGE_PIN,
) -> Path:
    path = directory / "docker-compose.test.yml"
    images = {"redis": redis_image, "postgres": postgres_image, "garage": garage_image}
    path.write_text(
        "services:\n"
        + "".join(
            f"  {service}:\n    image: {image}\n"
            for service, image in images.items()
            if image is not None
        )
    )
    return path


def _write_workflow(directory: Path, postgres_image: str, redis_image: str) -> Path:
    path = directory / "ci.yml"
    path.write_text(
        textwrap.dedent(
            f"""\
            on: push
            jobs:
              backend:
                runs-on: ubuntu-latest
              database-tests:
                runs-on: ubuntu-latest
                services:
                  postgres:
                    image: {postgres_image}
                  redis:
                    image: {redis_image}
            """
        )
    )
    return path


def test_equal_pins_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)

    assert checker.run(compose, workflow) == 0
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize(
    ("compose_images", "workflow_images"),
    [
        pytest.param(
            (POSTGRES_PIN, REDIS_PIN), (DRIFTED_POSTGRES_PIN, REDIS_PIN), id="postgres_ci_behind"
        ),
        pytest.param(
            (DRIFTED_POSTGRES_PIN, REDIS_PIN),
            (POSTGRES_PIN, REDIS_PIN),
            id="postgres_compose_first",
        ),
        pytest.param(
            (POSTGRES_PIN, REDIS_PIN), (POSTGRES_PIN, DRIFTED_REDIS_PIN), id="redis_ci_behind"
        ),
        pytest.param(
            (POSTGRES_PIN, DRIFTED_REDIS_PIN), (POSTGRES_PIN, REDIS_PIN), id="redis_compose_first"
        ),
    ],
)
def test_drifting_pins_fail_and_name_both_values(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    compose_images: tuple[str, str],
    workflow_images: tuple[str, str],
) -> None:
    compose = _write_compose(tmp_path, *compose_images)
    workflow = _write_workflow(tmp_path, *workflow_images)

    assert checker.run(compose, workflow) == 1
    message = capsys.readouterr().err
    assert all(image in message for image in {*compose_images} ^ {*workflow_images})


@pytest.mark.parametrize(
    ("missing", "declared", "declared_image"),
    [("postgres", "redis", REDIS_PIN), ("redis", "postgres", POSTGRES_PIN)],
)
def test_missing_ci_service_fails(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    missing: str,
    declared: str,
    declared_image: str,
) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN)
    workflow = tmp_path / "ci.yml"
    workflow.write_text(
        "on: push\njobs:\n  backend:\n    runs-on: ubuntu-latest\n"
        f"    services:\n      {declared}:\n        image: {declared_image}\n"
    )

    assert checker.run(compose, workflow) == 1
    assert f"'{missing}'" in capsys.readouterr().err


def _platform_manifests(
    postgres_image: str, redis_image: str, garage_image: str = GARAGE_PIN
) -> dict[str, str]:
    def statefulset(name: str, image: str) -> str:
        return (
            "apiVersion: apps/v1\nkind: StatefulSet\nspec:\n  template:\n    spec:\n"
            f"      containers:\n        - name: {name}\n"
            f"          image: docker.io/{image}\n"
        )

    return {
        checker.PLATFORM_MANIFESTS["postgres"]: "kind: Namespace\n---\n"
        + statefulset("postgres", postgres_image),
        checker.PLATFORM_MANIFESTS["redis"]: statefulset("redis", redis_image),
        checker.PLATFORM_MANIFESTS["garage"]: statefulset("garage", garage_image),
    }


def test_platform_leg_passes_when_tags_match_whatever_the_digest(tmp_path: Path) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)
    manifests = _platform_manifests(
        POSTGRES_PIN.replace("a" * 64, "e" * 64), REDIS_PIN.replace("c" * 64, "f" * 64)
    )

    assert checker.run(compose, workflow, manifests.__getitem__) == 0


@pytest.mark.parametrize(
    ("compose_garage", "platform_images", "drifted_service"),
    [
        pytest.param(
            GARAGE_PIN,
            (DRIFTED_POSTGRES_PIN, REDIS_PIN, GARAGE_PIN),
            "postgres",
            id="platform_postgres_ahead",
        ),
        pytest.param(
            GARAGE_PIN,
            (POSTGRES_PIN, DRIFTED_REDIS_PIN, GARAGE_PIN),
            "redis",
            id="platform_redis_ahead",
        ),
        pytest.param(
            GARAGE_PIN,
            (POSTGRES_PIN, REDIS_PIN, DRIFTED_GARAGE_PIN),
            "garage",
            id="platform_garage_ahead",
        ),
        pytest.param(
            DRIFTED_GARAGE_PIN,
            (POSTGRES_PIN, REDIS_PIN, GARAGE_PIN),
            "garage",
            id="compose_garage_ahead",
        ),
    ],
)
def test_platform_leg_fails_when_the_platform_runs_another_tag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    compose_garage: str,
    platform_images: tuple[str, str, str],
    drifted_service: str,
) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN, compose_garage)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)
    manifests = _platform_manifests(*platform_images)

    assert checker.run(compose, workflow, manifests.__getitem__) == 1
    assert f"{drifted_service} differs from the platform" in capsys.readouterr().err


def test_platform_leg_fails_when_the_manifest_names_no_image(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)

    assert checker.run(compose, workflow, lambda _path: "kind: Namespace\n") == 1
    assert "no 'postgres' image" in capsys.readouterr().err


@pytest.mark.parametrize(
    "omitted_service",
    [
        pytest.param("postgres", id="postgres_checked_by_both_legs"),
        pytest.param("redis", id="redis_checked_by_both_legs"),
        pytest.param("garage", id="garage_checked_by_the_platform_leg_only"),
    ],
)
def test_platform_leg_fails_with_one_message_when_the_compose_file_lacks_a_service(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], omitted_service: str
) -> None:
    compose = _write_compose(
        tmp_path,
        None if omitted_service == "postgres" else POSTGRES_PIN,
        None if omitted_service == "redis" else REDIS_PIN,
        None if omitted_service == "garage" else GARAGE_PIN,
    )
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)
    manifests = _platform_manifests(POSTGRES_PIN, REDIS_PIN)

    assert checker.run(compose, workflow, manifests.__getitem__) == 1
    assert capsys.readouterr().err.count(f"no '{omitted_service}' service image") == 1


@pytest.mark.parametrize(
    "failure",
    [
        urllib.error.URLError("name resolution failed"),
        TimeoutError("name resolution failed"),
    ],
    ids=["connect-error", "read-timeout"],
)
def test_platform_leg_fails_with_one_message_per_image_when_the_fetch_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failure: Exception
) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)

    def unreachable(_path: str) -> str:
        raise failure

    assert checker.run(compose, workflow, unreachable) == 1
    messages = capsys.readouterr().err.splitlines()
    assert len(messages) == len(checker.PLATFORM_MANIFESTS)
    assert all("name resolution failed" in message for message in messages)


def test_repository_pins_match() -> None:
    assert checker.main([]) == 0
