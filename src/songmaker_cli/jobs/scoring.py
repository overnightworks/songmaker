"""Scoring job runner — runs the scorer subprocess and persists results."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from songmaker_cli import jobs
from songmaker_cli.db.queries.generations import (
    get_generation,
    save_scores,
    set_generation_transcript,
)
from songmaker_cli.db.queries.jobs import JOB_ERROR_TOOK_TOO_LONG
from songmaker_cli.job_types import JobStatus
from songmaker_cli.parser import SongMeta
from songmaker_cli.scoring.models import SongScores
from songmaker_cli.scoring.pipeline import PipelineConfig
from songmaker_cli.settings import get_settings
from songmaker_cli.words import message
from songmaker_cli.worker_liveness import JobOwner

from ._runtime import (
    job_is_terminal,
    log_job_stopped_terminal,
    sanitize_error,
    update_job,
    write_if_active,
)

log = logging.getLogger(__name__)



@dataclass(frozen=True)
class ScoringInput:
    mp3_path_rel: str
    meta: SongMeta


def run_scoring_job(
    job_id: str,
    gen_id: str,
    scorers: list[str] | None,
    *,
    db_factory: sessionmaker[Session],
    audio_dir: Path,
    owner: JobOwner,
    device: str = "cpu",
) -> None:
    """Run scoring in a background thread, updating DB status."""
    log.info(
        "scoring_job.started",
        extra={"job_id": job_id, "generation_id": gen_id, "scorers": scorers or "all"},
    )

    try:
        if job_is_terminal(db_factory, job_id):
            log_job_stopped_terminal(job_id)
            return

        update_job(db_factory, job_id, JobStatus.RUNNING, owner=owner)
        if job_is_terminal(db_factory, job_id):
            log_job_stopped_terminal(job_id)
            return

        scoring_input = load_scoring_input(db_factory, job_id, gen_id)
        if scoring_input is None:
            return
        mp3_full = audio_dir / scoring_input.mp3_path_rel

        if not mp3_full.exists():
            update_job(
                db_factory,
                job_id,
                JobStatus.FAILED,
                error_message=message["jobFailure.scoringAudioMissing"](),
                error_type="setup_error",
            )
            log.error("scoring_mp3.missing", extra={"job_id": job_id})
            return

        scorer = jobs.get_scorer_process()

        config = _pipeline_config(device)
        def _score_progress(completed: int, total: int, scorer_name: str) -> None:
            update_job(db_factory, job_id, JobStatus.RUNNING, progress=completed / total)

        if job_is_terminal(db_factory, job_id):
            log_job_stopped_terminal(job_id)
            return

        song_scores = scorer.score(
            mp3_full,
            meta=scoring_input.meta,
            scorers=scorers,
            config=config,
            job_id=job_id,
            on_progress=_score_progress,
        )
        if job_is_terminal(db_factory, job_id):
            log_job_stopped_terminal(job_id)
            return

        if not _persist_scores(db_factory, job_id, gen_id, song_scores):
            return

        _log_scored(job_id, song_scores)
        _finish_scoring_job(db_factory, job_id, scorer, song_scores)

    except TimeoutError as exc:
        log.exception("scoring_job.timed_out", extra={"job_id": job_id})
        update_job(
            db_factory,
            job_id,
            JobStatus.FAILED,
            error_message=sanitize_error(exc, job_id),
            error_type=JOB_ERROR_TOOK_TOO_LONG.error_type,
        )
    except Exception as exc:
        log.exception("scoring_job.failed", extra={"job_id": job_id})
        update_job(
            db_factory,
            job_id,
            JobStatus.FAILED,
            error_message=sanitize_error(exc, job_id),
            error_type="scoring_error",
        )


def _log_scored(job_id: str, song_scores: SongScores) -> None:
    log.info(
        "scoring_job.scored",
        extra={
            "job_id": job_id,
            "metric_count": len(song_scores.to_dict()),
            "outcome_summary": song_scores.outcome_summary(),
        },
    )


def _pipeline_config(device: str) -> PipelineConfig:
    settings = get_settings()
    return PipelineConfig(
        device=device,
        scorer_timeout=settings.scorer_timeout_seconds,
        text_accuracy_timeout=settings.text_accuracy_timeout_seconds,
        whisper_model_dir=settings.scoring_whisper_model_dir,
        audiobox_checkpoint=settings.scoring_audiobox_checkpoint,
    )


def load_scoring_input(
    db_factory: sessionmaker[Session],
    job_id: str,
    gen_id: str,
) -> ScoringInput | None:
    with db_factory() as session:
        gen = get_generation(session, gen_id)
        if not gen:
            update_job(
                db_factory,
                job_id,
                JobStatus.FAILED,
                error_message=message["jobFailure.scoringGenerationMissing"](),
                error_type="setup_error",
            )
            return None
        song = gen.song
        version = gen.version
        meta = _score_meta(song, version)
        return ScoringInput(mp3_path_rel=gen.mp3_path, meta=meta)


def _score_meta(song, version) -> SongMeta:
    meta_kwargs = {"title": song.title}
    if version:
        meta_kwargs.update(prompt=version.prompt, lyrics=version.lyrics, bpm=version.bpm)
    if song.vocal_language:
        meta_kwargs["vocal_language"] = song.vocal_language
    return SongMeta(**meta_kwargs)


def _persist_scores(
    db_factory: sessionmaker[Session],
    job_id: str,
    gen_id: str,
    song_scores: SongScores,
) -> bool:
    def save(session: Session) -> None:
        save_scores(
            session,
            gen_id,
            song_scores.to_dict(),
            refreshed_keys=song_scores.refreshed_output_keys(),
        )
        if text_accuracy := song_scores.text_accuracy:
            set_generation_transcript(
                session, gen_id, text_accuracy.transcript, text_accuracy.whisper_cues,
            )

    return write_if_active(db_factory, job_id, save)


def _finish_scoring_job(
    db_factory: sessionmaker[Session],
    job_id: str,
    scorer,
    song_scores: SongScores,
) -> None:
    if song_scores.any_child_scorer_timed_out:
        log.warning("scorer_child.recycled", extra={"job_id": job_id})
        scorer.recycle()
    update_job(db_factory, job_id, JobStatus.COMPLETED, progress=1.0)
