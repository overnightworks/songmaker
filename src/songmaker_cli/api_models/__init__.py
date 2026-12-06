"""Pydantic models for API requests and responses.

Split by domain; the package re-exports the domain modules' models so callers import them
from ``songmaker_cli.api_models``.

The value objects shared with persistence (generation params, Whisper cues)
are re-exported here because ``scripts/generate_types.py`` reads this module's
``__all__`` to find the models that reach ``types.ts``.
"""

from __future__ import annotations

from pydantic import BaseModel

from songmaker_cli.api_models.auth import AuthMeResponse
from songmaker_cli.api_models.cover_suggestions import (
    CoverSuggestionRefusal,
    CoverSuggestionResponse,
    CoverSuggestionSelectionRequest,
    CoverSuggestionsResponse,
)
from songmaker_cli.api_models.health import HealthResponse, HealthStatusResponse
from songmaker_cli.api_models.jobs import GenerationUnavailableResponse, JobResponse
from songmaker_cli.api_models.library import (
    LibraryAlbumHit,
    LibraryListenItem,
    LibraryListenResponse,
    LibrarySearchHit,
    LibrarySearchResponse,
    LibrarySongHit,
    LibrarySort,
    LibraryWriteItem,
    LibraryWriteResponse,
)
from songmaker_cli.api_models.loras import (
    AdminUserLoraResponse,
    OwnPlayableTakeListResponse,
    OwnPlayableTakeResponse,
    UserLoraCreateRequest,
    UserLoraListResponse,
    UserLoraResponse,
    UserLoraSampleFromGenerationRequest,
    UserLoraSamplePatchRequest,
    UserLoraSampleResponse,
)
from songmaker_cli.api_models.playlists import (
    AddAlbumToPlaylistRequest,
    AddEntriesToPlaylistResponse,
    AddGenerationToPlaylistRequest,
    AddPlaylistToPlaylistRequest,
    AddSongToPlaylistRequest,
    PlaylistAddSkipResponse,
    PlaylistCreateRequest,
    PlaylistDetailResponse,
    PlaylistEntryResponse,
    PlaylistResponse,
    PlaylistUpdateRequest,
    ReorderPlaylistEntryRequest,
    SharedPlaylistEntryResponse,
    SharedPlaylistResponse,
)
from songmaker_cli.api_models.queue_streams import (
    DEFAULT_LIBRARY_TAKE_POOL,
    LibraryPoolQueueResponse,
    LibraryPoolTakeResponse,
    LibraryTakePool,
    QueueStreamManifestResponse,
    QueueStreamSkipResponse,
    QueueStreamTrackResponse,
)
from songmaker_cli.api_models.references import (
    ReferenceCountdownShownRequest,
    ReferenceListResponse,
    ReferenceListRowResponse,
    ReferenceRecordingResponse,
    ReferenceTakeUseResponse,
    ReferenceUsageResponse,
    ReferenceUsesResponse,
    ReferenceVersionUseResponse,
)
from songmaker_cli.api_models.refusals import RefusalResponse
from songmaker_cli.api_models.resource_events import (
    GenerationCreatedResourceEvent,
    ResourceHelloEvent,
    ResourceResyncEvent,
)
from songmaker_cli.api_models.settings import (
    AgentProblem,
    AssistantTextEvent,
    ChatMessageResponse,
    ChatTurnFailureFrame,
    ChatTurnFinalFrame,
    ChatTurnProblemFrame,
    ChatTurnV2Request,
    ConversationListResponse,
    ConversationMessagesResponse,
    ConversationResponse,
    CowriterSettingsRequest,
    CowriterSettingsResponse,
    DefaultConfigRequest,
    DefaultConfigResponse,
    GenerationDefaultsRequest,
    MemoryBundleResponse,
    MemoryScopeResponse,
    MemoryUpdateRequest,
    PresetCreateRequest,
    PresetResponse,
    PresetUpdateRequest,
    RateLimitItem,
    RateLimitsResponse,
    RateLimitUpdateRequest,
    ToolCallEvent,
    ToolResultEvent,
)
from songmaker_cli.api_models.songs import (
    VALID_SCORER_NAMES,
    AlbumCoverUrls,
    AlbumCreateRequest,
    AlbumResponse,
    AlbumUpdateRequest,
    BulkDeleteRequest,
    BulkDeleteResponse,
    CoverRequest,
    GenerateRequest,
    GenerationParams,
    GenerationResponse,
    RateRequest,
    RepaintRequest,
    ScoreRequest,
    SharedAlbumResponse,
    SharedGenerationResponse,
    SharedSongItem,
    SharedSongResponse,
    ShareResponse,
    SongCreateRequest,
    SongMoveRequest,
    SongResponse,
    SongSummaryResponse,
    SongUpdateRequest,
    TitleUpdateRequest,
    VersionResponse,
)
from songmaker_cli.api_models.take_evidence import (
    AnchorState,
    EvidencePart,
    EvidenceStatus,
    EvidenceVerdict,
    TakeAnchor,
    TakeAnchorResponse,
    TakeEvidenceResponse,
)
from songmaker_cli.api_models.workers import (
    EvictModelOnWorkerRequest,
    LoadedModelDetail,
    LoadModelOnWorkerRequest,
    ModelAvailability,
    PinModelOnWorkerRequest,
    RegistryModelResponse,
    RegistryResponse,
    UnpinModelOnWorkerRequest,
    WorkerEphemeralState,
    WorkerIdentity,
    WorkerInfo,
    WorkerPoolResponse,
    WorkerRegisterRequest,
    WorkerRegisterResponse,
)
from songmaker_cli.generation_params import (
    BaseGenerationParams,
    CoverTaskParams,
    RepaintTaskParams,
    StoredGenerationParams,
)
from songmaker_cli.messages import Message
from songmaker_cli.whisper_cues import (
    WhisperCue,
    WhisperWordCue,
)


