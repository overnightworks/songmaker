"""Scheduler — routes generation jobs to ACE-Step workers.

Stateless picker that lives inside the music worker's generation job. Reads worker
identity from PG and ephemeral state from Redis, picks the worker with the
lowest queue_depth, then dispatches via HTTP/SSE to the chosen worker. The
generation admission Lua script atomically rejects a LoRA hold and increments
the selected worker's queue depth. The generation job owns that admission for
its complete take series and releases it during final cleanup.

The scheduler does not commit DB or own any persistent state — it's a
pure dispatch layer between ``run_generation_job`` and the worker pool.

Before a take is submitted, the files it reads are uploaded to the worker and named by their
content; what the worker says it lacks is sent again, once.

If an SSE transport connection drops mid-generation, the scheduler reconnects
to the same task_id (the worker's task store survives across reconnects) with
exponential backoff up to ``MAX_SSE_RECONNECTS``. An SSE read timeout is not
retried: it means the worker stream went silent and must fail the job promptly.
The worker keeps generating through a transient transport drop regardless of
whether the scheduler is currently subscribed, so reconnecting does not waste
a 10-minute generation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass, is_dataclass
from functools import partial
from pathlib import Path
from types import MappingProxyType
from typing import BinaryIO, Final
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from sqlalchemy.orm import Session, sessionmaker

from songmaker_acestep_engine.constants import GPU_HELD_DETAIL, MODE_NOT_LOADED_DETAIL
from songmaker_acestep_engine.http_transport import plain_http_base_url
from songmaker_acestep_engine.models import AceStepConfig, InputRole
from songmaker_acestep_engine.progress import AceStepPhase
from songmaker_acestep_engine.thread_handoff import acquire_in_thread
from songmaker_acestep_engine.worker_redis import GpuHoldCause, gpu_hold_cause, read_queue_depth
from songmaker_cli.acestep_state import admit_generation, read_worker_state, worker_is_online
from songmaker_cli.api_models.workers import WorkerEphemeralState
from songmaker_cli.constants import INTERNAL_TOKEN_HEADER, JOB_ERROR_WORKER_STREAM_SILENT
from songmaker_cli.db.queries.workers import list_worker_identities
from songmaker_cli.job_timing import (
    ACESTEP_SSE_CONNECT_TIMEOUT_SECONDS,
    ACESTEP_SSE_READ_TIMEOUT_SECONDS,
    GENERATE_INPUT_UPLOAD_TOTAL_SECONDS,
    GENERATE_LOAD_MODEL_TIMEOUT_SECONDS,
    GENERATE_SUBMIT_TIMEOUT_SECONDS,
)
from songmaker_cli.settings import get_settings
from songmaker_cli.worker_transfer import (
    InputFile,
    UploadedTakeInputs,
    WorkerTransferError,
    fetch_result,
    release_result,
    upload_take_inputs,
)

log = logging.getLogger(__name__)

ProgressCallback = Callable[[float], Awaitable[None] | None]
GenerationProgressCallback = Callable[[AceStepPhase, float], Awaitable[None] | None]
ProgressEventHandler = Callable[[dict], Awaitable[None]]
HeartbeatCallback = Callable[[], Awaitable[None] | None]
WORKER_STREAM_WENT_SILENT = JOB_ERROR_WORKER_STREAM_SILENT
WORKER_ERROR_GPU_OUT_OF_MEMORY: Final = "gpu_out_of_memory"
WORKER_ERROR_SAMPLES_NOT_PREPARED: Final = "samples_not_prepared"
NO_ONLINE_ACESTEP_WORKERS_DETAIL: Final = "No online ACE-Step workers"
_TRAINING_CANCEL_TIMEOUT_SECONDS: Final = 5.0


class NoCapacityError(RuntimeError):
    """Raised when no online worker can serve the requested model."""


class AllWorkersHeld(RuntimeError):
    """Raised when online workers exist but every one has a LoRA hold, or an unsettled one.

    ``cause`` is ``LIVE`` when any hold is live.
    """

    def __init__(self, detail: str, cause: GpuHoldCause = GpuHoldCause.LIVE) -> None:
        super().__init__(detail)
        self.cause = cause


class WorkerTaskFailed(RuntimeError):
    """Raised when a worker request or task fails, preserving its cause."""


class WorkerGenerationFailed(WorkerTaskFailed):
    """Raised for a worker ``error`` event, preserving its diagnostic cause."""


class WorkerGpuOutOfMemory(WorkerGenerationFailed):
    """Raised only for the worker's typed GPU-memory failure."""


