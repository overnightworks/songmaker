"""Tests for the ACE-Step HTTP client (mocked)."""

from __future__ import annotations

import json
import re
from http.client import HTTPResponse
from io import BytesIO
from unittest.mock import MagicMock, patch

import pytest
from logline.testing import captured
from support.acestep_http import acestep_http
from support.acestep_http import mock_http_response as _mock_response
from support.log_fields import logged_events, logged_field_values

from songmaker_acestep_engine.client import (
    AUDIO_UPLOAD_FIELDS,
    MAX_CAUSE_CHARS,
    AceStepClient,
    build_submit_payload,
    validate_audio_path,
)
from songmaker_acestep_engine.errors import (
    AudioDownloadError,
    GenerationFailedError,
    GenerationTimeoutError,
    GpuOutOfMemoryError,
    TaskSubmissionError,
)
from songmaker_acestep_engine.models import AceStepConfig

pytestmark = pytest.mark.integration


def test_submit_task_success() -> None:
    client = AceStepClient(host="localhost", port=8001)
    config = AceStepConfig(prompt="test", lyrics="[verse]\nHello")

    response_data = json.dumps({
        "data": {"task_id": "abc123", "status": "queued"},
        "code": 200,
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(response_data)
        task_id = client._submit_task(config)

    assert task_id == "abc123"


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (
            AceStepConfig(prompt="test", lyrics="test"),
            {
                "sampler_mode": "euler",
                "velocity_norm_threshold": 0.0,
                "velocity_ema_factor": 0.0,
                "latent_shift": 0.0,
                "latent_rescale": 1.0,
                "seed": -1, "use_random_seed": True,
            },
        ),
        (
            AceStepConfig(
                prompt="test",
                lyrics="test",
                seed=42,
                sampler_mode="heun",
                velocity_norm_threshold=2.0,
                velocity_ema_factor=0.1,
                latent_shift=0.05,
                latent_rescale=1.2,
            ),
            {
                "sampler_mode": "heun",
                "velocity_norm_threshold": 2.0,
                "velocity_ema_factor": 0.1,
                "latent_shift": 0.05,
                "latent_rescale": 1.2,
                "seed": 42, "use_random_seed": False,
            },
        ),
    ],
)
def test_submit_task_forwards_dit_params_and_seed_policy(
    config: AceStepConfig, expected: dict[str, object],
) -> None:
    """Spec: REQ-SEED-02 -- a pinned seed is sent as fixed, an unpinned one as random."""
    client = AceStepClient(host="localhost", port=8001)

    with patch.object(
        client, "_send_submit_request", return_value="abc123",
    ) as mock_send:
        assert client._submit_task(config) == "abc123"

    payload = mock_send.call_args.args[0]
    assert {name: payload[name] for name in expected} == expected


def test_submit_task_failure() -> None:
    client = AceStepClient(host="localhost", port=8001)
    config = AceStepConfig(prompt="test", lyrics="test")

    with (
        patch("songmaker_acestep_engine.client.open_http") as mock_open_http,
        patch("songmaker_acestep_engine.client.time.sleep"),
    ):
        from urllib.error import URLError
        mock_open_http.side_effect = URLError("Connection refused")
        with pytest.raises(TaskSubmissionError, match="Connection refused"):
            client._submit_task(config)


def test_submit_task_retries_on_transient_error() -> None:
    client = AceStepClient(host="localhost", port=8001)
    config = AceStepConfig(prompt="test", lyrics="[verse]\nHello")

    success_data = json.dumps({
        "data": {"task_id": "abc123", "status": "queued"},
        "code": 200,
    }).encode()

    from urllib.error import URLError

    with (
        patch("songmaker_acestep_engine.client.open_http") as mock_open_http,
        patch("songmaker_acestep_engine.client.time.sleep") as mock_sleep,
    ):
        mock_open_http.side_effect = [
            URLError("Connection refused"),
            _mock_response(success_data),
        ]
        task_id = client._submit_task(config)

    assert task_id == "abc123"
    mock_sleep.assert_called_once_with(1.0)


