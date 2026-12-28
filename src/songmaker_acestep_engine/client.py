"""ACE-Step REST API client.

Talks to an ACE-Step 1.5 server at the host and port its caller passes.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from http.client import HTTPResponse
from pathlib import Path
from typing import Final
from urllib.parse import quote
from uuid import uuid4

from pydantic import ValidationError as PydanticValidationError

from songmaker_acestep_engine.errors import (
    AudioDownloadError,
    GenerationFailedError,
    GenerationTimeoutError,
    GpuOutOfMemoryError,
    TaskSubmissionError,
)
from songmaker_acestep_engine.http_transport import (
    HttpRequest,
    open_http,
    plain_http_base_url,
)
from songmaker_acestep_engine.models import (
    AceStepConfig,
    AceStepResult,
    TaskQueryEntry,
    TaskQueryResponse,
    TaskSubmitResponse,
)
from songmaker_acestep_engine.progress import AceStepProgress, progress_from_result
from songmaker_acestep_engine.settings import get_engine_settings

log = logging.getLogger(__name__)

@dataclass(frozen=True)
class PollResult:
    audio_path: str
    seed: int
    cot_caption: str = ""
    cot_lyrics: str = ""
    requested_batch_size: int | None = None
    delivered_batch_size: int | None = None


POLL_INTERVAL: Final[float] = 3.0
SUBMIT_RETRIES: Final[int] = 3
SUBMIT_RETRY_DELAYS: Final[tuple[float, ...]] = (1.0, 3.0, 10.0)
_TASK_STATUS_COMPLETE: Final[int] = 1
_TASK_STATUS_FAILED: Final[int] = 2
DOWNLOAD_DEADLINE_SECONDS: Final[float] = 60.0
_DOWNLOAD_CHUNK_SIZE: Final[int] = 65536
_NO_FAILURE_DETAIL: Final[str] = "generation failed (no detail from ACE-Step)"
MAX_CAUSE_CHARS: Final[int] = 300
_SIZE: Final[str] = r"(?P<number>\d+(?:\.\d+)?) (?P<unit>bytes|KiB|MiB|GiB|GB)"
# ACE-Step's "GB" is GiB; the other units are PyTorch's allocator's.
_UNITS_PER_GIB: Final[dict[str, int]] = {
    "bytes": 1024**3,
    "KiB": 1024**2,
    "MiB": 1024,
    "GiB": 1,
    "GB": 1,
}


@dataclass(frozen=True)
class _GpuMemoryLimit:
    """One way the graphics card's memory does not suffice: the failure text that says so, the
    code the failure line names it by, and where that text states the sizes."""

    marker: str
    reason: str
    needed: re.Pattern[str] | None = None
    free: re.Pattern[str] | None = None


# A text holding several markers is the first of these limits.
_GPU_MEMORY_LIMITS: Final[tuple[_GpuMemoryLimit, ...]] = (
    _GpuMemoryLimit(
        "Insufficient free VRAM",
        "insufficient_free_vram",
        needed=re.compile(f"need ~{_SIZE}"),
        free=re.compile(f"only {_SIZE} available"),
    ),
    _GpuMemoryLimit(
        "CUDA out of memory",
        "cuda_out_of_memory",
        needed=re.compile(f"Tried to allocate {_SIZE}"),
        free=re.compile(f"of which {_SIZE} is free"),
    ),
    _GpuMemoryLimit("OutOfMemoryError", "out_of_memory_error"),
    _GpuMemoryLimit("Insufficient KV cache to schedule sequence", "insufficient_kv_cache"),
)
AUDIO_UPLOAD_FIELDS: Final[tuple[tuple[str, str], ...]] = (
    ("src_audio_path", "ctx_audio"),
    ("reference_audio_path", "ref_audio"),
)
_JSON_CONTENT_TYPE: Final[str] = "application/json"
# The protocol values a request leaves out because ACE-Step applies them anyway.
_DEFAULT_CONFIG: Final[AceStepConfig] = AceStepConfig(prompt="", lyrics="")


def _completed_poll_result(entry: TaskQueryEntry, started_at: float) -> PollResult:
    items = entry.parse_result_items()
    if not items or not items[0].file:
        raise GenerationFailedError(
            f"ACE-Step completed but no audio returned: {entry.result}"
        )

    elapsed = time.monotonic() - started_at
    log.info("acestep_generation.completed", extra={"duration_ms": round(elapsed * 1000)})
    item = items[0]
    return PollResult(
        audio_path=item.file,
        seed=item.seed,
        cot_caption=item.cot_caption,
        cot_lyrics=item.cot_lyrics,
        requested_batch_size=item.requested_batch_size,
        delivered_batch_size=item.delivered_batch_size,
    )


def _report_poll_progress(
    entry: TaskQueryEntry,
    on_progress: Callable[[AceStepProgress], None],
) -> None:
    items = entry.parse_result_items()
    progress = progress_from_result(items[0]) if items else None
    if progress is None:
        log.warning("acestep_progress.went_missing", extra={"task_id": entry.task_id})
        return
    on_progress(progress)


def names_gpu_memory_failure(detail: str) -> bool:
    """Whether a failure's text says the graphics card's memory did not suffice."""
    return _gpu_memory_limit(detail) is not None


def _gpu_memory_limit(detail: str) -> _GpuMemoryLimit | None:
    return next((limit for limit in _GPU_MEMORY_LIMITS if limit.marker in detail), None)


def _stated_gib(pattern: re.Pattern[str] | None, detail: str) -> float | None:
    match = pattern.search(detail) if pattern else None
    if match is None:
        return None
    # Three decimals keep about a MiB and never render in exponent form.
    return round(float(match["number"]) / _UNITS_PER_GIB[match["unit"]], 3)


def _gpu_memory_fields(limit: _GpuMemoryLimit, detail: str) -> dict[str, str | float]:
    """The failure line's fields for a memory failure: codes and numbers, never the text."""
    sizes = {
        "needed_gb": _stated_gib(limit.needed, detail),
        "free_gb": _stated_gib(limit.free, detail),
    }
    stated = {name: size for name, size in sizes.items() if size is not None}
    return {"reason": limit.reason, **stated}


