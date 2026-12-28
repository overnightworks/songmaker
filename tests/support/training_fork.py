"""A fake ACE-Step training client: the fork answers a training without a GPU."""

from __future__ import annotations

import shutil
from functools import partial
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME
from songmaker_acestep_engine.models import LoraTrainingConfig
from songmaker_acestep_engine.training_client import (
    ExportResult,
    PreprocessStatus,
    PreprocessTaskHandle,
    ScanDatasetResult,
    TrainingStartedHandle,
    TrainingStatus,
)
from songmaker_acestep_worker.lora_training import default_train_lora_runner

FORK_ADAPTER_BYTES = b"weights"


def train_final_adapter(config: LoraTrainingConfig) -> TrainingStartedHandle:
    """A training that worked: its weights stand in `final` of the output directory."""
    final_dir = Path(config.output_dir) / "final"
    final_dir.mkdir(parents=True)
    (final_dir / LOKR_WEIGHTS_FILENAME).write_bytes(FORK_ADAPTER_BYTES)
    return TrainingStartedHandle(tensor_dir=config.tensor_dir, output_dir=config.output_dir)


def export_final_adapter(source: str, destination: str) -> ExportResult:
    final_dir = Path(source) / "final"
    shutil.copytree(final_dir, destination)
    return ExportResult(export_path=destination, source=str(final_dir))


def runner_with_fork(**overrides: Any) -> partial[Any]:
    """The real training runner on a fake client; `overrides` replace one method's behaviour."""
    behaviour: dict[str, Any] = {
        "initialize_model": lambda mode: None,
        "scan_dataset": lambda path: ScanDatasetResult(num_samples=3),
        "start_preprocess": lambda path: PreprocessTaskHandle(task_id="pre", total=2),
        "poll_preprocess": lambda task_id: PreprocessStatus(
            task_id="pre", status="completed", current=3, total=3, num_tensors=3
        ),
        "start_lokr": train_final_adapter,
        "poll_training": lambda: TrainingStatus(is_training=False, current_epoch=1),
        "export_training": export_final_adapter,
        "stop_training": lambda: None,
        **overrides,
    }
    client = SimpleNamespace(**behaviour)
    return partial(default_train_lora_runner, client_factory=lambda **_: client)
