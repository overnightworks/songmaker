"""Generation lifecycle API endpoints: generate, repaint, cover, score, share, delete."""

from __future__ import annotations

import logging
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Final

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import ObjectDeletedError
from webauth.ports import AuthenticatedUser

from songmaker_cli.acestep_state import read_worker_state, worker_is_online
from songmaker_cli.agent.mcp import Exclusion, ToolEffect, agent_tool, exclude_route
from songmaker_cli.api_helpers import (
    check_generation_access,
    check_generations_access,
    check_lora_ready_for_generation,
    check_own_generation_access,
    check_song_access,
    create_job_with_rate_limit,
    generation_not_found,
    vanished_take_is_not_found,
    version_not_found,
)
from songmaker_cli.api_models import (
    BulkDeleteRequest,
    BulkDeleteResponse,
    CoverRequest,
    CoverTaskParams,
    GenerateRequest,
    GenerationResponse,
    GenerationUnavailableResponse,
    JobResponse,
    LastFailedGenerationResponse,
    RepaintRequest,
    RepaintTaskParams,
    ScoreRequest,
    ShareResponse,
    StatusResponse,
    TakeEvidenceResponse,
)
from songmaker_cli.api_models.songs import ShareKind, public_share_url
from songmaker_cli.app_context import AppContext, get_app_context, get_db_session
from songmaker_cli.auth_dependencies import get_current_user
from songmaker_cli.constants import (
    MODEL_AVAILABLE_MODES,
    AuditAction,
    ResourceType,
)
from songmaker_cli.db.models import Generation, Job, Version
from songmaker_cli.db.queries.auth import record_audit
from songmaker_cli.db.queries.generations import (
    ArchivedTakeError,
    bulk_delete_generations,
    delete_generation,
    disable_generation_sharing,
    enable_generation_sharing,
    measure_generation_audio_duration,
)
from songmaker_cli.db.queries.jobs import (
    JobStatusUpdate,
    get_active_generate_job_for_song,
    get_last_generate_job_for_song,
    get_queue_position,
    update_job_status,
)
from songmaker_cli.db.queries.settings import list_active_models
from songmaker_cli.db.queries.take_evidence import latest_take_evidence, record_anchor
from songmaker_cli.generation_params import BaseGenerationParams
from songmaker_cli.job_payloads import GeneratePayload, ScorePayload
from songmaker_cli.job_queue import JobQueue, publish_queue_wake
from songmaker_cli.job_types import JobStatus, JobType, WorkerLivenessSignal
from songmaker_cli.jobs.generation_failure import (
    generation_failure,
    is_visible_generation_failure,
)
from songmaker_cli.reference_audio import commit_unused_stamps
from songmaker_cli.refusals import Refusal
from songmaker_cli.scheduler import NO_ONLINE_ACESTEP_WORKERS_DETAIL, NoCapacityError
from songmaker_cli.stored_files import delete_take_files, take_file_chunks
from songmaker_cli.take_evidence import check_take, stored_stem, take_anchor, take_file_suffix
from songmaker_cli.timestamps import utcnow
from songmaker_cli.words import SOURCE_LANGUAGE, text
from songmaker_cli.worker_liveness import WorkerLiveness, read_kind_roster, worker_kind_liveness

log = logging.getLogger(__name__)

router = APIRouter()

WORKER_NOT_RUNNING_DETAIL: Final = "Worker not running"
_GENERATE_DESCRIPTION: Final = (
    "Queue music generation for one of the person's own songs, using the song's latest "
    "version, or the version named by version_id. The version needs lyrics and a style "
    "prompt. model is one of: " + ", ".join(sorted(MODEL_AVAILABLE_MODES)) + ". count is "
    "how many takes to render. Jobs wait in one shared GPU queue and the "
    "person's generation limit applies; the answer names the queued job."
)


_ACTIVE_GENERATION_DESCRIPTION: Final = (
    "The generation job of one of the person's own songs that is waiting or running, with "
    "its status, progress and queue position. The answer is null when no job is active: "
    "then the takes are finished, or the job failed, which get_last_failed_generation tells."
)

