"""A patched ACE-Step training child: the fork's client answers a training without a GPU."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

from songmaker_acestep_engine.training_client import (
    ExportResult,
    PreprocessStatus,
    PreprocessTaskHandle,
    ScanDatasetResult,
    TrainingStartedHandle,
    TrainingStatus,
)

FORK_ADAPTER_BYTES = b"weights"
_CLIENT = "songmaker_acestep_engine.training_client.AceStepTrainingClient"


def export_final_adapter(source: str, destination: str) -> ExportResult:
    final_dir = Path(source) / "final"
    final_dir.mkdir(parents=True)
    (final_dir / "lokr_weights.safetensors").write_bytes(FORK_ADAPTER_BYTES)
    shutil.copytree(final_dir, destination)
    return ExportResult(export_path=destination, source=str(final_dir))


@contextmanager
def training_fork(**overrides: Any) -> Iterator[None]:
    """Patch the training child's client; `overrides` replace one method's behaviour."""
    behaviour: dict[str, Any] = {
        "initialize_model": lambda mode: None,
        "scan_dataset": lambda path: ScanDatasetResult(num_samples=3),
        "start_preprocess": lambda path: PreprocessTaskHandle(task_id="pre", total=2),
        "poll_preprocess": lambda task_id: PreprocessStatus(
            task_id="pre", status="completed", current=2, total=2
        ),
        "start_lokr": lambda config: TrainingStartedHandle(tensor_dir="t", output_dir="o"),
        "poll_training": lambda: TrainingStatus(is_training=False, current_epoch=1),
        "export_training": export_final_adapter,
        "stop_training": lambda: None,
        **overrides,
    }
    with ExitStack() as stack:
        for method, side_effect in behaviour.items():
            stack.enter_context(patch(f"{_CLIENT}.{method}", side_effect=side_effect))
        yield
