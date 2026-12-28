"""CI guard: CI's Postgres and Redis services run the images the test stack pins,
the browser server's image is the one of the installed Playwright version, and the
pins of Postgres, Redis and Garage carry the version tag the platform runs live.

Dependabot moves the pins in docker/docker-compose.test.yml only; the services in
.github/workflows/ci.yml repeat them by hand, so a compose bump would leave CI
testing another Postgres or Redis than the test stack boots. Garage is no CI
service (the backend job takes it from the platform's action), so only the platform
leg covers it. The WebKit leg's tests connect to the ``playwright-webkit`` service,
whose image must be of the ``@playwright/test`` version in frontend/package.json:
Playwright refuses a server of another version, and Dependabot moves the package
alone. The platform leg (``--platform``, CI only because it reads
overnightworks/platform's main over the network) fails when a test pin's version
tag differs from the platform's; it asks again for a file whose fetch meets a
passing failure (429, 5xx or a failed connection).

Run from the project root:

    python scripts/check_pinned_images_match.py [--platform]
"""

from __future__ import annotations

import argparse
import http.client
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path

import yaml
from redis.backoff import ExponentialBackoff
from redis.retry import Retry

REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = REPOSITORY_ROOT / "docker/docker-compose.test.yml"
WORKFLOW_FILE = REPOSITORY_ROOT / ".github/workflows/ci.yml"
PACKAGE_FILE = REPOSITORY_ROOT / "frontend/package.json"
SERVICE_NAMES = ("postgres", "redis")
BROWSER_SERVICE_NAME = "playwright-webkit"
PLATFORM_RAW_LOCATION = "raw.githubusercontent.com/overnightworks/platform/main/"
PLATFORM_MANIFESTS = {
    "postgres": "infrastructure/postgres/postgres.yaml",
    "redis": "infrastructure/redis/redis.yaml",
    "garage": "infrastructure/objectstore/garage.yaml",
}
# urlopen gives this to each address it connects to in turn and to each read, not to a whole
# try. With the file server's four IPv4 addresses all silent, 4 tries of 4 addresses and the
# waits between them (2, 4 and 8 seconds) take 54 seconds.
FETCH_TIMEOUT_SECONDS = 2.5
FETCH_RETRIES = 3
FETCH_BACKOFF_BASE_SECONDS = 1.0
FETCH_BACKOFF_CAP_SECONDS = 8.0
# urllib's own errors and timeouts are OSErrors; a cut-off answer is an HTTPException.
FETCH_FAILURES = (OSError, http.client.HTTPException)


def _compose_image(compose_file: Path, service_name: str) -> str | None:
    document = yaml.safe_load(compose_file.read_text())
    return document.get("services", {}).get(service_name, {}).get("image")


def _workflow_images(workflow_file: Path, service_name: str) -> dict[str, str]:
    """Map each job that declares the service to that service's image."""
    jobs = yaml.safe_load(workflow_file.read_text()).get("jobs", {})
    return {
        job_name: job["services"][service_name]["image"]
        for job_name, job in jobs.items()
        if service_name in job.get("services", {})
    }


def _mismatches(compose_file: Path, workflow_file: Path, service_name: str) -> list[str]:
    compose_image = _compose_image(compose_file, service_name)
    workflow_images = _workflow_images(workflow_file, service_name)
    if compose_image is None:
        return [f"{compose_file}: no '{service_name}' service image"]
    if not workflow_images:
        return [f"{workflow_file}: no job declares a '{service_name}' service"]
    return [
        f"{service_name} image differs: {compose_file.name} pins {compose_image}, "
        f"{workflow_file.name} job '{job}' pins {image}"
        for job, image in workflow_images.items()
        if image != compose_image
    ]