_LAST_FAILED_GENERATION_DESCRIPTION: Final = (
    "The latest failed generation job of one of the person's own songs, with its error. "
    "The job is null when the last attempt did not fail, or when a newer attempt has "
    "superseded the failure; a partial result with saved takes is returned with them."
)


def _check_model_active(session: Session, model: str) -> str:
    """Return the stored id of the active model the request names."""
    active_ids = {m.id: m.id for m in list_active_models(session)}
    if model not in active_ids:
        raise Refusal(400, "modelRefusal.unavailable", model=model)
    return active_ids[model]


def _check_version_lora_ready(
    session: Session, version, user: AuthenticatedUser,
) -> None:
    params_dict = version.generation_params or {}
    try:
        params = BaseGenerationParams.model_validate(params_dict)
    except Exception:
        return
    check_lora_ready_for_generation(session, params.user_lora_id, user)


async def _has_online_acestep_worker(session: Session, redis: AsyncRedis) -> bool:
    from songmaker_cli.db.queries.workers import list_worker_identities

    for w in list_worker_identities(session):
        if worker_is_online(await read_worker_state(redis, w.id)):
            return True
    return False


def _resolve_source_wav(audio_dir: Path, gen: Generation) -> tuple[Path, str]:
    """The take's wav and its name under ``audio_dir``, converting the mp3 once.

    It writes nothing to the database: the caller records the name after its lock.
    """
    if gen.wav_path:
        wav = audio_dir / gen.wav_path
        if wav.exists():
            return wav, gen.wav_path

    mp3 = audio_dir / gen.mp3_path
    if not mp3.exists():
        raise Refusal(400, "generationRefusal.sourceNoAudio")

    wav = mp3.with_suffix(".wav")
    if not wav.exists():
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg is None:
            raise Refusal(503, "generationRefusal.ffmpegMissing")
        try:
            subprocess.run(  # noqa: S603 - ffmpeg argv without a shell and both paths lie under audio_dir so none starts with a dash
                [ffmpeg, "-y", "-i", str(mp3), str(wav)],
                check=True, capture_output=True,
            )
        except FileNotFoundError as exc:
            raise Refusal(503, "generationRefusal.ffmpegMissing") from exc
        except subprocess.CalledProcessError as exc:
            raise Refusal(500, "generationRefusal.wavConversionFailed") from exc

    return wav, str(wav.relative_to(audio_dir))


def _generation_version_or_error(gen: Generation, version_id: str | None) -> Version:
    if version_id:
        version = next((v for v in gen.song.versions if v.id == version_id), None)
        if not version:
            raise version_not_found()
    else:
        version = gen.version
    if not version:
        raise Refusal(400, "generationRefusal.noLinkedVersion")
    return version


# ── Generations ──────────────────────────────────────────────────────


_GET_TAKE_DESCRIPTION = (
    "Read one take of the person's own songs with its audio details, scores, rating and "
    "flags."
)


