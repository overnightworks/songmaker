"""LoRA training job runner — materialize dataset, dispatch to worker, persist."""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from sqlalchemy.orm import Session, sessionmaker

from songmaker_acestep_engine.client import names_gpu_memory_failure
from songmaker_acestep_engine.constants import CAPTION_SUFFIX, LOKR_WEIGHTS_FILENAME
from songmaker_cli.audio_paths import (
    all_loras_root,
    confined_under,
    lora_owner_root,
    lora_relative_root,
    lora_root,
)
from songmaker_cli.constants import (
    LORA_ACTIVE_STATUSES,
    MODEL_AVAILABLE_MODES,
    MODEL_DEFAULT_MODE,
    USER_LORA_DATASET_DIRNAME,
    USER_LORA_OUTPUT_DIRNAME,
    USER_LORA_TRAINING_TMP_DIRNAME,
    AuditAction,
    LoraStatus,
    ResourceType,
)
from songmaker_cli.db.models import UserLora
from songmaker_cli.db.queries.auth import record_audit
from songmaker_cli.db.queries.jobs import (
    JobStatusUpdate,
    count_generation_jobs_awaiting_the_gpu,
    get_job,
    lock_active_job,
    queue_wait_start,
    update_job_status,
)
from songmaker_cli.db.queries.loras import (
    list_active_user_loras,
    lock_user_lora,
    update_user_lora,
    user_lora_id_of_training_job,
)
from songmaker_cli.db.queries.sentinels import unset_if_none
from songmaker_cli.job_timing import GPU_HOLD_POLL_INTERVAL_SECONDS, STALE_JOB_THRESHOLDS
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.lora_adapters import (
    AdapterSurvival,
    previous_adapter_dir,
    previous_adapter_survived,
    replace_claim_adapter,
    surviving_adapter,
)
from songmaker_cli.scheduler import (
    WORKER_ERROR_GPU_OUT_OF_MEMORY,
    WORKER_ERROR_SAMPLES_NOT_PREPARED,
    AllWorkersHeld,
    DispatchOptions,
    NoCapacityError,
    WorkerProtocolError,
    WorkerTaskFailed,
    cancel_worker_training,
    iterate_task_events,
    pick_worker,
    worker_request_headers,
    worker_response_cause,
)
from songmaker_cli.settings import LoraTrainingJobConfig
from songmaker_cli.timestamps import utcnow
from songmaker_cli.words import SOURCE_LANGUAGE, Message, message, message_text
from songmaker_cli.worker_liveness import JobOwner

from ._runtime import (
    defer_job,
    job_is_terminal,
    log_job_stopped_terminal,
    sanitize_error,
    touch_heartbeat,
    update_job,
    write_if_active,
)
from .generation_failure import GPU_OUT_OF_MEMORY
from .generation_wait import WAIT_REASON_OF_HOLD

if TYPE_CHECKING:
    from songmaker_cli.object_store import ObjectStore

log = logging.getLogger(__name__)


def sanitize_training_error(exc: Exception, job_id: str) -> Message:
    """Keep a worker failure truthful to the training task the musician started."""
    if isinstance(exc, NamedLoraTrainingError):
        return exc.failure
    return sanitize_error(exc, job_id, reported=message["voiceFailure.workerTrainingFailed"]())


WORKER_PROGRESS_INVALID_TRAINING_START_DETAIL: Final = (
    "Worker progress event has invalid training start time"
)

_LORA_PROGRESS_THROTTLE_SECONDS = 2.0
_LORA_SUBMIT_TIMEOUT_SECONDS = 30.0
_COMPLETED_TRAINING_MODE_FILENAME = "training_tmp.model_mode"


@dataclass
class LoraProgressThrottle:
    db_factory: sessionmaker[Session]
    job_id: str
    lora_id: str
    clock: Callable[[], float] = time.monotonic
    last_update: float = field(default=0.0, init=False)
    last_epoch: int | None = field(default=None, init=False)
    last_training_started_at: datetime | None = field(default=None, init=False)
    last_status_name: str = field(default=LoraStatus.PREPROCESSING, init=False)

    def report(
        self,
        fraction: float,
        current_epoch: int,
        train_epochs: int,
        training_started_at: datetime | None,
    ) -> None:
        now = self.clock()
        if (
            current_epoch == self.last_epoch
            and training_started_at == self.last_training_started_at
            and now - self.last_update < _LORA_PROGRESS_THROTTLE_SECONDS
        ):
            return
        self.last_update = now
        self.last_epoch = current_epoch
        self.last_training_started_at = training_started_at
        new_status = LoraStatus.PREPROCESSING
        if fraction >= 0.90:
            new_status = LoraStatus.EXPORTING
        elif fraction >= 0.20:
            new_status = LoraStatus.TRAINING
        if new_status != self.last_status_name and write_if_active(
            self.db_factory, self.job_id,
            lambda session: update_user_lora(session, self.lora_id, status=new_status),
        ):
            self.last_status_name = new_status
        update_job(
            self.db_factory,
            self.job_id,
            JobStatus.RUNNING,
            progress=fraction,
            current_epoch=current_epoch,
            train_epochs=train_epochs,
            training_started_at=unset_if_none(training_started_at),
        )


class TrainLoraTaskResultDTO(BaseModel):
    mode: str
    adapter_dir: str
    num_samples: int = 0
    final_loss: float | None = None


class CompletedLoraTrainingModeRecord(BaseModel):
    job_id: str
    model_mode: str


class NamedLoraTrainingError(Exception):
    """A training failure songmaker can name: the voice's message and the job's error type."""

    error_type: str

    def __init__(self, failure: Message) -> None:
        super().__init__(message_text(SOURCE_LANGUAGE, failure))
        self.failure = failure


class LoraTrainingOutOfMemoryError(NamedLoraTrainingError):
    """The graphics card's memory does not carry a training of this model."""

    error_type = GPU_OUT_OF_MEMORY

    def __init__(self, target_mode: str) -> None:
        super().__init__(message["voiceFailure.gpuOutOfMemory"](model=target_mode.upper()))