WorkerErrorClassifier = Callable[[dict], type[WorkerTaskFailed]]


class WorkerGenerationUnavailable(WorkerTaskFailed):
    """Raised when Generate cannot load, reach, or continue using its worker."""


class WorkerModeNotLoaded(WorkerTaskFailed):
    """Raised when ``/generate`` finds the job's mode no longer loaded.

    Another job's ``/load_model`` may evict this job's mode between two of
    its takes, since a mode is only held while a take runs on it.
    """


class WorkerHeld(WorkerTaskFailed):
    """Raised when ``/generate`` finds the worker held, or its hold unsettled after a Redis restart.

    The job's admission was checked before the hold, or before the restart, took the worker, so
    the job waits and runs again instead of failing.
    """


class WorkerProtocolError(WorkerTaskFailed):
    """Raised when a worker SSE event violates the wire contract.

    Subclasses :class:`WorkerTaskFailed` so existing ``except`` blocks
    continue to work, but the specific class lets diagnostics distinguish
    "the worker reported a real task failure" from "the worker sent a
    malformed event that should never happen". A protocol error always
    indicates a bug in the worker — not a transient failure.
    """


class DownloadTaskResultDTO(BaseModel):
    mode: str
    size_bytes: int


class GenerationTaskResultDTO(BaseModel):
    mode: str
    seed: int
    cot_caption: str = ""
    cot_lyrics: str = ""
    delivered_batch_size: int | None = None


class FetchedGeneration(GenerationTaskResultDTO):
    """A finished take: the worker's result and music's own copy of its WAV."""

    audio_path: str


@dataclass
class PickedWorker:
    """One job's view of a worker: its heartbeat at admission plus the loads this job made."""

    id: str
    host: str
    port: int
    loaded_modes: list[str]
    queue_depth: int

    @property
    def base_url(self) -> str:
        return plain_http_base_url(self.host, self.port)

    def record_loaded(self, mode: str) -> None:
        if mode not in self.loaded_modes:
            self.loaded_modes = [*self.loaded_modes, mode]


@dataclass
class DispatchOptions:
    max_sse_reconnects: int = 5
    load_model_timeout_seconds: float = GENERATE_LOAD_MODEL_TIMEOUT_SECONDS
    generate_submit_timeout_seconds: float = GENERATE_SUBMIT_TIMEOUT_SECONDS
    input_upload_total_seconds: float = GENERATE_INPUT_UPLOAD_TOTAL_SECONDS
    sse_connect_timeout_seconds: float = ACESTEP_SSE_CONNECT_TIMEOUT_SECONDS
    sse_read_timeout_seconds: float = ACESTEP_SSE_READ_TIMEOUT_SECONDS
    result_fetch_timeout_seconds: float = GENERATE_SUBMIT_TIMEOUT_SECONDS
    initial_reconnect_backoff_seconds: float = 1.0
    max_reconnect_backoff_seconds: float = 30.0
    transport: httpx.AsyncBaseTransport | None = None


async def _list_online_workers(
    db: Session,
    redis: Redis,
) -> list[PickedWorker]:
    identities = list_worker_identities(db)
    online: list[PickedWorker] = []
    for ident in identities:
        state = await read_worker_state(redis, ident.id)
        if not worker_is_online(state):
            continue
        try:
            heartbeat = WorkerEphemeralState.model_validate(state)
        except ValidationError:
            log.warning(
                "worker_heartbeat.unreadable",
                extra={"worker_id": ident.id},
                exc_info=True,
            )
            continue
        queue_depth = await read_queue_depth(redis, ident.id)
        online.append(
            PickedWorker(
                id=ident.id,
                host=ident.host,
                port=ident.port,
                loaded_modes=[model.mode for model in heartbeat.loaded],
                queue_depth=queue_depth,
            ),
        )
    return online