def _generation_failure(entry: TaskQueryEntry) -> GenerationFailedError:
    """Classify the full cause before shortening its diagnostic message."""
    for item in entry.parse_result_items():
        detail = (item.error or item.status_message or "").strip()
        if detail:
            limit = _gpu_memory_limit(detail)
            error_type = GenerationFailedError if limit is None else GpuOutOfMemoryError
            memory_fields = {} if limit is None else _gpu_memory_fields(limit, detail)
            log.error(
                "acestep_task.failed",
                extra={
                    "task_id": entry.task_id,
                    "error_type": error_type.__name__,
                    **memory_fields,
                },
            )
            return error_type(_shorten_cause(detail))
    log.error(
        "acestep_task.failed",
        extra={"task_id": entry.task_id, "error_type": GenerationFailedError.__name__},
    )
    return GenerationFailedError(_NO_FAILURE_DETAIL)


def _shorten_cause(detail: str) -> str:
    """Reduce a recorded traceback to a single capped line."""
    last_line = detail.splitlines()[-1].strip()
    if len(last_line) <= MAX_CAUSE_CHARS:
        return last_line
    return last_line[: MAX_CAUSE_CHARS - 1] + "\u2026"


def _open(
    url: str,
    *,
    timeout: float,
    data: bytes | None = None,
    content_type: str | None = None,
    method: str = "GET",
) -> HTTPResponse:
    headers = {"Content-Type": content_type} if content_type else {}
    return open_http(HttpRequest(url, data=data, headers=headers, method=method), timeout=timeout)


ALLOWED_AUDIO_PATH_RE = re.compile(
    r"^(?:/v1/audio\b.*|[a-zA-Z0-9_./ -]+)$"
)


def validate_audio_path(audio_path: str) -> None:
    """Reject server-returned audio paths that look like path traversal."""
    if ".." in audio_path or not ALLOWED_AUDIO_PATH_RE.match(audio_path):
        raise AudioDownloadError(
            f"Server returned suspicious audio path: {audio_path!r}"
        )


def build_submit_payload(config: AceStepConfig) -> dict[str, object]:
    """Build the canonical ``/release_task`` payload for one generation."""
    payload: dict[str, object] = {
        "task_type": config.task_type,
        "prompt": config.prompt,
        "lyrics": config.lyrics,
        "bpm": config.bpm,
        "audio_duration": config.audio_duration,
        "key_scale": config.key_scale,
        "time_signature": config.time_signature,
        "vocal_language": config.vocal_language,
        "seed": config.seed,
        "use_random_seed": config.seed < 0,
        "inference_steps": config.inference_steps,
        "guidance_scale": config.guidance_scale,
        "shift": config.shift,
        "thinking": config.thinking,
        "lm_temperature": config.lm_temperature,
        "lm_top_k": config.lm_top_k,
        "lm_top_p": config.lm_top_p,
        "lm_cfg_scale": config.lm_cfg_scale,
        "infer_method": config.infer_method,
        "sampler_mode": config.sampler_mode,
        "velocity_norm_threshold": config.velocity_norm_threshold,
        "velocity_ema_factor": config.velocity_ema_factor,
        "latent_shift": config.latent_shift,
        "latent_rescale": config.latent_rescale,
        "audio_format": "wav",
        "batch_size": config.batch_size,
    }
    payload.update(_optional_submit_payload(config))
    return payload


