"""SQLAlchemy ORM models for the songmaker database.

Hierarchy: Song → Version (content snapshot) → Generation (MP3 output)
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from pydantic import SecretStr
from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates
from webauth.ports import MAX_ACCOUNT_LANGUAGE_CHARS, AccountKind, AccountTheme

from songmaker_cli.constants import (
    AUTO_LENGTH_SECONDS,
    MODEL_DEFAULT_MODE,
)
from songmaker_cli.db.job_payload_column import JobPayloadColumn
from songmaker_cli.db.message_column import MessageColumn
from songmaker_cli.generation_params import (
    BaseGenerationParams,
    StoredGenerationParams,
)
from songmaker_cli.job_payloads import JobPayload
from songmaker_cli.job_types import JobStatus
from songmaker_cli.messages import Message
from songmaker_cli.theme_types import ThemeChoice
from songmaker_cli.timestamps import utcnow
from songmaker_cli.whisper_cues import stored_whisper_cues

SONG_SLUG_MAX_LENGTH: Final = 220
PLAYLIST_SLUG_MAX_LENGTH: Final = 220
ALBUM_SLUG_MAX_LENGTH: Final = 64
LORA_SLUG_MAX_LENGTH: Final = 120
USERNAME_MAX_LENGTH: Final = 100
USERS_ID: Final = "users.id"
ALBUMS_ID: Final = "albums.id"
SONGS_ID: Final = "songs.id"
GENERATIONS_ID: Final = "generations.id"
SET_NULL: Final = "SET NULL"
SESSION_ID_LENGTH: Final = 43
RESTRICT: Final = "RESTRICT"
REFERENCE_RECORDINGS_ID: Final = "reference_recordings.id"
DELETE_ORPHANS: Final = "all, delete-orphan"


def _validate_generation_params(
    value: object, model: type[BaseGenerationParams],
) -> dict | None:
    if value is None:
        return None
    return model.model_validate(value).model_dump(exclude_none=True)


def _uuid() -> str:
    return str(uuid.uuid4())


TZDateTime = DateTime(timezone=True)


class Base(DeclarativeBase):
    pass


class ShareMixin:
    """Mixin providing share_slug + is_shared columns for public sharing."""

    share_slug: Mapped[str | None] = mapped_column(
        String(36), unique=True, nullable=True, index=True,
    )
    is_shared: Mapped[bool] = mapped_column(Boolean, default=False)


class Album(ShareMixin, Base):
    __tablename__ = "albums"

    id: Mapped[str] = mapped_column(String(ALBUM_SLUG_MAX_LENGTH), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    artist: Mapped[str] = mapped_column(String(200))
    subtitle: Mapped[str] = mapped_column(String(400), default="")
    year: Mapped[str] = mapped_column(String(10), default="")
    colors: Mapped[dict] = mapped_column(JSON, default=dict)
    cover_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        ForeignKey(USERS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    deleted_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)
    archived_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True, index=True)

    songs: Mapped[list[Song]] = relationship(back_populates="album", cascade=DELETE_ORPHANS)
    cover_suggestions: Mapped[list[AlbumCoverSuggestion]] = relationship(
        back_populates="album", cascade=DELETE_ORPHANS,
    )


class Song(ShareMixin, Base):
    __tablename__ = "songs"
    __table_args__ = (
        Index("ix_songs_album_id_slug", "album_id", "slug", unique=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(200))
    album_id: Mapped[str] = mapped_column(ForeignKey(ALBUMS_ID))
    slug: Mapped[str] = mapped_column(
        String(SONG_SLUG_MAX_LENGTH), default="", server_default="",
    )
    vocal_language: Mapped[str] = mapped_column(String(10), default="")
    track_number: Mapped[int] = mapped_column(Integer, default=0)
    cover_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, onupdate=utcnow)
    last_played_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    album: Mapped[Album] = relationship(back_populates="songs")
    versions: Mapped[list[Version]] = relationship(
        back_populates="song", cascade=DELETE_ORPHANS,
        order_by="Version.created_at",
    )
    generations: Mapped[list[Generation]] = relationship(
        back_populates="song", cascade=DELETE_ORPHANS,
        order_by="Generation.created_at.desc()",
    )

    @property
    def latest_version(self) -> Version | None:
        return self.versions[-1] if self.versions else None


class UserSongWork(Base):
    """One person's own latest edit and listen on a song, whoever owns the song.

    ``edit_kind`` holds a ``SongWorkKind``; rows written before it existed
    hold none. ``album_played_at`` is the latest listen outside a playlist,
    unknown for listens before it existed.
    """

    __tablename__ = "user_song_work"

    user_id: Mapped[str] = mapped_column(
        ForeignKey(USERS_ID, ondelete="CASCADE"), primary_key=True,
    )
    song_id: Mapped[str] = mapped_column(
        ForeignKey(SONGS_ID, ondelete="CASCADE"), primary_key=True, index=True,
    )
    edited_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    edit_kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    played_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    album_played_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)


class Version(Base):
    """A content snapshot: lyrics, prompt, params. ``update_song`` decides when a save makes one."""

    __tablename__ = "versions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    song_id: Mapped[str] = mapped_column(ForeignKey(SONGS_ID), index=True)
    version_number: Mapped[int] = mapped_column(Integer, default=1)
    lyrics: Mapped[str] = mapped_column(Text, default="")
    prompt: Mapped[str] = mapped_column(Text, default="")
    bpm: Mapped[int] = mapped_column(Integer, default=0)
    audio_duration: Mapped[int] = mapped_column(Integer, default=AUTO_LENGTH_SECONDS)
    key_scale: Mapped[str] = mapped_column(String(10), default="")
    generation_params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    reference_recording_id: Mapped[str | None] = mapped_column(
        ForeignKey(REFERENCE_RECORDINGS_ID, ondelete=RESTRICT), nullable=True, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    song: Mapped[Song] = relationship(back_populates="versions")
    reference_recording: Mapped[ReferenceRecording | None] = relationship(lazy="joined")
    generations: Mapped[list[Generation]] = relationship(back_populates="version")

    @validates("generation_params")
    def _validate_generation_params(self, _key: str, value: object) -> dict | None:
        return _validate_generation_params(value, BaseGenerationParams)


class Generation(ShareMixin, Base):
    """A generated audio output from a specific version."""

    __tablename__ = "generations"
    __table_args__ = (
        UniqueConstraint("song_id", "generation_number", name="uq_generation_song_number"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    song_id: Mapped[str] = mapped_column(ForeignKey(SONGS_ID), index=True)
    version_id: Mapped[str | None] = mapped_column(
        ForeignKey("versions.id"), nullable=True, index=True,
    )
    generation_number: Mapped[int] = mapped_column(Integer, default=1)
    seed: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    mp3_path: Mapped[str] = mapped_column(String(500), index=True)
    wav_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    whisper_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    whisper_cues: Mapped[list | None] = mapped_column(JSON, nullable=True)
    generation_params: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    status: Mapped[str] = mapped_column(String(20), default=JobStatus.COMPLETED)
    is_archived: Mapped[bool] = mapped_column(Boolean, default=False)
    archived_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True, index=True)
    is_picked: Mapped[bool] = mapped_column(Boolean, default=False)
    is_kept: Mapped[bool] = mapped_column(Boolean, default=False)
    model_mode: Mapped[str] = mapped_column(
        String(10), nullable=False, default=MODEL_DEFAULT_MODE,
    )
    src_generation_id: Mapped[str | None] = mapped_column(
        ForeignKey(GENERATIONS_ID, ondelete=SET_NULL), nullable=True,
    )
    audio_duration_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    reference_recording_id: Mapped[str | None] = mapped_column(
        ForeignKey(REFERENCE_RECORDINGS_ID, ondelete=RESTRICT), nullable=True, index=True,
    )
    created_by: Mapped[str | None] = mapped_column(
        ForeignKey(USERS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    song: Mapped[Song] = relationship(back_populates="generations")
    version: Mapped[Version | None] = relationship(back_populates="generations")
    reference_recording: Mapped[ReferenceRecording | None] = relationship(lazy="joined")
    src_generation: Mapped[Generation | None] = relationship(
        remote_side=[id], foreign_keys=[src_generation_id],
    )
    scores: Mapped[list[Score]] = relationship(
        back_populates="generation", cascade=DELETE_ORPHANS,
    )
    rating: Mapped[Rating | None] = relationship(
        back_populates="generation", uselist=False, cascade=DELETE_ORPHANS,
    )

    @validates("generation_params")
    def _validate_generation_params(self, _key: str, value: object) -> dict | None:
        return _validate_generation_params(value, StoredGenerationParams)

    @validates("whisper_cues")
    def _validate_whisper_cues(self, _key: str, value: object) -> list[dict] | None:
        return stored_whisper_cues(value)


class Playlist(ShareMixin, Base):
    __tablename__ = "playlists"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    title: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(
        String(PLAYLIST_SLUG_MAX_LENGTH), unique=True, index=True,
        default="", server_default="",
    )
    cover_key: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str | None] = mapped_column(
        ForeignKey(USERS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, onupdate=utcnow)
    last_played_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    last_played_song_id: Mapped[str | None] = mapped_column(
        ForeignKey(SONGS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )

    entries: Mapped[list[PlaylistEntry]] = relationship(
        back_populates="playlist", cascade=DELETE_ORPHANS,
        order_by="PlaylistEntry.position",
    )


class PlaylistEntry(Base):
    __tablename__ = "playlist_entries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    playlist_id: Mapped[str] = mapped_column(ForeignKey("playlists.id"), index=True)
    generation_id: Mapped[str] = mapped_column(
        ForeignKey(GENERATIONS_ID, ondelete="CASCADE"), index=True,
    )
    position: Mapped[int] = mapped_column(Integer)
    added_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    playlist: Mapped[Playlist] = relationship(back_populates="entries")
    generation: Mapped[Generation] = relationship()


class Score(Base):
    __tablename__ = "scores"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    generation_id: Mapped[str] = mapped_column(ForeignKey(GENERATIONS_ID), index=True)
    scorer: Mapped[str] = mapped_column(String(50))
    value: Mapped[dict] = mapped_column(JSON)
    scored_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    generation: Mapped[Generation] = relationship(back_populates="scores")


class Rating(Base):
    __tablename__ = "ratings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    generation_id: Mapped[str] = mapped_column(ForeignKey(GENERATIONS_ID), unique=True)
    rating: Mapped[float] = mapped_column(Float)
    notes: Mapped[str] = mapped_column(Text, default="")
    rated_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    generation: Mapped[Generation] = relationship(back_populates="rating")


class AvailableModel(Base):
    __tablename__ = "available_models"

    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class GenerationPreset(Base):
    __tablename__ = "generation_presets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(100))
    model_mode: Mapped[str] = mapped_column(String(10))
    params: Mapped[dict] = mapped_column(JSON, default=dict)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    created_by: Mapped[str | None] = mapped_column(
        ForeignKey(USERS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, onupdate=utcnow)

    @validates("params")
    def _validate_params(self, _key: str, value: object) -> dict:
        return BaseGenerationParams.model_validate(value).model_dump(exclude_none=True)


class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (
        CheckConstraint(
            "error_message IS NULL OR ("
            "COALESCE(json_typeof(error_message->'key'), '') = 'string' "
            "AND COALESCE(json_typeof(error_message->'values'), '') = 'object')",
            name="ck_jobs_error_message_shape",
        ),
        CheckConstraint(
            "queue_reason_message IS NULL OR ("
            "COALESCE(json_typeof(queue_reason_message->'key'), '') = 'string' "
            "AND COALESCE(json_typeof(queue_reason_message->'values'), '') = 'object')",
            name="ck_jobs_queue_reason_message_shape",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    type: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(20), default=JobStatus.QUEUED, index=True)
    progress: Mapped[float] = mapped_column(Float, default=0.0)
    phase: Mapped[str | None] = mapped_column(String(20), nullable=True)
    generation_started_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    take_index: Mapped[int | None] = mapped_column(Integer, nullable=True)
    take_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    current_epoch: Mapped[int | None] = mapped_column(Integer, nullable=True)
    train_epochs: Mapped[int | None] = mapped_column(Integer, nullable=True)
    training_started_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    completed_takes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_message: Mapped[Message | None] = mapped_column(MessageColumn, nullable=True)
    error_type: Mapped[str | None] = mapped_column(String(30), nullable=True)
    retry_after_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    queue_reason_message: Mapped[Message | None] = mapped_column(MessageColumn, nullable=True)
    payload: Mapped[JobPayload | None] = mapped_column(JobPayloadColumn, nullable=True)
    run_after: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey(USERS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )
    song_id: Mapped[str | None] = mapped_column(
        ForeignKey(SONGS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )
    album_id: Mapped[str | None] = mapped_column(
        ForeignKey(ALBUMS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )
    version_id: Mapped[str | None] = mapped_column(
        ForeignKey("versions.id", ondelete=SET_NULL), nullable=True, index=True,
    )
    session_key: Mapped[str | None] = mapped_column(
        "session_id", String(SESSION_ID_LENGTH), ForeignKey("user_sessions.id", ondelete=SET_NULL),
        nullable=True, index=True,
    )
    owner_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    owner_generation: Mapped[str | None] = mapped_column(Text, nullable=True)
    heartbeat_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    started_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    album: Mapped[Album | None] = relationship()


class AlbumCoverSuggestion(Base):
    __tablename__ = "album_cover_suggestions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    album_id: Mapped[str] = mapped_column(
        ForeignKey(ALBUMS_ID, ondelete="CASCADE"), nullable=False, index=True,
    )
    job_id: Mapped[str] = mapped_column(
        ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True,
    )
    png_path: Mapped[str] = mapped_column(String(500), nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    album: Mapped[Album] = relationship(back_populates="cover_suggestions")
    job: Mapped[Job] = relationship()


# ── Auth ────────────────────────────────────────────────────────────


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(
            "theme IN (" + ", ".join(repr(choice.value) for choice in ThemeChoice) + ")",
            name="ck_users_theme",
        ),
        CheckConstraint(f"kind IN ({', '.join(repr(kind.value) for kind in AccountKind)})",
                        name="ck_users_kind"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    username: Mapped[str] = mapped_column(String(USERNAME_MAX_LENGTH))
    role: Mapped[str] = mapped_column(String(20), default="user")
    default_generation_config: Mapped[str | None] = mapped_column(
        String(36), nullable=True, default=None,
    )
    theme: Mapped[str] = mapped_column(
        String(6),
        nullable=False,
        default=ThemeChoice.SYSTEM,
        server_default=ThemeChoice.SYSTEM.value,
    )
    kind: Mapped[AccountKind] = mapped_column(
        Enum(AccountKind, native_enum=False, create_constraint=False, length=6,
             values_callable=lambda kinds: [kind.value for kind in kinds]),
        nullable=False, default=AccountKind.PERSON, server_default=AccountKind.PERSON.value)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, onupdate=utcnow)

    sessions: Mapped[list[UserSession]] = relationship(
        back_populates="user", cascade=DELETE_ORPHANS,
    )


REFERENCE_FILENAME_MAX_LENGTH: Final = 255


class ReferenceRecording(Base):
    """One uploaded reference audio file; the row, not the directory, is the owner's quota."""

    __tablename__ = "reference_recordings"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey(USERS_ID, ondelete=RESTRICT), nullable=False, index=True,
    )
    storage_path: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    original_filename: Mapped[str] = mapped_column(
        String(REFERENCE_FILENAME_MAX_LENGTH), nullable=False,
    )
    size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    duration_sec: Mapped[float | None] = mapped_column(Float, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    is_kept: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    unused_since: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)


