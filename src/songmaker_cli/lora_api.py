"""User LoRA API endpoints — CRUD for adapters + audio samples + training kickoff."""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from webauth.ports import AuthenticatedUser

from songmaker_cli.agent.mcp import Exclusion, ToolEffect, agent_tool, exclude_route
from songmaker_cli.api_helpers import (
    check_lora_access,
    check_lora_sample_access,
    check_own_generation_access,
    lock_lora_capacity,
    unique_lora_slug_under_capacity_lock,
    voice_sample_not_found,
)
from songmaker_cli.api_models import (
    OwnPlayableTakeListResponse,
    OwnPlayableTakeResponse,
    RefusalResponse,
    StatusResponse,
    UserLoraCreateRequest,
    UserLoraListResponse,
    UserLoraResponse,
    UserLoraSampleFromGenerationRequest,
    UserLoraSamplePatchRequest,
    UserLoraSampleResponse,
    UserLoraTrainRequest,
)
from songmaker_cli.api_models.settings import AvailableModelResponse
from songmaker_cli.app_context import AppContext, get_app_context, get_db_session
from songmaker_cli.audio_paths import canonical_audio_path, lora_relative_root
from songmaker_cli.auth_dependencies import get_current_user
from songmaker_cli.constants import (
    LORA_ACTIVE_STATUSES,
    MODEL_AVAILABLE_MODES,
    USER_LORA_AUDIO_EXTENSIONS,
    USER_LORA_MAX_SAMPLES,
    USER_LORA_MIN_SAMPLES_FOR_TRAINING,
    USER_LORA_SAMPLE_MAX_BYTES,
    USER_LORA_SAMPLES_DIRNAME,
    AuditAction,
    LoraStatus,
    ResourceType,
)
from songmaker_cli.db.queries.auth import record_audit
from songmaker_cli.db.queries.generations import list_own_playable_generations
from songmaker_cli.db.queries.jobs import (
    count_queued_lora_training_jobs,
    create_job,
)
from songmaker_cli.db.queries.loras import (
    add_user_lora_sample,
    count_active_user_loras,
    count_user_lora_samples,
    create_user_lora,
    delete_user_lora_sample,
    get_user_lora,
    get_user_lora_sample,
    last_trainings,
    list_user_loras_for_user,
    soft_delete_user_lora,
    update_user_lora,
    update_user_lora_sample,
)
from songmaker_cli.db.queries.settings import list_active_models
from songmaker_cli.db.queries.sharing import is_playable_take
from songmaker_cli.job_payloads import LoraTrainingPayload
from songmaker_cli.job_queue import JobQueue, publish_queue_wake
from songmaker_cli.job_types import JobType
from songmaker_cli.refusals import Refusal
from songmaker_cli.request_policies import API_CACHE_CONTROL
from songmaker_cli.settings import get_settings
from songmaker_cli.stored_files import (
    copy_take_file,
    delete_voice_sample_file,
    stored_audio_response,
    take_is_present,
)

if TYPE_CHECKING:
    from songmaker_cli.db.models import UserLora, UserLoraSample

router = APIRouter()


def _sample_relative_path(user_id: str, lora_id: str, sample_id: str, suffix: str) -> str:
    return (
        lora_relative_root(user_id, lora_id)
        / USER_LORA_SAMPLES_DIRNAME
        / f"{sample_id}{suffix}"
    ).as_posix()


def _sample_of_voice(
    session: Session, lora_id: str, sample_id: str, user: AuthenticatedUser,
) -> UserLoraSample:
    """The owner's sample, only under the address of its own voice."""
    sample = check_lora_sample_access(get_user_lora_sample(session, sample_id), user)
    if sample.user_lora_id != lora_id:
        raise voice_sample_not_found()
    return sample


def _upload_size(upload: UploadFile) -> int:
    upload.file.seek(0, os.SEEK_END)
    size = upload.file.tell()
    upload.file.seek(0)
    return size


def _reject_if_active_or_deleted(lora) -> None:
    if lora.deleted_at is not None:
        raise Refusal(409, "voiceRefusal.deleted")
    if lora.status in LORA_ACTIVE_STATUSES:
        raise Refusal(409, "voiceRefusal.modifyDuringTraining")


def _lora_responses(session: Session, loras: list[UserLora]) -> list[UserLoraResponse]:
    trainings = last_trainings(session, loras)
    return [
        UserLoraResponse.from_orm(lora, last_training=trainings.get(lora.id))
        for lora in loras
    ]


