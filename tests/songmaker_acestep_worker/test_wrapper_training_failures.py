"""Failure and edge paths of the ACE-Step worker's LoRA training runner and hold reservation."""

from __future__ import annotations

import asyncio
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from support.fake_monotonic_clock import FakeMonotonicClock
from support.training_fork import export_final_adapter, train_final_adapter, training_fork
from support.wrapper_deps import INTERNAL_HEADERS, training_runner_environment

from songmaker_acestep_engine.models import LoraTrainingConfig
from songmaker_acestep_engine.training_client import (
    ExportResult,
    PreprocessStatus,
    ScanDatasetResult,
    TrainingResponseError,
    TrainingStartedHandle,
    TrainingStatus,
)
from songmaker_acestep_worker.lora_training import (
    TRAINING_STALL_LIMIT_SECONDS,
    default_train_lora_runner,
)
from songmaker_acestep_worker.models import TrainLoraRequest
from songmaker_acestep_worker.task_store import TaskSnapshot, TaskStore
from songmaker_acestep_worker.wrapper import create_app

pytestmark = pytest.mark.integration


_WORKSPACE_PARENT = Path("safe-root") / "training"
_OUT_OF_MEMORY = "CUDA out of memory. Tried to allocate 2.00 GiB"


def _request(
    tmp_path: Path, train_body: Callable[..., dict[str, object]]
) -> TrainLoraRequest:
    dataset_dir = tmp_path / "source"
    dataset_dir.mkdir(exist_ok=True)
    for index in range(3):
        (dataset_dir / f"recording-{index}.caption.txt").write_text("warm pads\n")
    return TrainLoraRequest(
        mode="sft",
        dataset_dir=str(dataset_dir),
        output_dir=str(tmp_path / "out"),
        hold_token="test-token",
        **train_body(train_epochs=1, poll_interval_seconds=0.001),
    )


def _run_runner(
    tmp_path: Path,
    train_body: Callable[..., dict[str, object]],
    *,
    clock: Callable[[], float] = time.monotonic,
    **overrides: Any,
) -> tuple[TaskSnapshot, Path]:
    async def scenario() -> tuple[TaskSnapshot, Path]:
        task_store = TaskStore()
        task_id = await task_store.create("train_lora", train_epochs=1)
        with training_fork(**overrides):
            await default_train_lora_runner(
                task_store,
                task_id,
                request=_request(tmp_path, train_body),
                clock=clock,
                **training_runner_environment(tmp_path),
            )
        snapshot = await task_store.get(task_id)
        assert snapshot is not None
        return snapshot, tmp_path / _WORKSPACE_PARENT / task_id

    return asyncio.run(scenario())


def _failing(message: str) -> Callable[..., Any]:
    def fail(*_args: Any) -> Any:
        raise RuntimeError(message)

    return fail


def _no_weights(config: LoraTrainingConfig) -> TrainingStartedHandle:
    """A training the fork gave up on: it leaves no weights behind."""
    return TrainingStartedHandle(tensor_dir=config.tensor_dir, output_dir=config.output_dir)


def _ended_with(status: str) -> Callable[[], TrainingStatus]:
    return lambda: TrainingStatus(is_training=False, status=status)


def _no_memory_for_the_model(mode: str) -> None:
    raise TrainingResponseError(
        f"ACE-Step training request failed: Model initialization failed: {_OUT_OF_MEMORY}",
    )


@pytest.mark.parametrize(
    "fork",
    [
        pytest.param({"initialize_model": _no_memory_for_the_model}, id="model-start"),
        pytest.param(
            {
                "poll_preprocess": lambda task_id: PreprocessStatus(
                    task_id="pre", status="failed", error=_OUT_OF_MEMORY
                )
            },
            id="preprocessing",
        ),
        pytest.param(
            {
                "start_lokr": _no_weights,
                "poll_training": _ended_with(f"\u274c Training failed: {_OUT_OF_MEMORY}"),
            },
            id="training",
        ),
    ],
)
def test_a_training_that_runs_out_of_graphics_memory_says_so(
    tmp_path: Path, train_body, fork: dict[str, Any]
) -> None:
    snapshot, workspace = _run_runner(tmp_path, train_body, **fork)

    assert snapshot.state == "error"
    assert snapshot.error_kind == "gpu_out_of_memory"
    assert not workspace.exists()


