"""The object store of a test run: the bucket `TEST_S3_BUCKET` names, on a real Garage.

CI starts it with platform's garage action, `scripts/test_postgresql.sh` starts one locally; both
export `AWS_ENDPOINT_URL_S3`, `AWS_DEFAULT_REGION` and `AWS_SHARED_CREDENTIALS_FILE`, which the
client reads. Every worker and case shares the bucket, so a case that sweeps or fills the
queue-stream cache or stores a file names a key prefix of its own first.
"""

from __future__ import annotations

import io
import os
import socket
import socketserver
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from enum import StrEnum
from types import ModuleType

import boto3
import pytest
from botocore.config import Config
from botocore.response import StreamingBody
from sqlalchemy.engine import Engine

from songmaker_cli import audio_paths, queue_streams
from songmaker_cli import object_store as object_store_module
from songmaker_cli.object_store import (
    ObjectBody,
    ObjectStore,
    ObjectStoreUnavailableError,
    StoredObject,
)

BUCKET_VARIABLE = "TEST_S3_BUCKET"
UNCONFIGURED_BUCKET = "unconfigured"
"""A client builds without a store; a call to it fails, naming the missing endpoint."""


class StoredFilePlace(StrEnum):
    """Where a stored file is held: the audio directory (the claim) or the bucket."""

    CLAIM = "claim"
    BUCKET = "bucket"


def configured_bucket() -> str:
    return os.environ.get(BUCKET_VARIABLE, UNCONFIGURED_BUCKET)


def an_object_store() -> ObjectStore:
    return ObjectStore(configured_bucket())


def write_object(key: str, body: bytes, *, content_type: str) -> None:
    """Place an object in the run's bucket."""
    boto3.client("s3", config=Config(s3={"addressing_style": "path"})).put_object(
        Bucket=configured_bucket(), Key=key, Body=body, ContentType=content_type,
    )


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
        body_length = 0
        while (line := self.rfile.readline()) not in (b"\r\n", b""):
            name, _, value = line.partition(b":")
            if name.lower() == b"content-length":
                body_length = int(value)
        self.rfile.read(body_length)
        self.answer()

    def answer(self) -> None:
        raise NotImplementedError


class _TruncatedAnswer(_AnswersAfterTheRequestHead):
    def answer(self) -> None:
        self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n" + b"x" * 10)