class ResourceEventCursor(Base):
    """Per-user allocator retained independently from delivered event history."""

    __tablename__ = "resource_event_cursors"

    user_id: Mapped[str] = mapped_column(
        ForeignKey(USERS_ID, ondelete="CASCADE"), primary_key=True,
    )
    high_water_mark: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)


class ResourceEvent(Base):
    """Durable user-scoped invalidation event with historical resource IDs."""

    __tablename__ = "resource_events"
    __table_args__ = (
        UniqueConstraint("user_id", "sequence", name="uq_resource_event_user_sequence"),
        UniqueConstraint("kind", "generation_id", name="uq_resource_event_kind_generation"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey(USERS_ID, ondelete="CASCADE"), nullable=False,
    )
    sequence: Mapped[int] = mapped_column(BigInteger, nullable=False)
    kind: Mapped[str] = mapped_column(String(50), nullable=False)
    resource_type: Mapped[str] = mapped_column(String(30), nullable=False)
    resource_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    generation_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TZDateTime, nullable=False, default=utcnow, index=True,
    )


class UserSession(Base):
    __tablename__ = "user_sessions"

    id: Mapped[str] = mapped_column(String(SESSION_ID_LENGTH), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey(USERS_ID), index=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TZDateTime)
    stored_refresh_token: Mapped[str | None] = mapped_column("refresh_token", Text, nullable=True)
    stored_id_token: Mapped[str | None] = mapped_column("id_token", Text, nullable=True)
    account_language: Mapped[str | None] = mapped_column(
        String(MAX_ACCOUNT_LANGUAGE_CHARS), nullable=True,
    )
    stored_account_theme: Mapped[str | None] = mapped_column("account_theme", Text, nullable=True)

    user: Mapped[User] = relationship(back_populates="sessions")

    @property
    def refresh_token(self) -> SecretStr | None:
        """The issuer's refresh token, wrapped so no repr, log or response prints it."""
        if self.stored_refresh_token is None:
            return None
        return SecretStr(self.stored_refresh_token)

    @property
    def id_token(self) -> SecretStr | None:
        """The sign-in's ID token, wrapped like the refresh token and ending with this row."""
        if self.stored_id_token is None:
            return None
        return SecretStr(self.stored_id_token)

    @property
    def account_theme(self) -> AccountTheme | None:
        """Light or dark; a stored text this version does not know is no choice."""
        return AccountTheme.read(self.stored_account_theme)