class _ForkClock(FakeMonotonicClock):
    """A fake clock that moves on each time the fork answers a progress poll."""

    def __init__(self, seconds_per_poll: float) -> None:
        super().__init__()
        self.seconds_per_poll = seconds_per_poll
        self.polls = 0

    def poll(self) -> int:
        self.now += self.seconds_per_poll
        self.polls += 1
        return self.polls


_POLLS_UNTIL_THE_FORK_FINISHES = 8


def _preprocessing_polls(clock: _ForkClock, *, advances: bool) -> Callable[[str], PreprocessStatus]:
    def poll_preprocess(_task_id: str) -> PreprocessStatus:
        poll = clock.poll()
        return PreprocessStatus(
            task_id="pre",
            status="completed" if poll == _POLLS_UNTIL_THE_FORK_FINISHES else "running",
            current=poll if advances else 1,
            total=_POLLS_UNTIL_THE_FORK_FINISHES,
            num_tensors=3,
        )

    return poll_preprocess


def _training_polls(
    clock: _ForkClock, position: Callable[[int], tuple[int, int]],
) -> Callable[[], TrainingStatus]:
    def poll_training() -> TrainingStatus:
        poll = clock.poll()
        epoch, step = position(poll)
        return TrainingStatus(
            is_training=poll < _POLLS_UNTIL_THE_FORK_FINISHES,
            current_epoch=epoch,
            current_step=step,
        )

    return poll_training


@pytest.mark.parametrize(
    "stalled_fork",
    [
        lambda clock: {"poll_preprocess": _preprocessing_polls(clock, advances=False)},
        lambda clock: {"poll_training": _training_polls(clock, lambda _poll: (1, 5))},
    ],
    ids=["preprocessing", "training"],
)
def test_a_training_without_progress_fails_before_the_fork_ends_it(
    tmp_path: Path, train_body, stalled_fork,
) -> None:
    clock = _ForkClock(TRAINING_STALL_LIMIT_SECONDS / 2)
    stops: list[float] = []

    snapshot, workspace = _run_runner(
        tmp_path, train_body, clock=clock,
        stop_training=lambda: stops.append(clock.now), **stalled_fork(clock),
    )

    assert snapshot.state == "error"
    assert "no progress" in (snapshot.error or "")
    assert clock.polls < _POLLS_UNTIL_THE_FORK_FINISHES
    assert stops
    assert not workspace.exists()


@pytest.mark.parametrize(
    "slow_fork",
    [
        lambda clock: {"poll_preprocess": _preprocessing_polls(clock, advances=True)},
        lambda clock: {"poll_training": _training_polls(clock, lambda poll: (poll, 0))},
        lambda clock: {"poll_training": _training_polls(clock, lambda poll: (1, poll))},
    ],
    ids=["a recording at a time", "an epoch at a time", "a step at a time"],
)
def test_a_slow_training_that_keeps_advancing_is_not_cut(
    tmp_path: Path, train_body, slow_fork,
) -> None:
    clock = _ForkClock(TRAINING_STALL_LIMIT_SECONDS - 1)

    snapshot, _workspace = _run_runner(
        tmp_path, train_body, clock=clock, **slow_fork(clock),
    )

    assert snapshot.state == "done", snapshot.error
    assert clock.polls >= _POLLS_UNTIL_THE_FORK_FINISHES


@pytest.mark.parametrize(
    ("start_lokr", "status"),
    [
        pytest.param(_no_weights, "\u274c Training failed: shapes differ", id="failure-text"),
        pytest.param(_no_weights, "Starting...", id="no-weights"),
        pytest.param(
            train_final_adapter, "\u274c Training failed: disk full", id="weights-and-failure-text"
        ),
    ],
)
def test_a_training_that_did_not_finish_fails_with_the_forks_last_status(
    tmp_path: Path,
    train_body,
    start_lokr: Callable[[LoraTrainingConfig], TrainingStartedHandle],
    status: str,
) -> None:
    snapshot, _ = _run_runner(
        tmp_path, train_body, start_lokr=start_lokr, poll_training=_ended_with(status)
    )

    assert snapshot.state == "error"
    assert f"Training failed: {status}" in (snapshot.error or "")
    assert snapshot.error_kind is None
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    "fork",
    [
        pytest.param(
            {"scan_dataset": lambda path: ScanDatasetResult(num_samples=0)}, id="scan-finds-none"
        ),
        pytest.param(
            {
                "poll_preprocess": lambda task_id: PreprocessStatus(
                    task_id="pre", status="completed", current=3, total=3, num_tensors=2
                )
            },
            id="preprocessing-loses-one",
        ),
    ],
)
def test_a_lost_recording_fails_the_training_before_it_starts(
    tmp_path: Path, train_body, fork: dict[str, Any]
) -> None:
    snapshot, _ = _run_runner(tmp_path, train_body, **fork)

    assert snapshot.state == "error"
    assert snapshot.error_kind == "samples_not_prepared"
    assert snapshot.training_started_at is None


