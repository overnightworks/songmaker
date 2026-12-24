"""Protocol checks for the Voices E2E fake training worker."""

from __future__ import annotations

import importlib.util
import json
import sys
import time
import wave
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from support.web_app import make_test_app
from support.wrapper_deps import input_ref, settled_fake_redis

from songmaker_acestep_worker.heartbeat import worker_state_key
from songmaker_cli.constants import INTERNAL_TOKEN_HEADER

pytestmark = pytest.mark.integration


_FIXTURE_PATH = Path(__file__).parents[1] / "support" / "fake_training_worker.py"
_fixture_spec = importlib.util.spec_from_file_location("fake_training_worker", _FIXTURE_PATH)
if _fixture_spec is None or _fixture_spec.loader is None:
    raise RuntimeError(f"Could not load test fixture: {_FIXTURE_PATH}")
_fixture_module = importlib.util.module_from_spec(_fixture_spec)
sys.modules[_fixture_spec.name] = _fixture_module
_fixture_spec.loader.exec_module(_fixture_module)

FAKE_ADAPTER_BYTES = _fixture_module.FAKE_ADAPTER_BYTES
FAKE_HELD_TRAINING_CAPTION = _fixture_module.FAKE_HELD_TRAINING_CAPTION
FAKE_WORKER_ID = _fixture_module.FAKE_WORKER_ID
FakeTrainingWorkerSettings = _fixture_module.FakeTrainingWorkerSettings
build_fake_worker_deps = _fixture_module.build_fake_worker_deps
create_fake_training_worker_app = _fixture_module.create_fake_training_worker_app
fake_generation_wav_bytes = _fixture_module.fake_generation_wav_bytes


def _training_request(hold_token: str, **handoff: object) -> dict[str, object]:
    return {
        "mode": "sft",
        **handoff,
        "hold_token": hold_token,
        "lokr_linear_dim": 64,
        "lokr_linear_alpha": 128,
        "lokr_factor": -1,
        "lokr_decompose_both": False,
        "lokr_use_tucker": False,
        "lokr_use_scalar": False,
        "lokr_weight_decompose": True,
        "learning_rate": 0.03,
        "train_epochs": 4,
        "train_batch_size": 1,
        "gradient_accumulation": 4,
        "save_every_n_epochs": 5,
        "training_shift": 3.0,
        "training_seed": 42,
        "gradient_checkpointing": False,
        "poll_interval_seconds": 0.01,
    }


def _events(stream: str) -> list[tuple[str, dict[str, object]]]:
    events = []
    for block in stream.strip().split("\n\n"):
        event_type, data = block.splitlines()
        events.append((event_type.removeprefix("event: "), json.loads(data.removeprefix("data: "))))
    return events


def test_fake_worker_registers_with_the_internal_api(
    tmp_path: Path, pg_factory, internal_token: str,
) -> None:
    settings = FakeTrainingWorkerSettings(
        redis_url="redis://unused",
        internal_token=internal_token,
        audio_dir=tmp_path,
        output_dir=tmp_path / "worker-output",
    )
    registration = build_fake_worker_deps(settings).registration
    assert registration is not None

    client, _ = make_test_app(tmp_path, factory=pg_factory)
    with client:
        response = client.post(
            "/api/internal/workers/register",
            json=registration.to_payload(),
            headers={INTERNAL_TOKEN_HEADER: settings.internal_token},
        )

    assert response.status_code == 200
    assert response.json()["worker_id"] == FAKE_WORKER_ID


def test_fake_worker_publishes_the_worker_heartbeat(tmp_path: Path, internal_token: str) -> None:
    redis = settled_fake_redis()
    settings = FakeTrainingWorkerSettings(
        redis_url="redis://unused",
        internal_token=internal_token,
        audio_dir=tmp_path,
        output_dir=tmp_path / "worker-output",
        control_plane_url="",
    )
    deps = build_fake_worker_deps(settings, redis=redis)

    import asyncio

    async def publish_and_read_heartbeat() -> bytes | None:
        await deps.heartbeat.publish_once()
        return await redis.get(worker_state_key(FAKE_WORKER_ID))

    heartbeat = asyncio.run(publish_and_read_heartbeat())

    assert heartbeat is not None
    state = json.loads(heartbeat)
    assert state["gpu_healthy"] is True
    assert state["loaded"] == []


def test_fake_worker_emits_epoch_progress_and_an_adapter_result(
    tmp_path: Path, internal_token: str,
) -> None:
    dataset_dir = tmp_path / "dataset"
    dataset_dir.mkdir()
    (dataset_dir / "sample.caption.txt").write_text("voice", encoding="utf-8")
    output_dir = tmp_path / "output"
    settings = FakeTrainingWorkerSettings(
        redis_url="redis://unused",
        internal_token=internal_token,
        audio_dir=tmp_path,
        output_dir=tmp_path / "worker-output",
        control_plane_url="",
    )
    redis = settled_fake_redis()
    app = create_fake_training_worker_app(settings, redis=redis)
    headers = {INTERNAL_TOKEN_HEADER: settings.internal_token}

    with TestClient(app) as client:
        assert client.post("/load_model", json={"mode": "sft"}, headers=headers).status_code == 200
        hold = client.post("/gpu_hold/reserve", headers=headers)
        assert hold.status_code == 200
        task = client.post(
            "/tasks/train_lora",
            json=_training_request(
                hold.json()["token"], dataset_dir=str(dataset_dir), output_dir=str(output_dir),
            ),
            headers=headers,
        )
        assert task.status_code == 200
        stream = client.get(f"/tasks/{task.json()['task_id']}/stream", headers=headers)

    assert stream.status_code == 200
    events = _events(stream.text)
    progress = [data for event_type, data in events if event_type == "progress"]
    assert progress
    assert all(data["current_epoch"] is not None for data in progress)
    assert all(data["train_epochs"] == 4 for data in progress)
    done = next(data for event_type, data in events if event_type == "done")
    assert done["result"]["adapter_dir"] == str(output_dir)
    assert (output_dir / "lokr_weights.safetensors").is_file()


