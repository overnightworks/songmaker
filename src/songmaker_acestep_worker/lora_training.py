"""A LoRA training run in the worker: stage the dataset, drive the fork, hand the adapter back."""

from __future__ import annotations

import asyncio
import logging
import shutil
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Final

from songmaker_acestep_engine.client import names_gpu_memory_failure
from songmaker_acestep_engine.constants import CAPTION_SUFFIX, LOKR_WEIGHTS_FILENAME
from songmaker_acestep_engine.models import InputSuffix, LoraTrainingConfig, TrainingSample
from songmaker_acestep_worker.models import (
    SharedDirectories,
    TaskErrorKind,
    TrainLoraRequest,
)
from songmaker_acestep_worker.subprocess_runner import SUBPROCESS_BIND_HOST
from songmaker_acestep_worker.task_inputs import InputPool
from songmaker_acestep_worker.task_results import copy_result_file
from songmaker_acestep_worker.task_store import TaskStore

if TYPE_CHECKING:
    from songmaker_acestep_engine.training_client import AceStepTrainingClient, ScanDatasetResult

log = logging.getLogger(__name__)

SAMPLE_NAME_TEMPLATE: Final = "sample-{index:04d}"
# How the Fork's trainer begins the status of a training it gave up; it reports no error then.
_FORK_FAILURE_MARK: Final = "\u274c"

# The fork reports each recording it prepares and each epoch it trains, both within minutes even
# for a full voice on an XL model: this long without either means it hangs.
TRAINING_STALL_LIMIT_SECONDS: Final = 1800.0


class _SamplesNotPreparedError(RuntimeError):
    """The Fork dropped a recording; it does not say why."""


@dataclass(frozen=True)
class TrainingUploads:
    """Where an uploaded training reads its samples and leaves its adapter."""

    pool: InputPool
    result_dir: Path


@dataclass(frozen=True)
class _LoraTrainingPaths:
    workspace: Path
    dataset_dir: Path
    output_dir: Path
    export_dir: Path
    shared: SharedDirectories | None


def _lora_training_paths(
    checkpoint_dir: Path,
    training_workspace_dirname: str,
    task_id: str,
    request: TrainLoraRequest,
) -> _LoraTrainingPaths:
    workspace = checkpoint_dir / training_workspace_dirname / task_id
    return _LoraTrainingPaths(
        workspace=workspace,
        dataset_dir=workspace / "dataset",
        output_dir=workspace / "output",
        export_dir=workspace / "export",
        shared=request.shared_directories,
    )