class PaginatedResponse[T](BaseModel):
    items: list[T]
    total: int
    offset: int
    limit: int
    has_more: bool


class LastFailedGenerationResponse(BaseModel):
    """A song's last failed generate/repaint/cover job, if it is still the
    last word on the song's takes (see api_last_failed_generation)."""

    job: JobResponse | None = None


class StatusResponse(BaseModel):
    status: str = "ok"


class RateResponse(BaseModel):
    status: str = "ok"
    generation_id: str | None = None
    generation: str | None = None
    rating: float


class GenerationRetentionReportResponse(BaseModel):
    archived_ids: list[str]
    deleted_ids: list[str]
    archived_count: int
    deleted_count: int
    retention_days: int
    hard_delete_days: int
    scheduled_hour_utc: int
    dry_run: bool


__all__ = [
    "AddAlbumToPlaylistRequest",
    "AddEntriesToPlaylistResponse",
    "AddGenerationToPlaylistRequest",
    "AddPlaylistToPlaylistRequest",
    "AddSongToPlaylistRequest",
    "AdminUserLoraResponse",
    "AlbumCoverUrls",
    "AlbumCreateRequest",
    "AlbumResponse",
    "AlbumUpdateRequest",
    "AnchorState",
    "BaseGenerationParams",
    "BulkDeleteRequest",
    "BulkDeleteResponse",
    "ReferenceCountdownShownRequest",
    "ReferenceListResponse",
    "ReferenceListRowResponse",
    "ReferenceRecordingResponse",
    "ReferenceTakeUseResponse",
    "ReferenceUsageResponse",
    "ReferenceUsesResponse",
    "ReferenceVersionUseResponse",
    "AuthMeResponse",
    "ChatMessageResponse",
    "ChatTurnV2Request",
    "ChatTurnFailureFrame",
    "ChatTurnFinalFrame",
    "AgentProblem",
    "ChatTurnProblemFrame",
    "AssistantTextEvent",
    "ToolCallEvent",
    "ToolResultEvent",
    "MemoryBundleResponse",
    "MemoryScopeResponse",
    "MemoryUpdateRequest",
    "ConversationListResponse",
    "CowriterSettingsRequest",
    "CowriterSettingsResponse",
    "ConversationMessagesResponse",
    "ConversationResponse",
    "CoverRequest",
    "CoverSuggestionRefusal",
    "CoverSuggestionResponse",
    "CoverSuggestionSelectionRequest",
    "CoverSuggestionsResponse",
    "CoverTaskParams",
    "DEFAULT_LIBRARY_TAKE_POOL",
    "DefaultConfigRequest",
    "DefaultConfigResponse",
    "EvictModelOnWorkerRequest",
    "EvidencePart",
    "EvidenceStatus",
    "EvidenceVerdict",
    "GenerateRequest",
    "GenerationCreatedResourceEvent",
    "GenerationDefaultsRequest",
    "GenerationParams",
    "GenerationResponse",
    "GenerationRetentionReportResponse",
    "HealthResponse",
    "HealthStatusResponse",
    "JobResponse",
    "GenerationUnavailableResponse",
    "LastFailedGenerationResponse",
    "LibraryAlbumHit",
    "LibraryListenItem",
    "LibraryListenResponse",
    "LibrarySearchHit",
    "LibrarySearchResponse",
    "LibrarySongHit",
    "LibrarySort",
    "LibraryWriteItem",
    "LibraryWriteResponse",
    "LibraryPoolQueueResponse",
    "LibraryPoolTakeResponse",
    "LibraryTakePool",
    "LoadedModelDetail",
    "LoadModelOnWorkerRequest",
    "Message",
    "ModelAvailability",
    "OwnPlayableTakeListResponse",
    "OwnPlayableTakeResponse",
    "PaginatedResponse",
    "PinModelOnWorkerRequest",
    "PlaylistAddSkipResponse",
    "PlaylistCreateRequest",
    "PlaylistDetailResponse",
    "PlaylistEntryResponse",
    "PlaylistResponse",
    "PlaylistUpdateRequest",
    "PresetCreateRequest",
    "PresetResponse",
    "PresetUpdateRequest",
    "QueueStreamManifestResponse",
    "QueueStreamSkipResponse",
    "QueueStreamTrackResponse",
    "RateLimitItem",
    "RateLimitUpdateRequest",
    "RateLimitsResponse",
    "RateRequest",
    "RefusalResponse",
    "RegistryModelResponse",
    "RegistryResponse",
    "RepaintRequest",
    "RepaintTaskParams",
    "ReorderPlaylistEntryRequest",
    "RateResponse",
    "ResourceHelloEvent",
    "ResourceResyncEvent",
    "ScoreRequest",
    "ShareResponse",
    "SharedPlaylistEntryResponse",
    "SharedPlaylistResponse",
    "SharedAlbumResponse",
    "SharedGenerationResponse",
    "SharedSongResponse",
    "SharedSongItem",
    "SongCreateRequest",
    "SongMoveRequest",
    "SongResponse",
    "SongSummaryResponse",
    "SongUpdateRequest",
    "StatusResponse",
    "StoredGenerationParams",
    "TakeAnchor",
    "TakeAnchorResponse",
    "TakeEvidenceResponse",
    "TitleUpdateRequest",
    "UnpinModelOnWorkerRequest",
    "UserLoraCreateRequest",
    "UserLoraListResponse",
    "UserLoraResponse",
    "UserLoraSampleFromGenerationRequest",
    "UserLoraSamplePatchRequest",
    "UserLoraSampleResponse",
    "VALID_SCORER_NAMES",
    "VersionResponse",
    "WorkerEphemeralState",
    "WorkerIdentity",
    "WorkerInfo",
    "WorkerPoolResponse",
    "WhisperCue",
    "WhisperWordCue",
    "WorkerRegisterRequest",
    "WorkerRegisterResponse",
]