def test_fake_worker_returns_the_adapter_of_uploaded_samples_as_a_result_file(
    tmp_path: Path, internal_token: str,
) -> None:
    settings = FakeTrainingWorkerSettings(
        redis_url="redis://unused",
        internal_token=internal_token,
        audio_dir=tmp_path,
        output_dir=tmp_path / "worker-output",
        control_plane_url="",
    )
    app = create_fake_training_worker_app(settings, redis=settled_fake_redis())
    headers = {INTERNAL_TOKEN_HEADER: settings.internal_token}
    clip = b"clip"
    audio = input_ref(clip)
    sample = {"audio": audio.model_dump(mode="json"), "caption": "voice", "lyrics": "la"}

    with TestClient(app) as client:
        assert client.post("/load_model", json={"mode": "sft"}, headers=headers).status_code == 200
        upload = client.put(
            f"/inputs/{audio.sha256}",
            params={"suffix": audio.suffix.value},
            content=clip,
            headers=headers,
        )
        hold = client.post("/gpu_hold/reserve", headers=headers)
        task = client.post(
            "/tasks/train_lora",
            json=_training_request(hold.json()["token"], samples=[sample]),
            headers=headers,
        )
        task_id = task.json()["task_id"]
        stream = client.get(f"/tasks/{task_id}/stream", headers=headers)
        result = client.get(f"/tasks/{task_id}/result", headers=headers)

    assert upload.status_code == 204
    done = next(data for event_type, data in _events(stream.text) if event_type == "done")
    assert done["result"]["num_samples"] == 1
    assert (result.status_code, result.content) == (200, FAKE_ADAPTER_BYTES)


def test_fake_worker_holds_a_marked_training_until_it_is_cancelled_and_stops_late(
    tmp_path: Path, internal_token: str,
) -> None:
    dataset_dir = tmp_path / "dataset"
    dataset_dir.mkdir()
    (dataset_dir / "sample.caption.txt").write_text(FAKE_HELD_TRAINING_CAPTION, encoding="utf-8")
    settings = FakeTrainingWorkerSettings(
        redis_url="redis://unused",
        internal_token=internal_token,
        audio_dir=tmp_path,
        output_dir=tmp_path / "worker-output",
        control_plane_url="",
        progress_pause_seconds=0.0,
        cancelled_stop_seconds=5.0,
    )
    app = create_fake_training_worker_app(settings, redis=settled_fake_redis())
    headers = {INTERNAL_TOKEN_HEADER: settings.internal_token}

    with TestClient(app) as client:
        assert client.post("/load_model", json={"mode": "sft"}, headers=headers).status_code == 200
        hold = client.post("/gpu_hold/reserve", headers=headers)
        task = client.post(
            "/tasks/train_lora",
            json=_training_request(
                hold.json()["token"],
                dataset_dir=str(dataset_dir),
                output_dir=str(tmp_path / "output"),
            ),
            headers=headers,
        )
        task_url = f"/tasks/{task.json()['task_id']}"
        deadline = time.monotonic() + 10.0
        held = client.get(task_url, headers=headers).json()
        while held["current_epoch"] != 2 and time.monotonic() < deadline:
            time.sleep(0.01)
            held = client.get(task_url, headers=headers).json()
        assert client.post(f"{task_url}/cancel", headers=headers).status_code == 204
        stopping = client.get(task_url, headers=headers).json()
        events = _events(client.get(f"{task_url}/stream", headers=headers).text)

    assert (held["state"], held["current_epoch"]) == ("running", 2)
    assert stopping["state"] == "running"
    assert events[-1][0] == "error"
    assert events[-1][1]["error"] == "cancelled"


def test_fake_generation_wav_is_deterministic_and_binds_every_input() -> None:
    prompt = "warm e2e tenor"
    seed = 1234
    adapter_a = "/app/data/audio/user_loras/u1/a/output"
    adapter_b = "/app/data/audio/user_loras/u1/b/output"

    baseline = fake_generation_wav_bytes(prompt, seed, None)
    assert baseline == fake_generation_wav_bytes(prompt, seed, "")
    assert baseline == fake_generation_wav_bytes(prompt, seed, None)
    assert baseline != fake_generation_wav_bytes("different prompt", seed, None)
    assert baseline != fake_generation_wav_bytes(prompt, seed + 1, None)
    assert baseline != fake_generation_wav_bytes(prompt, seed, adapter_a)
    assert fake_generation_wav_bytes(prompt, seed, adapter_a) != fake_generation_wav_bytes(
        prompt, seed, adapter_b
    )

    with wave.open(BytesIO(baseline), "rb") as wav:
        assert wav.getnchannels() == 1
        assert wav.getsampwidth() == 2
        assert wav.getframerate() == 8_000
        assert wav.getnframes() == 8_000