def test_poll_result_success() -> None:
    client = AceStepClient(host="localhost", port=8001)

    result_items = json.dumps([{"file": "/v1/audio?path=test.wav", "seed_value": "42"}])
    response_data = json.dumps({
        "data": [{"task_id": "abc", "status": 1, "result": result_items}],
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(response_data)
        result = client._poll_result("abc", on_progress=lambda _progress: None)

    assert result is not None
    assert result.audio_path == "/v1/audio?path=test.wav"
    assert result.seed == 42


def test_poll_result_surfaces_batch_reduction() -> None:
    """A VRAM-guard batch reduction on the server must reach the caller.

    The server can silently cut the requested batch size down; the poll
    result has to carry both numbers so nothing downstream has to infer
    a reduction happened from a missing audio file.
    """
    client = AceStepClient(host="localhost", port=8001)

    result_items = json.dumps([{
        "file": "/v1/audio?path=test.wav",
        "seed_value": "42",
        "requested_batch_size": 2,
        "delivered_batch_size": 1,
    }])
    response_data = json.dumps({
        "data": [{"task_id": "abc", "status": 1, "result": result_items}],
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(response_data)
        result = client._poll_result("abc", on_progress=lambda _progress: None)

    assert result.requested_batch_size == 2
    assert result.delivered_batch_size == 1


_VRAM_CAUSE = (
    "Music generation failed: Insufficient free VRAM: "
    "need ~2.0 GB, only 1.3 GB available"
)
_VRAM_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/opt/acestep/acestep/api/job_execution_runtime.py", line 79, in _run\n'
    "    result = run_fn()\n"
    f"RuntimeError: {_VRAM_CAUSE}"
)
_NO_DETAIL = "generation failed (no detail from ACE-Step)"


def _failed_cache_entry(**overrides: object) -> str:
    """The failure payload ACE-Step caches for a failed job.

    Mirrors ``update_local_cache`` in the vendored fork, which serves
    ``/query_result`` before the job store does.
    """
    entry: dict[str, object] = {
        "file": "",
        "wave": "",
        "status": 2,
        "create_time": 1755000000,
        "env": "development",
        "progress": 0.0,
        "stage": "failed",
        "error": None,
    }
    entry.update(overrides)
    return json.dumps([entry])


def _failed_generation(
    result: str,
    error_type: type[GenerationFailedError],
) -> pytest.ExceptionInfo[GenerationFailedError]:
    with acestep_http(result) as boundary:
        client = AceStepClient(host="127.0.0.1", port=boundary.port)
        config = AceStepConfig(prompt="test", lyrics="")
        with pytest.raises(error_type) as excinfo:
            client.generate(config, on_progress=lambda _progress: None)
    return excinfo


@pytest.mark.parametrize(
    ("result", "expected_message"),
    [
        (_failed_cache_entry(error=_VRAM_TRACEBACK), f"RuntimeError: {_VRAM_CAUSE}"),
        (_failed_cache_entry(error=_VRAM_CAUSE), _VRAM_CAUSE),
        (_failed_cache_entry(error=None), _NO_DETAIL),
        (_failed_cache_entry(error=""), _NO_DETAIL),
        (_failed_cache_entry(error=None, status_message="Model load failed"), "Model load failed"),
        ("not json at all", _NO_DETAIL),
    ],
)
def test_poll_result_failure_reports_acestep_cause(
    result: str,
    expected_message: str,
) -> None:
    """Preserve diagnostic selection and missing-detail fallback."""
    excinfo = _failed_generation(result, GenerationFailedError)

    assert str(excinfo.value) == expected_message


@pytest.mark.parametrize(
    "marker",
    [
        "Insufficient free VRAM",
        "CUDA out of memory",
        "OutOfMemoryError",
        "Insufficient KV cache to schedule sequence",
    ],
)
@pytest.mark.parametrize("tail", ["", "\nGeneration stopped"])
def test_gpu_memory_failure_classified_before_shortening(marker: str, tail: str) -> None:
    """Each precise GPU marker survives diagnostic shortening."""
    detail = marker + tail
    excinfo = _failed_generation(_failed_cache_entry(error=detail), GpuOutOfMemoryError)
    assert str(excinfo.value) == detail.splitlines()[-1]


@pytest.mark.parametrize("detail", ["MemoryError", "out of memory", "Invalid model"])
def test_failure_without_gpu_marker_remains_generic(detail: str) -> None:
    """Host memory and unrelated errors are not GPU failures."""
    excinfo = _failed_generation(_failed_cache_entry(error=detail), GenerationFailedError)
    assert type(excinfo.value) is GenerationFailedError
    assert str(excinfo.value) == detail


@pytest.mark.parametrize(
    "detail, error_type",
    [
        ("Traceback\nRuntimeError: " + "x" * 1000, GenerationFailedError),
        ("CUDA out of memory\nRuntimeError: " + "x" * 1000, GpuOutOfMemoryError),
        ("RuntimeError: " + "x" * 1000 + " CUDA out of memory", GpuOutOfMemoryError),
    ],
)
def test_poll_result_failure_caps_the_cause_and_logs_no_message_text(
    caplog: pytest.LogCaptureFixture,
    detail: str,
    error_type: type[GenerationFailedError],
) -> None:
    """Classify before the cap; the failure line carries no ACE-Step message text."""
    with caplog.at_level("ERROR", logger="songmaker_acestep_engine.client"):
        excinfo = _failed_generation(_failed_cache_entry(error=detail), error_type)

    message = str(excinfo.value)
    assert len(message) == MAX_CAUSE_CHARS
    assert message.startswith("RuntimeError: x")
    assert message.endswith("\u2026")
    assert [detail in str(vars(record)) for record in caplog.records] == [False]


@pytest.mark.parametrize(
    "result, error_type",
    [
        (_failed_cache_entry(error="Invalid model"), GenerationFailedError),
        (_failed_cache_entry(error="CUDA out of memory"), GpuOutOfMemoryError),
        ("not json at all", GenerationFailedError),
    ],
    ids=["detail", "gpu-memory", "no-detail"],
)
def test_poll_result_failure_logs_the_error_type_of_the_failure(
    caplog: pytest.LogCaptureFixture,
    result: str,
    error_type: type[GenerationFailedError],
) -> None:
    with caplog.at_level("ERROR", logger="songmaker_acestep_engine.client"):
        _failed_generation(result, error_type)

    assert logged_field_values(caplog, "error_type") == [error_type.__name__]


_PREFLIGHT_CAUSE = (
    "Music generation failed: Insufficient free VRAM: need ~2.4 GB, only 2.3 GB available. "
    "Reduce batch size (currently 1) or audio duration (currently 230s)."
)


def _allocator_cause(allocation: str, free: str) -> str:
    return (
        "RuntimeError: Music generation failed: CUDA out of memory. "
        f"Tried to allocate {allocation}. "
        f"GPU 0 has a total capacity of 23.56 GiB of which {free} is free."
    )


@pytest.mark.parametrize(
    "detail, fields",
    [
        pytest.param(
            _VRAM_TRACEBACK.replace(_VRAM_CAUSE, _PREFLIGHT_CAUSE),
            {"reason": "insufficient_free_vram", "needed_gb": 2.4, "free_gb": 2.3},
            id="pre-flight-in-a-traceback",
        ),
        pytest.param(
            _allocator_cause("20.00 MiB", "17.06 MiB"),
            {"reason": "cuda_out_of_memory", "needed_gb": 0.02, "free_gb": 0.017},
            id="allocator-mib",
        ),
        pytest.param(
            _allocator_cause("2.50 GiB", "1.25 GiB"),
            {"reason": "cuda_out_of_memory", "needed_gb": 2.5, "free_gb": 1.25},
            id="allocator-gib",
        ),
        pytest.param(
            _allocator_cause("1024.00 KiB", "0 bytes"),
            {"reason": "cuda_out_of_memory", "needed_gb": 0.001, "free_gb": 0.0},
            id="allocator-kib-and-bytes",
        ),
        pytest.param(
            "Error in batch codes generation: Insufficient KV cache to schedule sequence: "
            "3 free of 40 blocks, 12 needed",
            {"reason": "insufficient_kv_cache"},
            id="language-model-cache",
        ),
        pytest.param(
            "torch.OutOfMemoryError",
            {"reason": "out_of_memory_error"},
            id="bare-class-name",
        ),
        pytest.param(
            "torch.OutOfMemoryError: " + _allocator_cause("2.50 GiB", "1.25 GiB"),
            {"reason": "cuda_out_of_memory", "needed_gb": 2.5, "free_gb": 1.25},
            id="two-markers",
        ),
        pytest.param(
            "CUDA out of memory",
            {"reason": "cuda_out_of_memory"},
            id="unreadable-figures",
        ),
        pytest.param(
            f"{_PREFLIGHT_CAUSE}\nRuntimeError: " + "x" * 1000,
            {"reason": "insufficient_free_vram", "needed_gb": 2.4, "free_gb": 2.3},
            id="figures-outside-the-capped-last-line",
        ),
        pytest.param("Invalid model", {}, id="another-reason"),
    ],
)
def test_failure_line_names_the_memory_limit_and_its_figures(
    caplog: pytest.LogCaptureFixture,
    detail: str,
    fields: dict[str, object],
) -> None:
    with caplog.at_level("ERROR", logger="songmaker_acestep_engine.client"):
        _failed_generation(_failed_cache_entry(error=detail), GenerationFailedError)

    [line] = logged_events(caplog, "songmaker_acestep_engine.client")
    assert {
        name: line[name] for name in ("reason", "needed_gb", "free_gb") if name in line
    } == fields


def test_the_written_failure_line_keeps_the_memory_figures_as_numbers() -> None:
    with captured("songmaker-acestep-worker") as stream:
        _failed_generation(_failed_cache_entry(error=_PREFLIGHT_CAUSE), GpuOutOfMemoryError)

    [line] = stream.events("acestep_task.failed")
    assert (line["reason"], line["needed_gb"], line["free_gb"]) == (
        "insufficient_free_vram", 2.4, 2.3,
    )


@pytest.mark.parametrize("audio_path", ["/v1/audio?path=test.wav", "output/song.wav"])
def test_validate_audio_path_valid(audio_path: str) -> None:
    validate_audio_path(audio_path)


def test_validate_audio_path_traversal() -> None:
    with pytest.raises(AudioDownloadError, match="suspicious"):
        validate_audio_path("/../../../etc/passwd")


def test_validate_audio_path_dotdot() -> None:
    with pytest.raises(AudioDownloadError, match="suspicious"):
        validate_audio_path("/v1/audio/../../secret")


def test_submit_task_no_task_id() -> None:
    client = AceStepClient(host="localhost", port=8001)
    config = AceStepConfig(prompt="test", lyrics="test")
    response_data = json.dumps({"data": {"status": "queued"}, "code": 200}).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(response_data)
        with pytest.raises(TaskSubmissionError, match="no task_id"):
            client._submit_task(config)


def test_poll_result_completed_no_audio() -> None:
    client = AceStepClient(host="localhost", port=8001)
    result_items = json.dumps([{"file": "", "seed_value": "1"}])
    response_data = json.dumps({
        "data": [{"task_id": "abc", "status": 1, "result": result_items}],
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(response_data)
        with pytest.raises(GenerationFailedError, match="no audio returned"):
            client._poll_result("abc", on_progress=lambda _progress: None)


def test_poll_result_timeout() -> None:
    client = AceStepClient(host="localhost", port=8001)
    response_data = json.dumps({
        "data": [{"task_id": "abc", "status": 0}],
    }).encode()

    call_count = 0

    def fake_monotonic() -> float:
        nonlocal call_count
        call_count += 1
        if call_count <= 2:
            return 0.0
        return 99999.0

    with (
        patch("songmaker_acestep_engine.client.open_http") as mock_open_http,
        patch("songmaker_acestep_engine.client.time.monotonic", side_effect=fake_monotonic),
        patch("songmaker_acestep_engine.client.time.sleep"),
    ):
        mock_open_http.return_value = _mock_response(response_data)
        with pytest.raises(GenerationTimeoutError, match="timed out"):
            client._poll_result("abc", on_progress=lambda _progress: None)


def test_download_audio_success() -> None:
    client = AceStepClient(host="localhost", port=8001)
    wav_header = b"RIFF" + b"\x00" * 40 + b"extra_data_here"

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(wav_header)
        result = client._download_audio("/v1/audio?path=test.wav", 42)

    assert result.seed == 42
    assert len(result.wav_bytes) > 44


def test_download_audio_too_small() -> None:
    client = AceStepClient(host="localhost", port=8001)

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(b"tiny")
        with pytest.raises(AudioDownloadError, match="empty or too small"):
            client._download_audio("/v1/audio?path=test.wav", 1)


def test_download_audio_relative_path() -> None:
    client = AceStepClient(host="localhost", port=8001)
    wav_header = b"RIFF" + b"\x00" * 40 + b"extra_data_here"

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(wav_header)
        result = client._download_audio("output/song.wav", 99)

    assert result.seed == 99


def test_download_audio_network_error() -> None:
    client = AceStepClient(host="localhost", port=8001)

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        from urllib.error import URLError
        mock_open_http.side_effect = URLError("Connection refused")
        with pytest.raises(AudioDownloadError, match="Failed to download"):
            client._download_audio("/v1/audio?path=test.wav", 1)


def test_generate_full_flow() -> None:
    client = AceStepClient(host="localhost", port=8001)
    config = AceStepConfig(prompt="test", lyrics="[verse]\nHello")
    wav_header = b"RIFF" + b"\x00" * 40 + b"extra_data_here"

    submit_resp = json.dumps({
        "data": {"task_id": "t1", "status": "queued"}, "code": 200,
    }).encode()
    result_items = json.dumps([{"file": "/v1/audio?path=test.wav", "seed_value": "7"}])
    poll_resp = json.dumps({
        "data": [{"task_id": "t1", "status": 1, "result": result_items}],
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.side_effect = [
            _mock_response(submit_resp),
            _mock_response(poll_resp),
            _mock_response(wav_header),
        ]
        result = client.generate(config, on_progress=lambda _progress: None)

    assert result.seed == 7
    assert len(result.wav_bytes) > 44
    assert result.requested_batch_size is None
    assert result.delivered_batch_size is None


def test_generate_full_flow_surfaces_batch_reduction() -> None:
    """`generate()` must return the server's requested/delivered batch size.

    Confirms the field survives the whole submit -> poll -> download path,
    not just the isolated `_poll_result` step.
    """
    client = AceStepClient(host="localhost", port=8001)
    config = AceStepConfig(prompt="test", lyrics="[verse]\nHello")
    wav_header = b"RIFF" + b"\x00" * 40 + b"extra_data_here"

    submit_resp = json.dumps({
        "data": {"task_id": "t1", "status": "queued"}, "code": 200,
    }).encode()
    result_items = json.dumps([{
        "file": "/v1/audio?path=test.wav",
        "seed_value": "7",
        "requested_batch_size": 2,
        "delivered_batch_size": 1,
    }])
    poll_resp = json.dumps({
        "data": [{"task_id": "t1", "status": 1, "result": result_items}],
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.side_effect = [
            _mock_response(submit_resp),
            _mock_response(poll_resp),
            _mock_response(wav_header),
        ]
        result = client.generate(config, on_progress=lambda _progress: None)

    assert result.requested_batch_size == 2
    assert result.delivered_batch_size == 1


# ── lm_negative_prompt in payload ──────────────────────────────────


def test_submit_task_with_lm_negative_prompt() -> None:
    client = AceStepClient(host="localhost", port=8001)
    config = AceStepConfig(
        prompt="test", lyrics="[verse]\nHello",
        lm_negative_prompt="no drums",
    )

    response_data = json.dumps({
        "data": {"task_id": "abc123", "status": "queued"},
        "code": 200,
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(response_data)
        task_id = client._submit_task(config)

    assert task_id == "abc123"
    call_args = mock_open_http.call_args
    req = call_args[0][0]
    payload = json.loads(req.data)
    assert payload["lm_negative_prompt"] == "no drums"


# ── repaint/cover payload keys ────────────────────────────────────


def test_repaint_payload_omits_protocol_defaults_and_forwards_explicit_values() -> None:
    default_payload = build_submit_payload(AceStepConfig(
        prompt="test",
        lyrics="la la",
        task_type="repaint",
    ))

    assert "repaint_mode" not in default_payload
    assert "repaint_strength" not in default_payload

    explicit_payload = build_submit_payload(AceStepConfig(
        prompt="test",
        lyrics="la la",
        task_type="repaint",
        repaint_mode="balanced",
        repaint_strength=0.0,
    ))

    assert explicit_payload["repaint_mode"] == "balanced"
    assert explicit_payload["repaint_strength"] == 0.0


def test_submit_task_repaint_uploads_source_audio(tmp_path) -> None:
    client = AceStepClient(host="localhost", port=8001)
    source_audio = tmp_path / "source.wav"
    source_audio.write_bytes(b"source audio")
    config = AceStepConfig(
        prompt="test", lyrics="la la",
        task_type="repaint", src_audio_path=str(source_audio),
        repainting_start=10.0, repainting_end=20.0,
    )

    response_data = json.dumps({
        "data": {"task_id": "r1", "status": "queued"},
        "code": 200,
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(response_data)
        client._submit_task(config)

    request = mock_open_http.call_args.args[0]
    body = request.data.decode()
    audio_form_names = dict(AUDIO_UPLOAD_FIELDS)
    assert request.headers["Content-type"].startswith("multipart/form-data; boundary=")
    assert f'name="{audio_form_names["src_audio_path"]}"; filename="source.wav"' in body
    assert 'name="src_audio_path"' not in body
    assert 'name="task_type"\r\n\r\nrepaint\r\n' in body
    assert 'name="repainting_start"\r\n\r\n10.0\r\n' in body
    assert 'name="repainting_end"\r\n\r\n20.0\r\n' in body
    assert "source audio" in body


def test_submit_task_uploads_reference_audio(tmp_path) -> None:
    client = AceStepClient(host="localhost", port=8001)
    reference_audio = tmp_path / "reference.wav"
    reference_audio.write_bytes(b"reference audio")
    config = AceStepConfig(
        prompt="test", lyrics="la la",
        reference_audio_path=str(reference_audio),
    )

    response_data = json.dumps({
        "data": {"task_id": "ref1", "status": "queued"},
        "code": 200,
    }).encode()

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(response_data)
        client._submit_task(config)

    request = mock_open_http.call_args.args[0]
    body = request.data.decode()
    audio_form_names = dict(AUDIO_UPLOAD_FIELDS)
    assert request.headers["Content-type"].startswith("multipart/form-data; boundary=")
    assert (
        f'name="{audio_form_names["reference_audio_path"]}"; '
        'filename="reference.wav"'
    ) in body
    assert 'name="reference_audio_path"' not in body
    assert "reference audio" in body


def test_submit_task_rejects_missing_audio_file(tmp_path) -> None:
    client = AceStepClient(host="localhost", port=8001)
    missing_audio = tmp_path / "missing.wav"
    config = AceStepConfig(
        prompt="test", lyrics="la la",
        task_type="repaint", src_audio_path=str(missing_audio),
    )

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        with pytest.raises(
            TaskSubmissionError,
            match=f"ACE-Step audio input is not a file: {re.escape(str(missing_audio))}",
        ):
            client._submit_task(config)

    mock_open_http.assert_not_called()


# ── submit json/pydantic decode error (non-retryable) ─────────────


def test_submit_task_bad_json_response() -> None:
    client = AceStepClient(host="localhost", port=8001)
    config = AceStepConfig(prompt="test", lyrics="test")

    with patch("songmaker_acestep_engine.client.open_http") as mock_open_http:
        mock_open_http.return_value = _mock_response(b"not json at all")
        with pytest.raises(TaskSubmissionError, match="Failed to submit"):
            client._submit_task(config)


# ── poll empty data continues ──────────────────────────────────────


def test_poll_result_empty_data_continues() -> None:
    client = AceStepClient(host="localhost", port=8001)

    empty_resp = json.dumps({"data": []}).encode()
    result_items = json.dumps([{"file": "/v1/audio?path=test.wav", "seed_value": "42"}])
    success_resp = json.dumps({
        "data": [{"task_id": "abc", "status": 1, "result": result_items}],
    }).encode()

    with (
        patch("songmaker_acestep_engine.client.open_http") as mock_open_http,
        patch("songmaker_acestep_engine.client.time.sleep"),
    ):
        mock_open_http.side_effect = [
            _mock_response(empty_resp),
            _mock_response(success_resp),
        ]
        result = client._poll_result("abc", on_progress=lambda _progress: None)

    assert result.audio_path == "/v1/audio?path=test.wav"
    assert result.seed == 42


# ── poll KeyboardInterrupt ─────────────────────────────────────────


def test_poll_result_keyboard_interrupt() -> None:
    client = AceStepClient(host="localhost", port=8001)

    with (
        patch("songmaker_acestep_engine.client.open_http") as mock_open_http,
        patch("songmaker_acestep_engine.client.time.sleep"),
    ):
        mock_open_http.side_effect = KeyboardInterrupt
        with pytest.raises(KeyboardInterrupt):
            client._poll_result("abc", on_progress=lambda _progress: None)


# ── poll transient error retries ───────────────────────────────────


def test_poll_result_retries_on_transient_error() -> None:
    client = AceStepClient(host="localhost", port=8001)

    from urllib.error import URLError

    result_items = json.dumps([{"file": "/v1/audio?path=test.wav", "seed_value": "1"}])
    success_resp = json.dumps({
        "data": [{"task_id": "abc", "status": 1, "result": result_items}],
    }).encode()

    with (
        patch("songmaker_acestep_engine.client.open_http") as mock_open_http,
        patch("songmaker_acestep_engine.client.time.sleep"),
    ):
        mock_open_http.side_effect = [
            URLError("transient error"),
            _mock_response(success_resp),
        ]
        result = client._poll_result("abc", on_progress=lambda _progress: None)

    assert result.audio_path == "/v1/audio?path=test.wav"
    assert result.seed == 1


# ── songmaker_acestep_engine/models.py coverage ─────────────────────────────


def test_result_item_seed_invalid() -> None:
    from songmaker_acestep_engine.models import ResultItem

    item = ResultItem(file="test.wav", seed_value="not_a_number")
    assert item.seed == -1


def test_result_item_seed_empty() -> None:
    from songmaker_acestep_engine.models import ResultItem

    item = ResultItem(file="test.wav", seed_value="")
    assert item.seed == -1


def test_task_query_entry_parse_invalid_json_string() -> None:
    from songmaker_acestep_engine.models import TaskQueryEntry

    entry = TaskQueryEntry(result="not valid json{{{")
    items = entry.parse_result_items()
    assert items == []


def test_task_query_entry_parse_non_list_result() -> None:
    from songmaker_acestep_engine.models import TaskQueryEntry

    entry = TaskQueryEntry(result=json.dumps({"key": "value"}))
    items = entry.parse_result_items()
    assert items == []


def test_task_query_entry_parse_list_with_non_dict() -> None:
    from songmaker_acestep_engine.models import TaskQueryEntry

    entry = TaskQueryEntry(result=json.dumps(["not a dict", 42]))
    items = entry.parse_result_items()
    assert items == []


# ── download deadline ─────────────────────────────────────────────


def test_download_audio_deadline_exceeded() -> None:
    client = AceStepClient(host="localhost", port=8001)

    call_count = 0

    def fake_monotonic() -> float:
        nonlocal call_count
        call_count += 1
        if call_count <= 1:
            return 0.0
        return 999.0

    wav_data = b"RIFF" + b"\x00" * 100

    resp = MagicMock(spec=HTTPResponse)
    resp.status = 200
    buf = BytesIO(wav_data)
    resp.read = buf.read
    resp.__enter__ = MagicMock(return_value=resp)
    resp.__exit__ = MagicMock(return_value=False)

    with (
        patch("songmaker_acestep_engine.client.open_http", return_value=resp),
        patch("songmaker_acestep_engine.client.time.monotonic", side_effect=fake_monotonic),
    ):
        with pytest.raises(AudioDownloadError, match="exceeded"):
            client._download_audio("/v1/audio?path=test.wav", 1)