class LoraTrainingModelNotStartedError(NamedLoraTrainingError):
    """The worker could not start the model to be trained."""

    error_type = "model_not_started"

    def __init__(self, target_mode: str) -> None:
        super().__init__(message["voiceFailure.modelNotStarted"](model=target_mode.upper()))


class LoraSamplesNotPreparedError(NamedLoraTrainingError):
    """Preprocessing lost a recording of the voice."""

    error_type = "samples_not_prepared"

    def __init__(self) -> None:
        super().__init__(message["voiceFailure.samplesNotPrepared"]())


class LoraTrainingModelModeError(NamedLoraTrainingError, ValueError):
    """A completed training job did not preserve the voice's model identity."""


class UnsupportedLoraTrainingModelModeError(LoraTrainingModelModeError):
    """The worker completed training in a mode no voice can represent."""

    error_type = "lora_mode_invalid"


class LoraTrainingModelModeMismatchError(LoraTrainingModelModeError):
    """The worker completed a different training mode than was requested."""

    error_type = "lora_mode_mismatch"


class GenerationsGoFirst(RuntimeError):
    """No training holds the card, but a generation has it or waits for it."""


@dataclass
class WorkerHandle:
    base_url: str
    id: str


@dataclass
class _LoraHoldHandover:
    complete: bool = False


@dataclass
class _LoraSubmissionAttempt:
    transmission_started: bool = False


@dataclass(frozen=True)
class _LoraHandoverProbe:
    claimed: bool | None
    task_id: str | None = None


ProgressCallback = Callable[[float, int, int, datetime | None], None]
HeartbeatCallback = Callable[[], None]