def pick_from(workers: list[PickedWorker], target_mode: str) -> PickedWorker:
    if not workers:
        raise NoCapacityError(NO_ONLINE_ACESTEP_WORKERS_DETAIL)
    loaded = [w for w in workers if target_mode in w.loaded_modes]
    pool = loaded if loaded else workers
    return min(pool, key=lambda w: w.queue_depth)


async def pick_worker(
    db: Session,
    redis: Redis,
    target_mode: str,
) -> PickedWorker:
    workers = await _list_online_workers(db, redis)
    if not workers:
        raise NoCapacityError(NO_ONLINE_ACESTEP_WORKERS_DETAIL)
    causes = {worker.id: await gpu_hold_cause(redis, worker.id) for worker in workers}
    available = [worker for worker in workers if causes[worker.id] is None]
    if not available:
        live = GpuHoldCause.LIVE in causes.values()
        cause = GpuHoldCause.LIVE if live else GpuHoldCause.UNSETTLED
        raise AllWorkersHeld("All online ACE-Step workers are held for LoRA training", cause)
    return pick_from(available, target_mode)


async def worker_hold_cause(redis: Redis, worker_id: str) -> GpuHoldCause:
    """Why the worker answered held, read once; a hold gone since the answer counts as live."""
    return await gpu_hold_cause(redis, worker_id) or GpuHoldCause.LIVE


async def pick_any_online_worker(
    db: Session,
    redis: Redis,
) -> PickedWorker:
    workers = await _list_online_workers(db, redis)
    if not workers:
        raise NoCapacityError(NO_ONLINE_ACESTEP_WORKERS_DETAIL)
    return min(workers, key=lambda w: w.id)


def worker_request_headers() -> dict[str, str]:
    return {INTERNAL_TOKEN_HEADER: get_settings().songmaker_internal_token.get_secret_value()}


def cancel_worker_training(db_factory: sessionmaker[Session], job_id: str) -> None:
    """Stop the training of a job songmaker has given up, on the worker that runs it.

    The worker names a training's task by its job, so every registered worker is asked and one
    without that task answers 404. A worker that cannot be reached is logged, never raised: the
    job is given up whether or not its card can be freed.
    """
    with db_factory() as session:
        worker_urls = {
            worker.id: plain_http_base_url(worker.host, worker.port)
            for worker in list_worker_identities(session)
        }
    task_segment = quote(job_id, safe="")
    with httpx.Client(timeout=_TRAINING_CANCEL_TIMEOUT_SECONDS) as client:
        for worker_id, url in worker_urls.items():
            try:
                response = client.post(
                    f"{url}/tasks/{task_segment}/cancel", headers=worker_request_headers(),
                )
                if response.status_code != 404:
                    response.raise_for_status()
            except httpx.HTTPError:
                log.warning(
                    "training_cancel.failed",
                    extra={"worker_id": worker_id, "job_id": job_id},
                    exc_info=True,
                )


async def _maybe_invoke(callback: Callable | None, *args) -> None:
    if callback is None:
        return
    result = callback(*args)
    if asyncio.iscoroutine(result):
        await result


def _parse_sse_event(buffer: str) -> tuple[str, dict] | None:
    event_type: str | None = None
    data_lines: list[str] = []
    for line in buffer.splitlines():
        if line.startswith("event:"):
            event_type = line[len("event:") :].strip()
        elif line.startswith("data:"):
            data_lines.append(line[len("data:") :].strip())
    if event_type is None or not data_lines:
        return None
    try:
        data = json.loads("\n".join(data_lines))
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    return event_type, data


def worker_response_cause(response: httpx.Response) -> str:
    if not response.text.strip():
        return f"Worker returned {response.status_code} with no detail"
    try:
        body = json.loads(response.text)
    except json.JSONDecodeError:
        return response.text
    if isinstance(body, dict) and isinstance(body.get("detail"), str):
        return body["detail"]
    return response.text


async def ensure_loaded(
    worker: PickedWorker,
    target_mode: str,
    options: DispatchOptions,
    on_progress: GenerationProgressCallback | None = None,
) -> None:
    if target_mode in worker.loaded_modes:
        return
    await _load_model(worker, target_mode, options, on_progress)


