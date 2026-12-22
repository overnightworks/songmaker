"""Saving a take: its row, its evidence record and the files they name, in one commit."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from sqlalchemy.orm import Session, sessionmaker

from songmaker_cli.api_models import EvidencePart, StoredGenerationParams
from songmaker_cli.config import audio_file_path
from songmaker_cli.db.queries.generations import all_generation_paths, create_generation
from songmaker_cli.db.queries.jobs import lock_active_job
from songmaker_cli.db.queries.reference_recordings import lock_and_mark_reference_used
from songmaker_cli.db.queries.resource_events import create_generation_created_event
from songmaker_cli.db.queries.take_evidence import add_take_evidence
from songmaker_cli.generation_params import BaseGenerationParams, stored_config_options
from songmaker_cli.take_evidence import (
    FILE_PARTS,
    EvidenceRecord,
    record_take_evidence,
    take_file_suffix,
)

from ._runtime import (
    REFERENCE_DELETED_DURING_TAKE,
    ReferenceDeletedDuringTake,
    write_if_active,
)

if TYPE_CHECKING:
    from .generation import GenerationContext

log = logging.getLogger(__name__)


def take_relative_names(user_id: str, generation_id: str) -> dict[EvidencePart, str]:
    """The stored names of the take's raw WAV, master WAV and MP3."""
    return {part: f"{user_id}/{generation_id}{take_file_suffix(part)}" for part in FILE_PARTS}


def take_file_paths(ctx: GenerationContext, generation_id: str) -> dict[EvidencePart, Path]:
    """Where the take's raw WAV, master WAV and MP3 are written."""
    return {
        part: audio_file_path(ctx.audio_dir, ctx.user_id, generation_id, take_file_suffix(part))
        for part in FILE_PARTS
    }


def persist_take(
    *,
    db_factory: sessionmaker[Session],
    ctx: GenerationContext,
    generation_id: str,
    write_files: Callable[[Mapping[EvidencePart, Path]], None],
    seed: int,
    cot_caption: str,
    cot_lyrics: str,
    delivered_batch_size: int | None,
    job_id: str,
) -> str | None:
    """Write the take's files, hash them and save its row with the record and the params it holds.

    A take that fails on the way leaves no file.
    """
    try:
        write_files(take_file_paths(ctx, generation_id))
        generation_params = stored_generation_params(
            ctx, cot_caption, cot_lyrics, delivered_batch_size,
        )
        evidence = evidence_of_take(
            ctx=ctx, generation_id=generation_id, seed=seed, generation_params=generation_params,
        )
    except BaseException:
        _discard_unsaved_take(db_factory, ctx, generation_id, job_id)
        raise
    return persist_generation_row(
        db_factory=db_factory,
        ctx=ctx,
        generation_id=generation_id,
        seed=seed,
        generation_params=generation_params,
        evidence=evidence,
        job_id=job_id,
    )


def evidence_of_take(
    *,
    ctx: GenerationContext,
    generation_id: str,
    seed: int,
    generation_params: dict,
) -> EvidenceRecord:
    """The evidence record of the take's written files and the recipe it was generated from."""
    files = take_file_paths(ctx, generation_id)
    recipe = {
        "seed": seed,
        "model_mode": ctx.model_name,
        "lyrics": ctx.ace_config.lyrics,
        "prompt": ctx.ace_config.prompt,
        "generation_params": generation_params,
        "src_generation_id": ctx.src_generation_id,
        "reference_recording_id": ctx.reference_recording_id,
    }
    return record_take_evidence(files, recipe)


