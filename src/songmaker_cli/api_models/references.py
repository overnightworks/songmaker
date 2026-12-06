"""Reference recording API models: the upload list, its storage usage and where a file is used."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from pydantic import BaseModel, ConfigDict

from songmaker_cli.api_models.songs import ReferenceResponse

if TYPE_CHECKING:
    from songmaker_cli.db.models import ReferenceRecording
    from songmaker_cli.db.queries.reference_recordings import (
        ReferenceLinkCounts,
        ReferenceUsage,
        ReferenceUses,
        TakeUse,
        VersionUse,
    )
    from songmaker_cli.settings import Settings


class ReferenceRecordingResponse(BaseModel):
    id: str
    filename: str
    size_bytes: int
    duration_sec: float | None
    created_at: str
    in_use: bool
    is_kept: bool
    used_by_versions: int
    used_by_takes: int

    @classmethod
    def from_orm(
        cls, recording: ReferenceRecording, counts: ReferenceLinkCounts,
    ) -> ReferenceRecordingResponse:
        link = ReferenceResponse.from_orm(recording)
        return cls(
            id=link.id,
            filename=link.filename,
            size_bytes=recording.size_bytes,
            duration_sec=recording.duration_sec,
            created_at=recording.created_at.isoformat(),
            in_use=not counts.is_unlinked,
            is_kept=recording.is_kept,
            used_by_versions=counts.versions,
            used_by_takes=counts.takes,
        )


class ReferenceListRowResponse(ReferenceRecordingResponse):
    deletes_at: str | None

    @classmethod
    def from_listed(
        cls, recording: ReferenceRecording, counts: ReferenceLinkCounts,
        deletes_at: datetime | None,
    ) -> ReferenceListRowResponse:
        return cls(
            **ReferenceRecordingResponse.from_orm(recording, counts).model_dump(),
            deletes_at=None if deletes_at is None else deletes_at.isoformat(),
        )


class ReferenceUsageResponse(BaseModel):
    files: int
    bytes: int
    file_limit: int
    byte_limit: int

    @classmethod
    def from_orm(cls, usage: ReferenceUsage, settings: Settings) -> ReferenceUsageResponse:
        return cls(
            files=usage.files,
            bytes=usage.bytes,
            file_limit=settings.reference_audio_quota_files,
            byte_limit=settings.reference_audio_quota_bytes,
        )


class ReferenceVersionUseResponse(BaseModel):
    # Pydantic's mypy plugin rejects from_orm on a model without from_attributes.
    model_config = ConfigDict(from_attributes=True)

    song_id: str
    song_title: str
    song_slug: str
    album_id: str
    version_number: int
    is_trashed: bool

    @classmethod
    def from_orm(cls, use: VersionUse) -> ReferenceVersionUseResponse:
        return cls(
            song_id=use.song_id,
            song_title=use.song_title,
            song_slug=use.song_slug,
            album_id=use.album_id,
            version_number=use.version_number,
            is_trashed=use.is_trashed,
        )


class ReferenceTakeUseResponse(BaseModel):
    # Pydantic's mypy plugin rejects from_orm on a model without from_attributes.
    model_config = ConfigDict(from_attributes=True)

    song_id: str
    song_title: str
    song_slug: str
    album_id: str
    generation_number: int
    version_number: int | None
    is_archived: bool
    is_trashed: bool
    audio_duration_sec: float | None

    @classmethod
    def from_orm(cls, use: TakeUse) -> ReferenceTakeUseResponse:
        return cls(
            song_id=use.song_id,
            song_title=use.song_title,
            song_slug=use.song_slug,
            album_id=use.album_id,
            generation_number=use.generation_number,
            version_number=use.version_number,
            is_archived=use.is_archived,
            is_trashed=use.is_trashed,
            audio_duration_sec=use.audio_duration_sec,
        )


class ReferenceUsesResponse(BaseModel):
    versions: list[ReferenceVersionUseResponse]
    takes: list[ReferenceTakeUseResponse]

    @classmethod
    def from_orm(cls, uses: ReferenceUses) -> ReferenceUsesResponse:
        return cls(
            versions=[ReferenceVersionUseResponse.from_orm(use) for use in uses.versions],
            takes=[ReferenceTakeUseResponse.from_orm(use) for use in uses.takes],
        )


class ReferenceCountdownShownRequest(BaseModel):
    epoch: str


class ReferenceListResponse(BaseModel):
    references: list[ReferenceListRowResponse]
    usage: ReferenceUsageResponse
    countdown_epoch: str | None