async def _load_model(
    worker: PickedWorker,
    target_mode: str,
    options: DispatchOptions,
    on_progress: GenerationProgressCallback | None,
) -> None:
    log.info(
        "worker_model.load_requested",
        extra={"worker_id": worker.id, "target_mode": target_mode},
    )
    await _maybe_invoke(on_progress, AceStepPhase.LOADING_MODEL, 0.0)
    async with httpx.AsyncClient(
        timeout=options.load_model_timeout_seconds,
        transport=options.transport,
    ) as client:
        try:
            resp = await client.post(
                f"{worker.base_url}/load_model",
                json={"mode": target_mode},
                headers=worker_request_headers(),
            )
        except httpx.TransportError as exc:
            raise WorkerGenerationUnavailable(str(exc)) from exc
        try:
            resp.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise WorkerGenerationUnavailable(worker_response_cause(resp)) from exc
    worker.record_loaded(target_mode)


async def submit_generation(
    worker: PickedWorker,
    ace_config: AceStepConfig,
    target_mode: str,
    options: DispatchOptions,
    uploaded: UploadedTakeInputs | None = None,
) -> str:
    config_payload = asdict(ace_config) if is_dataclass(ace_config) else dict(ace_config)
    request: dict[str, object] = {"mode": target_mode, "config": config_payload}
    if uploaded is not None and uploaded.refs:
        request["inputs"] = {
            role.value: ref.model_dump(mode="json") for role, ref in uploaded.refs.items()
        }
    async with httpx.AsyncClient(
        timeout=options.generate_submit_timeout_seconds,
        transport=options.transport,
    ) as client:
        post = partial(
            client.post, f"{worker.base_url}/generate",
            json=request, headers=worker_request_headers(),
        )
        try:
            resp = await post()
            # It ends: each answer must name an input that was not sent again before.
            while uploaded is not None and resp.status_code == httpx.codes.FAILED_DEPENDENCY:
                with _upload_failures():
                    await uploaded.send_absent(resp)
                resp = await post()
        except httpx.TransportError as exc:
            raise WorkerGenerationUnavailable(str(exc)) from exc
        if _answers_mode_not_loaded(resp, target_mode):
            raise WorkerModeNotLoaded(worker_response_cause(resp))
        if _answers_gpu_held(resp):
            raise WorkerHeld(worker_response_cause(resp))
        resp.raise_for_status()
        return resp.json()["task_id"]


def _answers_mode_not_loaded(response: httpx.Response, mode: str) -> bool:
    if response.status_code != httpx.codes.CONFLICT:
        return False
    return worker_response_cause(response) == MODE_NOT_LOADED_DETAIL.format(mode=mode)


def _answers_gpu_held(response: httpx.Response) -> bool:
    if response.status_code != httpx.codes.CONFLICT:
        return False
    return worker_response_cause(response) == GPU_HELD_DETAIL


@contextmanager
def _upload_failures() -> Iterator[None]:
    """A failed upload that may pass leaves generation unavailable; any other fails the take."""
    try:
        yield
    except WorkerTransferError as exc:
        failure = WorkerGenerationUnavailable if exc.retryable else WorkerTaskFailed
        raise failure(str(exc)) from exc


async def _upload_inputs(
    worker: PickedWorker,
    inputs: Mapping[InputRole, InputFile],
    options: DispatchOptions,
    on_heartbeat: HeartbeatCallback | None,
) -> UploadedTakeInputs:
    with _upload_failures():
        return await upload_take_inputs(
            worker.base_url, inputs,
            headers=worker_request_headers(),
            stall_timeout=httpx.Timeout(options.generate_submit_timeout_seconds),
            total_seconds=options.input_upload_total_seconds,
            transport=options.transport,
            on_sent=partial(_maybe_invoke, on_heartbeat),
        )