def _voice_models(session: Session) -> list[AvailableModelResponse]:
    """Every offered model, switched on or not."""
    switched_on = {model.id for model in list_active_models(session)}
    return [
        AvailableModelResponse(id=mode, is_active=mode in switched_on)
        for mode in MODEL_AVAILABLE_MODES
    ]


_CREATE_LORA_DESCRIPTION = (
    "Create a LoRA owned by the person, to be filled with samples and trained."
)


@router.post(
    "/loras",
    description=_CREATE_LORA_DESCRIPTION,
    openapi_extra=agent_tool(name="create_lora", effect=ToolEffect.SIDE_EFFECTING),
    responses={
        409: {"description": "LoRA capacity is unavailable", "model": RefusalResponse},
        422: {"description": "LoRA request is invalid"},
    },
)
def api_create_lora(
    data: UserLoraCreateRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> UserLoraResponse:
    name = data.name.strip()
    if not name:
        raise Refusal(422, "voiceRefusal.nameRequired")
    lock_lora_capacity(session)
    max_user_loras = get_settings().max_user_loras
    if count_active_user_loras(session, user.id) >= max_user_loras:
        session.rollback()
        raise Refusal(409, "voiceRefusal.limit", limit=str(max_user_loras))

    slug = unique_lora_slug_under_capacity_lock(session, user.id, name)
    try:
        lora = create_user_lora(session, user.id, name, slug)
        record_audit(session, user.id, AuditAction.CREATE, ResourceType.LORA, lora.id)
        session.commit()
    except IntegrityError:
        session.rollback()
        raise Refusal(409, "voiceRefusal.slugConflict", name=name)
    return UserLoraResponse.from_orm(lora)


_LIST_LORAS_DESCRIPTION = (
    "List the person's own LoRAs with their status and samples; include_deleted also lists "
    "removed ones. models is what a voice can be trained for, switched on or off, not what "
    "to generate with (list_models)."
)


@router.get(
    "/loras",
    description=_LIST_LORAS_DESCRIPTION,
    openapi_extra=agent_tool(name="list_loras", effect=ToolEffect.READ_ONLY),
)
def api_list_loras(
    include_deleted: bool = False,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> UserLoraListResponse:
    loras = list_user_loras_for_user(
        session, user.id, include_deleted=include_deleted,
    )
    return UserLoraListResponse(
        loras=_lora_responses(session, loras), models=_voice_models(session),
    )


_LIST_OWN_PLAYABLE_TAKES_DESCRIPTION = (
    "List the person's own playable takes, the ones a LoRA sample can be copied from."
)


@router.get(
    "/own-playable-takes",
    description=_LIST_OWN_PLAYABLE_TAKES_DESCRIPTION,
    openapi_extra=agent_tool(name="list_own_playable_takes", effect=ToolEffect.READ_ONLY),
)
def api_list_own_playable_takes(
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> OwnPlayableTakeListResponse:
    takes = list_own_playable_generations(session, user.id)
    return OwnPlayableTakeListResponse(
        takes=[OwnPlayableTakeResponse.from_orm(take) for take in takes],
    )


_GET_LORA_DESCRIPTION = "Read one of the person's own LoRAs with its samples and training state."


@router.get(
    "/loras/{lora_id}",
    description=_GET_LORA_DESCRIPTION,
    openapi_extra=agent_tool(name="get_lora", effect=ToolEffect.READ_ONLY),
)
def api_get_lora(
    lora_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> UserLoraResponse:
    lora = get_user_lora(session, lora_id, include_deleted_rows=True)
    return _lora_responses(session, [check_lora_access(lora, user)])[0]


@router.delete(
    "/loras/{lora_id}",
    responses={409: {"description": "LoRA cannot be deleted"}},
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
def api_delete_lora(
    lora_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> StatusResponse:
    lora = get_user_lora(session, lora_id)
    check_lora_access(lora, user)
    if lora.status in LORA_ACTIVE_STATUSES:
        raise Refusal(409, "voiceRefusal.deleteDuringTraining")
    soft_delete_user_lora(session, lora_id)
    record_audit(session, user.id, AuditAction.DELETE, ResourceType.LORA, lora_id)
    session.commit()
    return StatusResponse()


_ADD_LORA_SAMPLE_FROM_TAKE_DESCRIPTION = (
    "Add one of the person's own takes as a training sample to one of their LoRAs."
)


@router.post(
    "/loras/{lora_id}/samples/from-generation",
    description=_ADD_LORA_SAMPLE_FROM_TAKE_DESCRIPTION,
    openapi_extra=agent_tool(name="add_lora_sample_from_take", effect=ToolEffect.SIDE_EFFECTING),
    responses={
        404: {"description": "Generation does not exist"},
        409: {"description": "LoRA cannot accept another sample"},
        422: {"description": "Generation cannot be used as a sample"},
    },
)
def api_add_sample_from_generation(
    lora_id: str,
    data: UserLoraSampleFromGenerationRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> UserLoraSampleResponse:
    lora = get_user_lora(session, lora_id, include_deleted_rows=True)
    check_lora_access(lora, user)
    _reject_if_active_or_deleted(lora)

    generation = check_own_generation_access(session, data.generation_id, user)
    if not is_playable_take(generation):
        raise Refusal(422, "takeRefusal.notPlayable")

    if not take_is_present(ctx, generation.mp3_path):
        raise Refusal(404, "generationRefusal.audioMissing")

    if count_user_lora_samples(session, lora_id) >= USER_LORA_MAX_SAMPLES:
        raise Refusal(409, "voiceRefusal.sampleLimit", maximum=str(USER_LORA_MAX_SAMPLES))

    relative_path: str | None = None
    try:
        sample = add_user_lora_sample(
            session,
            lora_id,
            "",
            caption=generation.version.prompt if generation.version else "",
            lyrics=generation.version.lyrics if generation.version else "",
        )
        relative_path = _sample_relative_path(
            user.id, lora.id, sample.id, Path(generation.mp3_path).suffix.lower(),
        )
        sample.audio_path = relative_path
        session.flush()

        destination = canonical_audio_path(ctx.audio_dir, relative_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        copy_take_file(ctx, generation.mp3_path, destination)
        session.commit()
    except Exception:
        session.rollback()
        if relative_path is not None:
            delete_voice_sample_file(ctx.audio_dir, relative_path, ctx.object_store)
        raise

    return UserLoraSampleResponse.from_orm(sample)


@router.post(
    "/loras/{lora_id}/samples",
    responses={
        409: {"description": "LoRA cannot accept another sample"},
        413: {"description": "Sample file is too large"},
        422: {"description": "Sample upload is invalid"},
    },
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
def api_add_sample(
    lora_id: str,
    caption: str = Form(...),
    lyrics: str = Form(...),
    position: int | None = Form(default=None),
    audio: UploadFile = File(...),
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> UserLoraSampleResponse:
    lora = get_user_lora(session, lora_id, include_deleted_rows=True)
    check_lora_access(lora, user)
    _reject_if_active_or_deleted(lora)

    caption_clean = caption.strip()
    lyrics_clean = lyrics.strip()
    if not caption_clean:
        raise Refusal(422, "voiceRefusal.captionRequired")
    if not lyrics_clean:
        raise Refusal(422, "voiceRefusal.lyricsRequired")

    filename = audio.filename or ""
    ext = Path(filename).suffix.lower()
    if ext not in USER_LORA_AUDIO_EXTENSIONS:
        accepted = ", ".join(sorted(USER_LORA_AUDIO_EXTENSIONS))
        raise Refusal(422, "voiceRefusal.unsupportedFormat", extension=ext, accepted=accepted)

    size = _upload_size(audio)
    if size > USER_LORA_SAMPLE_MAX_BYTES:
        max_mb = USER_LORA_SAMPLE_MAX_BYTES // 1024 // 1024
        raise Refusal(413, "voiceRefusal.fileTooLarge", maxMb=str(max_mb))
    if size == 0:
        raise Refusal(422, "voiceRefusal.fileEmpty")

    if count_user_lora_samples(session, lora_id) >= USER_LORA_MAX_SAMPLES:
        raise Refusal(409, "voiceRefusal.sampleLimit", maximum=str(USER_LORA_MAX_SAMPLES))

    pending_path = ""
    rel_path: str | None = None
    try:
        sample = add_user_lora_sample(
            session, lora_id, pending_path,
            caption=caption_clean, lyrics=lyrics_clean, position=position,
        )
        rel_path = _sample_relative_path(user.id, lora.id, sample.id, ext)
        sample.audio_path = rel_path
        session.flush()

        dest = canonical_audio_path(ctx.audio_dir, rel_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with dest.open("wb") as target:
            shutil.copyfileobj(audio.file, target)

        session.commit()
    except Exception:
        session.rollback()
        if rel_path is not None:
            delete_voice_sample_file(ctx.audio_dir, rel_path, ctx.object_store)
        raise

    return UserLoraSampleResponse.from_orm(sample)


@router.get(
    "/loras/{lora_id}/samples/{sample_id}/audio",
    response_class=Response,
    responses={404: {"description": "Sample or its audio does not exist"}},
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
def api_sample_audio(
    lora_id: str,
    sample_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> Response:
    stored_path = _sample_of_voice(session, lora_id, sample_id, user).audio_path
    session.commit()  # end the transaction: the pooled connection must not outlive the transfer
    return stored_audio_response(
        ctx, stored_path, request.headers.get("range"),
        public=False, cache_control=API_CACHE_CONTROL,
    )


@router.patch(
    "/loras/{lora_id}/samples/{sample_id}",
    description="Change the caption, lyrics or position of a sample of an own idle LoRA.",
    responses={
        404: {"description": "Sample does not exist"},
        409: {"description": "LoRA cannot be modified during training"},
        422: {"description": "Sample update is invalid"},
    },
    openapi_extra=agent_tool(name="update_lora_sample", effect=ToolEffect.SIDE_EFFECTING),
)
def api_patch_sample(
    lora_id: str,
    sample_id: str,
    data: UserLoraSamplePatchRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> UserLoraSampleResponse:
    sample = _sample_of_voice(session, lora_id, sample_id, user)
    _reject_if_active_or_deleted(sample.user_lora)

    caption = data.caption.strip() if data.caption is not None else None
    if data.caption is not None and not caption:
        raise Refusal(422, "voiceRefusal.captionEmpty")
    lyrics = data.lyrics.strip() if data.lyrics is not None else None
    if data.lyrics is not None and not lyrics:
        raise Refusal(422, "voiceRefusal.lyricsEmpty")

    updated = update_user_lora_sample(
        session, sample_id,
        caption=caption, lyrics=lyrics, position=data.position,
    )
    session.commit()
    return UserLoraSampleResponse.from_orm(updated)


@router.delete(
    "/loras/{lora_id}/samples/{sample_id}",
    responses={
        404: {"description": "Sample does not exist"},
        409: {"description": "LoRA cannot be modified during training"},
    },
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
def api_delete_sample(
    lora_id: str,
    sample_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> StatusResponse:
    sample = _sample_of_voice(session, lora_id, sample_id, user)
    _reject_if_active_or_deleted(sample.user_lora)

    rel_path = delete_user_lora_sample(session, sample_id)
    session.commit()

    delete_voice_sample_file(ctx.audio_dir, rel_path, ctx.object_store)

    return StatusResponse()


@router.post(
    "/loras/{lora_id}/train",
    responses={
        409: {"description": "LoRA capacity is unavailable", "model": RefusalResponse},
        422: {"description": "LoRA training request is invalid"},
    },
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
async def api_train_lora(
    lora_id: str,
    data: UserLoraTrainRequest,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
    ctx: AppContext = Depends(get_app_context),
) -> UserLoraResponse:
    lora = get_user_lora(session, lora_id)
    check_lora_access(lora, user)

    lock_lora_capacity(session)
    lora = get_user_lora(session, lora_id)
    check_lora_access(lora, user)

    if lora.status in LORA_ACTIVE_STATUSES:
        raise Refusal(409, "voiceRefusal.alreadyTraining")

    samples = list(lora.samples or [])
    if len(samples) < USER_LORA_MIN_SAMPLES_FOR_TRAINING:
        raise Refusal(
            422,
            "voiceRefusal.tooFewSamples",
            minimum=str(USER_LORA_MIN_SAMPLES_FOR_TRAINING),
            have=str(len(samples)),
        )
    for sample in samples:
        if not sample.caption.strip() or not sample.lyrics.strip():
            raise Refusal(422, "voiceRefusal.samplesIncomplete")

    max_queued_lora_training_jobs = get_settings().max_queued_lora_training_jobs
    if count_queued_lora_training_jobs(session) >= max_queued_lora_training_jobs:
        session.rollback()
        raise Refusal(
            409, "voiceRefusal.trainingQueueFull", waiting=str(max_queued_lora_training_jobs),
        )

    job = create_job(
        session, JobType.LORA_TRAINING, user_id=user.id,
        payload=LoraTrainingPayload(
            lora_id=lora_id, user_id=user.id, target_mode=data.model,
        ),
    )
    update_user_lora(
        session, lora_id,
        status=LoraStatus.QUEUED, training_job_id=job.id, clear_error=True,
    )
    record_audit(session, user.id, AuditAction.TRAIN_LORA, ResourceType.LORA, lora_id)
    session.commit()

    await publish_queue_wake(ctx.wake_channel, JobQueue.MUSIC)

    refreshed = check_lora_access(get_user_lora(session, lora_id), user)
    return _lora_responses(session, [refreshed])[0]
