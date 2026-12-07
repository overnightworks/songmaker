"""Tests: AceStepClient loads/unloads LoRA around generation when configured."""

from __future__ import annotations

import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from support.acestep_http import mock_http_response

from songmaker_acestep_engine.client import AceStepClient
from songmaker_acestep_engine.errors import TaskSubmissionError
from songmaker_acestep_engine.models import AceStepConfig, AceStepResult
from songmaker_acestep_engine.training_client import AceStepTrainingClient, TrainingResponseError

pytestmark = pytest.mark.integration


def _config(lora_path: str = "") -> AceStepConfig:
    return AceStepConfig(
        prompt="p", lyrics="L",
        bpm=120, audio_duration=10,
        lora_path=lora_path,
    )


def _make_client() -> AceStepClient:
    return AceStepClient(host="localhost", port=8001)


def test_generate_skips_lora_when_path_empty(tmp_path: Path) -> None:
    client = _make_client()
    config = _config(lora_path="")

    calls: list[str] = []

    def fake_ensure(self, lora_path: str) -> bool:
        calls.append(f"load:{lora_path}")
        return True

    def fake_unload(self) -> None:
        calls.append("unload")

    with (
        patch.object(AceStepClient, "_ensure_lora_loaded", fake_ensure),
        patch.object(AceStepClient, "_unload_lora_best_effort", fake_unload),
        patch.object(
            AceStepClient, "_submit_task", return_value="task-1",
        ),
        patch.object(
            AceStepClient, "_poll_result",
            return_value=_fake_poll_result(tmp_path),
        ),
        patch.object(
            AceStepClient, "_download_audio",
            return_value=AceStepResult(wav_bytes=b"\x00" * 44, seed=42),
        ),
    ):
        client.generate(config, on_progress=lambda _progress: None)

    assert calls == []


def test_generate_loads_and_unloads_when_lora_set(tmp_path: Path) -> None:
    client = _make_client()
    config = _config(lora_path=str(tmp_path / "my-lora"))

    calls: list[str] = []

    def fake_ensure(self, lora_path: str) -> bool:
        calls.append(f"load:{lora_path}")
        return True

    def fake_unload(self) -> None:
        calls.append("unload")

    with (
        patch.object(AceStepClient, "_ensure_lora_loaded", fake_ensure),
        patch.object(AceStepClient, "_unload_lora_best_effort", fake_unload),
        patch.object(AceStepClient, "_submit_task", return_value="task-1"),
        patch.object(
            AceStepClient, "_poll_result",
            return_value=_fake_poll_result(tmp_path),
        ),
        patch.object(
            AceStepClient, "_download_audio",
            return_value=AceStepResult(wav_bytes=b"\x00" * 44, seed=42),
        ),
    ):
        client.generate(config, on_progress=lambda _progress: None)

    assert calls == [f"load:{config.lora_path}", "unload"]


def test_generate_ends_before_submission_if_lora_load_failed(tmp_path: Path) -> None:
    client = _make_client()
    config = _config(lora_path=str(tmp_path / "bad"))

    calls: list[str] = []

    def fake_ensure(self, lora_path: str) -> bool:
        calls.append("load-failed")
        return False

    def fake_unload(self) -> None:
        calls.append("unload")

    with (
        patch.object(AceStepClient, "_ensure_lora_loaded", fake_ensure),
        patch.object(AceStepClient, "_unload_lora_best_effort", fake_unload),
        patch.object(AceStepClient, "_submit_task") as submit_task,
        patch.object(
            AceStepClient, "_poll_result", return_value=_fake_poll_result(tmp_path),
        ),
        patch.object(
            AceStepClient, "_download_audio",
            return_value=AceStepResult(wav_bytes=b"\x00" * 44, seed=42),
        ),
    ):
        with pytest.raises(
            TaskSubmissionError,
            match=f"Failed to load configured LoRA adapter: {re.escape(config.lora_path)}",
        ):
            client.generate(config, on_progress=lambda _progress: None)

    assert calls == ["load-failed"]
    submit_task.assert_not_called()


