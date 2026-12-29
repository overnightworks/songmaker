"""The bytes between the music worker and a GPU worker: inputs go up, a task's result comes down.

Callers pass the worker's address, the headers, the size bound and the time limits; a failed
transfer says whether asking again can help. A ``stall_timeout`` bounds each wait for the
worker, never a transfer as a whole.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from io import BufferedReader
from typing import BinaryIO, Final

import httpx
from pydantic import BaseModel, ValidationError

from songmaker_acestep_engine.models import (
    CACHED_INPUT_ROLES,
    AbsentInputs,
    InputRef,
    InputRole,
    InputSuffix,
    TrainingSample,
)
from songmaker_acestep_engine.thread_handoff import acquire_in_thread

log = logging.getLogger(__name__)

_RESULT_TOO_LARGE: Final = "Worker result is larger than music takes from a worker"
_UPLOAD_CHUNK_BYTES: Final = 64 * 1024

OpenInput = Callable[[], BufferedReader]
"""Opens one file that goes to the worker, at its start."""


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


@dataclass(frozen=True)
class InputFile:
    """One file that goes to the worker as an input."""

    open: OpenInput
    suffix: InputSuffix

    async def ref(self) -> InputRef:
        """The name the worker knows it by: its content's digest and its suffix."""
        return InputRef(sha256=await _digest(self.open), suffix=self.suffix)


@dataclass(frozen=True)
class TrainingRecording(InputFile):
    """One recording of a voice as music holds it."""

    caption: str
    lyrics: str


class _AbsentAnswer(BaseModel):
    detail: AbsentInputs


async def _nothing() -> None:
    return None


@dataclass(frozen=True, kw_only=True)
class UploadedInputs:
    """Files as inputs of one worker, named by their content.

    A file the worker says it lacks is sent again at most once. ``total_seconds`` bounds the
    upload of each file as a whole, and ``on_sent`` runs after each one.
    """

    base_url: str
    headers: dict[str, str]
    stall_timeout: httpx.Timeout
    files: Mapping[InputRef, OpenInput]
    total_seconds: float | None = None
    transport: httpx.AsyncBaseTransport | None = None
    on_sent: Callable[[], Awaitable[None]] = _nothing
    _sent_again: set[InputRef] = field(default_factory=set, init=False)

    async def send_absent(self, answer: httpx.Response) -> None:
        """Send again what the worker's answer says it does not hold.

        The answer comes from the worker, so it only picks among what music named itself.
        """
        try:
            named_absent = _AbsentAnswer.model_validate_json(answer.content).detail.absent
        except ValidationError as error:
            raise WorkerTransferError("Worker did not name the absent inputs") from error
        absent = dict.fromkeys(named_absent)
        if absent.keys() - self.files.keys():
            raise WorkerTransferError("Worker asked for an input music never named")
        if not self._sent_again.isdisjoint(absent):
            raise WorkerTransferError("Worker lost an input again")
        self._sent_again.update(absent)
        await self.send(absent)

    async def send(self, refs: Iterable[InputRef]) -> None:
        for ref in refs:
            await upload_input(
                self.base_url, ref, self.files[ref],
                headers=self.headers, stall_timeout=self.stall_timeout,
                total_seconds=self.total_seconds, transport=self.transport,
            )
            await self.on_sent()


@dataclass(frozen=True, kw_only=True)
class UploadedSamples(UploadedInputs):
    """A training's recordings as inputs of one worker."""

    samples: list[TrainingSample]


@dataclass(frozen=True, kw_only=True)
class UploadedTakeInputs(UploadedInputs):
    """A take's files as inputs of one worker, named by the role each plays."""

    refs: dict[InputRole, InputRef]


async def upload_take_inputs(
    base_url: str,
    inputs: Mapping[InputRole, InputFile],
    *,
    headers: dict[str, str],
    stall_timeout: httpx.Timeout,
    total_seconds: float,
    transport: httpx.AsyncBaseTransport | None,
    on_sent: Callable[[], Awaitable[None]],
) -> UploadedTakeInputs:
    """Name each of a take's files by its content and send those the worker drops afterwards.

    One the worker keeps is only named here: it is sent when the worker says it lacks it.
    """
    refs = {role: await file.ref() for role, file in inputs.items()}
    uploaded = UploadedTakeInputs(
        refs=refs, base_url=base_url, headers=headers, stall_timeout=stall_timeout,
        files={refs[role]: file.open for role, file in inputs.items()},
        total_seconds=total_seconds, transport=transport, on_sent=on_sent,
    )
    await uploaded.send(
        dict.fromkeys(ref for role, ref in refs.items() if role not in CACHED_INPUT_ROLES),
    )
    return uploaded


