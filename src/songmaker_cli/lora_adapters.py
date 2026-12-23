"""Where a voice's adapter lives: the object its row's value keys, else the claim directory `lora/`.

A retraining swaps the directory with `lora.previous`; a failed training settles an interrupted
swap before it writes its voice, a crash leaves that to the web's reconciliation.
"""

from __future__ import annotations

import os
import shutil
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Final

from songmaker_cli.audio_paths import stored_file_key

if TYPE_CHECKING:
    from songmaker_cli.object_store import ObjectStore

LORA_ADAPTER_DESCRIPTION: Final = "LoRA adapter"


class AdapterSurvival(Enum):
    OBJECT_KEPT = "object_kept"
    CLAIM_RECOVERED = "claim_recovered"
    NONE = "none"


def surviving_adapter(
    store: ObjectStore,
    storage_path: str | None,
    final_dir: Path,
    tmp_output: Path,
    *,
    training_recorded: bool,
) -> AdapterSurvival:
    """Where the voice still holds an adapter: the row's value as an object key, else the claim.

    The claim's adapter is the directory after its swap is settled.
    """
    if storage_path is not None and store.exists(stored_file_key(storage_path)):
        return AdapterSurvival.OBJECT_KEPT
    if recover_claim_adapter(final_dir, tmp_output, training_recorded=training_recorded):
        return AdapterSurvival.CLAIM_RECOVERED
    return AdapterSurvival.NONE


def recover_claim_adapter(
    final_dir: Path, tmp_output: Path, *, training_recorded: bool,
) -> bool:
    """Settle an interrupted swap and report whether `final_dir` holds an adapter."""
    previous_dir = previous_adapter_dir(final_dir)
    if training_recorded:
        return _recover_recorded_lora_adapter(final_dir, previous_dir, tmp_output)
    return restore_previous_lora_adapter(final_dir, previous_dir)


def _recover_recorded_lora_adapter(
    final_dir: Path,
    previous_dir: Path,
    tmp_output: Path,
) -> bool:
    _require_lora_adapter_directory(final_dir, LORA_ADAPTER_DESCRIPTION)
    _require_lora_adapter_directory(previous_dir, "Previous LoRA adapter")
    _require_lora_adapter_directory(tmp_output, "Temporary LoRA adapter")
    if tmp_output.is_dir():
        if final_dir.exists():
            os.rename(final_dir, previous_dir)
        os.rename(tmp_output, final_dir)
    if previous_dir.exists():
        shutil.rmtree(previous_dir)
    return final_dir.is_dir()


def previous_adapter_survived(storage_path: str | None, final_dir: Path) -> bool:
    """Whether a voice keeps the adapter it sang with after a training that failed.

    Its row names one; an interrupted swap is settled first.
    """
    restore_previous_lora_adapter(final_dir, previous_adapter_dir(final_dir))
    return storage_path is not None


def previous_adapter_dir(final_dir: Path) -> Path:
    return final_dir.with_name(f"{final_dir.name}.previous")


def restore_previous_lora_adapter(final_dir: Path, previous_dir: Path) -> bool:
    if not previous_dir.exists():
        return final_dir.is_dir()
    if final_dir.exists():
        _require_lora_adapter_directory(final_dir, LORA_ADAPTER_DESCRIPTION)
        shutil.rmtree(previous_dir)
    else:
        os.rename(previous_dir, final_dir)
    return final_dir.is_dir()


def _require_lora_adapter_directory(path: Path, description: str) -> None:
    if path.exists() and not path.is_dir():
        raise RuntimeError(f"{description} path is not a directory: {path}")


def replace_claim_adapter(final_dir: Path, tmp_output: Path) -> None:
    """Move the new adapter into the claim, setting the one it replaces aside."""
    final_dir.parent.mkdir(parents=True, exist_ok=True)
    _stage_current_lora_adapter(final_dir, previous_adapter_dir(final_dir))
    os.rename(tmp_output, final_dir)


def _stage_current_lora_adapter(final_dir: Path, previous_dir: Path) -> None:
    if previous_dir.exists():
        raise RuntimeError(f"Previous LoRA adapter handoff is still pending at {previous_dir}")
    if final_dir.exists():
        _require_lora_adapter_directory(final_dir, LORA_ADAPTER_DESCRIPTION)
        os.rename(final_dir, previous_dir)