def _optional_submit_payload(config: AceStepConfig) -> dict[str, object]:
    payload: dict[str, object] = {}
    optional_values = {
        "lm_negative_prompt": config.lm_negative_prompt,
        "src_audio_path": config.src_audio_path,
        "reference_audio_path": config.reference_audio_path,
        "timesteps": config.timesteps,
        "model": config.model,
    }
    payload.update({key: value for key, value in optional_values.items() if value})
    if config.task_type == "repaint":
        payload.update(_repaint_submit_payload(config))
    if config.task_type == "cover":
        payload.update(_cover_submit_payload(config))
    if not config.use_cot_caption:
        payload["use_cot_caption"] = False
    if not config.use_cot_language:
        payload["use_cot_language"] = False
    if not math.isclose(config.lm_repetition_penalty, _DEFAULT_CONFIG.lm_repetition_penalty):
        payload["lm_repetition_penalty"] = config.lm_repetition_penalty
    if config.use_adg:
        payload["use_adg"] = True
    if config.cfg_interval_start > 0.0:
        payload["cfg_interval_start"] = config.cfg_interval_start
    if config.cfg_interval_end < 1.0:
        payload["cfg_interval_end"] = config.cfg_interval_end
    return payload


def _repaint_submit_payload(config: AceStepConfig) -> dict[str, object]:
    payload: dict[str, object] = {
        "repainting_start": config.repainting_start,
        "repainting_end": config.repainting_end,
    }
    if config.repaint_mode:
        payload["repaint_mode"] = config.repaint_mode
    if not math.isclose(config.repaint_strength, _DEFAULT_CONFIG.repaint_strength):
        payload["repaint_strength"] = config.repaint_strength
    if config.repaint_latent_crossfade_frames > 0:
        payload["repaint_latent_crossfade_frames"] = config.repaint_latent_crossfade_frames
    if config.repaint_wav_crossfade_sec > 0:
        payload["repaint_wav_crossfade_sec"] = config.repaint_wav_crossfade_sec
    return payload


def _cover_submit_payload(config: AceStepConfig) -> dict[str, object]:
    payload: dict[str, object] = {"audio_cover_strength": config.audio_cover_strength}
    if config.cover_noise_strength > 0:
        payload["cover_noise_strength"] = config.cover_noise_strength
    return payload


def _encode_multipart_submit_payload(payload: dict) -> tuple[bytes, str] | None:
    """Encode audio inputs as the multipart form accepted by ``/release_task``.

    Each upload is read completely into memory; a six-hour reference file needs
    a full in-memory buffer until its submission request is sent.
    """
    audio_files = [
        (payload_name, form_name, Path(path))
        for payload_name, form_name in AUDIO_UPLOAD_FIELDS
        if isinstance(path := payload.get(payload_name), str) and path
    ]
    if not audio_files:
        return None

    for _, _, audio_path in audio_files:
        if not audio_path.is_file():
            raise TaskSubmissionError(
                f"ACE-Step audio input is not a file: {audio_path}",
            )

    boundary = f"----songmaker-{uuid4().hex}"
    chunks: list[bytes] = []
    audio_payload_names = {payload_name for payload_name, _, _ in audio_files}

    for name, value in payload.items():
        if name in audio_payload_names or value is None:
            continue
        chunks.extend((
            f"--{boundary}\r\n".encode(),
            f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(),
            f"{str(value).lower() if isinstance(value, bool) else value}\r\n".encode(),
        ))

    for _, form_name, audio_path in audio_files:
        chunks.extend((
            f"--{boundary}\r\n".encode(),
            (
                "Content-Disposition: form-data; "
                f'name="{form_name}"; filename="{audio_path.name}"\r\n'
            ).encode(),
            b"Content-Type: audio/wav\r\n\r\n",
            audio_path.read_bytes(),
            b"\r\n",
        ))

    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