def worker_training_started_at(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise WorkerProtocolError(WORKER_PROGRESS_INVALID_TRAINING_START_DETAIL)
    try:
        training_started_at = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise WorkerProtocolError(
            WORKER_PROGRESS_INVALID_TRAINING_START_DETAIL,
        ) from exc
    if training_started_at.tzinfo is None:
        raise WorkerProtocolError(WORKER_PROGRESS_INVALID_TRAINING_START_DETAIL)
    return training_started_at


def _dataset_dir(audio_dir: Path, user_id: str, lora_id: str) -> Path:
    return lora_root(audio_dir, user_id, lora_id) / USER_LORA_DATASET_DIRNAME


def _output_dir(audio_dir: Path, user_id: str, lora_id: str) -> Path:
    return lora_root(audio_dir, user_id, lora_id) / USER_LORA_OUTPUT_DIRNAME


def _tmp_training_dir(audio_dir: Path, user_id: str, lora_id: str) -> Path:
    return lora_root(audio_dir, user_id, lora_id) / USER_LORA_TRAINING_TMP_DIRNAME


def completed_training_mode_path(audio_dir: Path, user_id: str, lora_id: str) -> Path:
    return lora_root(audio_dir, user_id, lora_id) / _COMPLETED_TRAINING_MODE_FILENAME


def _completed_training_mode_tmp_path(audio_dir: Path, user_id: str, lora_id: str) -> Path:
    path = completed_training_mode_path(audio_dir, user_id, lora_id)
    return path.with_name(f"{path.name}.new")


def record_completed_training_model_mode(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
    job_id: str,
    model_mode: str,
) -> None:
    path = completed_training_mode_path(audio_dir, user_id, lora_id)
    temporary_path = _completed_training_mode_tmp_path(audio_dir, user_id, lora_id)
    record = CompletedLoraTrainingModeRecord(job_id=job_id, model_mode=model_mode)
    try:
        temporary_path.write_text(record.model_dump_json(), encoding="utf-8")
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def _read_completed_training_model_mode(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
) -> CompletedLoraTrainingModeRecord | None:
    path = completed_training_mode_path(audio_dir, user_id, lora_id)
    if not path.exists():
        return None
    try:
        record = CompletedLoraTrainingModeRecord.model_validate_json(
            path.read_text(encoding="utf-8"),
        )
    except ValidationError as exc:
        raise ValueError("Completed LoRA training mode record is invalid") from exc
    if record.model_mode not in MODEL_AVAILABLE_MODES:
        raise ValueError(
            f"Completed LoRA training recorded invalid model mode: {record.model_mode!r}",
        )
    return record


def clear_completed_training_model_mode(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
) -> None:
    try:
        completed_training_mode_path(audio_dir, user_id, lora_id).unlink(missing_ok=True)
    except OSError:
        log.exception("lora_training_mode_record.remove_failed")


def _validate_completed_training_model_mode(
    *,
    requested_mode: str,
    worker_mode: str,
) -> str:
    """Accept only a supported worker mode that preserves the request's identity."""
    if worker_mode not in MODEL_AVAILABLE_MODES:
        raise UnsupportedLoraTrainingModelModeError(
            message["voiceFailure.modeUnsupported"](workerMode=repr(worker_mode)),
        )
    if worker_mode != requested_mode:
        raise LoraTrainingModelModeMismatchError(
            message["voiceFailure.modeMismatch"](
                workerMode=repr(worker_mode),
                requestedMode=repr(requested_mode),
            ),
        )
    return worker_mode


def materialize_dataset(
    *,
    audio_dir: Path,
    user_id: str,
    lora_id: str,
    samples: list,
) -> Path:
    dataset_dir = _dataset_dir(audio_dir, user_id, lora_id)
    if dataset_dir.exists():
        shutil.rmtree(dataset_dir)
    dataset_dir.mkdir(parents=True, exist_ok=True)

    for sample in samples:
        src = (audio_dir / sample.audio_path).resolve()
        if not src.exists():
            raise FileNotFoundError(f"Missing LoRA sample audio: {sample.audio_path}")
        ext = Path(sample.audio_path).suffix or ".wav"
        base = sample.id
        dst_audio = dataset_dir / f"{base}{ext}"
        try:
            os.symlink(src, dst_audio)
        except (OSError, NotImplementedError):
            shutil.copy2(src, dst_audio)
        (dataset_dir / f"{base}{CAPTION_SUFFIX}").write_text(
            sample.caption.strip() + "\n",
            encoding="utf-8",
        )
        (dataset_dir / f"{base}.lyrics.txt").write_text(
            sample.lyrics.strip() + "\n",
            encoding="utf-8",
        )
    return dataset_dir


async def pick_and_call_worker(
    *,
    target_mode: str,
    request_payload: dict,
    worker: WorkerHandle,
    hold_token: str,
    renew_task: asyncio.Task[None],
    handover: _LoraHoldHandover | None = None,
    on_handover: Callable[[], Awaitable[None]] | None = None,
    on_progress: ProgressCallback,
    on_heartbeat: HeartbeatCallback,
) -> TrainLoraTaskResultDTO:
    if handover is None:
        handover = _LoraHoldHandover()
    submission = _LoraSubmissionAttempt()
    task_id: str | None = None
    try:
        await _load_lora_training_model(worker, target_mode, renew_task)
        task_id = await _submit_lora_training(
            worker,
            request_payload,
            hold_token,
            renew_task,
            submission,
        )
        handover.complete = True
    except BaseException as error:
        task_id = await _recover_lora_submission(
            worker,
            hold_token,
            handover,
            task_id,
            submission.transmission_started,
        )
        # A time limit and a drain end the job even when the worker holds its task.
        if task_id is None or not isinstance(error, Exception):
            raise
    finally:
        # A failed renewal never replaces a time limit or a drain that is being raised.
        cut = not isinstance(sys.exception(), Exception | None)
        await _cancel_child_task(renew_task, suppress_failure=handover.complete or cut)

    if on_handover is not None:
        await on_handover()
    return await _read_lora_training_events(
        worker,
        task_id,
        target_mode,
        on_progress,
        on_heartbeat,
    )


async def _load_lora_training_model(
    worker: WorkerHandle,
    target_mode: str,
    renew_task: asyncio.Task[None],
) -> None:
    import httpx

    options = DispatchOptions()
    async with httpx.AsyncClient(timeout=options.load_model_timeout_seconds) as client:
        response = await race_with_renewal(
            client.post(
                f"{worker.base_url}/load_model",
                json={"mode": target_mode},
                headers=worker_request_headers(),
            ),
            renew_task,
        )
        if response.status_code in (HTTPStatus.CONFLICT, HTTPStatus.BAD_GATEWAY):
            cause = worker_response_cause(response)
            out_of_memory = (
                response.status_code == HTTPStatus.CONFLICT or names_gpu_memory_failure(cause)
            )
            failure = (
                LoraTrainingOutOfMemoryError if out_of_memory else LoraTrainingModelNotStartedError
            )
            raise failure(target_mode) from WorkerTaskFailed(cause)
        response.raise_for_status()


async def _submit_lora_training(
    worker: WorkerHandle,
    request_payload: dict,
    hold_token: str,
    renew_task: asyncio.Task[None],
    submission: _LoraSubmissionAttempt,
) -> str:
    import httpx

    async with httpx.AsyncClient(timeout=_LORA_SUBMIT_TIMEOUT_SECONDS) as client:
        submission.transmission_started = True
        response = await race_with_renewal(
            client.post(
                f"{worker.base_url}/tasks/train_lora",
                json={**request_payload, "hold_token": hold_token},
                headers=worker_request_headers(),
            ),
            renew_task,
        )
        response.raise_for_status()
        return response.json()["task_id"]


async def _recover_lora_submission(
    worker: WorkerHandle,
    hold_token: str,
    handover: _LoraHoldHandover,
    task_id: str | None,
    submit_transmission_started: bool,
) -> str | None:
    if submit_transmission_started:
        handover.complete = True
        probe = await _worker_claimed_lora_handover(worker, hold_token)
        if probe.task_id is not None:
            task_id = probe.task_id
        elif probe.claimed is False:
            handover.complete = False
    if not handover.complete:
        await release_lora_hold(worker, hold_token, best_effort=True)
    return task_id


async def _read_lora_training_events(
    worker: WorkerHandle,
    task_id: str,
    target_mode: str,
    on_progress: ProgressCallback,
    on_heartbeat: HeartbeatCallback,
) -> TrainLoraTaskResultDTO:
    async for event_type, data in iterate_task_events(
        worker,
        task_id,
        options=DispatchOptions(),
    ):
        result = _handle_lora_training_event(event_type, data, target_mode, on_progress)
        on_heartbeat()
        if result is not None:
            return result
    raise WorkerTaskFailed("SSE stream ended without done/error event")


def _handle_lora_training_event(
    event_type: str,
    data: dict,
    target_mode: str,
    on_progress: ProgressCallback,
) -> TrainLoraTaskResultDTO | None:
    if event_type == "progress":
        _report_lora_training_progress(data, on_progress)
        return None
    if event_type == "done":
        return _read_lora_training_result(data)
    if event_type == "error":
        cause = WorkerTaskFailed(data.get("error") or "train_lora failed")
        if data.get("error_kind") == WORKER_ERROR_GPU_OUT_OF_MEMORY:
            raise LoraTrainingOutOfMemoryError(target_mode) from cause
        if data.get("error_kind") == WORKER_ERROR_SAMPLES_NOT_PREPARED:
            raise LoraSamplesNotPreparedError from cause
        raise cause
    return None


def _report_lora_training_progress(
    data: dict,
    on_progress: ProgressCallback,
) -> None:
    fraction = float(data.get("progress", 0.0))
    current_epoch, train_epochs = _read_lora_training_epochs(data)
    training_started_at = worker_training_started_at(data.get("training_started_at"))
    on_progress(
        fraction,
        current_epoch,
        train_epochs,
        training_started_at,
    )


def _read_lora_training_epochs(data: dict) -> tuple[int, int]:
    current_epoch = data.get("current_epoch")
    train_epochs = data.get("train_epochs")
    if (
        isinstance(current_epoch, bool)
        or not isinstance(current_epoch, int)
        or isinstance(train_epochs, bool)
        or not isinstance(train_epochs, int)
        or current_epoch < 0
        or train_epochs < 1
        or current_epoch > train_epochs
    ):
        raise WorkerProtocolError("Worker progress event has invalid training epoch fields")
    return current_epoch, train_epochs


def _read_lora_training_result(data: dict) -> TrainLoraTaskResultDTO:
    if "result" not in data:
        raise WorkerProtocolError("Worker done event missing 'result' field")
    try:
        return TrainLoraTaskResultDTO.model_validate(data["result"])
    except ValidationError as exc:
        raise WorkerTaskFailed(f"Worker returned invalid train_lora result: {exc}") from exc


async def race_with_renewal(awaitable, renew_task: asyncio.Task[None]):
    operation_task = asyncio.create_task(awaitable)
    done, _ = await asyncio.wait(
        {operation_task, renew_task},
        return_when=asyncio.FIRST_COMPLETED,
    )
    if operation_task in done:
        return await operation_task
    if renew_task in done:
        await _cancel_child_task(operation_task)
        return await renew_task
    return await operation_task


async def _cancel_child_task(
    child_task: asyncio.Task[Any],
    *,
    suppress_failure: bool = False,
) -> None:
    if not child_task.done():
        child_task.cancel()
    try:
        await child_task
    except asyncio.CancelledError:
        current_task = asyncio.current_task()
        if current_task is not None and current_task.cancelling():
            raise
    except Exception:
        if not suppress_failure:
            raise


async def _worker_claimed_lora_handover(
    worker: WorkerHandle,
    hold_token: str,
) -> _LoraHandoverProbe:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=_LORA_SUBMIT_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{worker.base_url}/gpu_hold/handover",
                json={"token": hold_token},
                headers=worker_request_headers(),
            )
            response.raise_for_status()
    except httpx.HTTPError:
        log.exception("lora_hold_handover.unconfirmed", extra={"worker_id": worker.id})
        return _LoraHandoverProbe(claimed=None)
    try:
        payload = response.json()
    except ValueError:
        log.error("lora_handover_status.invalid_json", extra={"worker_id": worker.id})
        return _LoraHandoverProbe(claimed=None)
    if not isinstance(payload, dict) or not isinstance(payload.get("claimed"), bool):
        log.error("lora_handover_status.invalid", extra={"worker_id": worker.id})
        return _LoraHandoverProbe(claimed=None)
    if payload["claimed"] is not True:
        return _LoraHandoverProbe(claimed=False)
    task_id = payload.get("task_id")
    return _LoraHandoverProbe(
        claimed=True,
        task_id=task_id if isinstance(task_id, str) else None,
    )


