"""The S3 object store: the one module that owns boto3.

The platform hands every web process the store's address, region and credentials file through
the environment (`AWS_ENDPOINT_URL_S3`, `AWS_DEFAULT_REGION`, `AWS_SHARED_CREDENTIALS_FILE`),
which botocore reads itself, so the client takes no endpoint, region or key. Calls block; an
async caller runs them in a worker thread.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from itertools import batched
from pathlib import Path
from typing import TYPE_CHECKING, Final

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ConnectionError, HTTPClientError
from botocore.response import StreamingBody

from songmaker_cli.settings import process_environment_variable

if TYPE_CHECKING:
    from songmaker_cli.settings import Settings

DELETE_OBJECTS_PER_CALL: Final = 1000
STREAM_CHUNK_BYTES: Final = 64 * 1024
# botocore waits 60 s for each of connect and read and retries a failed call on its own, so a
# stalled store would hold a request thread for minutes. A same-host store answers in
# milliseconds: two seconds to connect, ten to receive the next bytes (per read, so a long
# object streams on), and one retry for a connection reset in between.
CONNECT_TIMEOUT_SECONDS: Final = 2
READ_TIMEOUT_SECONDS: Final = 10
TOTAL_ATTEMPTS: Final = 2
_MISSING_KEY_CODES: Final = frozenset({"NoSuchKey", "404"})
_UNSATISFIABLE_RANGE_CODE: Final = "InvalidRange"


class ObjectMissingError(Exception):
    """The key names no object."""


class ObjectRangeError(Exception):
    """The requested byte range lies outside the object."""


class ObjectStoreUnavailableError(Exception):
    """The store cannot be reached: a refused or dropped connection, a timeout, a DNS failure."""


@contextmanager
def _unavailable_as_error() -> Iterator[None]:
    try:
        yield
    except (ConnectionError, HTTPClientError) as exc:
        raise ObjectStoreUnavailableError from exc


@dataclass(frozen=True)
class StoredObject:
    key: str
    size: int
    last_modified: datetime


class ObjectBody:
    """An object read from the store, all of it or the byte range asked for."""

    def __init__(self, body: StreamingBody, length: int, content_range: str | None) -> None:
        self._body = body
        self.length = length
        self.content_range = content_range
        """`bytes first-last/total` when a range was asked for, else None."""

    def chunks(self) -> Iterator[bytes]:
        try:
            with _unavailable_as_error():
                yield from self._body.iter_chunks(STREAM_CHUNK_BYTES)
        finally:
            self._body.close()

    def read(self) -> bytes:
        try:
            with _unavailable_as_error():
                return self._body.read()
        finally:
            self._body.close()


class ObjectStore:
    """One bucket, reached through one client for the process."""

    def __init__(self, bucket: str) -> None:
        self._bucket = bucket
        self._client = boto3.client(
            "s3",
            config=Config(
                s3={"addressing_style": "path"},
                connect_timeout=CONNECT_TIMEOUT_SECONDS,
                read_timeout=READ_TIMEOUT_SECONDS,
                retries={"total_max_attempts": TOTAL_ATTEMPTS, "mode": "standard"},
            ),
        )

    def put_file(self, key: str, path: Path, *, content_type: str) -> None:
        with _unavailable_as_error():
            self._client.upload_file(
                str(path), self._bucket, key, ExtraArgs={"ContentType": content_type},
            )

    def put_bytes(self, key: str, body: bytes, *, content_type: str) -> None:
        with _unavailable_as_error():
            self._client.put_object(
                Bucket=self._bucket, Key=key, Body=body, ContentType=content_type,
            )

    def get_bytes(self, key: str) -> bytes:
        return self.open(key).read()

    def open(self, key: str, byte_range: str | None = None) -> ObjectBody:
        """Stream the object; `byte_range` is an HTTP `Range` header value."""
        try:
            with _unavailable_as_error():
                answer = self._client.get_object(
                    Bucket=self._bucket, Key=key, **({"Range": byte_range} if byte_range else {}),
                )
        except ClientError as exc:
            raise _store_error(exc) from exc
        return ObjectBody(answer["Body"], answer["ContentLength"], answer.get("ContentRange"))

    def exists(self, key: str) -> bool:
        try:
            with _unavailable_as_error():
                self._client.head_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if isinstance(_store_error(exc), ObjectMissingError):
                return False
            raise
        return True

    def delete(self, keys: list[str]) -> list[str]:
        """Remove the keys and return those the store refused inside an otherwise answered call.

        A call the store refuses whole raises. An absent key is not refused.
        """
        refused: list[str] = []
        for batch in batched(keys, DELETE_OBJECTS_PER_CALL):
            with _unavailable_as_error():
                answer = self._client.delete_objects(
                    Bucket=self._bucket,
                    Delete={"Objects": [{"Key": key} for key in batch], "Quiet": True},
                )
            refused.extend(entry["Key"] for entry in answer.get("Errors", []))
        return refused

    def list(self, prefix: str) -> Iterator[StoredObject]:
        pages = self._client.get_paginator("list_objects_v2").paginate(
            Bucket=self._bucket, Prefix=prefix,
        )
        with _unavailable_as_error():
            for page in pages:
                for entry in page.get("Contents", []):
                    yield StoredObject(entry["Key"], entry["Size"], entry["LastModified"])


def _store_error(exc: ClientError) -> ObjectMissingError | ObjectRangeError | ClientError:
    code = exc.response.get("Error", {}).get("Code")
    if code in _MISSING_KEY_CODES:
        return ObjectMissingError()
    if code == _UNSATISFIABLE_RANGE_CODE:
        return ObjectRangeError()
    return exc


_PLATFORM_STORE_VARIABLES: Final = ("AWS_ENDPOINT_URL_S3", "AWS_DEFAULT_REGION")
_CREDENTIALS_FILE_VARIABLE: Final = "AWS_SHARED_CREDENTIALS_FILE"


def _is_readable_file(path: str) -> bool:
    return Path(path).is_file() and os.access(path, os.R_OK)


def object_store_of(settings: Settings) -> ObjectStore:
    """The store a web process uses; refuses to start without its bucket or the platform's address.

    botocore falls back to real AWS when its variables are unset, so each is checked here.
    """
    if not settings.songmaker_s3_bucket:
        raise ValueError("SONGMAKER_S3_BUCKET names the object store's bucket and is required")
    for variable in _PLATFORM_STORE_VARIABLES:
        if not process_environment_variable(variable):
            raise ValueError(f"{variable} is set by the platform and is required")
    credentials_file = process_environment_variable(_CREDENTIALS_FILE_VARIABLE)
    if not credentials_file or not _is_readable_file(credentials_file):
        raise ValueError(f"{_CREDENTIALS_FILE_VARIABLE} must name a readable credentials file")
    return ObjectStore(settings.songmaker_s3_bucket)