class AceStepClient:
    """HTTP client for the ACE-Step 1.5 REST API.

    Submits generation jobs, polls for completion, and downloads
    the result as stereo audio at the server's native sample rate.

    Usage:
        client = AceStepClient(host=server_host, port=server_port)
        result = client.generate(AceStepConfig(
            prompt="female vocal, piano ballad",
            lyrics="[verse]\\nHello world",
            bpm=72,
            audio_duration=30,
        ), on_progress=show_progress)
    """

    def __init__(self, host: str, port: int) -> None:
        self.base_url = plain_http_base_url(host, port)

    def generate(
        self, config: AceStepConfig,
        on_progress: Callable[[AceStepProgress], None],
    ) -> AceStepResult:
        """Generate music via ACE-Step and return audio samples.

        Args:
            config: Generation parameters.
            on_progress: Called with the phase and its fraction on each poll
                tick whose entry carries ACE-Step's progress value.

        Raises:
            TaskSubmissionError: Failed to submit the generation task.
            GenerationFailedError: Server reported generation failure.
            GenerationTimeoutError: Polling timed out.
            AudioDownloadError: Failed to download or parse audio.
        """
        lora_loaded_by_us = False
        if config.lora_path:
            lora_loaded_by_us = self._ensure_lora_loaded(config.lora_path)
            if not lora_loaded_by_us:
                raise TaskSubmissionError(
                    f"Failed to load configured LoRA adapter: {config.lora_path}"
                )
        try:
            task_id = self._submit_task(config)
            poll_result = self._poll_result(task_id, on_progress=on_progress)
            result = self._download_audio(poll_result.audio_path, poll_result.seed)
            result = replace(
                result,
                cot_caption=poll_result.cot_caption,
                cot_lyrics=poll_result.cot_lyrics,
                requested_batch_size=poll_result.requested_batch_size,
                delivered_batch_size=poll_result.delivered_batch_size,
            )
            return result
        finally:
            if lora_loaded_by_us:
                self._unload_lora_best_effort()

    def _ensure_lora_loaded(self, lora_path: str) -> bool:
        """Load adapter if not already loaded. Returns True if we triggered the load.

        Adapter name is the sha256 of the path so repeated loads of the
        same path with the same adapter name are a no-op on the server
        side.
        """
        adapter_name = hashlib.sha256(lora_path.encode("utf-8")).hexdigest()[:16]
        try:
            payload = json.dumps(
                {"lora_path": lora_path, "adapter_name": adapter_name},
            ).encode()
            with _open(
                f"{self.base_url}/v1/lora/load",
                data=payload,
                content_type=_JSON_CONTENT_TYPE,
                method="POST",
                timeout=30,
            ) as resp:
                resp.read()
            log.info("lora.loaded", extra={"adapter_name": adapter_name})
            return True
        except OSError as exc:
            log.warning("lora.load_failed", extra={"adapter_name": adapter_name}, exc_info=exc)
            return False

    def _unload_lora_best_effort(self) -> None:
        try:
            with _open(
                f"{self.base_url}/v1/lora/unload",
                data=b"",
                content_type=_JSON_CONTENT_TYPE,
                method="POST",
                timeout=30,
            ) as resp:
                resp.read()
            log.info("lora.unloaded")
        except OSError as exc:
            log.warning("lora.unload_failed", exc_info=exc)

    def _submit_task(self, config: AceStepConfig) -> str:
        """Submit a generation task to the server with retry.

        Retries up to SUBMIT_RETRIES times on transient network errors.

        Raises:
            TaskSubmissionError: On persistent network error or missing task_id.
        """
        payload = build_submit_payload(config)

        last_exc: Exception | None = None
        for attempt in range(SUBMIT_RETRIES):
            try:
                return self._send_submit_request(payload)
            except OSError as exc:
                last_exc = exc
                if attempt < SUBMIT_RETRIES - 1:
                    delay = SUBMIT_RETRY_DELAYS[attempt]
                    log.warning(
                        "acestep_submit_attempt.failed",
                        extra={
                            "attempt": attempt + 1,
                            "attempt_limit": SUBMIT_RETRIES,
                            "retry_delay_ms": round(delay * 1000),
                        },
                        exc_info=exc,
                    )
                    time.sleep(delay)
            except (json.JSONDecodeError, PydanticValidationError) as exc:
                raise TaskSubmissionError(
                    f"Failed to submit ACE-Step task: {exc}"
                ) from exc

        raise TaskSubmissionError(
            f"Failed to submit ACE-Step task after {SUBMIT_RETRIES} attempts: {last_exc}"
        ) from last_exc

    def _send_submit_request(self, payload: dict) -> str:
        """Send one submission request and return the task_id.

        Raises:
            URLError/OSError: On network error (retryable).
            json.JSONDecodeError/PydanticValidationError: On bad response (not retryable).
            TaskSubmissionError: If the server returns no task_id.
        """
        multipart = _encode_multipart_submit_payload(payload)
        if multipart is None:
            data = json.dumps(payload).encode()
            content_type = _JSON_CONTENT_TYPE
        else:
            data, content_type = multipart
        with _open(
            f"{self.base_url}/release_task",
            data=data,
            content_type=content_type,
            method="POST",
            timeout=30,
        ) as resp:
            raw = json.loads(resp.read())

        response = TaskSubmitResponse.model_validate(raw)
        task_id = response.data.task_id
        if not task_id:
            raise TaskSubmissionError(
                f"ACE-Step returned no task_id: {raw}"
            )

        log.info("acestep_task.submitted", extra={"task_id": task_id})
        return task_id

    def _poll_result(
        self, task_id: str,
        on_progress: Callable[[AceStepProgress], None],
    ) -> PollResult:
        """Poll until the generation task completes.

        Returns:
            PollResult with audio path, seed, and optional CoT data.

        Raises:
            GenerationFailedError: Server reported failure.
            GenerationTimeoutError: Polling exceeded ``acestep_poll_timeout``.
            KeyboardInterrupt: User cancelled during generation.
        """
        poll_timeout = get_engine_settings().acestep_poll_timeout
        payload = json.dumps({"task_id_list": [task_id]}).encode()
        start = time.monotonic()

        while time.monotonic() - start < poll_timeout:
            try:
                result = self._read_polled_result(payload, start, on_progress)
                if result is not None:
                    return result

            except KeyboardInterrupt:
                log.warning("acestep_generation.cancelled", extra={"task_id": task_id})
                raise

            except (OSError, json.JSONDecodeError, PydanticValidationError) as exc:
                log.warning("acestep_poll.failed", exc_info=exc)

            time.sleep(POLL_INTERVAL)

        raise GenerationTimeoutError(
            f"ACE-Step generation timed out after {poll_timeout:.0f}s"
        )

    def _read_polled_result(
        self,
        payload: bytes,
        started_at: float,
        on_progress: Callable[[AceStepProgress], None],
    ) -> PollResult | None:
        response = self._query_task_result(payload)
        if not response.data:
            return None

        entry = response.data[0]
        if entry.status == _TASK_STATUS_FAILED:
            raise _generation_failure(entry)
        if entry.status == _TASK_STATUS_COMPLETE:
            return _completed_poll_result(entry, started_at)

        _report_poll_progress(entry, on_progress)
        return None

    def _query_task_result(self, payload: bytes) -> TaskQueryResponse:
        with _open(
            f"{self.base_url}/query_result",
            data=payload,
            content_type=_JSON_CONTENT_TYPE,
            method="POST",
            timeout=10,
        ) as resp:
            raw = json.loads(resp.read())
        return TaskQueryResponse.model_validate(raw)

    def _download_audio(
        self, audio_path: str, seed: int,
    ) -> AceStepResult:
        """Download generated audio from the server and return raw WAV bytes.

        Raises:
            AudioDownloadError: On network error or empty response.
        """
        try:
            validate_audio_path(audio_path)
            if audio_path.startswith("/"):
                url = f"{self.base_url}{audio_path}"
            else:
                url = f"{self.base_url}/v1/audio?path={quote(audio_path)}"
            with _open(url, timeout=60) as resp:
                start = time.monotonic()
                chunks: list[bytes] = []
                while True:
                    if time.monotonic() - start > DOWNLOAD_DEADLINE_SECONDS:
                        raise AudioDownloadError(
                            f"Audio download exceeded {DOWNLOAD_DEADLINE_SECONDS:.0f}s deadline"
                        )
                    chunk = resp.read(_DOWNLOAD_CHUNK_SIZE)
                    if not chunk:
                        break
                    chunks.append(chunk)
                wav_bytes = b"".join(chunks)

            if len(wav_bytes) < 44:
                raise AudioDownloadError("Downloaded audio is empty or too small")

            log.info("acestep_audio.downloaded", extra={"audio_bytes": len(wav_bytes)})

            return AceStepResult(wav_bytes=wav_bytes, seed=seed)

        except OSError as exc:
            raise AudioDownloadError(
                f"Failed to download ACE-Step audio: {exc}"
            ) from exc