def persist_generation_row(
    *,
    db_factory: sessionmaker[Session],
    ctx: GenerationContext,
    generation_id: str,
    seed: int,
    generation_params: dict,
    evidence: EvidenceRecord,
    job_id: str,
) -> str | None:
    relative_names = take_relative_names(ctx.user_id, generation_id)

    persisted_ids: list[str] = []

    def save(session: Session) -> None:
        _lock_reference_or_fail(session, ctx)
        generation = create_generation(
            session,
            song_id=ctx.song_id,
            version_id=ctx.version_id,
            mp3_path=relative_names[EvidencePart.MP3],
            seed=seed,
            generation_params=generation_params,
            wav_path=relative_names[EvidencePart.MASTER],
            model_mode=ctx.model_name,
            src_generation_id=ctx.src_generation_id,
            audio_dir=ctx.audio_dir,
            created_by=ctx.user_id,
            reference_recording_id=ctx.reference_recording_id,
        )
        add_take_evidence(session, generation_id=generation.id, **asdict(evidence))
        create_generation_created_event(
            session, user_id=ctx.user_id, song_id=ctx.song_id, generation_id=generation.id,
        )
        persisted_ids.append(generation.id)

    written = False
    try:
        written = write_if_active(db_factory, job_id, save)
    finally:
        if not written:
            _discard_unsaved_take(db_factory, ctx, generation_id, job_id)
    if not written:
        return None
    log.info("generation.persisted", extra={"generation_id": generation_id, "seed": seed})
    return persisted_ids[0]


def _discard_unsaved_take(
    db_factory: sessionmaker[Session], ctx: GenerationContext, generation_id: str, job_id: str,
) -> None:
    """Remove the files of a take that was not saved, unless a saved take names one of them.

    A commit that raised may have landed all the same. The save holds the job row's lock until
    its transaction ends, so a look under that lock sees whether it did; it runs in the save's
    own thread, so no later commit follows the look. The files stay when a take names them or
    the database cannot answer.
    """
    relative_names = take_relative_names(ctx.user_id, generation_id).values()
    logged = {"job_id": job_id, "generation_id": generation_id}
    try:
        with db_factory() as session:
            lock_active_job(session, job_id)  # locks the row whatever its status
            named_by_a_take = not all_generation_paths(session).isdisjoint(relative_names)
    except Exception:
        log.exception("unsaved_take.check_failed", extra=logged)
        return
    if named_by_a_take:
        log.warning("unsaved_take.files_kept", extra=logged)
        return
    cleanup_orphaned_files(ctx.audio_dir, *relative_names)


def _lock_reference_or_fail(session: Session, ctx: GenerationContext) -> None:
    """Hold the take's reference row until the take is saved; a row gone ends the job."""
    reference_id = ctx.reference_recording_id
    if reference_id is None:
        return
    if lock_and_mark_reference_used(session, ctx.user_id, reference_id) is None:
        raise ReferenceDeletedDuringTake(REFERENCE_DELETED_DURING_TAKE)


def extract_user_lora_id(base_params: object) -> str | None:
    if isinstance(base_params, BaseGenerationParams):
        return base_params.user_lora_id
    if isinstance(base_params, dict):
        try:
            return BaseGenerationParams.model_validate(base_params).user_lora_id
        except Exception:
            return None
    return None


def stored_generation_params(
    ctx: GenerationContext,
    cot_caption: str,
    cot_lyrics: str,
    delivered_batch_size: int | None,
) -> dict:
    config = ctx.ace_config
    stored = StoredGenerationParams(
        acestep_model=ctx.model_name,
        bpm=config.bpm,
        audio_duration=config.audio_duration,
        key_scale=ctx.meta.key_scale,
        guidance_scale=config.guidance_scale,
        inference_steps=config.inference_steps,
        shift=config.shift,
        lm_temperature=config.lm_temperature,
        infer_method=config.infer_method,
        thinking=config.thinking,
        **stored_config_options(config, delivered_batch_size),
        cot_caption=cot_caption or None,
        cot_lyrics=cot_lyrics or None,
        user_lora_id=extract_user_lora_id(ctx.base_params),
    )
    return stored.model_dump(exclude_none=True)


def cleanup_orphaned_files(audio_dir: Path, *rel_paths: str) -> None:
    for rel in rel_paths:
        path = audio_dir / rel
        try:
            if path.exists():
                path.unlink()
        except OSError:
            log.warning("orphaned_file.clean_failed", exc_info=True)
