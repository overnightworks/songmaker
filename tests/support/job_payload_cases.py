"""Job payloads of every type, as the payload column stores and reads them."""

from __future__ import annotations

import pytest

from songmaker_cli.generation_params import CoverTaskParams, RepaintTaskParams
from songmaker_cli.job_payloads import (
    DownloadModelPayload,
    GeneratePayload,
    LoadModelPayload,
    LoraTrainingPayload,
    ScorePayload,
)
from songmaker_cli.job_types import JobType

REPAINT = RepaintTaskParams(
    src_wav_path="/audio/u/take.wav", src_generation_id="take",
    repainting_start=0.2, repainting_end=0.6, lyrics="la", prompt="warm",
)
COVER = CoverTaskParams(
    src_wav_path="/audio/u/take.wav", src_generation_id="take",
    audio_cover_strength=0.5, lyrics="la", prompt="warm",
)


def generate_payload(task_params) -> GeneratePayload:
    return GeneratePayload(
        song_id="song", version_id="version", count=2, user_id="user", seed=7,
        target_model="turbo", task_params=task_params,
    )


PAYLOADS = [
    pytest.param(JobType.GENERATE, generate_payload(None), id="generate"),
    pytest.param(JobType.GENERATE, generate_payload(REPAINT), id="repaint"),
    pytest.param(JobType.GENERATE, generate_payload(COVER), id="cover-take"),
    pytest.param(JobType.SCORE, ScorePayload(gen_id="take", scorers=("silence",)), id="score"),
    pytest.param(JobType.SCORE, ScorePayload(gen_id="take", scorers=None), id="score-all"),
    pytest.param(
        JobType.LORA_TRAINING,
        LoraTrainingPayload(lora_id="voice", user_id="user", target_mode="sft"),
        id="lora-training",
    ),
    pytest.param(
        JobType.LOAD_MODEL_ON_WORKER, LoadModelPayload(worker_id="gpu", mode="turbo"),
        id="load-model",
    ),
    pytest.param(
        JobType.DOWNLOAD_MODEL_ON_WORKER, DownloadModelPayload(mode="turbo"), id="download-model",
    ),
]
