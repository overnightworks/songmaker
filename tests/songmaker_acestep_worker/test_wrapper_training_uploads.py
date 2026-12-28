"""A LoRA training takes its samples as uploads and hands its adapter back as a task result."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from support.training_fork import FORK_ADAPTER_BYTES, export_final_adapter, runner_with_fork
from support.wrapper_deps import input_ref, pool_files

from songmaker_acestep_engine.models import InputRef, InputSuffix
from songmaker_acestep_engine.training_client import (
    ExportResult,
    ScanDatasetResult,
    TrainingStatus,
)
from songmaker_acestep_worker.task_store import TaskSnapshot

pytestmark = pytest.mark.integration


_WEIGHTS = InputSuffix.SAFETENSORS
_FAST = {"train_epochs": 1, "poll_interval_seconds": 0.001}


def _sample(
    content: bytes,
    caption: str = "a caption",
    lyrics: str = "a line",
    suffix: InputSuffix = InputSuffix.WAV,
) -> dict[str, Any]:
    return {
        "audio": input_ref(content, suffix).model_dump(mode="json"),
        "caption": caption,
        "lyrics": lyrics,
    }


def _export_with_extra_file(source: str, destination: str) -> ExportResult:
    exported = export_final_adapter(source, destination)
    (Path(destination) / "adapter_config.json").write_text("{}")
    return exported


def _export_without_safetensors(source: str, destination: str) -> ExportResult:
    exported = export_final_adapter(source, destination)
    for weights in Path(destination).glob("*.safetensors"):
        weights.unlink()
    return exported


def _export_through_symlink(source: str, destination: str) -> ExportResult:
    exported = export_final_adapter(source, destination)
    weights = next(Path(destination).glob("*.safetensors"))
    outside = Path(source) / "outside.bin"
    outside.write_bytes(b"not an adapter")
    weights.unlink()
    weights.symlink_to(outside)
    return exported


@pytest.fixture
def uploading_worker(train_lora_worker: Callable[[], Any]) -> Callable[[], Any]:
    """A worker with `sft` loaded, an empty pool in its temporary directory and the real runner."""

    @asynccontextmanager
    async def worker(**fork: Any):
        async with train_lora_worker() as training:
            training.deps.train_lora_runner = runner_with_fork(**fork)
            yield training

    return worker


async def _put_clip(client: httpx.AsyncClient, content: bytes) -> InputRef:
    ref = input_ref(content)
    response = await client.put(
        f"/inputs/{ref.sha256}", params={"suffix": ref.suffix.value}, content=content,
    )
    assert response.status_code == 204
    return ref


async def _train_with_samples(worker: Any, *samples: dict[str, Any]) -> httpx.Response:
    return await worker.train(
        await worker.reserve_hold(),
        dataset_dir=None,
        output_dir=None,
        samples=list(samples),
        **_FAST,
    )


async def _run_to_the_end(worker: Any, response: httpx.Response) -> TaskSnapshot:
    assert response.status_code == 200
    await worker.spawned[0]
    snapshot = await worker.deps.task_store.get(response.json()["task_id"])
    assert snapshot is not None
    return snapshot


def test_a_training_with_uploaded_samples_returns_one_safetensors_file(
    uploading_worker: Callable[[], Any],
) -> None:
    dataset_seen: dict[str, bytes] = {}

    def scan_dataset(path: str) -> ScanDatasetResult:
        dataset_seen.update({file.name: file.read_bytes() for file in Path(path).iterdir()})
        return ScanDatasetResult(num_samples=len(dataset_seen) // 3)

    async def scenario() -> tuple[TaskSnapshot, httpx.Response]:
        async with uploading_worker(scan_dataset=scan_dataset) as worker:
            await _put_clip(worker.client, b"clip one")
            response = await _train_with_samples(
                worker, _sample(b"clip one", caption=" warm pads \n", lyrics="la la"),
            )
            snapshot = await _run_to_the_end(worker, response)
            return snapshot, await worker.client.get(f"/tasks/{snapshot.task_id}/result")

    snapshot, result = asyncio.run(scenario())

    assert snapshot.state == "done"
    assert snapshot.result is not None
    assert snapshot.result.adapter_dir is None
    assert (result.status_code, result.content) == (200, FORK_ADAPTER_BYTES)
    audio_files = [name for name in dataset_seen if name.endswith(".wav")]
    assert [dataset_seen[name] for name in audio_files] == [b"clip one"]
    stem = Path(audio_files[0]).stem
    assert dataset_seen[f"{stem}.caption.txt"] == b"warm pads\n"
    assert dataset_seen[f"{stem}.lyrics.txt"] == b"la la\n"
    assert len(dataset_seen) == 3


@pytest.mark.parametrize(
    ("export", "reported"),
    [
        pytest.param(_export_with_extra_file, "adapter_config.json", id="extra-file"),
        pytest.param(_export_without_safetensors, "nothing", id="no-adapter"),
        pytest.param(_export_through_symlink, "lokr_weights.safetensors", id="symlink"),
    ],
)
def test_an_export_with_other_content_fails_the_task_and_leaves_no_result(
    uploading_worker: Callable[[], Any], export: Callable[..., ExportResult], reported: str,
) -> None:
    async def scenario() -> tuple[TaskSnapshot, httpx.Response]:
        async with uploading_worker(export_training=export) as worker:
            await _put_clip(worker.client, b"clip one")
            response = await _train_with_samples(worker, _sample(b"clip one"))
            snapshot = await _run_to_the_end(worker, response)
            return snapshot, await worker.client.get(f"/tasks/{snapshot.task_id}/result")

    snapshot, result = asyncio.run(scenario())

    assert snapshot.state == "error"
    assert "must be one safetensors file" in (snapshot.error or "")
    assert reported in (snapshot.error or "")
    assert result.status_code == 404


def test_a_training_naming_a_sample_that_is_not_in_the_pool_is_refused_before_the_gpu_hold(
    uploading_worker: Callable[[], Any],
) -> None:
    async def scenario() -> tuple[httpx.Response, dict[str, Any], int]:
        async with uploading_worker() as worker:
            await _put_clip(worker.client, b"present")
            hold = await worker.reserve_hold()
            response = await worker.train(
                hold,
                dataset_dir=None,
                output_dir=None,
                samples=[_sample(b"present"), _sample(b"missing")],
            )
            handover = await worker.client.post("/gpu_hold/handover", json={"token": hold})
            return response, handover.json(), len(worker.spawned)

    response, handover, spawned = asyncio.run(scenario())

    assert response.status_code == 424
    assert response.json()["detail"]["absent"] == [input_ref(b"missing").model_dump(mode="json")]
    assert handover["claimed"] is False
    assert spawned == 0


def test_a_refused_training_keeps_its_samples_for_the_retry_and_deletes_them_when_it_ends(
    uploading_worker: Callable[[], Any],
) -> None:
    async def scenario() -> tuple[int, bool, list[str], list[InputRef]]:
        async with uploading_worker() as worker:
            ref = await _put_clip(worker.client, b"clip one")
            refused = await worker.train(
                "not-a-hold", dataset_dir=None, output_dir=None, samples=[_sample(b"clip one")],
            )
            kept = worker.deps.input_pool.contains(ref)
            retried = await _train_with_samples(worker, _sample(b"clip one"))
            await _run_to_the_end(worker, retried)
            pool = worker.deps.input_pool
            return refused.status_code, kept, pool_files(pool), list(pool.held)

    status_code, kept, files, held = asyncio.run(scenario())

    assert (status_code, kept) == (409, True)
    assert (files, held) == ([], [])


@pytest.mark.parametrize(
    ("fork", "state"),
    [
        pytest.param({}, "done", id="success"),
        pytest.param(
            {"poll_training": lambda: TrainingStatus(is_training=False, error="boom")},
            "error",
            id="failure",
        ),
    ],
)
def test_the_samples_of_a_finished_training_are_gone_from_the_pool(
    uploading_worker: Callable[[], Any], fork: dict[str, Any], state: str,
) -> None:
    async def scenario() -> tuple[TaskSnapshot, list[str], list[InputRef]]:
        async with uploading_worker(**fork) as worker:
            await _put_clip(worker.client, b"clip one")
            await _put_clip(worker.client, b"clip two")
            response = await _train_with_samples(
                worker, _sample(b"clip one"), _sample(b"clip two"),
            )
            pool = worker.deps.input_pool
            assert len(pool.held) == 2
            snapshot = await _run_to_the_end(worker, response)
            return snapshot, pool_files(pool), list(pool.held)

    snapshot, files, held = asyncio.run(scenario())

    assert snapshot.state == state
    assert (files, held) == ([], [])


async def _lose_the_hold_renewal(*args: Any, **kwargs: Any) -> None:
    raise RuntimeError("renewal lost")


async def _end_by_lost_renewal(background: Any, runner_started: asyncio.Event) -> None:
    with pytest.raises(RuntimeError, match="renewal lost"):
        await background


async def _end_by_cancel(background: Any, runner_started: asyncio.Event) -> None:
    task = asyncio.create_task(background)
    await runner_started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize(
    ("renewal", "end"),
    [
        pytest.param(_lose_the_hold_renewal, _end_by_lost_renewal, id="renewal-lost"),
        pytest.param(None, _end_by_cancel, id="cancelled"),
    ],
)
def test_the_samples_of_a_training_that_ends_by_raising_are_gone_from_the_pool(
    uploading_worker: Callable[[], Any], monkeypatch: pytest.MonkeyPatch,
    renewal: Callable[..., Any] | None, end: Callable[..., Any],
) -> None:
    runner_started = asyncio.Event()

    async def blocking_runner(*args: Any, **kwargs: Any) -> None:
        runner_started.set()
        await asyncio.Event().wait()

    if renewal is not None:
        monkeypatch.setattr("songmaker_acestep_worker.wrapper.renew_gpu_hold_until_done", renewal)

    async def scenario() -> tuple[list[str], list[InputRef]]:
        async with uploading_worker() as worker:
            worker.deps.train_lora_runner = blocking_runner
            await _put_clip(worker.client, b"clip one")
            response = await _train_with_samples(worker, _sample(b"clip one"))
            assert response.status_code == 200
            await end(worker.spawned[0], runner_started)
            pool = worker.deps.input_pool
            return pool_files(pool), list(pool.held)

    assert asyncio.run(scenario()) == ([], [])


@pytest.mark.parametrize(
    "overrides",
    [
        pytest.param({"samples": []}, id="no-samples-and-no-directories"),
        pytest.param({"dataset_dir": "/x"}, id="samples-beside-a-dataset-directory"),
        pytest.param({"output_dir": "/y"}, id="samples-beside-an-output-directory"),
        pytest.param(
            {"samples": [_sample(b"adapter", suffix=_WEIGHTS)]},
            id="a-sample-that-is-not-audio",
        ),
    ],
)
def test_a_malformed_training_request_is_refused_before_any_task(
    uploading_worker: Callable[[], Any], overrides: dict[str, Any],
) -> None:
    async def scenario() -> tuple[int, int]:
        async with uploading_worker() as worker:
            await _put_clip(worker.client, b"clip one")
            body = {
                "dataset_dir": None, "output_dir": None, "samples": [_sample(b"clip one")],
                **overrides,
            }
            response = await worker.train(await worker.reserve_hold(), **body)
            return response.status_code, len(worker.spawned)

    assert asyncio.run(scenario()) == (422, 0)


def test_a_training_request_naming_nothing_is_refused_for_naming_no_samples(
    uploading_worker: Callable[[], Any],
) -> None:
    async def scenario() -> str:
        async with uploading_worker() as worker:
            response = await worker.train(
                await worker.reserve_hold(), dataset_dir=None, output_dir=None,
            )
            return response.json()["detail"][0]["msg"]

    assert "names no samples" in asyncio.run(scenario())


def test_the_path_based_training_still_hands_its_adapter_to_the_shared_directory(
    uploading_worker: Callable[[], Any],
) -> None:
    async def scenario() -> tuple[TaskSnapshot, httpx.Response, Path]:
        async with uploading_worker() as worker:
            output_dir = worker.deps.shared_audio_root / "out"
            response = await worker.train(
                await worker.reserve_hold(), output_dir=str(output_dir), **_FAST,
            )
            snapshot = await _run_to_the_end(worker, response)
            result = await worker.client.get(f"/tasks/{snapshot.task_id}/result")
            return snapshot, result, output_dir

    snapshot, result, output_dir = asyncio.run(scenario())

    assert snapshot.state == "done"
    assert snapshot.result is not None
    assert snapshot.result.adapter_dir == str(output_dir)
    assert [file.name for file in output_dir.iterdir()] == ["lokr_weights.safetensors"]
    assert result.status_code == 404
