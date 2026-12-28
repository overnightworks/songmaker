"""The bytes between the music worker and a GPU worker: a task's result comes down.

Callers pass the worker's address, the headers, the size bound and the time limits; a failed
transfer says whether asking again can help.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import BinaryIO, Final

import httpx

log = logging.getLogger(__name__)

_RESULT_TOO_LARGE: Final = "Worker result is larger than music takes from a worker"


class WorkerTransferError(RuntimeError):
    """A transfer between the workers that failed."""

    def __init__(self, detail: str, *, retryable: bool = False) -> None:
        super().__init__(detail)
        self.retryable = retryable


def _failed(transfer: str, error: httpx.HTTPError) -> WorkerTransferError:
    """A lost connection, a timeout, a cut body and a 5xx may pass; nothing else does."""
    retryable = isinstance(
        error, httpx.TimeoutException | httpx.NetworkError | httpx.RemoteProtocolError,
    ) or (isinstance(error, httpx.HTTPStatusError) and error.response.is_server_error)
    return WorkerTransferError(f"Worker {transfer} failed: {error}", retryable=retryable)


def _result_url(base_url: str, task_id: str) -> str:
    return f"{base_url}/tasks/{task_id}/result"


async def fetch_result(
    base_url: str,
    task_id: str,
    sink: BinaryIO,
    *,
    headers: dict[str, str],
    limit: int,
    timeout: httpx.Timeout,
    retry_waits: Sequence[float] = (),
    total_seconds: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Fill ``sink`` with a task's result of at most ``limit`` bytes.

    Each wait of ``retry_waits`` allows one more attempt after a failure that may pass, into
    the emptied sink. ``total_seconds`` bounds all attempts and waits together.
    """
    try:
        async with asyncio.timeout(total_seconds):
            for wait in (*retry_waits, None):
                await asyncio.to_thread(_empty, sink)
                try:
                    await _stream_result(
                        _result_url(base_url, task_id), sink,
                        headers=headers, limit=limit, timeout=timeout, transport=transport,
                    )
                    return
                except WorkerTransferError as error:
                    if wait is None or not error.retryable:
                        raise
                    log.warning(
                        "worker_result.fetch_retried", extra={"task_id": task_id}, exc_info=error,
                    )
                    await asyncio.sleep(wait)
    except TimeoutError as error:
        raise WorkerTransferError(
            f"Worker result fetch took longer than {total_seconds} seconds",
        ) from error


def _empty(sink: BinaryIO) -> None:
    sink.seek(0)
    sink.truncate()


async def _stream_result(
    url: str,
    sink: BinaryIO,
    *,
    headers: dict[str, str],
    limit: int,
    timeout: httpx.Timeout,
    transport: httpx.AsyncBaseTransport | None,
) -> None:
    # A content-encoded body could expand past the limit inside the decoder, before any
    # byte is counted: music asks for identity, refuses anything else and counts raw bytes.
    try:
        async with (
            httpx.AsyncClient(timeout=timeout, transport=transport) as client,
            client.stream(
                "GET", url, headers={**headers, "Accept-Encoding": "identity"},
            ) as response,
        ):
            response.raise_for_status()
            if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
                raise WorkerTransferError("Worker result arrived content-encoded")
            if int(response.headers.get("content-length", 0)) > limit:
                raise WorkerTransferError(_RESULT_TOO_LARGE)
            received = 0
            async for chunk in response.aiter_raw():
                received += len(chunk)
                if received > limit:
                    raise WorkerTransferError(_RESULT_TOO_LARGE)
                await asyncio.to_thread(sink.write, chunk)
    except httpx.HTTPError as exc:
        raise _failed("result fetch", exc) from exc


async def release_result(
    base_url: str,
    task_id: str,
    *,
    worker_id: str,
    headers: dict[str, str],
    timeout: float,
    total_seconds: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Free the worker's copy; a failure only delays the worker's own expiry sweep.

    Only the status counts: the answer's body is never read, so its size cannot matter.
    """
    try:
        async with (
            asyncio.timeout(total_seconds),
            httpx.AsyncClient(timeout=timeout, transport=transport) as client,
            client.stream("DELETE", _result_url(base_url, task_id), headers=headers) as response,
        ):
            response.raise_for_status()
    except (httpx.HTTPError, TimeoutError) as exc:
        log.warning(
            "worker_result.kept",
            extra={"worker_id": worker_id, "task_id": task_id},
            exc_info=exc,
        )
