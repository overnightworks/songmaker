"""Tests for ``scripts/check_pinned_images_match.py``."""

from __future__ import annotations

import io
import json
import textwrap
import urllib.error
import urllib.request
from collections import Counter
from collections.abc import Callable
from email.message import Message
from functools import partial
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path

import check_pinned_images_match as checker
import pytest

POSTGRES_PIN = "postgres:16.15-alpine@sha256:" + "a" * 64
REDIS_PIN = "redis:7.4.12-alpine@sha256:" + "c" * 64
DRIFTED_POSTGRES_PIN = "postgres:16.16-alpine@sha256:" + "b" * 64
DRIFTED_REDIS_PIN = "redis:7.4.13-alpine@sha256:" + "d" * 64
GARAGE_PIN = "dxflrs/garage:v2.5.0@sha256:" + "1" * 64
DRIFTED_GARAGE_PIN = "dxflrs/garage:v2.6.0@sha256:" + "2" * 64
PLAYWRIGHT_VERSION = "1.64.1"
PLAYWRIGHT_PIN = f"mcr.microsoft.com/playwright:v{PLAYWRIGHT_VERSION}-noble@sha256:" + "3" * 64


def _write_compose(
    directory: Path,
    postgres_image: str | None,
    redis_image: str | None,
    garage_image: str | None = GARAGE_PIN,
    playwright_image: str | None = PLAYWRIGHT_PIN,
) -> Path:
    path = directory / "docker-compose.test.yml"
    images = {
        "redis": redis_image,
        "postgres": postgres_image,
        "garage": garage_image,
        "playwright-webkit": playwright_image,
    }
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


def _check(
    compose: Path,
    workflow: Path,
    platform_fetch: Callable[[str], str] | None = None,
    playwright_version: str = PLAYWRIGHT_VERSION,
) -> int:
    package = compose.parent / "package.json"
    package.write_text(json.dumps({"devDependencies": {"@playwright/test": playwright_version}}))
    return checker.run(compose, workflow, package, platform_fetch)


def test_equal_pins_pass(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)

    assert _check(compose, workflow) == 0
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

    assert _check(compose, workflow) == 1
    message = capsys.readouterr().err
    assert all(image in message for image in {*compose_images} ^ {*workflow_images})


@pytest.mark.parametrize(
    ("image", "package_version"),
    [
        pytest.param(PLAYWRIGHT_PIN, "1.64.2", id="package_moved_without_the_image"),
        pytest.param(
            PLAYWRIGHT_PIN.replace("v1.64.1", "v1.65.0"),
            PLAYWRIGHT_VERSION,
            id="image_moved_without_the_package",
        ),
    ],
)
def test_a_browser_image_of_another_version_than_the_package_fails_and_names_both_places(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    image: str,
    package_version: str,
) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN, playwright_image=image)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)

    assert _check(compose, workflow, playwright_version=package_version) == 1
    message = capsys.readouterr().err
    assert all(
        part in message for part in (compose.name, image, "package.json", package_version)
    )


def test_a_compose_file_without_the_browser_server_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN, playwright_image=None)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)

    assert _check(compose, workflow) == 1
    assert "no 'playwright-webkit' service image" in capsys.readouterr().err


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

    assert _check(compose, workflow) == 1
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

    assert _check(compose, workflow, manifests.__getitem__) == 0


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

    assert _check(compose, workflow, manifests.__getitem__) == 1
    assert f"{drifted_service} differs from the platform" in capsys.readouterr().err


def test_platform_leg_fails_when_the_manifest_names_no_image(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)

    assert _check(compose, workflow, lambda _path: "kind: Namespace\n") == 1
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

    assert _check(compose, workflow, manifests.__getitem__) == 1
    assert capsys.readouterr().err.count(f"no '{omitted_service}' service image") == 1


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        pytest.param(
            urllib.error.URLError("name resolution failed"),
            "name resolution failed",
            id="connect-error",
        ),
        pytest.param(TimeoutError("timed out"), "timed out", id="read-timeout"),
        pytest.param(
            RemoteDisconnected("closed without response"),
            "closed without response",
            id="disconnect",
        ),
        pytest.param(IncompleteRead(b"kind:"), "IncompleteRead(5 bytes read)", id="cut-off-answer"),
    ],
)
def test_platform_leg_fails_with_one_message_per_image_when_the_fetch_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], failure: Exception, reason: str
) -> None:
    compose = _write_compose(tmp_path, POSTGRES_PIN, REDIS_PIN)
    workflow = _write_workflow(tmp_path, POSTGRES_PIN, REDIS_PIN)

    def unreachable(_path: str) -> str:
        raise failure

    assert _check(compose, workflow, unreachable) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"platform {path}: cannot fetch it ({reason})"
        for path in checker.PLATFORM_MANIFESTS.values()
    ]