async def release_lora_hold(
    worker: WorkerHandle,
    hold_token: str,
    *,
    best_effort: bool = False,
) -> None:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=_LORA_SUBMIT_TIMEOUT_SECONDS) as client:
            release = await client.post(
                f"{worker.base_url}/gpu_hold/release",
                json={"token": hold_token},
                headers=worker_request_headers(),
            )
            release.raise_for_status()
    except httpx.HTTPError:
        if not best_effort:
            raise
        log.exception("lora_hold.release_failed", extra={"worker_id": worker.id})


async def renew_lora_hold(
    worker: WorkerHandle, hold_token: str, on_renewed: HeartbeatCallback,
) -> None:
    """Keep the hold until cancelled; each renewal is also the job's sign of life."""
    import httpx

    while True:
        await asyncio.sleep(GPU_HOLD_POLL_INTERVAL_SECONDS)
        async with httpx.AsyncClient(timeout=_LORA_SUBMIT_TIMEOUT_SECONDS) as client:
            response = await client.post(
                f"{worker.base_url}/gpu_hold/renew",
                json={"token": hold_token},
                headers=worker_request_headers(),
            )
            response.raise_for_status()
        on_renewed()


async def start_lora_hold_renewal(
    worker: WorkerHandle,
    hold_token: str,
    on_renewed: HeartbeatCallback,
) -> asyncio.Task[None]:
    started = asyncio.Event()

    async def renew() -> None:
        started.set()
        await renew_lora_hold(worker, hold_token, on_renewed)

    task = asyncio.create_task(renew())
    await started.wait()
    return task


async def reserve_lora_worker(
    *,
    target_mode: str,
    redis: Redis,
    db_factory: sessionmaker[Session],
) -> tuple[WorkerHandle, str]:
    import httpx

    with db_factory() as session:
        picked = await pick_worker(session, redis, target_mode)
        if count_generation_jobs_awaiting_the_gpu(session) > 0:
            raise GenerationsGoFirst("A generation is waiting before LoRA training")
    async with httpx.AsyncClient(timeout=_LORA_SUBMIT_TIMEOUT_SECONDS) as client:
        response = await client.post(
            f"{picked.base_url}/gpu_hold/reserve",
            headers=worker_request_headers(),
        )
        if response.status_code == 409:
            raise GenerationsGoFirst("ACE-Step worker is busy or held")
        response.raise_for_status()
    return WorkerHandle(base_url=picked.base_url, id=picked.id), response.json()["token"]


def _record_card_held(
    db_factory: sessionmaker[Session],
    job_id: str,
    owner: JobOwner,
    training_config: LoraTrainingJobConfig,
) -> bool:
    """Name the training's epochs on its row: from here queued trainings wait for it."""
    return update_job(
        db_factory, job_id, JobStatus.RUNNING, owner=owner,
        train_epochs=training_config.train_epochs,
    )