@router.get(
    "/generations/{gen_id}",
    description=_GET_TAKE_DESCRIPTION,
    openapi_extra=agent_tool(name="get_take", effect=ToolEffect.READ_ONLY),
)
def api_get_generation(
    gen_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> GenerationResponse:
    gen = check_generation_access(session, gen_id, user)
    measure_generation_audio_duration(session, ctx.audio_dir, gen)
    response = GenerationResponse.from_orm(gen)
    session.commit()
    return response


_TAKE_EVIDENCE_DESCRIPTION = (
    "Check one of the person's own takes against the record written when it was made. intact: "
    "its raw, master and MP3 files and its recipe still match. changed: the answer names the "
    "parts that no longer match. unrecorded: the take was made before records existed. The "
    "answer's anchor tells where the record stands in the day's public timestamp: unanchored "
    "(no day holds it yet), pending (the day is stamped at calendars, not yet in a Bitcoin "
    "block) or complete (the day's proof holds a Bitcoin attestation, whose lowest block "
    "height is the calendar's claim songmaker has not checked). It carries the day, the "
    "record document and a detached OpenTimestamps proof of it in base64; save both as files "
    "and run `ots verify` against the document to check the proof and, with a Bitcoin node, "
    "the block."
)


@router.get(
    "/generations/{gen_id}/evidence",
    description=_TAKE_EVIDENCE_DESCRIPTION,
    openapi_extra=agent_tool(name="get_take_evidence", effect=ToolEffect.READ_ONLY),
    responses={404: {"description": "Generation does not exist"}},
)
def api_get_take_evidence(
    gen_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> TakeEvidenceResponse:
    gen = check_own_generation_access(session, gen_id, user)
    stem = stored_stem(gen.mp3_path)
    record = latest_take_evidence(session, gen.id)
    verdict = check_take(record, lambda part: take_file_chunks(ctx, stem + take_file_suffix(part)))
    anchor = take_anchor(record, None if record is None else record_anchor(session, record.id))
    return TakeEvidenceResponse.from_orm(replace(verdict, anchor=anchor))


@router.delete(
    "/generations/{gen_id}",
    responses={404: {"description": "Generation does not exist"}},
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
def api_delete_generation(
    gen_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> StatusResponse:
    gen = check_generation_access(session, gen_id, user)
    candidates = {gen.reference_recording_id} if gen.reference_recording_id else set()
    with vanished_take_is_not_found():
        paths = delete_generation(session, gen_id)
    record_audit(session, user.id, AuditAction.DELETE, ResourceType.GENERATION, gen_id)
    session.commit()
    commit_unused_stamps(session, candidates)
    delete_take_files(ctx.audio_dir, paths, store=ctx.object_store)
    return StatusResponse()


@router.post(
    "/generations/bulk-delete",
    responses={404: {"description": "One or more generations do not exist"}},
    openapi_extra=exclude_route(Exclusion.BULK_DELETION),
)
def api_bulk_delete_generations(
    req: BulkDeleteRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> BulkDeleteResponse:
    if not req.generation_ids:
        return BulkDeleteResponse(deleted=0)
    deduplicated_ids = list(set(req.generation_ids))
    generations = check_generations_access(session, deduplicated_ids, user)
    candidates = {
        take.reference_recording_id for take in generations if take.reference_recording_id
    }
    deletion = bulk_delete_generations(session, generations)
    for gen_id in deletion.deleted_ids:
        record_audit(session, user.id, AuditAction.DELETE, ResourceType.GENERATION, gen_id)
    session.commit()
    commit_unused_stamps(session, candidates)
    delete_take_files(ctx.audio_dir, deletion.paths, store=ctx.object_store)
    return BulkDeleteResponse(deleted=len(deletion.deleted_ids))


# ── Generation + Scoring ─────────────────────────────────────────────


@router.post(
    "/songs/{song_id}/generate",
    description=_GENERATE_DESCRIPTION,
    openapi_extra=agent_tool(name="generate_song", effect=ToolEffect.SIDE_EFFECTING),
    response_model=JobResponse,
    responses={
        400: {"description": "Generation request is invalid"},
        404: {"description": "Version does not exist"},
        503: {"description": "Generation worker or job queue is unavailable"},
    },
)
async def api_generate_song(
    song_id: str,
    req: GenerateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> JobResponse | JSONResponse:
    song = check_song_access(session, song_id, user)
    if req.version_id:
        version = next((v for v in song.versions if v.id == req.version_id), None)
        if not version:
            raise version_not_found()
    else:
        version = song.latest_version
    if not version or not version.lyrics or not version.prompt:
        raise Refusal(400, "generationRefusal.needsLyricsAndPrompt")

    active_model_id = _check_model_active(session, req.model)
    _check_version_lora_ready(session, version, user)

    shortfall = await _capacity_shortfall(session, ctx)
    job = await create_job_with_rate_limit(
        session, user, JobType.GENERATE, song_id=song_id, version_id=version.id,
        payload=GeneratePayload(
            song_id=song_id, version_id=version.id, count=req.count, user_id=user.id,
            seed=req.seed, target_model=req.model, task_params=None,
        ),
        redis=ctx.redis, owner_leases=ctx.owner_leases, kind_leases=ctx.kind_leases,
    )
    record_audit(
        session, user.id, AuditAction.GENERATE, ResourceType.SONG,
        song_id, f"count={req.count}",
    )
    log.info(
        "generation.enqueued",
        extra={
            "song_id": song.id,
            "take_count": req.count,
            "job_id": job.id,
            "model_id": active_model_id,
        },
    )
    return await _finish_music_admission(session, ctx, job, shortfall)


@router.get(
    "/songs/{song_id}/active-generation",
    description=_ACTIVE_GENERATION_DESCRIPTION,
    openapi_extra=agent_tool(name="get_active_generation", effect=ToolEffect.READ_ONLY),
)
def api_active_generation(
    song_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> JobResponse | None:
    check_song_access(session, song_id, user)
    job = get_active_generate_job_for_song(session, song_id)
    if job is None:
        return None
    return JobResponse.from_orm(job, queue_position=get_queue_position(session, job))


@router.get(
    "/songs/{song_id}/last-failed-generation",
    description=_LAST_FAILED_GENERATION_DESCRIPTION,
    openapi_extra=agent_tool(name="get_last_failed_generation", effect=ToolEffect.READ_ONLY),
)
def api_last_failed_generation(
    song_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> LastFailedGenerationResponse:
    """Recover the latest FAILED or typed OOM PARTIAL job after reload.

    Any newer attempt supersedes the failure. Only an unarchived take
    created strictly after completion hides it; the job's own saved takes
    remain available alongside its partial result. Historical jobs without
    a completion timestamp are not recoverable.
    """
    song = check_song_access(session, song_id, user)
    job = get_last_generate_job_for_song(session, song_id)
    if job is None or job.completed_at is None or not (
        job.status == JobStatus.FAILED
        or (job.status == JobStatus.PARTIAL and is_visible_generation_failure(job.error_type))
    ):
        return LastFailedGenerationResponse(job=None)
    newest_take = next((g for g in song.generations if not g.is_archived), None)
    if (
        newest_take is not None
        and newest_take.created_at > job.completed_at
    ):
        return LastFailedGenerationResponse(job=None)
    return LastFailedGenerationResponse(job=JobResponse.from_orm(job))


def _repaint_task(
    req: RepaintRequest, gen_id: str, source_wav: Path, lyrics: str, prompt: str,
) -> RepaintTaskParams:
    return RepaintTaskParams(
        src_wav_path=str(source_wav),
        src_generation_id=gen_id,
        repainting_start=req.repainting_start,
        repainting_end=req.repainting_end,
        lyrics=lyrics,
        prompt=prompt,
        repaint_mode=req.repaint_mode,
        repaint_strength=req.repaint_strength,
        repaint_latent_crossfade_frames=req.repaint_latent_crossfade_frames,
        repaint_wav_crossfade_sec=req.repaint_wav_crossfade_sec,
    )


_REPAINT_TAKE_DESCRIPTION = (
    "Queue a job that repaints a time span of one of the person's own takes as a new take. "
    "Counts against the generation limit."
)


@router.post(
    "/generations/{gen_id}/repaint",
    description=_REPAINT_TAKE_DESCRIPTION,
    openapi_extra=agent_tool(name="repaint_take", effect=ToolEffect.SIDE_EFFECTING),
    response_model=JobResponse,
    responses={
        400: {"description": "Repaint request or source audio is invalid"},
        404: {"description": "Version does not exist"},
        500: {"description": "Source audio conversion failed"},
        503: {"description": "Generation worker or job queue is unavailable"},
    },
)
async def api_repaint_generation(
    gen_id: str,
    req: RepaintRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> JobResponse | JSONResponse:
    gen = check_generation_access(session, gen_id, user)
    song = gen.song
    version = _generation_version_or_error(gen, req.version_id)

    if req.repainting_start >= req.repainting_end:
        raise Refusal(400, "generationRefusal.repaintRange")

    _check_model_active(session, req.model)
    _check_version_lora_ready(session, version, user)

    wav_path, wav_name = _resolve_source_wav(ctx.audio_dir, gen)
    lyrics = req.lyrics if req.lyrics is not None else version.lyrics
    prompt = req.prompt if req.prompt is not None else version.prompt

    repaint_task = _repaint_task(req, gen_id, wav_path, lyrics, prompt)
    shortfall = await _capacity_shortfall(session, ctx)
    job = await create_job_with_rate_limit(
        session, user, JobType.GENERATE, song_id=song.id, version_id=version.id,
        payload=GeneratePayload(
            song_id=song.id, version_id=version.id, count=req.count, user_id=user.id,
            seed=req.seed, target_model=req.model, task_params=repaint_task,
        ),
        redis=ctx.redis, owner_leases=ctx.owner_leases, kind_leases=ctx.kind_leases,
    )
    gen.wav_path = wav_name
    record_audit(
        session, user.id, AuditAction.REPAINT, ResourceType.GENERATION, gen_id,
        f"range={req.repainting_start:.2f}-{req.repainting_end:.2f}",
    )
    log.info("repaint_job.enqueued", extra={"job_id": job.id})
    return await _finish_music_admission(session, ctx, job, shortfall)


_COVER_TAKE_DESCRIPTION = (
    "Queue a job that makes a new take as a cover of one of the person's own takes. Counts "
    "against the generation limit."
)


@router.post(
    "/generations/{gen_id}/cover",
    description=_COVER_TAKE_DESCRIPTION,
    openapi_extra=agent_tool(name="cover_take", effect=ToolEffect.SIDE_EFFECTING),
    response_model=JobResponse,
    responses={
        400: {"description": "Cover request or source audio is invalid"},
        404: {"description": "Version does not exist"},
        500: {"description": "Source audio conversion failed"},
        503: {"description": "Generation worker or job queue is unavailable"},
    },
)
async def api_cover_generation(
    gen_id: str,
    req: CoverRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> JobResponse | JSONResponse:
    gen = check_generation_access(session, gen_id, user)
    song = gen.song

    version = _generation_version_or_error(gen, req.version_id)

    _check_model_active(session, req.model)
    _check_version_lora_ready(session, version, user)

    wav_path, wav_name = _resolve_source_wav(ctx.audio_dir, gen)

    lyrics = req.lyrics if req.lyrics is not None else version.lyrics
    prompt = req.prompt if req.prompt is not None else version.prompt

    cover_task = CoverTaskParams(
        src_wav_path=str(wav_path),
        src_generation_id=gen_id,
        audio_cover_strength=req.audio_cover_strength,
        lyrics=lyrics,
        prompt=prompt,
        cover_noise_strength=req.cover_noise_strength,
    )
    shortfall = await _capacity_shortfall(session, ctx)
    job = await create_job_with_rate_limit(
        session, user, JobType.GENERATE, song_id=song.id, version_id=version.id,
        payload=GeneratePayload(
            song_id=song.id, version_id=version.id, count=req.count, user_id=user.id,
            seed=req.seed, target_model=req.model, task_params=cover_task,
        ),
        redis=ctx.redis, owner_leases=ctx.owner_leases, kind_leases=ctx.kind_leases,
    )
    gen.wav_path = wav_name
    record_audit(
        session, user.id, AuditAction.COVER, ResourceType.GENERATION, gen_id,
        f"strength={req.audio_cover_strength:.2f}",
    )
    log.info("cover_job.enqueued", extra={"job_id": job.id})
    return await _finish_music_admission(session, ctx, job, shortfall)


_SCORE_TAKE_DESCRIPTION = (
    "Queue a job that scores one of the person's own takes. Counts against the scoring "
    "limit."
)


@router.post(
    "/generations/{gen_id}/score",
    description=_SCORE_TAKE_DESCRIPTION,
    openapi_extra=agent_tool(name="score_take", effect=ToolEffect.SIDE_EFFECTING),
    responses={503: {"description": "Scoring worker or job queue is unavailable"}},
)
async def api_score_generation(
    gen_id: str,
    req: ScoreRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> JobResponse:
    take = check_generation_access(session, gen_id, user)

    # Before the row exists: once committed, the row is the queue entry and a live scoring
    # worker may claim it at once, so a refusal after the commit would fail a running job.
    if not await _worker_kind_is_up(ctx, WorkerLivenessSignal.SCORING):
        raise Refusal(503, "generationRefusal.workerNotRunning")
    job = await create_job_with_rate_limit(
        session, user, JobType.SCORE, take.song_id,
        payload=ScorePayload(gen_id=gen_id, scorers=req.scorers),
        redis=ctx.redis, owner_leases=ctx.owner_leases, kind_leases=ctx.kind_leases,
    )
    record_audit(session, user.id, AuditAction.SCORE, ResourceType.GENERATION, gen_id)
    session.commit()

    await publish_queue_wake(ctx.wake_channel, JobQueue.SCORE)

    return JobResponse.from_orm(job, queue_position=get_queue_position(session, job))


@router.post(
    "/generations/{gen_id}/share",
    responses={
        404: {"description": "Generation does not exist"},
        409: {"description": text(SOURCE_LANGUAGE, "takeRefusal.archived")},
    },
    openapi_extra=exclude_route(Exclusion.SHARING),
)
def api_share_generation(
    gen_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> ShareResponse:
    check_generation_access(session, gen_id, user)
    try:
        gen = enable_generation_sharing(session, gen_id)
    except ValueError:
        raise generation_not_found()
    except ArchivedTakeError:
        raise Refusal(409, "takeRefusal.archived")
    record_audit(session, user.id, AuditAction.SHARE, ResourceType.GENERATION, gen_id)
    share_url = public_share_url(ShareKind.GENERATION, gen.share_slug)
    session.commit()
    try:
        share_slug = gen.share_slug
    except ObjectDeletedError as exc:
        raise generation_not_found() from exc
    return ShareResponse(share_url=share_url, share_slug=share_slug)


_UNSHARE_TAKE_DESCRIPTION = (
    "End the share of one of the person's own takes. "
    "Its public link stops working for good, and sharing the take again makes a new link."
)


@router.delete(
    "/generations/{gen_id}/share",
    description=_UNSHARE_TAKE_DESCRIPTION,
    openapi_extra=agent_tool(name="unshare_take", effect=ToolEffect.SIDE_EFFECTING),
    responses={404: {"description": "Generation does not exist"}},
)
def api_unshare_generation(
    gen_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> StatusResponse:
    check_generation_access(session, gen_id, user)
    with vanished_take_is_not_found():
        disable_generation_sharing(session, gen_id)
    record_audit(session, user.id, AuditAction.UNSHARE, ResourceType.GENERATION, gen_id)
    session.commit()
    return StatusResponse()


async def _worker_kind_is_up(ctx: AppContext, kind: WorkerLivenessSignal) -> bool:
    """Whether the kind's signal is alive: a live lease holder, or a restart inside its grace."""
    roster = await read_kind_roster(kind, ctx.kind_leases[kind])
    return worker_kind_liveness(ctx.redis, kind, roster, now=utcnow()) is WorkerLiveness.ALIVE


async def _capacity_shortfall(session: Session, ctx: AppContext) -> NoCapacityError | None:
    """What keeps a generation from running now, or none.

    It is read before the job's row exists: a committed row is claimable at once.
    """
    if not await _worker_kind_is_up(ctx, WorkerLivenessSignal.MUSIC):
        return NoCapacityError(WORKER_NOT_RUNNING_DETAIL)
    if not await _has_online_acestep_worker(session, ctx.async_redis):
        return NoCapacityError(NO_ONLINE_ACESTEP_WORKERS_DETAIL)
    return None


async def _finish_music_admission(
    session: Session, ctx: AppContext, job: Job, shortfall: NoCapacityError | None,
) -> JobResponse | JSONResponse:
    """End a music job's admission: commit or fail it with 503, else wake the queue and answer."""
    rejection = _commit_job_or_fail_it(session, job, shortfall)
    if rejection is not None:
        return rejection
    await publish_queue_wake(ctx.wake_channel, JobQueue.MUSIC)
    return JobResponse.from_orm(job, queue_position=get_queue_position(session, job))


def _commit_job_or_fail_it(
    session: Session, job: Job, shortfall: NoCapacityError | None,
) -> JSONResponse | None:
    """Commit the job's row; one that nothing can run commits failed and is answered with 503.

    The failure is written before the commit, so no worker ever claims the row.
    """
    if shortfall is None:
        session.commit()
        return None
    failure = generation_failure(shortfall, job.id)
    update_job_status(
        session, job.id,
        JobStatusUpdate(
            JobStatus.FAILED, error_message=failure.message, error_type=failure.error_type,
        ),
    )
    session.commit()
    response = GenerationUnavailableResponse(
        detail=failure.message.sentence(),
        message=failure.message,
        error_type=failure.error_type,
        job_id=job.id,
    )
    return JSONResponse(status_code=503, content=response.model_dump())