def _refusal(code: int, reason: str) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://example.invalid", code, reason, Message(), None)


def _serve_platform(
    monkeypatch: pytest.MonkeyPatch, failures: list[Exception], lasting: Exception | None = None
) -> Counter[str]:
    """Each file is refused with ``failures`` first, then served unless ``lasting`` refuses it.

    Returns how often each file was asked for.
    """
    manifests = _platform_manifests(POSTGRES_PIN, REDIS_PIN)
    asked: Counter[str] = Counter()

    def urlopen(url: str, *, timeout: float) -> io.BytesIO:
        path = url.split(checker.PLATFORM_RAW_LOCATION)[1]
        asked[path] += 1
        if asked[path] <= len(failures):
            raise failures[asked[path] - 1]
        if lasting is not None:
            raise lasting
        return io.BytesIO(manifests[path].encode())

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return asked


def _check_against_served_platform(directory: Path) -> int:
    compose = _write_compose(directory, POSTGRES_PIN, REDIS_PIN)
    workflow = _write_workflow(directory, POSTGRES_PIN, REDIS_PIN)
    fetch = partial(checker.fetch_platform_manifest, backoff_base_seconds=0)
    return _check(compose, workflow, fetch)


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(_refusal(503, "Backend.max_conn reached"), id="503"),
        pytest.param(_refusal(429, "Too Many Requests"), id="429"),
        pytest.param(urllib.error.URLError("connection refused"), id="connect_error"),
        pytest.param(TimeoutError("timed out"), id="read_timeout"),
        pytest.param(RemoteDisconnected("closed without response"), id="disconnect"),
        pytest.param(IncompleteRead(b"kind:"), id="cut_off_answer"),
    ],
)
def test_platform_leg_passes_when_a_passing_failure_is_followed_by_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    _serve_platform(monkeypatch, [failure])

    assert _check_against_served_platform(tmp_path) == 0


def test_platform_leg_names_file_and_reason_when_the_refusal_lasts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = _serve_platform(monkeypatch, [], _refusal(503, "Backend.max_conn reached"))

    assert _check_against_served_platform(tmp_path) == 1
    assert capsys.readouterr().err.splitlines() == [
        f"platform {path}: cannot fetch it (Backend.max_conn reached)"
        for path in checker.PLATFORM_MANIFESTS.values()
    ]
    assert all(times > 1 for times in asked.values())


def test_platform_leg_asks_once_for_a_file_that_is_not_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked = _serve_platform(monkeypatch, [], _refusal(404, "Not Found"))

    assert _check_against_served_platform(tmp_path) == 1
    assert "cannot fetch it (Not Found)" in capsys.readouterr().err
    assert asked == Counter(checker.PLATFORM_MANIFESTS.values())


def test_one_file_gives_up_within_a_minute_when_no_address_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spent_seconds: list[float] = []

    class SilentSocket:
        def __init__(self, *_address_family: object) -> None:
            self.timeout_seconds = float("inf")

        def settimeout(self, seconds: float) -> None:
            self.timeout_seconds = seconds

        def connect(self, _address: object) -> None:
            spent_seconds.append(self.timeout_seconds)
            raise TimeoutError("timed out")

        def close(self) -> None:
            pass

    # The file server's host has four IPv4 addresses, and each is tried in turn.
    addresses = [(None, None, None, "", (f"192.0.2.{n}", 443)) for n in range(1, 5)]
    monkeypatch.setattr("socket.getaddrinfo", lambda *_args, **_kwargs: addresses)
    monkeypatch.setattr("socket.socket", SilentSocket)
    monkeypatch.setattr("redis.retry.sleep", spent_seconds.append)

    with pytest.raises(urllib.error.URLError):
        checker.fetch_platform_manifest(checker.PLATFORM_MANIFESTS["redis"])

    assert sum(spent_seconds) < 60


def test_repository_pins_match() -> None:
    assert checker.main([]) == 0