class _StallWatch:
    """Fails a training whose reported position stands still for the stall limit."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._position: tuple[int, ...] | None = None
        self._since = 0.0

    def observe(self, *position: int) -> None:
        now = self._clock()
        if position != self._position:
            self._position, self._since = position, now
        elif now - self._since >= TRAINING_STALL_LIMIT_SECONDS:
            raise RuntimeError(
                f"Training made no progress for {TRAINING_STALL_LIMIT_SECONDS:.0f} seconds",
            )


async def default_train_lora_runner(
    task_store: TaskStore,
    task_id: str,
    *,
    request: TrainLoraRequest,
    port: int,
    checkpoint_dir: Path,
    training_workspace_dirname: str,
    uploads: TrainingUploads,
    clock: Callable[[], float] = time.monotonic,
    client_factory: Callable[..., AceStepTrainingClient] | None = None,
) -> None:
    if client_factory is None:
        from songmaker_acestep_engine.training_client import AceStepTrainingClient

        client_factory = AceStepTrainingClient

    await task_store.mark_running(task_id)
    client = client_factory(host=SUBPROCESS_BIND_HOST, port=port)
    paths = _lora_training_paths(
        checkpoint_dir,
        training_workspace_dirname,
        task_id,
        request,
    )
    try:
        await _run_lora_training(task_store, task_id, request, client, paths, uploads, clock)
    except asyncio.CancelledError:
        await _stop_training_after_cancel(client)
        await task_store.fail(task_id, "cancelled")
        raise
    except Exception as exc:
        log.exception("training_task.failed", extra={"task_id": task_id})
        await _stop_training_after_failure(client)
        cause = f"{type(exc).__name__}: {exc}"
        await task_store.fail(task_id, cause, error_kind=_training_error_kind(exc, cause))
    finally:
        await _remove_lora_workspace(paths.workspace)


def _training_error_kind(exc: Exception, cause: str) -> TaskErrorKind | None:
    """Name the failure for the person, whether model start, preprocessing or training raised it."""
    if isinstance(exc, _SamplesNotPreparedError):
        return "samples_not_prepared"
    if names_gpu_memory_failure(cause):
        return "gpu_out_of_memory"
    return None


async def _run_lora_training(
    task_store: TaskStore,
    task_id: str,
    request: TrainLoraRequest,
    client: AceStepTrainingClient,
    paths: _LoraTrainingPaths,
    uploads: TrainingUploads,
    clock: Callable[[], float],
) -> None:
    scan_result = await _stage_lora_dataset(task_store, task_id, request, client, paths, uploads)
    await _await_preprocessing(task_store, task_id, request, client, paths, _StallWatch(clock))
    await _start_lora_training(task_store, task_id, request, client, paths.output_dir)
    final_loss = await _await_lora_training(
        task_store, task_id, request, client, paths.output_dir, _StallWatch(clock),
    )
    result_file = await _export_lora_adapter(task_store, task_id, client, paths, uploads)
    await _complete_lora_training(
        task_store, task_id, request, scan_result, final_loss, paths, result_file,
    )


async def _stage_lora_dataset(
    task_store: TaskStore,
    task_id: str,
    request: TrainLoraRequest,
    client: AceStepTrainingClient,
    paths: _LoraTrainingPaths,
    uploads: TrainingUploads,
) -> ScanDatasetResult:
    shared = paths.shared
    if shared is not None and paths.workspace.is_relative_to(shared.dataset_dir):
        raise ValueError(
            f"LoRA workspace must not be nested in dataset: {shared.dataset_dir}",
        )
    await asyncio.to_thread(shutil.rmtree, paths.workspace, ignore_errors=True)
    await asyncio.to_thread(paths.workspace.mkdir, parents=True, exist_ok=True)
    if shared is None:
        await _finish_before_cleanup(
            partial(write_dataset, uploads.pool, request.samples, paths.dataset_dir),
        )
    else:
        await _finish_before_cleanup(
            partial(shutil.copytree, shared.dataset_dir, paths.dataset_dir, symlinks=False),
        )
    await _report_until_done(
        task_store, task_id, request.poll_interval_seconds,
        asyncio.to_thread(client.initialize_model, request.mode),
    )
    scan_result = await asyncio.to_thread(client.scan_dataset, str(paths.dataset_dir))
    await task_store.update_progress(task_id, 0.02)
    if scan_result.num_samples == 0:
        raise _SamplesNotPreparedError(f"Dataset scan found 0 samples in {paths.dataset_dir}")
    return scan_result


async def _report_until_done(
    task_store: TaskStore, task_id: str, interval_seconds: float, work: Awaitable[None],
) -> None:
    """Keep the task's events coming during ``work``, so its coordinator sees it alive."""
    work_task = asyncio.ensure_future(work)
    try:
        while not (await asyncio.wait({work_task}, timeout=interval_seconds))[0]:
            await task_store.update_progress(task_id, 0.0)
        await work_task
    finally:
        work_task.cancel()


async def _await_preprocessing(
    task_store: TaskStore,
    task_id: str,
    request: TrainLoraRequest,
    client: AceStepTrainingClient,
    paths: _LoraTrainingPaths,
    stall_watch: _StallWatch,
) -> None:
    preprocess_handle = await asyncio.to_thread(
        client.start_preprocess,
        str(paths.output_dir / "tensors"),
    )
    await task_store.update_progress(task_id, 0.05)
    while True:
        await asyncio.sleep(request.poll_interval_seconds)
        status = await asyncio.to_thread(client.poll_preprocess, preprocess_handle.task_id)
        if status.total > 0:
            fraction = 0.05 + 0.15 * min(status.current / status.total, 1.0)
            await task_store.update_progress(task_id, fraction)
        if status.status == "completed":
            await asyncio.to_thread(
                _require_every_recording, paths.dataset_dir, status.num_tensors or 0,
            )
            return
        if status.status == "failed":
            raise RuntimeError(f"Preprocess failed: {status.error or status.progress}")
        stall_watch.observe(status.current)