class RateLimitSetting(Base):
    __tablename__ = "rate_limit_settings"
    __table_args__ = (
        UniqueConstraint("user_id", "setting_key", name="uq_rate_limit_user_key",
                         postgresql_nulls_not_distinct=True),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey(USERS_ID, ondelete="CASCADE"), nullable=True, index=True,
    )
    setting_key: Mapped[str] = mapped_column(String(50))
    value: Mapped[int] = mapped_column(Integer)
    value_text: Mapped[str | None] = mapped_column(String(100), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, onupdate=utcnow)


class Conversation(Base):
    """A user-scoped chat session. Each user has at most one active (non-archived)
    conversation at a time, held by a partial unique index; "new conversation" archives
    the current one and starts a fresh row. Messages attach via ``ChatMessage.conversation_id``.
    """

    __tablename__ = "conversations"
    __table_args__ = (
        Index(
            "uq_conversations_one_active_per_user", "user_id",
            unique=True, postgresql_where=text("archived_at IS NULL"),
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey(USERS_ID, ondelete="CASCADE"), index=True,
    )
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, onupdate=utcnow,
    )
    archived_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)

    messages: Mapped[list[ChatMessage]] = relationship(
        back_populates="conversation",
        cascade=DELETE_ORPHANS,
        order_by="ChatMessage.created_at",
    )
    summary: Mapped[ConversationSummary | None] = relationship(
        back_populates="conversation",
        uselist=False,
        cascade=DELETE_ORPHANS,
    )