async def iterate_task_events(
    worker: PickedWorker,
    task_id: str,
    *,
    options: DispatchOptions = DispatchOptions(),
) -> AsyncIterator[tuple[str, dict]]:
    """Yield (event_type, data) tuples from a worker's /tasks/{id}/stream.

    Reconnects on transport drops with exponential backoff up to
    ``options.max_sse_reconnects``. ``httpx.ReadTimeout`` is deliberately
    raised without retrying before the broader ``httpx.TransportError`` catch:
    it is a transport-error subclass, but for this stream it means the worker
    went silent. Stops yielding after a ``done`` or ``error`` event (both ARE
    yielded so the caller can validate or surface them). Raises the underlying
    httpx error after exhausting the reconnect budget.
    """
    reconnects = 0
    while True:
        try:
            async for event_type, data in _worker_task_events(worker, task_id, options):
                yield event_type, data
                if event_type in ("done", "error"):
                    return
            return
        except httpx.ReadTimeout:
            raise
        except (httpx.TransportError, httpx.RemoteProtocolError) as exc:
            reconnects += 1
            backoff = _sse_reconnect_delay(worker, task_id, reconnects, options, exc)
            await asyncio.sleep(backoff)


async def _worker_task_events(
    worker: PickedWorker,
    task_id: str,
    options: DispatchOptions,
) -> AsyncIterator[tuple[str, dict]]:
    timeout = httpx.Timeout(
        connect=options.sse_connect_timeout_seconds,
        read=options.sse_read_timeout_seconds,
        write=options.sse_connect_timeout_seconds,
        pool=options.sse_connect_timeout_seconds,
    )
    async with (
        httpx.AsyncClient(timeout=timeout, transport=options.transport) as client,
        client.stream(
            "GET",
            f"{worker.base_url}/tasks/{task_id}/stream",
            headers=worker_request_headers(),
        ) as response,
    ):
        response.raise_for_status()
        buffer = ""
        async for chunk in response.aiter_text():
            buffer += chunk
            while "\n\n" in buffer:
                raw, buffer = buffer.split("\n\n", 1)
                parsed = _parse_sse_event(raw)
                if parsed is not None:
                    yield parsed


def _sse_reconnect_delay(
    worker: PickedWorker,
    task_id: str,
    reconnects: int,
    options: DispatchOptions,
    error: Exception,
) -> float:
    if reconnects > options.max_sse_reconnects:
        log.error(
            "sse_reconnect_budget.exhausted",
            extra={"task_id": task_id, "worker_id": worker.id},
        )
        raise error
    backoff = min(
        options.initial_reconnect_backoff_seconds * (2 ** (reconnects - 1)),
        options.max_reconnect_backoff_seconds,
    )
    log.warning(
        "sse_stream.dropped",
        extra={
            "worker_id": worker.id,
            "task_id": task_id,
            "attempt_count": reconnects,
            "max_attempt_count": options.max_sse_reconnects,
            "backoff_ms": round(backoff * 1000),
        },
        exc_info=error,
    )
    return backoff


async def _consume_task_stream[_TaskResultT: BaseModel](
    worker: PickedWorker,
    task_id: str,
    *,
    result_type: type[_TaskResultT],
    invalid_result_label: str,
    error_classifier: WorkerErrorClassifier,
    on_progress_event: ProgressEventHandler,
    silence_exception_type: type[WorkerTaskFailed] = WorkerTaskFailed,
    on_heartbeat: HeartbeatCallback | None = None,
    options: DispatchOptions = DispatchOptions(),
) -> _TaskResultT:
    """Consume a worker task stream. Returns the validated ``result_type`` DTO.

    ``error_classifier`` selects the exception for a validated non-empty
    error event. Generation consumes typed causes; other task kinds retain
    their own failure class. The diagnostic message is retained for logging.

    Raises ``WorkerProtocolError`` when an SSE event violates the wire
    contract: a ``done`` event missing ``result``, an ``error`` event
    missing ``error``, or an ``error`` event whose ``error`` field is empty
    (the worker is required to always attach a cause).
    """
    try:
        async for event_type, data in iterate_task_events(worker, task_id, options=options):
            await _maybe_invoke(on_heartbeat)
            result = await _consume_stream_event(
                event_type,
                data,
                result_type=result_type,
                invalid_result_label=invalid_result_label,
                error_classifier=error_classifier,
                on_progress_event=on_progress_event,
            )
            if result is not None:
                return result
    except httpx.ReadTimeout as exc:
        raise silence_exception_type(WORKER_STREAM_WENT_SILENT) from exc
    raise WorkerTaskFailed("SSE stream ended without done/error event")