def _http_answer(status: str, body: bytes) -> bytes:
    return (
        f"HTTP/1.1 {status}\r\nContent-Type: application/xml\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    ).encode() + body


class _RefusesTheCall(_AnswersAfterTheRequestHead):
    def answer(self) -> None:
        self.wfile.write(_http_answer(
            "403 Forbidden",
            b"<Error><Code>AccessDenied</Code><Message>denied</Message></Error>",
        ))


class _RefusesEveryKeyInAnAnsweredCall(_AnswersAfterTheRequestHead):
    def answer(self) -> None:
        self.wfile.write(_http_answer(
            "200 OK",
            b"<DeleteResult>"
            + b"".join(
                f"<Error><Key>{key}</Key><Code>InternalError</Code><Message>x</Message></Error>"
                .encode()
                for key in self.server.refused_keys
            )
            + b"</DeleteResult>",
        ))


class _RefusingServer(socketserver.ThreadingTCPServer):
    def __init__(self, handler: type[_AnswersAfterTheRequestHead], refused_keys: list[str]) -> None:
        super().__init__(("127.0.0.1", 0), handler)
        self.refused_keys = refused_keys


@contextmanager
def a_store_that_refuses_every_call(monkeypatch: pytest.MonkeyPatch) -> Iterator[ObjectStore]:
    """A store answering every call `403 AccessDenied`."""
    with _RefusingServer(_RefusesTheCall, []) as server, _serving_on_loopback(server) as port:
        yield _point_at_loopback_port(monkeypatch, port)


@contextmanager
def a_store_that_refuses_keys_inside_an_answered_delete(
    monkeypatch: pytest.MonkeyPatch, refused_keys: list[str],
) -> Iterator[ObjectStore]:
    """A store answering every call `200` with an `Errors` entry for each of `refused_keys`."""
    with (
        _RefusingServer(_RefusesEveryKeyInAnAnsweredCall, refused_keys) as server,
        _serving_on_loopback(server) as port,
    ):
        yield _point_at_loopback_port(monkeypatch, port)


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
    deadline_seconds = object_store_module.TOTAL_ATTEMPTS * (
        object_store_module.READ_TIMEOUT_SECONDS + object_store_module.CONNECT_TIMEOUT_SECONDS
    )
    executor = ThreadPoolExecutor(max_workers=1)
    try:
        future = executor.submit(call)
        finished, _ = wait([future], timeout=deadline_seconds)
        assert finished, "the call outlasted the store's bounds"
        return future.result()
    finally:
        executor.shutdown(wait=False)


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


class _BodyThatDropsAfterFourBytes(ObjectBody):
    def __init__(self, first_bytes: bytes) -> None:
        super().__init__(StreamingBody(io.BytesIO(), 0), 0, None)
        self._first_bytes = first_bytes

    def chunks(self) -> Iterator[bytes]:
        yield self._first_bytes
        raise ObjectStoreUnavailableError

    def read(self) -> bytes:
        raise ObjectStoreUnavailableError


class MidBodyDroppingObjectStore(ObjectStore):
    """The real store, whose reads of a stored object yield four bytes, then lose the connection."""

    def open(self, key: str, byte_range: str | None = None) -> ObjectBody:
        return _BodyThatDropsAfterFourBytes(super().open(key, byte_range).read()[:4])


def a_mid_body_dropping_object_store() -> MidBodyDroppingObjectStore:
    return MidBodyDroppingObjectStore(configured_bucket())


class _BodyObservedWhileRead(ObjectBody):
    def __init__(self, stored: ObjectBody, observe: Callable[[], None]) -> None:
        super().__init__(StreamingBody(io.BytesIO(), 0), stored.length, stored.content_range)
        self._stored = stored
        self._observe = observe

    def chunks(self) -> Iterator[bytes]:
        for chunk in self._stored.chunks():
            self._observe()
            yield chunk

    def read(self) -> bytes:
        self._observe()
        return self._stored.read()


class CheckoutRecordingObjectStore(ObjectStore):
    """The real store, noting how many pooled database connections are checked out as it is read.

    Every call to `open` adds the count, one that finds no object included, and so does every
    piece of a body while it is read. A case sets `engine` once its context exists.
    """

    engine: Engine

    def __init__(self, bucket: str) -> None:
        super().__init__(bucket)
        self.checked_out_during_reads: list[int] = []

    def open(self, key: str, byte_range: str | None = None) -> ObjectBody:
        self._record_checkouts()
        return _BodyObservedWhileRead(super().open(key, byte_range), self._record_checkouts)

    def _record_checkouts(self) -> None:
        self.checked_out_during_reads.append(self.engine.pool.checkedout())


def a_checkout_recording_object_store() -> CheckoutRecordingObjectStore:
    return CheckoutRecordingObjectStore(configured_bucket())


def _isolate_key_prefix(monkeypatch: pytest.MonkeyPatch, owner: ModuleType, attribute: str) -> str:
    """Give this case its own prefix, on top of the owner's, in the shared bucket."""
    prefix = f"case-{uuid.uuid4().hex}/{getattr(owner, attribute)}"
    monkeypatch.setattr(owner, attribute, prefix)
    return prefix


def isolate_queue_stream_keys(monkeypatch: pytest.MonkeyPatch) -> str:
    return _isolate_key_prefix(monkeypatch, queue_streams, "QUEUE_STREAM_KEY_PREFIX")


def isolate_stored_file_keys(monkeypatch: pytest.MonkeyPatch) -> str:
    return _isolate_key_prefix(monkeypatch, audio_paths, "STORED_FILE_KEY_PREFIX")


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