class ConversationSummary(Base):
    """Rolling summary of older messages in a conversation.

    One row per conversation (unique FK). Updated in place when the
    conversation grows past the summarization threshold. The last-
    summarized message id is an exclusive upper bound — messages
    created *after* that row are kept verbatim in the prompt; everything
    up to and including it is represented by ``summary_text``.
    """

    __tablename__ = "conversation_summaries"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        unique=True, index=True,
    )
    summary_text: Mapped[str] = mapped_column(Text)
    last_summarized_message_id: Mapped[str | None] = mapped_column(
        ForeignKey("chat_messages.id", ondelete=SET_NULL), nullable=True,
    )
    message_count: Mapped[int] = mapped_column(Integer, default=0)
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, onupdate=utcnow,
    )

    conversation: Mapped[Conversation] = relationship(back_populates="summary")


class CowriterUserMemory(Base):
    """Durable per-user co-writer notes. Survives conversation archive."""

    __tablename__ = "cowriter_user_memories"

    user_id: Mapped[str] = mapped_column(
        ForeignKey(USERS_ID, ondelete="CASCADE"), primary_key=True,
    )
    body: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, onupdate=utcnow,
    )


class CowriterSongMemory(Base):
    """Durable per-song co-writer notes. Not a second lyrics store."""

    __tablename__ = "cowriter_song_memories"

    song_id: Mapped[str] = mapped_column(
        ForeignKey(SONGS_ID, ondelete="CASCADE"), primary_key=True,
    )
    body: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, onupdate=utcnow,
    )