def _export_without_weights(source: str, destination: str) -> ExportResult:
    exported = export_final_adapter(source, destination)
    next(Path(destination).glob("*.safetensors")).unlink()
    return exported


def test_a_held_worker_refuses_a_second_reservation(tmp_path: Path, train_scenario) -> None:
    app = create_app(train_scenario(tmp_path).deps)
    with TestClient(app) as client:
        first = client.post("/gpu_hold/reserve", headers=INTERNAL_HEADERS)
        second = client.post("/gpu_hold/reserve", headers=INTERNAL_HEADERS)

    assert first.status_code == 200
    assert second.status_code == 409


def test_a_preprocess_poll_without_a_total_does_not_fail_the_training(
    tmp_path: Path, train_body
) -> None:
    polls = iter(
        [
            PreprocessStatus(task_id="pre", status="running"),
            PreprocessStatus(
                task_id="pre", status="completed", current=3, total=3, num_tensors=3
            ),
        ]
    )

    snapshot, workspace = _run_runner(
        tmp_path, train_body, poll_preprocess=lambda task_id: next(polls)
    )

    assert snapshot.state == "done"
    assert not workspace.exists()


def test_the_task_keeps_reporting_while_the_model_loads_a_second_time(
    tmp_path: Path, train_body,
) -> None:
    model_loaded = threading.Event()

    async def scenario() -> TaskSnapshot | None:
        task_store = TaskStore()
        task_id = await task_store.create("train_lora", train_epochs=1)
        with training_fork(initialize_model=lambda mode: model_loaded.wait(30)):
            events = task_store.subscribe(task_id)
            await anext(events)
            run = asyncio.create_task(default_train_lora_runner(
                task_store, task_id, request=_request(tmp_path, train_body),
                **training_runner_environment(tmp_path),
            ))
            try:
                async with asyncio.timeout(5):
                    # The start of the task, then two reports that only the load can owe.
                    for _ in range(3):
                        await anext(events)
            finally:
                model_loaded.set()
                await run
                await events.aclose()
        return await task_store.get(task_id)

    snapshot = asyncio.run(scenario())

    assert snapshot is not None
    assert snapshot.state == "done"


def test_a_training_error_from_the_fork_fails_the_task_and_removes_the_workspace(
    tmp_path: Path,
    train_body,
) -> None:
    snapshot, workspace = _run_runner(
        tmp_path,
        train_body,
        poll_training=lambda: TrainingStatus(is_training=False, error="out of memory"),
    )

    assert snapshot.state == "error"
    assert "Training failed: out of memory" in (snapshot.error or "")
    assert not workspace.exists()


@pytest.mark.parametrize(
    ("export", "expected_error"),
    [
        pytest.param(
            lambda source, destination: ExportResult(export_path=destination, source="/elsewhere"),
            "unexpected source",
            id="source",
        ),
        pytest.param(
            lambda source, destination: ExportResult(
                export_path="/elsewhere", source=str(Path(source) / "final")
            ),
            "unexpected path",
            id="path",
        ),
        pytest.param(
            lambda source, destination: ExportResult(
                export_path=destination, source=str(Path(source) / "final")
            ),
            "export is missing",
            id="directory",
        ),
        pytest.param(_export_without_weights, "one safetensors file", id="no-weights"),
    ],
)
def test_an_export_that_breaks_the_forks_contract_fails_the_task(
    tmp_path: Path,
    train_body,
    export: Callable[[str, str], ExportResult],
    expected_error: str,
) -> None:
    snapshot, workspace = _run_runner(tmp_path, train_body, export_training=export)

    assert snapshot.state == "error"
    assert expected_error in (snapshot.error or "")
    assert not (tmp_path / "out").exists()
    assert not workspace.exists()