def _browser_mismatches(compose_file: Path, package_file: Path) -> list[str]:
    compose_image = _compose_image(compose_file, BROWSER_SERVICE_NAME)
    if compose_image is None:
        return [f"{compose_file}: no '{BROWSER_SERVICE_NAME}' service image"]
    version = json.loads(package_file.read_text())["devDependencies"]["@playwright/test"]
    # Playwright's tags are ``v<version>-<Ubuntu release>``.
    if _version_tag(compose_image).startswith(f"v{version}-"):
        return []
    return [
        f"Playwright version differs: {compose_file.name} service '{BROWSER_SERVICE_NAME}' pins "
        f"{compose_image}, {package_file.name} pins @playwright/test {version}; move the image's "
        "tag and digest with the package"
    ]


def _is_passing_failure(error: Exception) -> bool:
    if isinstance(error, urllib.error.HTTPError):
        return error.code == 429 or error.code >= 500
    return True


def fetch_platform_manifest(
    relative_path: str, backoff_base_seconds: float = FETCH_BACKOFF_BASE_SECONDS
) -> str:
    url = f"https://{PLATFORM_RAW_LOCATION}{relative_path}"

    def read() -> str:
        with urllib.request.urlopen(url, timeout=FETCH_TIMEOUT_SECONDS) as response:
            return response.read().decode()

    backoff = ExponentialBackoff(base=backoff_base_seconds, cap=FETCH_BACKOFF_CAP_SECONDS)
    retry = Retry(backoff, FETCH_RETRIES, FETCH_FAILURES, is_retryable=_is_passing_failure)
    return retry.call_with_retry(read, lambda _error: None)


def _version_tag(image: str) -> str:
    """The tag of ``registry/name:tag@sha256:digest``."""
    return image.split("@", 1)[0].rsplit(":", 1)[-1]


def _images_in(node: object, service_name: str) -> list[str]:
    """Images of ``service_name`` found anywhere in a Kubernetes-style manifest."""
    if isinstance(node, dict):
        found = [
            value
            for key, value in node.items()
            if key == "image" and isinstance(value, str) and f"/{service_name}:" in value
        ]
        return found + [i for value in node.values() for i in _images_in(value, service_name)]
    if isinstance(node, list):
        return [i for value in node for i in _images_in(value, service_name)]
    return []


def _platform_mismatches(
    compose_file: Path, service_name: str, fetch: Callable[[str], str]
) -> list[str]:
    compose_image = _compose_image(compose_file, service_name)
    if compose_image is None:
        return [f"{compose_file}: no '{service_name}' service image"]
    manifest_path = PLATFORM_MANIFESTS[service_name]
    try:
        manifest = fetch(manifest_path)
    except FETCH_FAILURES as error:
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        return [f"platform {manifest_path}: cannot fetch it ({reason})"]
    platform_images = [
        image
        for document in yaml.safe_load_all(manifest)
        for image in _images_in(document, service_name)
    ]
    if not platform_images:
        return [f"platform {manifest_path}: no '{service_name}' image"]
    if _version_tag(platform_images[0]) == _version_tag(compose_image):
        return []
    return [
        f"{service_name} differs from the platform: {compose_file.name} pins {compose_image}, "
        f"platform {manifest_path} runs {platform_images[0]}"
    ]


def run(
    compose_file: Path,
    workflow_file: Path,
    package_file: Path,
    platform_fetch: Callable[[str], str] | None = None,
) -> int:
    messages = [
        message
        for service_name in SERVICE_NAMES
        for message in _mismatches(compose_file, workflow_file, service_name)
    ]
    messages += _browser_mismatches(compose_file, package_file)
    if platform_fetch is not None:
        messages += [
            message
            for service_name in PLATFORM_MANIFESTS
            for message in _platform_mismatches(compose_file, service_name, platform_fetch)
        ]
    for message in dict.fromkeys(messages):  # both legs may report a missing compose service
        print(message, file=sys.stderr)
    return 1 if messages else 0


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--platform", action="store_true", help="also compare with the platform's main (network)"
    )
    options = parser.parse_args(arguments)
    platform_fetch = fetch_platform_manifest if options.platform else None
    return run(COMPOSE_FILE, WORKFLOW_FILE, PACKAGE_FILE, platform_fetch)


if __name__ == "__main__":
    raise SystemExit(main())
