from __future__ import annotations

from typing import Final

MODEL_CONFIG_PATHS: Final[dict[str, str]] = {
    "turbo": "acestep-v15-turbo",
    "sft": "acestep-v15-sft",
    "xl-turbo": "acestep-v15-xl-turbo",
    "xl-sft": "acestep-v15-xl-sft",
    "xl-base": "acestep-v15-xl-base",
}

# The one file of a trained LoKr adapter; a directory without it is no adapter.
LOKR_WEIGHTS_FILENAME: Final[str] = "lokr_weights.safetensors"
# Ends the caption file of a recording in a training dataset; the worker counts recordings by it.
CAPTION_SUFFIX: Final[str] = ".caption.txt"

MODE_NOT_LOADED_DETAIL: Final[str] = "Mode {mode} not loaded; call /load_model first"
GPU_HELD_DETAIL: Final[str] = "GPU is held for LoRA training"

WORKER_KEY_PREFIX: Final[str] = "songmaker:acestep:worker"
ADMITTED_KEY_PREFIX: Final[str] = "songmaker:acestep:admitted"
LM_FAILURE_KEY_PREFIX: Final[str] = "songmaker:acestep:lm-failure"


def worker_state_key(worker_id: str) -> str:
    return f"{WORKER_KEY_PREFIX}:{worker_id}"


def admitted_key(worker_id: str) -> str:
    """The set of job ids admitted on the worker; its size is the worker's queue depth."""
    return f"{ADMITTED_KEY_PREFIX}:{worker_id}"


def lm_failure_key(worker_id: str) -> str:
    return f"{LM_FAILURE_KEY_PREFIX}:{worker_id}"
