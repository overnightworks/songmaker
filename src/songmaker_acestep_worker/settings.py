"""Settings for the acestep-worker container.

The GPU worker pod has no database, sessions, or API of its own; it only
needs Redis, its identity, and subprocess controls.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from songmaker_acestep_worker.constants import SECRETS_DIRECTORY

# Container-local, outside the shared audio volume: music fetches a take over HTTP.
DEFAULT_AUDIO_OUTPUT_DIR = "/app/data/worker_output"
DEFAULT_SHARED_AUDIO_ROOT = "/app/data/audio"
# Container-local as well, and apart from the output root, whose emptiness the GPU probe proves.
DEFAULT_INPUT_POOL_DIR = "/app/data/worker_inputs"
# The size a take may have, since a generation's source is a take.
DEFAULT_INPUT_MAX_BYTES = 256 * 1024 * 1024
# One training's sample set (20 x 50 MB) plus one generation's three inputs.
DEFAULT_INPUT_POOL_MAX_BYTES = 2 * 1024 * 1024 * 1024
DEFAULT_TRAINING_WORKSPACE_DIRNAME = "training"
# A deployment that serves the control plane over a network sets WORKER_BIND_HOST.
DEFAULT_WORKER_BIND_HOST = "127.0.0.1"


class WorkerSettings(BaseSettings):
    """Validated settings for the acestep-worker container."""

    model_config = SettingsConfigDict(
        extra="forbid",
        case_sensitive=False,
        # A missing directory would make pydantic-settings warn.
        secrets_dir=SECRETS_DIRECTORY if SECRETS_DIRECTORY.is_dir() else None,
        # The input dict of a failed validation would show a loaded secret.
        hide_input_in_errors=True,
    )

    worker_id: str
    redis_url: str
    # The password of the user `redis_url` names; without one the worker sends none.
    redis_password: SecretStr | None = None
    songmaker_internal_token: SecretStr
    worker_host: str | None = None
    worker_bind_host: str = DEFAULT_WORKER_BIND_HOST
    worker_port: int = 8001
    vram_budget_gb: float = 24.0
    acestep_checkpoint_dir: str = "/opt/acestep"
    audio_output_dir: str = DEFAULT_AUDIO_OUTPUT_DIR
    shared_audio_root: str = DEFAULT_SHARED_AUDIO_ROOT
    input_pool_dir: str = DEFAULT_INPUT_POOL_DIR
    input_max_bytes: int = Field(default=DEFAULT_INPUT_MAX_BYTES, gt=0)
    input_pool_max_bytes: int = Field(default=DEFAULT_INPUT_POOL_MAX_BYTES, gt=0)
    acestep_training_workspace_dirname: str = DEFAULT_TRAINING_WORKSPACE_DIRNAME
    acestep_inner_port: int = 8101
    control_plane_url: str | None = None
    gpu_id: int | None = None
    hf_token: SecretStr | None = None

    @field_validator("songmaker_internal_token")
    @classmethod
    def require_internal_token(cls, token: SecretStr) -> SecretStr:
        if not token.get_secret_value():
            raise ValueError("songmaker_internal_token must not be empty")
        return token

    # ACE-Step subprocess environment
    acestep_device: str = "cuda"
    acestep_init_llm: bool = True
    # 4B by operator decision (issue #202, 2026-08-24): 123 historical
    # xl-turbo takes over 120s ran on 4B without an OOM, and switching the
    # LM would silently change the sound of existing productions. ACE-Step's
    # own GPU_TIER_CONFIGS["tier6b"]["recommended_lm_model"]
    # (vendor/acestep/acestep/gpu_config.py, 20-24GB cards e.g. RTX 3090/4090)
    # suggests 1.7B for a tighter VRAM budget — override via
    # ACESTEP_LM_MODEL_PATH on a card that needs the smaller LM.
    acestep_lm_model_path: str = "acestep-5Hz-lm-4B"
    acestep_lm_backend: str = "vllm"
    acestep_compile_model: bool = False
    pytorch_cuda_alloc_conf: str = "expandable_segments:True"

    # Subprocess timeouts
    acestep_startup_timeout_seconds: int = 540
    acestep_shutdown_grace_seconds: int = 15
    acestep_shutdown_kill_seconds: int = 5
    acestep_health_poll_seconds: float = 2.0


@lru_cache
def get_worker_settings() -> WorkerSettings:
    """Return the process-wide ``WorkerSettings`` singleton (acestep-worker only)."""
    return WorkerSettings()