def _open_take_file() -> tuple[Path, BinaryIO]:
    fd, name = tempfile.mkstemp(prefix="songmaker_take_", suffix=".wav")
    return Path(name), os.fdopen(fd, "wb")


def _discard_take_file(opened: tuple[Path, BinaryIO]) -> None:
    path, take = opened
    take.close()
    path.unlink(missing_ok=True)


async def _fetch_generation_result(
    worker: PickedWorker, task_id: str, options: DispatchOptions,
) -> Path:
    """Copy the worker's take into a file of music's own, then free it on the worker.

    One attempt: any failure leaves no file behind and surfaces as ``WorkerTaskFailed``.
    The file work runs in a thread so a large take never blocks the event loop.
    """
    path, take = await acquire_in_thread(_open_take_file, _discard_take_file)
    try:
        try:
            await fetch_result(
                worker.base_url, task_id, take,
                headers=worker_request_headers(),
                limit=get_settings().generation_result_max_bytes,
                stall_timeout=httpx.Timeout(
                    options.result_fetch_timeout_seconds,
                    connect=options.sse_connect_timeout_seconds,
                ),
                transport=options.transport,
            )
        except WorkerTransferError as exc:
            raise WorkerTaskFailed(str(exc)) from exc
        finally:
            await asyncio.to_thread(take.close)
        await release_result(
            worker.base_url, task_id,
            worker_id=worker.id,
            headers=worker_request_headers(),
            stall_timeout=options.result_fetch_timeout_seconds,
            transport=options.transport,
        )
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


async def _consume_stream_event[_TaskResultT: BaseModel](
    event_type: str,
    data: dict,
    *,
    result_type: type[_TaskResultT],
    invalid_result_label: str,
    error_classifier: WorkerErrorClassifier,
    on_progress_event: ProgressEventHandler,
) -> _TaskResultT | None:
    if event_type == "progress":
        await on_progress_event(data)
        return None
    if event_type == "done":
        return _validate_task_result(data, result_type, invalid_result_label)
    if event_type == "error":
        _raise_worker_event_error(data, error_classifier)
    return None


def _plain_progress_events(on_progress: ProgressCallback | None) -> ProgressEventHandler:
    async def handle(data: dict) -> None:
        await _maybe_invoke(on_progress, float(data.get("progress", 0.0)))

    return handle


def _generation_progress_events(
    on_progress: GenerationProgressCallback | None,
) -> ProgressEventHandler:
    """Hand on a generate task's phase and fraction.

    An event without a known phase or without a progress value is logged and
    dropped rather than failing the take: the generation keeps running and
    the job keeps its last value.
    """

    async def handle(data: dict) -> None:
        try:
            phase = AceStepPhase(data.get("phase"))
        except ValueError:
            log.warning("progress_event.phase_unknown")
            return
        if "progress" not in data:
            log.warning("progress_event.progress_missing")
            return
        await _maybe_invoke(on_progress, phase, float(data["progress"]))

    return handle


def _validate_task_result[_TaskResultT: BaseModel](
    data: dict,
    result_type: type[_TaskResultT],
    invalid_result_label: str,
) -> _TaskResultT:
    if "result" not in data:
        raise WorkerProtocolError("Worker done event missing 'result' field")
    try:
        return result_type.model_validate(data["result"])
    except ValidationError as exc:
        raise WorkerTaskFailed(
            f"Worker returned {invalid_result_label}: {exc}",
        ) from exc


def _generation_error_class(data: dict) -> type[WorkerTaskFailed]:
    if data.get("error_kind") == WORKER_ERROR_GPU_OUT_OF_MEMORY:
        return WorkerGpuOutOfMemory
    return WorkerGenerationFailed