async def _prepare_and_submit_lora(
    *,
    audio_dir: Path,
    db_factory: sessionmaker[Session],
    hold_token: str,
    job_id: str,
    lora_id: str,
    owner: JobOwner,
    samples: list,
    target_mode: str,
    user_id: str,
    worker: WorkerHandle,
    training_config: LoraTrainingJobConfig,
) -> tuple[TrainLoraTaskResultDTO, Path, Path] | None:
    renew_task: asyncio.Task[None] | None = None
    handover = _LoraHoldHandover()
    on_heartbeat = partial(touch_heartbeat, db_factory, job_id)
    try:
        renew_task = await start_lora_hold_renewal(worker, hold_token, on_heartbeat)
        if not _record_card_held(db_factory, job_id, owner, training_config):
            return None
        dataset_dir = await race_with_renewal(
            asyncio.to_thread(
                materialize_dataset,
                audio_dir=audio_dir,
                user_id=user_id,
                lora_id=lora_id,
                samples=samples,
            ),
            renew_task,
        )
        if not write_if_active(
            db_factory, job_id, lambda session: update_user_lora(
                session, lora_id, status=LoraStatus.PREPROCESSING, clear_error=True),
        ):
            return None
        update_job(db_factory, job_id, JobStatus.RUNNING, progress=0.05)

        output_dir = _output_dir(audio_dir, user_id, lora_id)
        output_dir.parent.mkdir(parents=True, exist_ok=True)
        tmp_output = _tmp_training_dir(audio_dir, user_id, lora_id)
        if tmp_output.exists():
            shutil.rmtree(tmp_output)

        request_payload = {
            "mode": target_mode,
            "dataset_dir": str(dataset_dir),
            "output_dir": str(tmp_output),
            "task_id": job_id,
            **training_config.payload(),
        }
        worker_result = await _train_on_the_worker(
            db_factory=db_factory,
            job_id=job_id,
            lora_id=lora_id,
            request_payload=request_payload,
            target_mode=target_mode,
            worker=worker,
            hold_token=hold_token,
            renew_task=renew_task,
            handover=handover,
            on_heartbeat=on_heartbeat,
        )
        return worker_result, dataset_dir, tmp_output
    finally:
        if not handover.complete:
            await release_lora_hold(worker, hold_token, best_effort=True)
        if renew_task is not None:
            await _cancel_child_task(renew_task, suppress_failure=True)


async def _train_on_the_worker(
    *,
    db_factory: sessionmaker[Session],
    job_id: str,
    lora_id: str,
    request_payload: dict,
    target_mode: str,
    worker: WorkerHandle,
    hold_token: str,
    renew_task: asyncio.Task[None],
    handover: _LoraHoldHandover,
    on_heartbeat: HeartbeatCallback,
) -> TrainLoraTaskResultDTO:
    """Run the training on the worker; one songmaker gives up after the handover is cancelled."""
    progress = LoraProgressThrottle(db_factory, job_id, lora_id)

    async def cancel() -> None:
        await asyncio.to_thread(cancel_worker_training, db_factory, job_id)

    async def cancel_if_the_job_has_ended() -> None:
        # A job ended before the worker had its task found nothing there to cancel.
        if job_is_terminal(db_factory, job_id):
            await cancel()

    try:
        return await pick_and_call_worker(
            target_mode=target_mode,
            request_payload=request_payload,
            worker=worker,
            hold_token=hold_token,
            renew_task=renew_task,
            handover=handover,
            on_handover=cancel_if_the_job_has_ended,
            on_progress=progress.report,
            on_heartbeat=on_heartbeat,
        )
    except BaseException:
        # Whatever ends the wait, the time limit included, the worker would train on.
        if handover.complete:
            await cancel()
        raise


def cleanup_failed_lora_paths(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
) -> bool:
    """Remove disposable training paths and report whether all removals worked."""
    removed_cleanly = True
    for path in (
        _dataset_dir(audio_dir, user_id, lora_id),
        _tmp_training_dir(audio_dir, user_id, lora_id),
        completed_training_mode_path(audio_dir, user_id, lora_id),
        _completed_training_mode_tmp_path(audio_dir, user_id, lora_id),
    ):
        try:
            if path.exists():
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
        except OSError:
            removed_cleanly = False
            log.exception("lora_cleanup_file.remove_failed")
    return removed_cleanly


def cleanup_failed_lora(
    *,
    session: Session,
    lora_id: str,
    user_id: str,
    error_message: Message,
    adapter_survived: bool,
    draft_again: bool = False,
) -> None:
    """Write one failed training to its LoRA and the audit log in ``session``.

    A voice whose old adapter survived stays READY with it; else ``draft_again``
    makes it a DRAFT, and without it it is FAILED.  Each keeps the failure's
    message.  The caller owns the transaction and decides when to commit.  This
    core deliberately does not touch disk, so status and audit become durable
    before any slow or fallible filesystem cleanup begins.
    """
    if adapter_survived:
        status = LoraStatus.READY
    elif draft_again:
        status = LoraStatus.DRAFT
    else:
        status = LoraStatus.FAILED
    update_user_lora(
        session,
        lora_id,
        status=status,
        error_message=error_message,
        completed_at=utcnow() if status == LoraStatus.FAILED else None,
    )
    record_audit(
        session,
        user_id,
        AuditAction.TRAIN_LORA,
        ResourceType.LORA,
        lora_id,
        f"failed: {message_text(SOURCE_LANGUAGE, error_message)}",
    )


def cleanup_failed_lora_with_factory(
    *,
    lora_id: str,
    user_id: str,
    audio_dir: Path,
    db_factory: sessionmaker[Session],
    error_message: Message,
    job_id: str,
    error_type: str,
) -> None:
    """Write a failed training to its voice and job under one lock of the job's row, then clean up.

    A row that has ended lands no failure: ``end_voice_of_ended_training`` or the reconciliation
    of ended rows decides the voice.
    A training that failed only after its adapter was in place leaves the voice ready with that
    adapter under its model's name.
    Database failures propagate to the caller, and so does a filesystem failure
    while an interrupted adapter swap is settled: neither voice nor job is
    written then.
    """
    def fail_voice_and_job(session: Session) -> None:
        landed_model_mode = _landed_model_mode(audio_dir, user_id, lora_id, job_id)
        if landed_model_mode is not None:
            _mark_lora_ready(
                session,
                lora_id,
                user_id,
                landed_model_mode,
                "ready: adapter was in place when the training failed",
            )
        else:
            cleanup_failed_lora(
                session=session,
                lora_id=lora_id,
                user_id=user_id,
                error_message=error_message,
                adapter_survived=previous_adapter_survived(
                    session.get_one(UserLora, lora_id).storage_path,
                    _output_dir(audio_dir, user_id, lora_id),
                ),
            )
        failed = JobStatusUpdate(
            JobStatus.FAILED, error_message=error_message, error_type=error_type,
        )
        update_job_status(session, job_id, failed)

    if not write_if_active(db_factory, job_id, fail_voice_and_job):
        return

    remove_training_dirs_of_ended_voice(db_factory, audio_dir, lora_id, job_id)


