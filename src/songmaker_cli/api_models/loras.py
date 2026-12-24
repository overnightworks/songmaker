"""User LoRA API request and response models."""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field, field_validator

from songmaker_cli.api_models.settings import AvailableModelResponse
from songmaker_cli.api_models.songs import validate_model_mode
from songmaker_cli.api_models.stored_sentence import stored_sentence
from songmaker_cli.constants import LoraStatus
from songmaker_cli.words import Message

if TYPE_CHECKING:
    from songmaker_cli.db.models import Generation, UserLora, UserLoraSample
    from songmaker_cli.db.queries.loras import LastTraining


class UserLoraCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class UserLoraSampleFromGenerationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    generation_id: str = Field(min_length=1)


class UserLoraTrainRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str

    _validate_model = field_validator("model")(validate_model_mode)


class UserLoraSamplePatchRequest(BaseModel):
    caption: str | None = None
    lyrics: str | None = None
    position: int | None = Field(default=None, ge=0)


class UserLoraSampleResponse(BaseModel):
    id: str
    user_lora_id: str
    audio_path: str
    caption: str
    lyrics: str
    position: int
    created_at: str
    updated_at: str

    @classmethod
    def from_orm(cls, sample: UserLoraSample) -> UserLoraSampleResponse:
        return cls(
            id=sample.id,
            user_lora_id=sample.user_lora_id,
            audio_path=sample.audio_path,
            caption=sample.caption,
            lyrics=sample.lyrics,
            position=sample.position,
            created_at=sample.created_at.isoformat(),
            updated_at=sample.updated_at.isoformat(),
        )


class UserLoraResponse(BaseModel):
    id: str
    user_id: str
    name: str
    slug: str
    status: LoraStatus
    model_mode: str
    training_model: str | None = None
    storage_path: str | None = None
    tensor_path: str | None = None
    training_job_id: str | None = None
    training_cancelled: bool = False
    error: str | None = None
    error_message: Message | None = None
    created_at: str
    completed_at: str | None = None
    deleted_at: str | None = None
    samples: list[UserLoraSampleResponse] = Field(default_factory=list)

    @classmethod
    def from_orm(
        cls, lora: UserLora, *, last_training: LastTraining | None = None,
    ) -> UserLoraResponse:
        """``last_training`` is the voice's last training job; a voice never trained has none.

        A voice whose adapter outlived its job's arguments was last trained for the model it
        sings with; a voice never trained has no training model.
        """
        sung_model = None if lora.storage_path is None else lora.model_mode
        samples = sorted(lora.samples or [], key=lambda s: s.position)
        job_model = None if last_training is None else last_training.model
        return cls(
            id=lora.id,
            user_id=lora.user_id,
            name=lora.name,
            slug=lora.slug,
            status=lora.status,
            model_mode=lora.model_mode,
            training_model=job_model or sung_model,
            storage_path=lora.storage_path,
            tensor_path=lora.tensor_path,
            training_job_id=lora.training_job_id,
            training_cancelled=last_training is not None and last_training.cancelled,
            error=stored_sentence(lora.error_message, f"Voice {lora.id} failure"),
            error_message=lora.error_message,
            created_at=lora.created_at.isoformat(),
            completed_at=lora.completed_at.isoformat() if lora.completed_at else None,
            deleted_at=lora.deleted_at.isoformat() if lora.deleted_at else None,
            samples=[UserLoraSampleResponse.from_orm(s) for s in samples],
        )


class AdminUserLoraResponse(BaseModel):
    id: str
    name: str
    owner_username: str
    status: LoraStatus

    @classmethod
    def from_orm(cls, lora: UserLora, owner_username: str) -> AdminUserLoraResponse:
        return cls(
            id=lora.id,
            name=lora.name,
            owner_username=owner_username,
            status=lora.status,
        )


class UserLoraListResponse(BaseModel):
    loras: list[UserLoraResponse]
    models: list[AvailableModelResponse]
    """Every model a voice can be trained for, in the order a person picks from them."""


class OwnPlayableTakeResponse(BaseModel):
    generation_id: str
    song_title: str
    generation_number: int
    audio_url: str
    caption: str
    lyrics: str

    @classmethod
    def from_orm(cls, generation: Generation) -> OwnPlayableTakeResponse:
        return cls(
            generation_id=generation.id,
            song_title=generation.song.title,
            generation_number=generation.generation_number,
            audio_url=f"/audio/{generation.mp3_path}",
            caption=generation.version.prompt if generation.version else "",
            lyrics=generation.version.lyrics if generation.version else "",
        )


class OwnPlayableTakeListResponse(BaseModel):
    takes: list[OwnPlayableTakeResponse]