def _raise_worker_event_error(
    data: dict,
    error_classifier: WorkerErrorClassifier,
) -> None:
    if "error" not in data:
        raise WorkerProtocolError("Worker error event missing 'error' field")
    message = data["error"]
    if not message:
        log.warning("error_event.error_empty")
        raise WorkerProtocolError("Worker error event has an empty 'error' field")
    raise error_classifier(data)(message)


async def consume_task_stream(
    worker: PickedWorker,
    task_id: str,
    *,
    on_progress: GenerationProgressCallback | None = None,
    on_heartbeat: HeartbeatCallback | None = None,
    options: DispatchOptions = DispatchOptions(),
) -> GenerationTaskResultDTO:
    """Consume a worker generate task stream. Returns the validated DTO.

    Raises ``WorkerTaskFailed`` on error events or invalid result payloads.
    Raises ``WorkerGenerationUnavailable`` on silence or exhausted reconnects.
    """
    try:
        return await _consume_task_stream(
            worker,
            task_id,
            result_type=GenerationTaskResultDTO,
            invalid_result_label="invalid result",
            error_classifier=_generation_error_class,
            silence_exception_type=WorkerGenerationUnavailable,
            on_progress_event=_generation_progress_events(on_progress),
            on_heartbeat=on_heartbeat,
            options=options,
        )
    except httpx.TransportError as exc:
        raise WorkerGenerationUnavailable(str(exc)) from exc


async def consume_download_task_stream(
    worker: PickedWorker,
    task_id: str,
    *,
    on_progress: ProgressCallback | None = None,
    on_heartbeat: HeartbeatCallback | None = None,
    options: DispatchOptions = DispatchOptions(),
) -> DownloadTaskResultDTO:
    """Consume a worker download task stream. Returns the validated DTO.

    Raises ``WorkerTaskFailed`` on error events, invalid payloads, or silence.
    Exhausted reconnects retain the transport error; only generation streams
    translate silence and exhausted reconnects to ``WorkerGenerationUnavailable``.
    """
    return await _consume_task_stream(
        worker,
        task_id,
        result_type=DownloadTaskResultDTO,
        invalid_result_label="invalid download result",
        error_classifier=lambda _data: WorkerTaskFailed,
        on_progress_event=_plain_progress_events(on_progress),
        on_heartbeat=on_heartbeat,
        options=options,
    )


async def admit_generation_worker(
    *,
    target_mode: str,
    job_id: str,
    redis: Redis,
    db_factory: sessionmaker[Session],
) -> PickedWorker:
    with db_factory() as session:
        worker = await pick_worker(session, redis, target_mode)
    refused_on = await admit_generation(redis, worker.id, job_id)
    if refused_on is not None:
        raise AllWorkersHeld("ACE-Step worker became held before generation admission", refused_on)
    return worker


async def dispatch_generation_on_worker(
    *,
    worker: PickedWorker,
    ace_config: AceStepConfig,
    target_mode: str,
    inputs: Mapping[InputRole, InputFile] = MappingProxyType({}),
    on_progress: GenerationProgressCallback | None = None,
    on_heartbeat: HeartbeatCallback | None = None,
    options: DispatchOptions = DispatchOptions(),
) -> FetchedGeneration:
    await ensure_loaded(worker, target_mode, options, on_progress)
    # A load and each upload may be slow: the reaper's window starts again after each.
    await _maybe_invoke(on_heartbeat)
    uploaded = await _upload_inputs(worker, inputs, options, on_heartbeat)
    submit = partial(submit_generation, worker, ace_config, target_mode, options, uploaded)
    try:
        task_id = await submit()
    except WorkerModeNotLoaded:
        log.info(
            "worker_model.reload_requested",
            extra={"worker_id": worker.id, "target_mode": target_mode},
        )
        await _load_model(worker, target_mode, options, on_progress)
        await _maybe_invoke(on_heartbeat)
        try:
            task_id = await submit()
        except WorkerModeNotLoaded as exc:
            raise WorkerGenerationUnavailable(str(exc)) from exc
    result = await consume_task_stream(
        worker,
        task_id,
        on_progress=on_progress,
        on_heartbeat=on_heartbeat,
        options=options,
    )
    take = await _fetch_generation_result(worker, task_id, options)
    return FetchedGeneration(**result.model_dump(), audio_path=str(take))