async def upload_samples(
    base_url: str,
    recordings: Sequence[TrainingRecording],
    *,
    headers: dict[str, str],
    stall_timeout: httpx.Timeout,
) -> UploadedSamples:
    """Name every recording by its content, then send each distinct file once."""
    named: dict[InputRef, OpenInput] = {}
    samples = []
    for recording in recordings:
        ref = await recording.ref()
        named[ref] = recording.open
        samples.append(
            TrainingSample(audio=ref, caption=recording.caption, lyrics=recording.lyrics),
        )
    uploaded = UploadedSamples(
        samples=samples, base_url=base_url, headers=headers,
        stall_timeout=stall_timeout, files=named,
    )
    await uploaded.send(named)
    return uploaded


async def upload_input(
    base_url: str,
    ref: InputRef,
    open_input: OpenInput,
    *,
    headers: dict[str, str],
    stall_timeout: httpx.Timeout,
    total_seconds: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Send one file into the worker's pool of inputs; one attempt of ``total_seconds`` at most."""
    source = await acquire_in_thread(open_input, _close)
    try:
        size = os.fstat(source.fileno()).st_size
        async with asyncio.timeout(total_seconds):
            await _put_input(
                f"{base_url}/inputs/{ref.sha256}", source,
                suffix=ref.suffix.value,
                headers={**headers, "Content-Length": str(size)},
                stall_timeout=stall_timeout, transport=transport,
            )
    except httpx.HTTPError as exc:
        raise _failed("input upload", exc) from exc
    except TimeoutError as exc:
        raise WorkerTransferError(
            f"Worker input upload took longer than {total_seconds} seconds", retryable=True,
        ) from exc
    finally:
        source.close()


async def _put_input(
    url: str,
    source: BufferedReader,
    *,
    suffix: str,
    headers: dict[str, str],
    stall_timeout: httpx.Timeout,
    transport: httpx.AsyncBaseTransport | None,
) -> None:
    # Only the status counts: the answer's body is never read, so its size cannot matter.
    async with (
        httpx.AsyncClient(timeout=stall_timeout, transport=transport) as client,
        client.stream(
            "PUT", url, params={"suffix": suffix}, headers=headers, content=_chunks(source),
        ) as response,
    ):
        response.raise_for_status()


async def _digest(open_input: OpenInput) -> str:
    source = await acquire_in_thread(open_input, _close)
    try:
        return (await asyncio.to_thread(hashlib.file_digest, source, "sha256")).hexdigest()
    finally:
        source.close()


def _close(source: BufferedReader) -> None:
    source.close()


async def _chunks(source: BufferedReader) -> AsyncIterator[bytes]:
    while chunk := await asyncio.to_thread(source.read, _UPLOAD_CHUNK_BYTES):
        yield chunk


def _result_url(base_url: str, task_id: str) -> str:
    return f"{base_url}/tasks/{task_id}/result"


async def fetch_result(
    base_url: str,
    task_id: str,
    sink: BinaryIO,
    *,
    headers: dict[str, str],
    limit: int,
    stall_timeout: httpx.Timeout,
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
                        headers=headers, limit=limit, stall_timeout=stall_timeout,
                        transport=transport,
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
    stall_timeout: httpx.Timeout,
    transport: httpx.AsyncBaseTransport | None,
) -> None:
    # A content-encoded body could expand past the limit inside the decoder, before any
    # byte is counted: music asks for identity, refuses anything else and counts raw bytes.
    try:
        async with (
            httpx.AsyncClient(timeout=stall_timeout, transport=transport) as client,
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
    stall_timeout: float,
    total_seconds: float | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> None:
    """Free the worker's copy; a failure only delays the worker's own expiry sweep."""
    try:
        async with asyncio.timeout(total_seconds):
            await _delete_result(
                _result_url(base_url, task_id),
                headers=headers, stall_timeout=stall_timeout, transport=transport,
            )
    except (httpx.HTTPError, TimeoutError) as exc:
        log.warning(
            "worker_result.kept",
            extra={"worker_id": worker_id, "task_id": task_id},
            exc_info=exc,
        )


async def _delete_result(
    url: str,
    *,
    headers: dict[str, str],
    stall_timeout: float,
    transport: httpx.AsyncBaseTransport | None,
) -> None:
    # Only the status counts: the answer's body is never read, so its size cannot matter.
    async with (
        httpx.AsyncClient(timeout=stall_timeout, transport=transport) as client,
        client.stream("DELETE", url, headers=headers) as response,
    ):
        response.raise_for_status()