def end_voice_of_ended_training(
    db_factory: sessionmaker[Session],
    audio_dir: Path,
    job_id: str,
) -> None:
    """Free the voice of one ended training job and remove what the training left behind.

    An active job, a voice that no longer trains and one that names a newer training are left
    alone, and so is a voice whose completed-mode record of this job leaves its new adapter to
    ``reconcile_crashed_loras``.  Logs its own failure and never raises: its callers hold an
    error or a committed cancel of their own.
    """
    try:
        with db_factory() as session:
            lora_id = user_lora_id_of_training_job(session, job_id)
            if lora_id is None:
                return
            lora = _next_reconcilable_lora(session, training_job_id=job_id)
            if lora is not None and _completed_model_mode_for_lora(
                audio_dir, lora.user_id, lora.id, job_id,
            ) is None:
                _write_ended_training(
                    session,
                    lora,
                    adapter_survived=previous_adapter_survived(
                        lora.storage_path, _output_dir(audio_dir, lora.user_id, lora.id),
                    ),
                )
                session.commit()
    except Exception:
        log.exception("lora_voice.end_failed", extra={"job_id": job_id})
        return
    remove_training_dirs_of_ended_voice(db_factory, audio_dir, lora_id, job_id)


def remove_training_dirs_of_ended_voice(
    db_factory: sessionmaker[Session],
    audio_dir: Path,
    lora_id: str,
    training_job_id: str | None,
) -> None:
    """Remove the work directories of a voice's ended training, unless the voice trains again.

    The directories are the voice's, not the job's, so its row stays locked while they go and a
    new training starts only after them.  Call it after the commit that freed the voice.  A
    failure is logged with its traceback, a directory that stays is followed by an
    orphan-work-dir audit, and sample audio is never removed.
    """
    try:
        with db_factory() as session:
            lora = lock_user_lora(session, lora_id)
            if (
                lora is None
                or lora.training_job_id != training_job_id
                or lora.status in LORA_ACTIVE_STATUSES
            ):
                return
            removed_cleanly = cleanup_failed_lora_paths(audio_dir, lora.user_id, lora.id)
    except Exception:
        log.exception("lora_work_dirs.remove_failed", extra={"lora_id": lora_id})
        return
    if not removed_cleanly:
        _log_failed_lora_cleanup(db_factory, audio_dir)


def log_orphaned_lora_work_dirs(
    db_factory: sessionmaker[Session],
    audio_dir: Path,
) -> None:
    """Log disposable LoRA work dirs whose LoRA is missing or no longer active."""
    loras_root = all_loras_root(audio_dir)
    if not loras_root.exists():
        return

    with db_factory() as session:
        active_ids = {lora.id for lora in list_active_user_loras(session)}

    orphaned = _find_orphaned_lora_work_dirs(loras_root, active_ids)
    if orphaned:
        log.warning(
            "lora_work_dirs.orphaned",
            extra={"orphaned_count": len(orphaned)},
        )


def _find_orphaned_lora_work_dirs(loras_root: Path, active_ids: set[str]) -> list[Path]:
    orphaned: list[Path] = []
    for user_dir in loras_root.iterdir():
        if not user_dir.is_dir():
            continue
        for lora_dir in user_dir.iterdir():
            orphaned.extend(_orphaned_lora_work_dirs(lora_dir, active_ids))
    return orphaned


def _orphaned_lora_work_dirs(lora_dir: Path, active_ids: set[str]) -> list[Path]:
    if not lora_dir.is_dir() or lora_dir.name in active_ids:
        return []
    return [
        work_dir
        for work_dirname in (
            USER_LORA_DATASET_DIRNAME,
            USER_LORA_TRAINING_TMP_DIRNAME,
        )
        if (work_dir := lora_dir / work_dirname).exists()
    ]


def _log_failed_lora_cleanup(
    db_factory: sessionmaker[Session],
    audio_dir: Path,
) -> None:
    """Log an audit failure without blocking later LoRA reconciliation rows."""
    try:
        log_orphaned_lora_work_dirs(db_factory, audio_dir)
    except Exception:
        log.exception("lora_work_dirs.audit_failed")


def reconcile_crashed_loras(
    db_factory: sessionmaker[Session],
    audio_dir: Path,
    store: ObjectStore,
) -> int:
    """Reconcile terminal-job LoRAs per locked row; a store that cannot answer defers a voice."""
    reconciled = 0
    excluded_ids: set[str] = set()

    while True:
        lora_id: str | None = None
        training_job_id: str | None = None
        try:
            with db_factory() as session:
                lora = _next_reconcilable_lora(session, excluded_ids=excluded_ids)
                if lora is None:
                    return reconciled
                lora_id = lora.id
                training_job_id = lora.training_job_id
                completed_model_mode = _completed_model_mode_for_lora(
                    audio_dir,
                    lora.user_id,
                    lora_id,
                    training_job_id,
                )
                final_dir = _output_dir(audio_dir, lora.user_id, lora.id)
                survival = surviving_adapter(
                    store,
                    lora.storage_path,
                    final_dir,
                    _tmp_training_dir(audio_dir, lora.user_id, lora.id),
                    training_recorded=completed_model_mode is not None,
                )
                _persist_crashed_lora_reconciliation(
                    session, lora, completed_model_mode, survival, final_dir,
                )
                session.commit()
        except Exception:
            if lora_id is None:
                log.exception("crashed_lora.select_failed")
                return reconciled
            log.exception("crashed_lora.reconcile_failed", extra={"lora_id": lora_id})
            excluded_ids.add(lora_id)
            continue

        # Whoever ended this job, the reaper above all, may have left its training running.
        if training_job_id is not None:
            cancel_worker_training(db_factory, training_job_id)
        reconciled += 1
        remove_training_dirs_of_ended_voice(db_factory, audio_dir, lora_id, training_job_id)


def _next_reconcilable_lora(
    session: Session,
    *,
    excluded_ids: set[str] | None = None,
    training_job_id: str | None = None,
) -> UserLora | None:
    candidates = list_active_user_loras(
        session,
        reconcilable_only=True,
        excluded_ids=excluded_ids,
        training_job_id=training_job_id,
    )
    return candidates[0] if candidates else None