def _require_every_recording(dataset_dir: Path, prepared: int) -> None:
    """Both handoffs lay one caption per recording; the Fork skips a recording it cannot prepare."""
    recordings = len(list(dataset_dir.glob(f"*{CAPTION_SUFFIX}")))
    if prepared < recordings:
        raise _SamplesNotPreparedError(f"Preprocess prepared {prepared} of {recordings} recordings")


async def _start_lora_training(
    task_store: TaskStore,
    task_id: str,
    request: TrainLoraRequest,
    client: AceStepTrainingClient,
    output_dir: Path,
) -> None:
    await task_store.mark_training_started(task_id)
    await asyncio.to_thread(client.start_lokr, _lokr_training_config(request, output_dir))
    await task_store.update_progress(task_id, 0.20)


def _lokr_training_config(request: TrainLoraRequest, output_dir: Path) -> LoraTrainingConfig:
    return LoraTrainingConfig(
        tensor_dir=str(output_dir / "tensors"),
        output_dir=str(output_dir),
        lokr_linear_dim=request.lokr_linear_dim,
        lokr_linear_alpha=request.lokr_linear_alpha,
        lokr_factor=request.lokr_factor,
        lokr_decompose_both=request.lokr_decompose_both,
        lokr_use_tucker=request.lokr_use_tucker,
        lokr_use_scalar=request.lokr_use_scalar,
        lokr_weight_decompose=request.lokr_weight_decompose,
        learning_rate=request.learning_rate,
        train_epochs=request.train_epochs,
        train_batch_size=request.train_batch_size,
        gradient_accumulation=request.gradient_accumulation,
        save_every_n_epochs=request.save_every_n_epochs,
        training_shift=request.training_shift,
        training_seed=request.training_seed,
        gradient_checkpointing=request.gradient_checkpointing,
    )


async def _await_lora_training(
    task_store: TaskStore,
    task_id: str,
    request: TrainLoraRequest,
    client: AceStepTrainingClient,
    output_dir: Path,
    stall_watch: _StallWatch,
) -> float | None:
    total_epochs = max(request.train_epochs, 1)
    final_loss: float | None = None
    while True:
        await asyncio.sleep(request.poll_interval_seconds)
        status = await asyncio.to_thread(client.poll_training)
        if status.current_loss is not None:
            final_loss = status.current_loss
        await task_store.update_progress(
            task_id,
            0.20 + 0.70 * min(status.current_epoch / total_epochs, 1.0),
            current_epoch=status.current_epoch,
        )
        if status.error:
            raise RuntimeError(f"Training failed: {status.error}")
        if not status.is_training:
            _require_trained_adapter(output_dir, status.status)
            return final_loss
        stall_watch.observe(status.current_epoch, status.current_step)


def _require_trained_adapter(output_dir: Path, last_status: str) -> None:
    weights = output_dir / "final" / LOKR_WEIGHTS_FILENAME
    if last_status.startswith(_FORK_FAILURE_MARK) or not weights.is_file():
        raise RuntimeError(f"Training failed: {last_status}")


async def _export_lora_adapter(
    task_store: TaskStore,
    task_id: str,
    client: AceStepTrainingClient,
    paths: _LoraTrainingPaths,
    uploads: TrainingUploads,
) -> Path | None:
    """Hand the adapter back: the shared output directory, or the task's one result file."""
    export_result = await asyncio.to_thread(
        client.export_training,
        str(paths.output_dir),
        str(paths.export_dir),
    )
    expected_source = (paths.output_dir / "final").resolve()
    if Path(export_result.source).resolve() != expected_source:
        raise RuntimeError(f"ACE-Step exported an unexpected source: {export_result.source}")
    if Path(export_result.export_path).resolve() != paths.export_dir.resolve():
        raise RuntimeError(f"ACE-Step exported to an unexpected path: {export_result.export_path}")
    if not paths.export_dir.is_dir():
        raise RuntimeError(f"ACE-Step export is missing: {paths.export_dir}")
    result_file = None
    if paths.shared is None:
        result_file = await asyncio.to_thread(
            _publish_adapter, paths.export_dir, uploads.result_dir, task_id,
        )
    else:
        await asyncio.to_thread(_only_exported_adapter, paths.export_dir)
        await asyncio.to_thread(
            paths.shared.output_dir.parent.mkdir, parents=True, exist_ok=True,
        )
        await _finish_before_cleanup(
            partial(
                shutil.copytree, paths.export_dir, paths.shared.output_dir, symlinks=False,
            ),
        )
    await task_store.update_progress(task_id, 0.99)
    return result_file