class CowriterAlbumMemory(Base):
    """Optional album-scoped co-writer notes."""

    __tablename__ = "cowriter_album_memories"

    album_id: Mapped[str] = mapped_column(
        ForeignKey(ALBUMS_ID, ondelete="CASCADE"), primary_key=True,
    )
    body: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, onupdate=utcnow,
    )


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    song_id: Mapped[str | None] = mapped_column(
        ForeignKey(SONGS_ID, ondelete="CASCADE"), index=True, nullable=True,
    )
    conversation_id: Mapped[str | None] = mapped_column(
        ForeignKey("conversations.id", ondelete="CASCADE"),
        index=True, nullable=True,
    )
    role: Mapped[str] = mapped_column(String(10))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)

    conversation: Mapped[Conversation | None] = relationship(back_populates="messages")


class AceStepWorker(Base):
    __tablename__ = "acestep_workers"

    id: Mapped[str] = mapped_column(String(50), primary_key=True)
    host: Mapped[str] = mapped_column(String(255))
    port: Mapped[int] = mapped_column(Integer)
    gpu_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    vram_total_gb: Mapped[float | None] = mapped_column(Float, nullable=True)
    registered_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    last_register_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, onupdate=utcnow,
    )


class UserLora(Base):
    """User-trained LoRA adapter. One row per training run container.

    ``status`` moves through ``LoraStatus.DRAFT`` → ``QUEUED`` → ``PREPROCESSING``
    → ``TRAINING`` → ``EXPORTING`` → ``READY`` (or ``FAILED`` at any step).
    A first training its person cancels leads back to ``DRAFT``.
    ``storage_path`` points at the exported adapter dir once status is READY;
    it is None while draft/training.
    """

    __tablename__ = "user_loras"
    __table_args__ = (
        CheckConstraint(
            "error_message IS NULL OR ("
            "COALESCE(json_typeof(error_message->'key'), '') = 'string' "
            "AND COALESCE(json_typeof(error_message->'values'), '') = 'object')",
            name="ck_user_loras_error_message_shape",
        ),
        UniqueConstraint("user_id", "slug", name="uq_user_lora_user_slug"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(
        ForeignKey(USERS_ID, ondelete="CASCADE"), index=True,
    )
    name: Mapped[str] = mapped_column(String(100))
    slug: Mapped[str] = mapped_column(String(LORA_SLUG_MAX_LENGTH))
    model_mode: Mapped[str] = mapped_column(
        String(10),
        ForeignKey("available_models.id", name="fk_user_loras_model_mode_available_models"),
        default=MODEL_DEFAULT_MODE,
    )
    status: Mapped[str] = mapped_column(String(20), default="draft", index=True)
    storage_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    tensor_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    training_job_id: Mapped[str | None] = mapped_column(
        ForeignKey("jobs.id", ondelete=SET_NULL), nullable=True, index=True,
    )
    error_message: Mapped[Message | None] = mapped_column(MessageColumn, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True)
    deleted_at: Mapped[datetime | None] = mapped_column(TZDateTime, nullable=True, index=True)

    samples: Mapped[list[UserLoraSample]] = relationship(
        back_populates="user_lora",
        cascade=DELETE_ORPHANS,
        order_by="UserLoraSample.position",
    )


class UserLoraSample(Base):
    """An audio take inside a UserLora. Caption + lyrics live in DB; the
    on-disk sidecar ``.caption.txt`` / ``.lyrics.txt`` files are written
    only at training time and deleted afterward."""

    __tablename__ = "user_lora_samples"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_lora_id: Mapped[str] = mapped_column(
        ForeignKey("user_loras.id", ondelete="CASCADE"), index=True,
    )
    audio_path: Mapped[str] = mapped_column(String(500))
    caption: Mapped[str] = mapped_column(Text, default="")
    lyrics: Mapped[str] = mapped_column(Text, default="")
    position: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        TZDateTime, default=utcnow, onupdate=utcnow,
    )

    user_lora: Mapped[UserLora] = relationship(back_populates="samples")


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(
        ForeignKey(USERS_ID, ondelete=SET_NULL), nullable=True, index=True,
    )
    action: Mapped[str] = mapped_column(String(30), index=True)
    resource_type: Mapped[str] = mapped_column(String(30))
    resource_id: Mapped[str] = mapped_column(String(64), default="")
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow, index=True)
