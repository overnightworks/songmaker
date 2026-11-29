"""The object store of a test run: the bucket `TEST_S3_BUCKET` names, on a real Garage.

CI starts it with platform's garage action, `scripts/test_postgresql.sh` starts one locally; both
export `AWS_ENDPOINT_URL_S3`, `AWS_DEFAULT_REGION` and `AWS_SHARED_CREDENTIALS_FILE`, which the
client reads. Every worker and case shares the bucket, so a case that sweeps or fills the
queue-stream cache or stores a file names a key prefix of its own first.
"""

from __future__ import annotations

import os
import socket
import socketserver
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from types import ModuleType

import boto3
import pytest

from songmaker_cli import object_store as object_store_module
from songmaker_cli import queue_streams, stored_files
from songmaker_cli.object_store import ObjectStore, StoredObject

BUCKET_VARIABLE = "TEST_S3_BUCKET"
UNCONFIGURED_BUCKET = "unconfigured"
"""A client builds without a store; a call to it fails, naming the missing endpoint."""


def configured_bucket() -> str:
    return os.environ.get(BUCKET_VARIABLE, UNCONFIGURED_BUCKET)


def an_object_store() -> ObjectStore:
    return ObjectStore(configured_bucket())


def _point_at_loopback_port(monkeypatch: pytest.MonkeyPatch, port: int) -> ObjectStore:
    # boto3 caches its credentials in the default session; a fresh one reads this case's variables.
    monkeypatch.setattr(boto3, "DEFAULT_SESSION", None)
    monkeypatch.setenv("AWS_ENDPOINT_URL_S3", f"http://127.0.0.1:{port}")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "garage")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "unreachable")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "unreachable")
    return ObjectStore(UNCONFIGURED_BUCKET)


def an_unreachable_object_store(monkeypatch: pytest.MonkeyPatch) -> ObjectStore:
    """A store whose endpoint is a loopback port nothing listens on: every call is refused."""
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        port = reserved.getsockname()[1]
    return _point_at_loopback_port(monkeypatch, port)


class _AnswersAfterTheRequestHead(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        while self.rfile.readline() not in (b"\r\n", b""):
            pass
        self.answer()

    def answer(self) -> None:
        raise NotImplementedError


class _TruncatedAnswer(_AnswersAfterTheRequestHead):
    def answer(self) -> None:
        self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n" + b"x" * 10)


@contextmanager
def _serving_on_loopback(server: socketserver.ThreadingTCPServer) -> Iterator[int]:
    """Serve on a thread and yield the loopback port; shut the server down on exit."""
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        thread.join()


@contextmanager
def a_store_that_drops_the_connection_mid_body(
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[ObjectStore]:
    """A store answering every GET with 100 announced bytes, sending 10 and closing."""
    with (
        socketserver.ThreadingTCPServer(("127.0.0.1", 0), _TruncatedAnswer) as server,
        _serving_on_loopback(server) as port,
    ):
        yield _point_at_loopback_port(monkeypatch, port)


@dataclass(frozen=True)
class StalledStore:
    store: ObjectStore
    requested: threading.Event
    """Set once a request has reached the store, which then holds it unanswered."""
    released: threading.Event
    """Set to close every held connection."""
    request_count: Callable[[], int]
    """How many requests the store has received."""


class _NeverAnswers(_AnswersAfterTheRequestHead):
    def answer(self) -> None:
        assert isinstance(self.server, _StalledServer)
        self.server.note_request()
        self.server.released.wait()


class _StalledServer(socketserver.ThreadingTCPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _NeverAnswers)
        self.requested = threading.Event()
        self.released = threading.Event()
        self._count_lock = threading.Lock()
        self._count = 0

    def note_request(self) -> None:
        with self._count_lock:
            self._count += 1
        self.requested.set()

    def request_count(self) -> int:
        with self._count_lock:
            return self._count


@contextmanager
def a_store_that_accepts_and_never_answers(
    monkeypatch: pytest.MonkeyPatch, *, read_timeout_seconds: float = 0.2,
) -> Iterator[StalledStore]:
    """A store that takes every request and holds it, until released or the context ends.

    The client's read bound is shortened to `read_timeout_seconds` so that a case which waits
    for it stays fast; a case that watches the request while it waits passes a long one.
    """
    monkeypatch.setattr(object_store_module, "READ_TIMEOUT_SECONDS", read_timeout_seconds)
    with _StalledServer() as server, _serving_on_loopback(server) as port:
        try:
            yield StalledStore(
                _point_at_loopback_port(monkeypatch, port),
                server.requested,
                server.released,
                server.request_count,
            )
        finally:
            server.released.set()


def call_within_the_stalled_bound[T](call: Callable[[], T]) -> T:
    """Run a call against a stalled store and return its result, or raise what it raised.

    The call must end within every attempt's read and connect bounds, which is far below
    botocore's own defaults; a call that outlasts them fails here instead of hanging the run.
    """
    outcome: list[T | Exception] = []

    def run() -> None:
        try:
            outcome.append(call())
        except Exception as exc:  # noqa: BLE001 - re-raised in the caller's thread below
            outcome.append(exc)

    deadline_seconds = object_store_module.TOTAL_ATTEMPTS * (
        object_store_module.READ_TIMEOUT_SECONDS + object_store_module.CONNECT_TIMEOUT_SECONDS
    )
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(timeout=deadline_seconds)
    assert not thread.is_alive(), "the call outlasted the store's bounds"
    result = outcome[0]
    if isinstance(result, Exception):
        raise result
    return result


class AgedObjectStore(ObjectStore):
    """The real store, whose listing shows chosen objects as older than they are.

    A write stamps an object with the time it is made, which a case cannot set; the sweep and
    the quota read that time from the listing.
    """

    def __init__(self, bucket: str) -> None:
        super().__init__(bucket)
        self._extra_age: dict[str, timedelta] = {}

    def age(self, key: str, by: timedelta) -> None:
        self._extra_age[key] = by

    def list(self, prefix: str) -> Iterator[StoredObject]:
        for entry in super().list(prefix):
            older = self._extra_age.get(entry.key, timedelta())
            yield replace(entry, last_modified=entry.last_modified - older)


def an_aged_object_store() -> AgedObjectStore:
    return AgedObjectStore(configured_bucket())


def _isolate_key_prefix(monkeypatch: pytest.MonkeyPatch, owner: ModuleType, attribute: str) -> str:
    """Give this case its own prefix, on top of the owner's, in the shared bucket."""
    prefix = f"case-{uuid.uuid4().hex}/{getattr(owner, attribute)}"
    monkeypatch.setattr(owner, attribute, prefix)
    return prefix


def isolate_queue_stream_keys(monkeypatch: pytest.MonkeyPatch) -> str:
    return _isolate_key_prefix(monkeypatch, queue_streams, "QUEUE_STREAM_KEY_PREFIX")


def isolate_stored_file_keys(monkeypatch: pytest.MonkeyPatch) -> str:
    return _isolate_key_prefix(monkeypatch, stored_files, "STORED_FILE_KEY_PREFIX")


@pytest.fixture
def object_store(monkeypatch: pytest.MonkeyPatch) -> ObjectStore:
    """The run's store, with this case's queue-stream and file keys apart from the others'."""
    if BUCKET_VARIABLE not in os.environ:
        pytest.fail(
            f"{BUCKET_VARIABLE} is not set: run object store tests through "
            "scripts/test_postgresql.sh, which starts a disposable Garage.",
            pytrace=False,
        )
    isolate_queue_stream_keys(monkeypatch)
    isolate_stored_file_keys(monkeypatch)
    return an_object_store()