def test_a_failed_training_still_ends_when_the_child_cannot_be_stopped(
    tmp_path: Path, train_body
) -> None:
    snapshot, workspace = _run_runner(
        tmp_path,
        train_body,
        poll_training=lambda: TrainingStatus(is_training=False, error="boom"),
        stop_training=_failing("child is gone"),
    )

    assert snapshot.state == "error"
    assert "Training failed: boom" in (snapshot.error or "")
    assert not workspace.exists()


def test_a_cancelled_training_still_ends_when_the_child_cannot_be_stopped(
    tmp_path: Path, train_body
) -> None:
    training_polled = threading.Event()

    def keep_training() -> TrainingStatus:
        training_polled.set()
        return TrainingStatus(is_training=True, current_epoch=0)

    async def scenario() -> tuple[TaskSnapshot, Path]:
        task_store = TaskStore()
        task_id = await task_store.create("train_lora", train_epochs=1)
        with training_fork(poll_training=keep_training, stop_training=_failing("child is gone")):
            runner = asyncio.create_task(
                default_train_lora_runner(
                    task_store,
                    task_id,
                    request=_request(tmp_path, train_body),
                    **training_runner_environment(tmp_path),
                )
            )
            await asyncio.to_thread(training_polled.wait)
            runner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await runner
        snapshot = await task_store.get(task_id)
        assert snapshot is not None
        return snapshot, tmp_path / _WORKSPACE_PARENT / task_id

    snapshot, workspace = asyncio.run(scenario())

    assert snapshot.state == "error"
    assert snapshot.error == "cancelled"
    assert not workspace.exists()


@pytest.mark.parametrize(
    ("removal_error", "is_reported"),
    [(FileNotFoundError("no workspace"), False), (PermissionError("tree is busy"), True)],
    ids=["missing", "busy"],
)
def test_a_workspace_that_cannot_be_removed_does_not_hide_the_failed_task(
    tmp_path: Path,
    train_body,
    caplog: pytest.LogCaptureFixture,
    removal_error: OSError,
    is_reported: bool,
) -> None:
    real_rmtree = shutil.rmtree

    def rmtree(path: Path, **kwargs: Any) -> None:
        if kwargs.get("ignore_errors"):
            real_rmtree(path, **kwargs)
            return
        raise removal_error

    with patch("songmaker_acestep_worker.lora_training.shutil.rmtree", side_effect=rmtree):
        snapshot, _ = _run_runner(
            tmp_path,
            train_body,
            scan_dataset=lambda path: ScanDatasetResult(num_samples=0),
        )

    assert snapshot.state == "error"
    reported = any(
        record.getMessage() == "lora_training_workspace.remove_failed" for record in caplog.records
    )
    assert reported is is_reported


def test_a_workspace_inside_the_dataset_fails_the_training_and_keeps_every_dataset_file(
    train_lora_worker: Callable[[], Any],
) -> None:
    async def scenario() -> tuple[TaskSnapshot, list[Path]]:
        async with train_lora_worker() as worker:
            dataset = worker.deps.shared_audio_root
            (dataset / "clip.wav").write_bytes(b"audio")
            worker.deps.checkpoint_dir = dataset / "checkpoints"
            worker.deps.train_lora_runner = default_train_lora_runner
            response = await worker.train(await worker.reserve_hold(), dataset_dir=str(dataset))
            assert response.status_code == 200
            with training_fork():
                await worker.spawned[0]
            snapshot = await worker.deps.task_store.get(response.json()["task_id"])
            assert snapshot is not None
            return snapshot, sorted(path for path in dataset.rglob("*") if path.is_file())

    snapshot, dataset_files = asyncio.run(scenario())

    assert snapshot.state == "error"
    assert "nested in dataset" in (snapshot.error or "")
    assert [path.name for path in dataset_files] == ["clip.wav"]
    assert dataset_files[0].read_bytes() == b"audio"


def test_a_dataset_that_is_a_file_is_refused_without_a_task(
    train_lora_worker: Callable[[], Any],
) -> None:
    async def scenario() -> tuple[int, dict[str, Any]]:
        async with train_lora_worker() as worker:
            dataset_file = worker.deps.shared_audio_root / "dataset.zip"
            dataset_file.write_bytes(b"archive")
            token = await worker.reserve_hold()
            response = await worker.train(token, dataset_dir=str(dataset_file))
            handover = await worker.client.post("/gpu_hold/handover", json={"token": token})
            assert not worker.spawned
            return response.status_code, handover.json()

    status_code, handover = asyncio.run(scenario())

    assert status_code == 422
    assert handover == {"claimed": False, "task_id": None}