def _write_ended_training(session: Session, lora: UserLora, *, adapter_survived: bool) -> None:
    """Write to its voice that an ended training landed no adapter.

    A job its person cancelled says so, and makes a voice that never had an adapter a draft
    again; any other ended job reads as a crash.
    """
    job = None if lora.training_job_id is None else get_job(session, lora.training_job_id)
    cancelled = job is not None and job.status == JobStatus.CANCELLED
    error_message = (
        message["voiceFailure.cancelled"]() if cancelled else message["voiceFailure.crashed"]()
    )
    cleanup_failed_lora(
        session=session,
        lora_id=lora.id,
        user_id=lora.user_id,
        error_message=error_message,
        adapter_survived=adapter_survived,
        draft_again=cancelled and lora.storage_path is None,
    )


def _completed_model_mode_for_lora(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
    training_job_id: str | None,
) -> str | None:
    completed_mode_record = _read_completed_training_model_mode(audio_dir, user_id, lora_id)
    if completed_mode_record is None:
        return None
    if completed_mode_record.job_id == training_job_id:
        return completed_mode_record.model_mode
    log.warning(
        "lora_training_mode_record.stale",
        extra={"job_id": completed_mode_record.job_id},
    )
    return None


def _landed_model_mode(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
    job_id: str,
) -> str | None:
    """The model of the adapter ``job_id`` moved into the voice's claim, if it got that far."""
    model_mode = _completed_model_mode_for_lora(audio_dir, user_id, lora_id, job_id)
    if _tmp_training_dir(audio_dir, user_id, lora_id).exists():
        return None
    return model_mode


def _mark_lora_ready(
    session: Session,
    lora_id: str,
    user_id: str,
    model_mode: str,
    audit_detail: str,
) -> None:
    update_user_lora(
        session,
        lora_id,
        status=LoraStatus.READY,
        storage_path=str(lora_relative_root(user_id, lora_id) / USER_LORA_OUTPUT_DIRNAME),
        completed_at=utcnow(),
        model_mode=model_mode,
        clear_error=True,
    )
    record_audit(
        session,
        user_id,
        AuditAction.TRAIN_LORA,
        ResourceType.LORA,
        lora_id,
        audit_detail,
    )


def _persist_crashed_lora_reconciliation(
    session: Session,
    lora: UserLora,
    completed_model_mode: str | None,
    survival: AdapterSurvival,
    final_dir: Path,
) -> None:
    if survival is AdapterSurvival.CLAIM_RECOVERED and completed_model_mode is not None:
        _mark_lora_ready(
            session,
            lora.id,
            lora.user_id,
            completed_model_mode,
            "ready: recovered complete adapter after interrupted training",
        )
        return
    _write_ended_training(
        session,
        lora,
        adapter_survived=survival is not AdapterSurvival.NONE
        and previous_adapter_survived(lora.storage_path, final_dir),
    )


async def run_lora_training_job(
    job_id: str,
    lora_id: str,
    user_id: str,
    *,
    db_factory: sessionmaker[Session],
    audio_dir: Path,
    owner: JobOwner,
    redis: Redis,
    target_mode: str = MODEL_DEFAULT_MODE,
    training_config: LoraTrainingJobConfig,
) -> None:
    """Materialize the dataset, dispatch training to a worker, persist.

    Status transitions:
        QUEUED -> PREPROCESSING -> TRAINING -> EXPORTING -> READY / FAILED
    A first training its person cancels goes back to DRAFT.

    The music worker runs it for a claimed ``lora_training`` row.
    """
    try:
        await _run_lora_training(
            audio_dir=audio_dir,
            db_factory=db_factory,
            job_id=job_id,
            lora_id=lora_id,
            owner=owner,
            redis=redis,
            target_mode=target_mode,
            training_config=training_config,
            user_id=user_id,
        )
    except asyncio.CancelledError:
        _handle_cancelled_lora_training(db_factory, audio_dir, job_id, lora_id, user_id)
        raise
    except Exception as exc:
        if isinstance(exc, WorkerTaskFailed) and job_is_terminal(db_factory, job_id):
            # The worker reports a task cancelled with its job as failed.
            log_job_stopped_terminal(job_id)
            return
        log.exception("lora_training_job.failed", extra={"job_id": job_id})
        error_type = "lora_training_error"
        if isinstance(exc, NamedLoraTrainingError):
            error_type = exc.error_type
        _fail_lora_training(db_factory, audio_dir, exc, error_type, job_id, lora_id, user_id)
    finally:
        # However the job's row ended, the training has stopped here: its voice is free.
        end_voice_of_ended_training(db_factory, audio_dir, job_id)


async def _run_lora_training(
    *,
    audio_dir: Path,
    db_factory: sessionmaker[Session],
    job_id: str,
    lora_id: str,
    owner: JobOwner,
    redis: Redis,
    target_mode: str,
    training_config: LoraTrainingJobConfig,
    user_id: str,
) -> None:
    samples = _load_lora_training_samples(db_factory, job_id, lora_id)
    if samples is None:
        return
    try:
        worker, hold_token = await reserve_lora_worker(
            target_mode=target_mode,
            redis=redis,
            db_factory=db_factory,
        )
    except AllWorkersHeld as held:
        # Every online worker is held for a training: waiting behind it has no limit.
        defer_job(db_factory, job_id, WAIT_REASON_OF_HOLD[held.cause])
        return
    except GenerationsGoFirst:
        _defer_lora_training_for_generation(audio_dir, db_factory, job_id, lora_id, user_id)
        return
    submitted = await _submit_lora_training_job(
        audio_dir,
        db_factory,
        hold_token,
        job_id,
        lora_id,
        owner,
        samples,
        target_mode,
        training_config,
        user_id,
        worker,
    )
    if submitted is not None:
        _complete_lora_training(
            audio_dir,
            db_factory,
            job_id,
            lora_id,
            target_mode,
            user_id,
            submitted,
        )


def _load_lora_training_samples(
    db_factory: sessionmaker[Session],
    job_id: str,
    lora_id: str,
) -> list | None:
    from songmaker_cli.db.queries.loras import get_user_lora

    with db_factory() as session:
        lora = get_user_lora(session, lora_id, include_deleted_rows=True)
        if lora is None:
            update_job(
                db_factory,
                job_id,
                JobStatus.FAILED,
                error_message=message["voiceFailure.notFound"](),
                error_type="lora_missing",
            )
            return None
        if lora.deleted_at is not None:
            update_job(
                db_factory,
                job_id,
                JobStatus.FAILED,
                error_message=message["voiceFailure.deleted"](),
                error_type="lora_deleted",
            )
            return None
        return list(lora.samples or [])


