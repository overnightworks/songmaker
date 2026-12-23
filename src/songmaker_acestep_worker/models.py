from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Literal, NamedTuple
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from songmaker_acestep_engine.models import AceStepConfig
from songmaker_acestep_engine.progress import AceStepPhase
from songmaker_acestep_worker.task_inputs import AUDIO_SUFFIXES, InputRef, InputRole

TaskKind = Literal["generate", "download", "train_lora"]
TaskState = Literal["pending", "running", "done", "error"]
TaskErrorKind = Literal["gpu_out_of_memory", "samples_not_prepared"]
EventType = Literal["progress", "done", "error"]


class LoadModelRequest(BaseModel):
    mode: str


class EvictModelRequest(BaseModel):
    mode: str


class PinModelRequest(BaseModel):
    mode: str


class UnpinModelRequest(BaseModel):
    mode: str


class PinModelResponse(BaseModel):
    mode: str
    pinned: list[str]


class RestartResponse(BaseModel):
    status: Literal["restarting"]
    pid: int


class LoadedModelDetailItem(BaseModel):
    mode: str
    size_gb: float


class LoadModelResponse(BaseModel):
    loaded: list[str]
    evicted: list[str]
    target_loading: str | None = None


class EvictModelResponse(BaseModel):
    loaded: list[str]
    evicted: list[str]


class GenerateRequest(BaseModel):
    """Extra rejected: an unrecognized config field (a typo, a renamed
    ACE-Step param) must 422 here, not silently fall back to
    AceStepConfig's default for that field."""

    model_config = ConfigDict(extra="forbid")

    mode: str
    config: AceStepConfig
    inputs: dict[InputRole, InputRef] = Field(default_factory=dict)


class DownloadModelRequest(BaseModel):
    mode: str


class TaskCreatedResponse(BaseModel):
    task_id: str


class GpuHoldResponse(BaseModel):
    token: str


class GpuHoldTokenRequest(BaseModel):
    token: str


class GpuHoldHandoverResponse(BaseModel):
    claimed: bool
    task_id: str | None = None


class WorkerTaskEvent(BaseModel):
    type: EventType
    data: dict[str, Any] = Field(default_factory=dict)


class GenerationTaskResult(BaseModel):
    mode: str
    seed: int
    cot_caption: str = ""
    cot_lyrics: str = ""
    delivered_batch_size: int | None = None


class TrainLoraTaskResult(BaseModel):
    mode: str
    adapter_dir: str | None = None
    num_samples: int = 0
    final_loss: float | None = None


class DownloadTaskResult(BaseModel):
    mode: str
    size_bytes: int


TaskResult = GenerationTaskResult | TrainLoraTaskResult | DownloadTaskResult
"""What a finished task hands back — one model per ``TaskKind``."""


class TaskSnapshot(BaseModel):
    task_id: str
    kind: TaskKind
    state: TaskState
    progress: float = 0.0
    phase: AceStepPhase | None = None
    current_epoch: int | None = None
    train_epochs: int | None = None
    training_started_at: datetime | None = None
    result: TaskResult | None = None
    error: str | None = None
    error_kind: TaskErrorKind | None = None
    created_at: datetime
    updated_at: datetime


class LoadedModelsResponse(BaseModel):
    loaded: list[LoadedModelDetailItem]
    target_loading: str | None
    loading_started_at: str | None = None
    loading_last_log_line: str | None = None
    queue_depth: int
    vram_used_gb: float
    vram_total_gb: float
    vram_measured: bool
    available_modes: list[str]
    pinned: list[str] = []


class HealthResponse(BaseModel):
    status: Literal["ok"]


class TrainingSample(BaseModel):
    """An uploaded audio input with the caption and lyrics that describe it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    audio: InputRef
    caption: str
    lyrics: str

    @field_validator("audio")
    @classmethod
    def _require_audio_suffix(cls, audio: InputRef) -> InputRef:
        if audio.suffix not in AUDIO_SUFFIXES:
            raise ValueError(f"A training sample must be audio, not {audio.suffix}")
        return audio


class SharedDirectories(NamedTuple):
    """The shared-root directories of a path-based training: its dataset and its adapter."""

    dataset_dir: Path
    output_dir: Path


class TrainLoraRequest(BaseModel):
    """Either uploaded `samples` (the adapter returns as the task's result file), or a
    `dataset_dir` and `output_dir` under the shared root (the adapter lands in `output_dir`)."""

    mode: str
    dataset_dir: str | None = None
    output_dir: str | None = None
    samples: list[TrainingSample] = Field(default_factory=list)
    hold_token: str
    # The id of the training's task when the caller has to cancel it without the answer to
    # this request; a UUID, because the id names the training's workspace directory.
    task_id: UUID | None = None
    lokr_linear_dim: int
    lokr_linear_alpha: int
    lokr_factor: int
    lokr_decompose_both: bool
    lokr_use_tucker: bool
    lokr_use_scalar: bool
    lokr_weight_decompose: bool
    learning_rate: float
    train_epochs: int
    train_batch_size: int
    gradient_accumulation: int
    save_every_n_epochs: int
    training_shift: float
    training_seed: int
    gradient_checkpointing: bool
    poll_interval_seconds: float

    @property
    def shared_directories(self) -> SharedDirectories | None:
        """The directories of a path-based training; None when it uploads its samples."""
        if self.dataset_dir is None or self.output_dir is None:
            return None
        return SharedDirectories(Path(self.dataset_dir), Path(self.output_dir))

    @model_validator(mode="after")
    def _require_one_handoff(self) -> TrainLoraRequest:
        paths = (self.dataset_dir, self.output_dir)
        names_one_form = paths == (None, None) if self.samples else None not in paths
        if not names_one_form:
            raise ValueError(
                "A training names uploaded samples, or a dataset_dir with an output_dir, not both",
            )
        return self
