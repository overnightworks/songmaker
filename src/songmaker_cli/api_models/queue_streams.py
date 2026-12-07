"""Queue stream API models."""

from __future__ import annotations

from pydantic import BaseModel, Field

from songmaker_cli.api_models.library import LibraryPoolSkipResponse


class QueueStreamTrackResponse(BaseModel):
    key: str
    index: int
    entry_id: str | None
    generation_id: str
    song_id: str
    song_title: str
    artist: str
    album_title: str
    lyrics: str | None
    generation_number: int
    mp3_path: str
    audio_url: str
    seed: int | None
    model_mode: str
    duration: float
    start_offset: float
    end_offset: float


class QueueStreamManifestResponse(BaseModel):
    snapshot_id: str
    stream_url: str
    expires_at: str
    total_duration: float
    tracks: list[QueueStreamTrackResponse]
    windowed: bool = False
    skipped: list[LibraryPoolSkipResponse] = Field(default_factory=list)
    skipped_complete: bool = True