def test_ensure_lora_loaded_idempotent_uses_sha_adapter_name(tmp_path: Path) -> None:
    import hashlib

    client = _make_client()
    lora_path = str(tmp_path / "my-lora")
    expected_name = hashlib.sha256(lora_path.encode()).hexdigest()[:16]
    captured: dict = {}

    def capture(req, timeout):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data)
        return mock_http_response(b"{}")

    with patch("songmaker_acestep_engine.client.open_http", side_effect=capture):
        result_a = client._ensure_lora_loaded(lora_path)
        result_b = client._ensure_lora_loaded(lora_path)
    assert result_a is True
    assert result_b is True
    assert "/v1/lora/load" in captured["url"]
    assert captured["body"]["adapter_name"] == expected_name


def test_ensure_lora_loaded_returns_false_on_network_error(tmp_path: Path) -> None:
    from urllib.error import URLError

    client = _make_client()
    with patch("songmaker_acestep_engine.client.open_http", side_effect=URLError("boom")):
        assert client._ensure_lora_loaded(str(tmp_path / "x")) is False


def test_unload_lora_best_effort_swallows_errors() -> None:
    from urllib.error import URLError

    client = _make_client()
    with patch("songmaker_acestep_engine.client.open_http", side_effect=URLError("boom")):
        client._unload_lora_best_effort()


def test_unload_lora_sends_post() -> None:
    client = _make_client()
    captured: dict = {}

    def capture(req, timeout):
        captured["url"] = req.full_url
        captured["method"] = req.get_method()
        return mock_http_response(b"{}")

    with patch("songmaker_acestep_engine.client.open_http", side_effect=capture):
        client._unload_lora_best_effort()
    assert "/v1/lora/unload" in captured["url"]
    assert captured["method"] == "POST"


def test_training_model_initialization_uses_canonical_mode_payload() -> None:
    client = AceStepTrainingClient(host="localhost", port=8001)
    captured: dict = {}

    def capture(req, timeout):
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data)
        return mock_http_response(b'{"data":{"loaded_model":"acestep-v15-sft"}}')

    with patch("songmaker_acestep_engine.training_client.open_http", side_effect=capture):
        client.initialize_model("sft")

    assert captured["url"].endswith("/v1/init")
    assert captured["body"] == {"model": "acestep-v15-sft", "init_llm": False}


def test_training_model_initialization_rejects_wrapped_fork_error() -> None:
    client = AceStepTrainingClient(host="localhost", port=8001)

    with patch(
        "songmaker_acestep_engine.training_client.open_http",
        return_value=mock_http_response(b'{"data":null,"code":500,"error":"boom"}'),
    ):
        with pytest.raises(TrainingResponseError, match="boom"):
            client.initialize_model("sft")


def test_training_model_initialization_rejects_a_reply_naming_another_model() -> None:
    client = AceStepTrainingClient(host="localhost", port=8001)

    with patch(
        "songmaker_acestep_engine.training_client.open_http",
        return_value=mock_http_response(
            b'{"data":{"loaded_model":"acestep-v15-turbo","error":"init failed"}}',
        ),
    ):
        with pytest.raises(TrainingResponseError, match="init failed"):
            client.initialize_model("sft")


def test_training_client_preserves_fork_safe_path_rejection() -> None:
    client = AceStepTrainingClient(host="localhost", port=8001)

    with patch(
        "songmaker_acestep_engine.training_client.open_http",
        return_value=mock_http_response(
            b'{"data":null,"code":400,"error":"Rejected unsafe directory path"}',
        ),
    ):
        with pytest.raises(TrainingResponseError, match="Rejected unsafe directory path"):
            client.scan_dataset("/outside-the-safe-root")


def _fake_poll_result(tmp_path: Path):
    from songmaker_acestep_engine.client import PollResult

    return PollResult(audio_path=str(tmp_path / "x.wav"), seed=42)


@pytest.mark.parametrize(
    "lora_a,lora_b,expect_same",
    [
        ("/worker-loras/a", "/worker-loras/a", True),
        ("/worker-loras/a", "/worker-loras/b", False),
    ],
)
def test_adapter_name_varies_with_path(lora_a, lora_b, expect_same) -> None:
    import hashlib

    name_a = hashlib.sha256(lora_a.encode()).hexdigest()[:16]
    name_b = hashlib.sha256(lora_b.encode()).hexdigest()[:16]
    assert (name_a == name_b) is expect_same