async def _complete_lora_training(
    task_store: TaskStore,
    task_id: str,
    request: TrainLoraRequest,
    scan_result: ScanDatasetResult,
    final_loss: float | None,
    paths: _LoraTrainingPaths,
    result_file: Path | None,
) -> None:
    from songmaker_acestep_worker.models import TrainLoraTaskResult

    await task_store.complete(
        task_id,
        TrainLoraTaskResult(
            mode=request.mode,
            adapter_dir=str(paths.shared.output_dir) if paths.shared is not None else None,
            num_samples=scan_result.num_samples,
            final_loss=final_loss,
        ),
        result_file=result_file,
    )


async def _stop_training_after_cancel(client: AceStepTrainingClient) -> None:
    try:
        await asyncio.to_thread(client.stop_training)
    except Exception:
        log.warning("training_cancel_stop.failed", exc_info=True)


async def _stop_training_after_failure(client: AceStepTrainingClient) -> None:
    try:
        await asyncio.to_thread(client.stop_training)
    except Exception:
        log.debug("training_best_effort_stop.failed", exc_info=True)


async def _remove_lora_workspace(workspace: Path) -> None:
    try:
        await asyncio.to_thread(shutil.rmtree, workspace)
    except FileNotFoundError:
        pass
    except OSError:
        log.exception("lora_training_workspace.remove_failed")


async def _finish_before_cleanup(work: Callable[[], object]) -> None:
    """Run blocking work in a thread and, on a cancel, wait for it before the workspace goes."""
    work_task = asyncio.create_task(asyncio.to_thread(work))
    try:
        await asyncio.shield(work_task)
    except asyncio.CancelledError:
        try:
            await asyncio.shield(work_task)
        except Exception:
            log.exception("lora_staging.failed_while_cancelling")
        raise


def write_dataset(pool: InputPool, samples: Sequence[TrainingSample], dataset_dir: Path) -> None:
    """Lay uploaded samples out as the fork reads a dataset: audio, caption and lyrics per name."""
    dataset_dir.mkdir(parents=True)
    for index, sample in enumerate(samples):
        base = SAMPLE_NAME_TEMPLATE.format(index=index)
        shutil.copyfile(pool.path_of(sample.audio), dataset_dir / f"{base}{sample.audio.suffix}")
        (dataset_dir / f"{base}{CAPTION_SUFFIX}").write_text(
            sample.caption.strip() + "\n", encoding="utf-8",
        )
        (dataset_dir / f"{base}.lyrics.txt").write_text(
            sample.lyrics.strip() + "\n", encoding="utf-8",
        )


def _publish_adapter(export_dir: Path, result_dir: Path, task_id: str) -> Path:
    """Copy the export's one safetensors file to the task's result file."""
    only = _only_exported_adapter(export_dir)
    return copy_result_file(result_dir, task_id, only, suffix=InputSuffix.SAFETENSORS)


def _only_exported_adapter(export_dir: Path) -> Path:
    """The export's one safetensors file; anything else fails."""
    exported = sorted(export_dir.iterdir())
    only = exported[0] if len(exported) == 1 else None
    if only is None or only.is_symlink() or only.suffix != InputSuffix.SAFETENSORS:
        names = ", ".join(entry.name for entry in exported) or "nothing"
        raise RuntimeError(f"ACE-Step export must be one safetensors file, found: {names}")
    return only
