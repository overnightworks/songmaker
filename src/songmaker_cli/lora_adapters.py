"""Where a voice's adapter lives: the object its row's value keys, else the claim directory `lora/`.

A fetched adapter is written into `training_tmp/` and recorded with its model before a retraining
swaps the directory with `lora.previous`; a failed training settles an interrupted
swap before it writes its voice, a crash leaves that to the web's reconciliation.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, BinaryIO, Final

from pydantic import BaseModel, ValidationError

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME
from songmaker_cli.audio_paths import (
    NotADirectoryComponentError,
    create_file_without_links,
    lora_relative_root,
    lora_root,
    open_directory_without_links,
    open_regular_file_without_links,
    stored_file_key,
)
from songmaker_cli.constants import MODEL_AVAILABLE_MODES, USER_LORA_TRAINING_TMP_DIRNAME

if TYPE_CHECKING:
    from songmaker_cli.object_store import ObjectStore

log = logging.getLogger(__name__)

LORA_ADAPTER_DESCRIPTION: Final = "LoRA adapter"
_COMPLETED_TRAINING_MODE_FILENAME: Final = "training_tmp.model_mode"


class CompletedLoraTrainingModeRecord(BaseModel):
    job_id: str
    model_mode: str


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


def remove_left_training_output(tmp_output: Path) -> None:
    """Remove the training output an earlier run left; a link in its place is refused."""
    if tmp_output.is_symlink():
        raise NotADirectoryComponentError(is_link=True)
    if tmp_output.exists():
        shutil.rmtree(tmp_output)


def _part_name(job_id: str) -> str:
    return f"{job_id}.part"


@contextmanager
def new_adapter_part(audio_dir: Path, voice_root: PurePosixPath, job_id: str) -> Iterator[BinaryIO]:
    """The file a job's fetched adapter is written to, in a `training_tmp` made new for it.

    The GPU worker may write the voice's directory: no link is followed and no existing name
    is opened.
    """
    remove_left_training_output(audio_dir / voice_root / USER_LORA_TRAINING_TMP_DIRNAME)
    with ExitStack() as stack:
        voice = open_directory_without_links(stack, audio_dir, voice_root.parts, create=True)
        os.mkdir(USER_LORA_TRAINING_TMP_DIRNAME, dir_fd=voice)
        tmp_output = _open_tmp_output(stack, audio_dir, voice_root)
        descriptor = create_file_without_links(tmp_output, _part_name(job_id), 0o666)
        with os.fdopen(descriptor, "wb") as part:
            yield part


def _open_tmp_output(stack: ExitStack, audio_dir: Path, voice_root: PurePosixPath) -> int:
    parts = (*voice_root.parts, USER_LORA_TRAINING_TMP_DIRNAME)
    return open_directory_without_links(stack, audio_dir, parts, create=False)


def flush_to_disk(part: BinaryIO) -> None:
    part.flush()
    os.fsync(part.fileno())


def adopt_adapter_part(audio_dir: Path, voice_root: PurePosixPath, job_id: str) -> bool:
    """Give a job's fetched adapter its name in `training_tmp`.

    An empty part is no adapter, and neither is a link or anything else put in its place.
    """
    part = _part_name(job_id)
    with ExitStack() as stack:
        tmp_output = _open_tmp_output(stack, audio_dir, voice_root)
        found = os.stat(part, dir_fd=tmp_output, follow_symlinks=False)
        if not stat.S_ISREG(found.st_mode) or not found.st_size:
            return False
        os.rename(part, LOKR_WEIGHTS_FILENAME, src_dir_fd=tmp_output, dst_dir_fd=tmp_output)
    return True


def completed_training_mode_path(audio_dir: Path, user_id: str, lora_id: str) -> Path:
    return lora_root(audio_dir, user_id, lora_id) / _COMPLETED_TRAINING_MODE_FILENAME


def completed_training_mode_tmp_path(audio_dir: Path, user_id: str, lora_id: str) -> Path:
    path = completed_training_mode_path(audio_dir, user_id, lora_id)
    return path.with_name(f"{path.name}.new")


def record_completed_training_model_mode(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
    job_id: str,
    model_mode: str,
) -> None:
    """Record the model of the adapter a job is about to move into the voice.

    The temporary file is removed and made new: no link a GPU worker planted is followed.
    """
    name = completed_training_mode_path(audio_dir, user_id, lora_id).name
    temporary_name = completed_training_mode_tmp_path(audio_dir, user_id, lora_id).name
    record = CompletedLoraTrainingModeRecord(job_id=job_id, model_mode=model_mode)
    with ExitStack() as stack:
        voice = open_directory_without_links(
            stack, audio_dir, lora_relative_root(user_id, lora_id).parts, create=False,
        )

        def remove_temporary() -> None:
            with suppress(FileNotFoundError):
                os.unlink(temporary_name, dir_fd=voice)

        remove_temporary()
        try:
            descriptor = create_file_without_links(voice, temporary_name, 0o666)
            with os.fdopen(descriptor, "w", encoding="utf-8") as temporary:
                temporary.write(record.model_dump_json())
            os.replace(temporary_name, name, src_dir_fd=voice, dst_dir_fd=voice)
        finally:
            remove_temporary()


def read_completed_training_model_mode(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
) -> CompletedLoraTrainingModeRecord | None:
    """The record of the adapter a job moves into the voice, or None where there is none.

    A link or a named pipe in its place is refused, never followed or waited on. Below
    anything but a real directory there is none: music writes no record there.
    """
    name = completed_training_mode_path(audio_dir, user_id, lora_id).name
    relative_path = lora_relative_root(user_id, lora_id) / name
    try:
        with open_regular_file_without_links(audio_dir, relative_path.as_posix()) as source:
            content = source.read()
    except (FileNotFoundError, NotADirectoryComponentError):
        return None
    try:
        record = CompletedLoraTrainingModeRecord.model_validate_json(content)
    except ValidationError:
        # The content stays out of the chain: it reaches the log with the traceback.
        raise ValueError("Completed LoRA training mode record is invalid") from None
    if record.model_mode not in MODEL_AVAILABLE_MODES:
        raise ValueError("Completed LoRA training recorded an unknown model mode")
    return record


def clear_completed_training_model_mode(
    audio_dir: Path,
    user_id: str,
    lora_id: str,
) -> None:
    try:
        completed_training_mode_path(audio_dir, user_id, lora_id).unlink(missing_ok=True)
    except OSError:
        log.exception("lora_training_mode_record.remove_failed")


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
