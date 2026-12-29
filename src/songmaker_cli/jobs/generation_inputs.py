"""Which files below the audio root a generation's takes read, and how each is opened.

A file is named relative to the audio root, and no link is followed on the way to it. Each is
opened once while the job's context is built, so a missing one fails the job before a model is
loaded, and again when a take needs it.
"""

from __future__ import annotations

import copy
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from io import BufferedReader
from pathlib import Path, PurePosixPath

from sqlalchemy.orm import Session, sessionmaker

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME
from songmaker_acestep_engine.models import InputRole, InputSuffix
from songmaker_cli.audio_paths import AudioPathRejectedError, open_regular_file_without_links
from songmaker_cli.constants import LoraStatus
from songmaker_cli.db.queries.loras import get_user_lora
from songmaker_cli.generation_params import BaseGenerationParams
from songmaker_cli.reference_audio import ReferenceAudioRejected, resolve_linked_reference_audio
from songmaker_cli.scheduler import WorkerTaskFailed
from songmaker_cli.worker_transfer import InputFile

from ._runtime import REFERENCE_AUDIO_NOT_FOUND, USER_LORA_UNAVAILABLE, GenerationSetupError


@dataclass(frozen=True)
class GenerationInputs:
    """A generation's files, each named relative to the audio root."""

    sent: Mapping[InputRole, str] = field(default_factory=dict)
    """What the GPU worker reads, by the role it plays there."""
    splice_source: str | None = None
    """What a repaint splices back around its window."""

    def for_worker(self, audio_dir: Path) -> dict[InputRole, InputFile]:
        return {
            role: InputFile(
                open=partial(open_for_take, audio_dir, name),
                suffix=InputSuffix(PurePosixPath(name).suffix.lower()),
            )
            for role, name in self.sent.items()
        }


def open_for_take(audio_dir: Path, name: str) -> BufferedReader:
    """A file the context opened before; one that cannot be opened now fails the take."""
    try:
        return open_regular_file_without_links(audio_dir, name)
    except (AudioPathRejectedError, OSError) as exc:
        raise WorkerTaskFailed("A generation input can no longer be opened") from exc


def linked_inputs(
    db_factory: sessionmaker[Session],
    audio_dir: Path,
    user_id: str,
    reference_recording_id: str | None,
    base_params: BaseGenerationParams,
    model_mode: str,
) -> GenerationInputs:
    """The version's reference and the adapter of the voice it sings with, both the person's."""
    sent: dict[InputRole, str] = {}
    try:
        reference = resolve_linked_reference_audio(
            db_factory, audio_dir, user_id, reference_recording_id,
        )
        if reference is not None:
            _open_once(audio_dir, reference)
            sent[InputRole.REFERENCE] = reference
    except (ReferenceAudioRejected, AudioPathRejectedError, OSError) as exc:
        raise GenerationSetupError(REFERENCE_AUDIO_NOT_FOUND) from exc
    adapter = voice_adapter(db_factory, base_params, user_id, model_mode)
    if adapter is not None:
        try:
            _open_once(audio_dir, adapter)
        except (AudioPathRejectedError, OSError) as exc:
            raise WorkerTaskFailed("The voice's adapter cannot be opened") from exc
        sent[InputRole.ADAPTER] = adapter
    return GenerationInputs(sent)


def voice_adapter(
    db_factory: sessionmaker[Session],
    base_params: BaseGenerationParams,
    user_id: str,
    model_mode: str,
) -> str | None:
    """The adapter file of the chosen voice, or none; the voice must be ready and the person's."""
    user_lora_id = base_params.user_lora_id
    if not user_lora_id:
        return None
    with db_factory() as session:
        lora = get_user_lora(session, user_lora_id, include_deleted_rows=True)
        if (
            lora is None
            or lora.user_id != user_id
            or lora.deleted_at is not None
            or lora.status != LoraStatus.READY
            or not lora.storage_path
            or lora.model_mode != model_mode
        ):
            raise GenerationSetupError(USER_LORA_UNAVAILABLE)
        return (PurePosixPath(lora.storage_path) / LOKR_WEIGHTS_FILENAME).as_posix()


def with_source(inputs: GenerationInputs, audio_dir: Path, src_wav_path: str) -> GenerationInputs:
    """``inputs`` with the take a repaint or a cover works on."""
    name = _name_below(audio_dir, src_wav_path)
    _open_once(audio_dir, name)
    return copy.replace(inputs, sent={**inputs.sent, InputRole.SOURCE: name})


def with_repaint_source(
    inputs: GenerationInputs, audio_dir: Path, src_wav_path: str,
) -> GenerationInputs:
    """``with_source``, splicing back the take's raw wav, else its wav."""
    inputs = with_source(inputs, audio_dir, src_wav_path)
    source = inputs.sent[InputRole.SOURCE]
    raw_wav = PurePosixPath(source).with_suffix(".raw.wav").as_posix()
    try:
        _open_once(audio_dir, raw_wav)
    except FileNotFoundError:
        raw_wav = source
    return replace(inputs, splice_source=raw_wav)


def _name_below(audio_dir: Path, path: str) -> str:
    """``path`` relative to the audio root by name alone: nothing on disk is resolved."""
    try:
        return Path(os.path.abspath(path)).relative_to(os.path.abspath(audio_dir)).as_posix()
    except ValueError:
        raise AudioPathRejectedError("source take lies outside the audio root") from None


def _open_once(audio_dir: Path, name: str) -> None:
    open_regular_file_without_links(audio_dir, name).close()