def _defer_lora_training_for_generation(
    audio_dir: Path,
    db_factory: sessionmaker[Session],
    job_id: str,
    lora_id: str,
    user_id: str,
) -> None:
    waited_seconds = _lora_queue_wait_seconds(db_factory, job_id)
    drain_bound = STALE_JOB_THRESHOLDS[JobType.LORA_TRAINING].queued_seconds
    if waited_seconds is not None and waited_seconds >= drain_bound:
        error_message = message["voiceFailure.drainTimeout"]()
        cleanup_failed_lora_with_factory(
            lora_id=lora_id,
            user_id=user_id,
            audio_dir=audio_dir,
            db_factory=db_factory,
            error_message=error_message,
            job_id=job_id,
            error_type="generation_queue_timeout",
        )
        return
    defer_job(db_factory, job_id, message["jobWait.queuedGenerations"]())


def _lora_queue_wait_seconds(
    db_factory: sessionmaker[Session],
    job_id: str,
) -> float | None:
    """How long the job's drain bound has run, or None while it does not apply."""
    with db_factory() as session:
        job = get_job(session, job_id)
        waiting_since = None if job is None else queue_wait_start(session, job)
    return None if waiting_since is None else (utcnow() - waiting_since).total_seconds()


async def _submit_lora_training_job(
    audio_dir: Path,
    db_factory: sessionmaker[Session],
    hold_token: str,
    job_id: str,
    lora_id: str,
    owner: JobOwner,
    samples: list,
    target_mode: str,
    training_config: LoraTrainingJobConfig,
    user_id: str,
    worker: WorkerHandle,
) -> tuple[TrainLoraTaskResultDTO, Path, Path] | None:
    try:
        return await _prepare_and_submit_lora(
            audio_dir=audio_dir,
            db_factory=db_factory,
            hold_token=hold_token,
            job_id=job_id,
            lora_id=lora_id,
            owner=owner,
            samples=samples,
            target_mode=target_mode,
            user_id=user_id,
            worker=worker,
            training_config=training_config,
        )
    except NoCapacityError as exc:
        _fail_lora_training(db_factory, audio_dir, exc, "no_workers", job_id, lora_id, user_id)
        return None


def _complete_lora_training(
    audio_dir: Path,
    db_factory: sessionmaker[Session],
    job_id: str,
    lora_id: str,
    target_mode: str,
    user_id: str,
    submitted: tuple[TrainLoraTaskResultDTO, Path, Path],
) -> None:
    """Land a finished training while its job row is active, under one lock of the row.

    A row that has ended lands nothing: the end of its voice removes the trained output.
    """
    worker_result, dataset_dir, tmp_output = submitted
    with db_factory() as session:
        if lock_active_job(session, job_id) is None:
            log.warning("lora_training_result.dropped", extra={"job_id": job_id})
            return
        completed_model_mode = _validate_completed_training_model_mode(
            requested_mode=target_mode,
            worker_mode=worker_result.mode,
        )
        validated_lora_adapter_handoff(audio_dir, user_id, tmp_output, worker_result)
        record_completed_training_model_mode(
            audio_dir,
            user_id,
            lora_id,
            job_id,
            completed_model_mode,
        )
        final_dir = _output_dir(audio_dir, user_id, lora_id)
        replace_claim_adapter(final_dir, tmp_output)
        _remove_replaced_lora_paths(dataset_dir, final_dir)
        _mark_lora_ready(
            session,
            lora_id,
            user_id,
            completed_model_mode,
            f"ready: samples={worker_result.num_samples}",
        )
        update_job_status(session, job_id, JobStatusUpdate(JobStatus.COMPLETED, progress=1.0))
        session.commit()
        clear_completed_training_model_mode(audio_dir, user_id, lora_id)


def validated_lora_adapter_handoff(
    audio_dir: Path, user_id: str, tmp_output: Path, worker_result: TrainLoraTaskResultDTO
) -> Path:
    reported = worker_result.adapter_dir
    adapter_src = confined_under(lora_owner_root(audio_dir, user_id), Path(reported))
    if adapter_src is None or adapter_src != tmp_output.resolve():
        raise RuntimeError(f"Worker reported unexpected training handoff path: {reported}")
    if not (adapter_src / LOKR_WEIGHTS_FILENAME).is_file():
        raise RuntimeError(f"Worker reported adapter at {adapter_src} without its weights")
    return adapter_src


def _remove_replaced_lora_paths(dataset_dir: Path, final_dir: Path) -> None:
    previous_dir = previous_adapter_dir(final_dir)
    if previous_dir.exists():
        try:
            shutil.rmtree(previous_dir)
        except OSError:
            log.exception("lora_adapter.remove_failed")
    try:
        shutil.rmtree(dataset_dir)
    except OSError:
        log.warning("lora_dataset_dir.remove_failed", exc_info=True)


def _handle_cancelled_lora_training(
    db_factory: sessionmaker[Session],
    audio_dir: Path,
    job_id: str,
    lora_id: str,
    user_id: str,
) -> None:
    error_message = message["voiceFailure.cancelled"]()
    log.warning("lora_training_job.cancelled", extra={"job_id": job_id})
    cleanup_failed_lora_with_factory(
        lora_id=lora_id,
        user_id=user_id,
        audio_dir=audio_dir,
        db_factory=db_factory,
        error_message=error_message,
        job_id=job_id,
        error_type="timeout",
    )


def _fail_lora_training(
    db_factory: sessionmaker[Session],
    audio_dir: Path,
    exc: Exception,
    error_type: str,
    job_id: str,
    lora_id: str,
    user_id: str,
) -> None:
    cleanup_failed_lora_with_factory(
        lora_id=lora_id,
        user_id=user_id,
        audio_dir=audio_dir,
        db_factory=db_factory,
        error_message=sanitize_training_error(exc, job_id),
        job_id=job_id,
        error_type=error_type,
    )
