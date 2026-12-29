"""Typed application settings — single source of truth for env config.

Reads ``.env`` (project root) automatically via pydantic-settings.
Constructed lazily via ``get_settings()`` on first call (lru_cached).

Tests construct ``Settings(...)`` directly with explicit kwargs and bypass
``get_settings()`` (or override the lru_cache).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Final, Self
from urllib.parse import urlsplit

from pydantic import BeforeValidator, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from webauth.admission import GroupPath

from songmaker_acestep_engine.settings import EngineSettings
from songmaker_cli.agent.settings import AgentSettings
from songmaker_cli.constants import (
    AUDIO_UPLOAD_BODY_MAX_BYTES,
    COVER_UPLOAD_BODY_MAX_BYTES,
    JSON_REQUEST_BODY_MAX_BYTES,
    SCORER_TIMEOUT_SECONDS,
    SESSION_ABSOLUTE_MAX_AGE_SECONDS_DEFAULT,
    SESSION_IDLE_SECONDS_DEFAULT,
    TEXT_ACCURACY_TIMEOUT_SECONDS,
)
from songmaker_cli.job_timing import (
    LORA_TRAINING_HEARTBEAT_STALE_THRESHOLD_SECONDS,
    acestep_sse_read_timeout_seconds,
    generate_job_heartbeat_stale_threshold_seconds,
)
from songmaker_cli.job_types import JobType

# The most a worker may hand music as one result: a take's WAV or a training's adapter. The
# take sets the size. Songmaker asks ACE-Step for `audio_format: "wav"`
# (songmaker_acestep_engine/client.py); the pinned vendor/acestep saves that with
# `torchaudio.save(..., backend="soundfile")` in acestep/audio_utils.py: stereo at 48 kHz, at
# most 4 bytes per sample (a float tensor saves as 32-bit FLOAT). A song request asks
# for at most SONG_DURATION_MAX_SECONDS (constants.py) as `audio_duration`. The product,
# 600 s * 48000 Hz * 2 channels * 4 bytes = 230,400,000 bytes, plus a header allowance, is
# rounded up to a whole 256 MiB. The bound covers every generated take. A repaint or cover
# follows its source's length, so one of a longer reimported source can exceed it and then
# fails as a refused take; raising the setting
# `generation_result_max_bytes` (environment GENERATION_RESULT_MAX_BYTES) admits it.
GENERATION_RESULT_MAX_BYTES: Final[int] = 256 * 1024 * 1024

# The web server's port: the CLI and server default.
DEFAULT_SERVER_PORT: Final = 8080

# What `/health/details` reports for an image built without the release build arguments.
UNRELEASED_TAG: Final[str] = "unreleased"
UNKNOWN_COMMIT: Final[str] = "unknown"

_PUBLIC_BASE_URL_SCHEMES: Final = frozenset({"http", "https"})
# urlsplit hands back a nonsense netloc verbatim ("http://https://host" splits
# into netloc "https:"), so the whole netloc must be a plain hostname or a
# bracketed IPv6 address with an optional numeric port. Credentials never
# match: a public base address carries none.
_PUBLIC_BASE_URL_NETLOC: Final = re.compile(
    r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?)*"
    r"|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?",
)


@dataclass(frozen=True)
class LoraTrainingJobConfig:
    """Explicit LoRA training payload owned by Songmaker settings."""

    lokr_linear_dim: int
    lokr_linear_alpha: int
    lokr_factor: int
    lokr_decompose_both: bool
    lokr_use_tucker: bool
    lokr_use_scalar: bool
    lokr_weight_decompose: bool
    learning_rate: float
    train_epochs: int
    train_batch_size: int
    gradient_accumulation: int
    save_every_n_epochs: int
    training_shift: float
    training_seed: int
    gradient_checkpointing: bool
    poll_interval_seconds: float

    def payload(self) -> dict[str, int | float | bool]:
        return {
            "lokr_linear_dim": self.lokr_linear_dim,
            "lokr_linear_alpha": self.lokr_linear_alpha,
            "lokr_factor": self.lokr_factor,
            "lokr_decompose_both": self.lokr_decompose_both,
            "lokr_use_tucker": self.lokr_use_tucker,
            "lokr_use_scalar": self.lokr_use_scalar,
            "lokr_weight_decompose": self.lokr_weight_decompose,
            "learning_rate": self.learning_rate,
            "train_epochs": self.train_epochs,
            "train_batch_size": self.train_batch_size,
            "gradient_accumulation": self.gradient_accumulation,
            "save_every_n_epochs": self.save_every_n_epochs,
            "training_shift": self.training_shift,
            "training_seed": self.training_seed,
            "gradient_checkpointing": self.gradient_checkpointing,
            "poll_interval_seconds": self.poll_interval_seconds,
        }


# Where the container runtime mounts secret files. songmaker_acestep_worker/constants.py
# keeps its own copy: the engine packages never import songmaker_cli.
SECRETS_DIRECTORY: Final[Path] = Path("/run/secrets")
DATABASE_PASSWORD_SECRET_FILE: Final[str] = "postgres_password"


def find_env_file() -> Path | None:
    """Walk up from CWD to find .env at the project root.

    Honors ``SONGMAKER_SKIP_ENV_FILE`` (any value) to bypass loading
    entirely — used by the test suite so .env values do not leak into
    monkeypatched env tests.
    """
    import os as _os
    if "SONGMAKER_SKIP_ENV_FILE" in _os.environ:
        return None
    cwd = Path.cwd().resolve()
    for parent in (cwd, *cwd.parents):
        candidate = parent / ".env"
        if candidate.exists():
            return candidate
        if (parent / "pyproject.toml").exists():
            return None
    return None


def process_environment_variable(name: str) -> str | None:
    """A variable of the process environment, which the env file does not feed.

    botocore reads the platform's store variables from here alone, so the web checks it too.
    """
    return os.environ.get(name) or None


def _split_token_clients(value: str) -> list[str]:
    return [entry.strip() for entry in value.split(",")]


def _group_path(value: object) -> object:
    return GroupPath(value) if isinstance(value, str) else value


# NoDecode: pydantic-settings would JSON-decode an environment value for a dataclass field
# before any validator ran.
_RealmGroup = Annotated[GroupPath, NoDecode, BeforeValidator(_group_path)]
_OptionalRealmGroup = Annotated[GroupPath | None, NoDecode, BeforeValidator(_group_path)]


class RealmSettings(BaseSettings):
    """The platform's realm names for the web app, read from its ``REALM_`` keys.

    The one owner of these names: the client the sign-in uses, the groups that admit, administer
    and reach the MCP endpoint, the person's own agent's client, scope and group, and the group
    that admits to the AI gateway. The environment is the only source, so ``.env`` never feeds
    it. Only the web reads it, so the workers start without the keys. ``REALM_MCP_CLIENT_ID`` and
    ``REALM_MCP_SCOPE`` are set together or not at all and turn the MCP endpoint on;
    ``REALM_AGENT_GROUP`` is always parsed and validated, and required while it is on, and
    ``REALM_AI_GROUP`` likewise, required through ``require_ai_group`` once the gateway is
    configured. A refusal names its key and never echoes the value.
    """

    model_config = SettingsConfigDict(hide_input_in_errors=True)

    client_id: str = Field(min_length=1, validation_alias="REALM_CLIENT_ID")
    login_group: _RealmGroup = Field(validation_alias="REALM_LOGIN_GROUP")
    admin_group: _RealmGroup = Field(validation_alias="REALM_ADMIN_GROUP")
    mcp_group: _RealmGroup = Field(validation_alias="REALM_MCP_GROUP")
    mcp_scope: str | None = Field(None, min_length=1, validation_alias="REALM_MCP_SCOPE")
    agent_group: _OptionalRealmGroup = Field(None, validation_alias="REALM_AGENT_GROUP")
    ai_group: _OptionalRealmGroup = Field(None, validation_alias="REALM_AI_GROUP")
    mcp_client_id: str | None = Field(None, min_length=1, validation_alias="REALM_MCP_CLIENT_ID")

    @model_validator(mode="after")
    def _groups_and_mcp_values_agree(self) -> Self:
        if (self.mcp_client_id is None) != (self.mcp_scope is None):
            raise ValueError(
                "REALM_MCP_CLIENT_ID and REALM_MCP_SCOPE are set together or not at all",
            )
        if self.mcp_client_id is not None and self.agent_group is None:
            raise ValueError("REALM_AGENT_GROUP is required while the MCP endpoint is on")
        return self

    def require_ai_group(self) -> GroupPath:
        """The group that admits to the AI gateway, which the web needs once it is configured."""
        if self.ai_group is None:
            raise ValueError("REALM_AI_GROUP is required while the AI gateway is configured")
        return self.ai_group


class RedisConnectionSettings(BaseSettings):
    """The settings every Redis connection needs.

    Processes that must not require the app's other settings or secrets (the
    worker healthcheck) read them through this type; ``REDIS_URL`` has no
    default. It names the user, and the secret file ``redis_password`` holds that
    user's password; without one the client sends none.
    """

    model_config = SettingsConfigDict(
        extra="ignore",
        case_sensitive=False,
        # A missing directory would make pydantic-settings warn.
        secrets_dir=SECRETS_DIRECTORY if SECRETS_DIRECTORY.is_dir() else None,
        # The input dict of a failed validation would show a loaded secret.
        hide_input_in_errors=True,
    )

    redis_url: str
    redis_password: SecretStr | None = None


class Settings(RedisConnectionSettings):
    """Validated application settings, loaded from env, .env and the secret files.

    All env reads in ``src/songmaker_cli`` and ``src/songmaker_acestep_worker`` go
    through this class. Required fields raise at startup if missing.
    Optional fields have explicit, named defaults that are visible in
    code review (no fallback chains, no sentinel coercion).
    """

    # Precedence: constructor, environment, .env, then the inherited secret files.
    model_config = SettingsConfigDict(
        env_file=find_env_file(),
        env_file_encoding="utf-8",
        extra="forbid",
        env_nested_delimiter="__",
    )

    # ── Required (no defaults — startup fails if missing) ─────────────
    database_url: str
    session_secret: Annotated[SecretStr, Field(min_length=1)]
    songmaker_internal_token: Annotated[SecretStr, Field(min_length=1)]
    # Optional so direct runs and tests start; /metrics answers 503 while unset.
    songmaker_monitoring_token: SecretStr | None = None
    # The object store's bucket; only the web uses the store and refuses to start without one.
    songmaker_s3_bucket: str | None = None

    @field_validator("songmaker_commit", mode="before")
    @classmethod
    def blank_commit_is_missing(cls, value: object) -> object:
        """An unset build argument reaches the image as an empty ENV: that is "missing"."""
        if isinstance(value, str) and not value.strip():
            return UNKNOWN_COMMIT
        return value

    @field_validator("scoring_whisper_model_dir", "scoring_audiobox_checkpoint", mode="before")
    @classmethod
    def blank_model_path_is_unset(cls, value: object) -> object:
        """An empty value would read as the current directory, not as unset."""
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("token_clients")
    @classmethod
    def token_clients_have_no_empty_entry(cls, value: str) -> str:
        """An empty list admits no client; an empty entry in a non-empty list is a typo."""
        if value and "" in _split_token_clients(value):
            raise ValueError("TOKEN_CLIENTS has an empty entry")
        return value

    @field_validator("public_base_url")
    @classmethod
    def public_base_url_is_a_bare_origin(cls, value: str) -> str:
        """Store scheme://host[:port]; a query or fragment is dropped, a path refused."""
        raw = value.strip()
        if not raw:
            return ""
        parsed = urlsplit(raw)
        if parsed.scheme not in _PUBLIC_BASE_URL_SCHEMES or not _PUBLIC_BASE_URL_NETLOC.fullmatch(
            parsed.netloc,
        ):
            raise ValueError(
                f"PUBLIC_BASE_URL={raw!r} is not an absolute http:// or https:// URL "
                "with a plain host[:port]",
            )
        if parsed.path not in ("", "/"):
            raise ValueError(
                f"PUBLIC_BASE_URL={raw!r} carries a path ({parsed.path!r}); configure the "
                "bare origin (scheme://host[:port]), a subdirectory deployment is not supported",
            )
        return f"{parsed.scheme}://{parsed.netloc}"

    @property
    def release_tag(self) -> str:
        """The running image's release tag: `v` plus its service version, if built with one."""
        version = self.service_version.strip()
        return f"v{version}" if version else UNRELEASED_TAG

    @property
    def token_client_ids(self) -> frozenset[str]:
        """The admitted `azp` values, trimmed; matched exactly and case-sensitively."""
        if not self.token_clients:
            return frozenset()
        return frozenset(_split_token_clients(self.token_clients))

    def job_time_limit_seconds(self, job_type: JobType, *, repeats: int) -> int:
        """How long a claimed job may run: the limit of its type, once for each of its repeats."""
        per_repeat = (
            self.lora_training_job_timeout
            if job_type is JobType.LORA_TRAINING
            else self.worker_job_timeout
        )
        return per_repeat * repeats

    @model_validator(mode="after")
    def validate_job_timeout_orders(self) -> Settings:
        """Keep scheduler, reaper, and worker silent-worker bounds ordered."""
        sse_read_timeout = acestep_sse_read_timeout_seconds(
            EngineSettings().acestep_poll_timeout,
        )
        generate_reaper_threshold = generate_job_heartbeat_stale_threshold_seconds(
            sse_read_timeout,
        )
        if not sse_read_timeout < generate_reaper_threshold < self.worker_job_timeout:
            raise ValueError(
                "Generation timeout order must be SSE read < reaper < worker job timeout "
                f"({sse_read_timeout} < {generate_reaper_threshold} < "
                f"{self.worker_job_timeout})",
            )
        if not (
            self.lora_training_poll_interval_seconds
            < LORA_TRAINING_HEARTBEAT_STALE_THRESHOLD_SECONDS
            < self.lora_training_job_timeout
        ):
            raise ValueError(
                "LoRA training timeout order must be progress poll < reaper < worker job timeout "
                f"({self.lora_training_poll_interval_seconds} < "
                f"{LORA_TRAINING_HEARTBEAT_STALE_THRESHOLD_SECONDS} < "
                f"{self.lora_training_job_timeout})",
            )
        return self

    # ── HTTP server ───────────────────────────────────────────────────
    host: str = "127.0.0.1"
    request_timeout_seconds: int = Field(default=30, alias="REQUEST_TIMEOUT")
    # How long a web process that got SIGTERM lets its running co-writer turns finish; it stays
    # below the platform's 30 s grace period with the teardown that follows.
    web_drain_seconds: int = Field(default=20, gt=0)
    allowed_hosts: str = ""
    cors_origin: str | None = None
    # Comma list of the `azp` values of the OAuth clients whose access tokens
    # reach the person paths as the person behind them. Empty admits no token.
    token_clients: str = ""
    trusted_proxies: str = ""
    # The one owner of "what address am I reachable at from outside": the bare
    # origin of every share link and sign-in redirect. Behind a TLS-terminating
    # proxy the request's own scheme is wrong, so nothing derives it from the
    # request. Empty means unconfigured; the web app's sign-in refuses to start
    # without it.
    public_base_url: str = ""
    max_request_body_bytes: int = Field(default=JSON_REQUEST_BODY_MAX_BYTES)
    reference_audio_quota_bytes: int = Field(default=500_000_000, gt=0)
    reference_audio_quota_files: int = Field(default=50, gt=0)
    max_upload_body_bytes: int = Field(default=AUDIO_UPLOAD_BODY_MAX_BYTES)
    max_cover_upload_body_bytes: int = Field(default=COVER_UPLOAD_BODY_MAX_BYTES)
    generation_result_max_bytes: int = Field(default=GENERATION_RESULT_MAX_BYTES, gt=0)

    # ── Logging ───────────────────────────────────────────────────────
    # logline reads LOG_LEVEL from the environment itself; the field is declared so
    # extra="forbid" accepts the LOG_LEVEL a .env sets for the compose services.
    log_level: str = "INFO"

    # ── Database ──────────────────────────────────────────────────────
    database_pool_size: int = 5
    database_max_overflow: int = 10

    # ── Sessions / auth ───────────────────────────────────────────────
    session_idle_seconds: int = Field(
        default=SESSION_IDLE_SECONDS_DEFAULT, alias="SESSION_IDLE_SECONDS", ge=1,
    )
    session_absolute_max_age_seconds: int = Field(
        default=SESSION_ABSOLUTE_MAX_AGE_SECONDS_DEFAULT, alias="SESSION_ABSOLUTE_MAX_AGE", ge=1,
    )
    max_concurrent_sessions_per_user: int = Field(
        default=10, alias="MAX_CONCURRENT_SESSIONS_PER_USER", ge=1,
    )
    cookie_secure: bool = Field(default=True, alias="COOKIE_SECURE")
    # The OpenID Connect relying party. Both are required to serve the web app and are checked
    # only where the relying party is built, so workers start without them. The secret is a
    # file, never a value. The client id and the realm groups are `RealmSettings`.
    oidc_issuer: str | None = None
    oidc_client_secret_file: Path | None = None
    # The co-writer's gateway, read as AGENT__GATEWAY__ORIGIN, AGENT__GATEWAY__KEY_FILE,
    # AGENT__GATEWAY__CA_FILE; its group is `RealmSettings.ai_group`. Unset leaves the co-writer
    # unavailable; a partly set value stops startup.
    agent: AgentSettings | None = None

    # ── Rate limits ───────────────────────────────────────────────────
    generation_rate_limit_user: int = 30
    scoring_rate_limit_user: int = 100
    max_queue_depth: int = 100
    max_user_active_jobs: int = 10
    ip_rate_limit: int = 120
    # Range-request media (`/audio/*` and its Media-class siblings, see
    # `request_policies.py`) is a distinct budget class from plain API
    # calls (issue #257): a single MP3 played with normal scrubbing is
    # estimated at roughly 40 range requests (order-of-magnitude from
    # typical browser Range-chunking behavior -- estimated, not measured; no
    # cheap existing e2e report captured real counts). A user comparing
    # takes can move through several songs within a minute -- 40 * 5 songs =
    # 200 requests/min in ordinary use. 600 leaves 3x headroom for
    # aggressive seeking while still bounding disk I/O per IP (not
    # unlimited).
    media_rate_limit: int = 600
    # SSE connection *opens* (issue #257), sized between the legitimate
    # worst case and the observed storm rate:
    #   legitimate worst case: a normal page load opens one resource-events
    #   stream plus one job stream per active job. At the
    #   `max_user_active_jobs` default (10) that is 11 opens/load; 3 loads
    #   within a minute (full queue, operator reloads) = 33.
    #   storm rate: the operator incident's reconnect storm ran at roughly
    #   80 opens/min. It self-terminates, but not via a backoff -- there
    #   isn't one yet (that's the still-open #257 frontend slice).
    #   `MAX_POLL_ERRORS` (`frontend/src/lib/stores/jobs.ts`) is a plain
    #   error counter with no delay, closing the EventSource after 10
    #   failures; a 429 to an EventSource is also fatal per spec (no
    #   browser auto-reconnect), so the burst is short-lived either way.
    # 45 sits clearly above 33 and clearly below 80. This has no live
    # dependency on `max_user_active_jobs` -- raising that setting should
    # prompt re-checking this comment's math, not a settings cross-reference.
    # The resource-events endpoint additionally enforces its own tighter
    # per-user open limit (`resource_event_stream_open_limit` below).
    stream_rate_limit: int = 45
    # Resource-event SSE stream opens per user per
    # `RESOURCE_EVENT_STREAM_OPEN_WINDOW_SECONDS` (constants.py) — tighter
    # than `stream_rate_limit` above because this stream also holds a leased
    # DB connection for its whole lifetime (see resource_event_api.py). CI
    # overrides this the same way it overrides `ip_rate_limit`
    # (docker/docker-compose.test.yml): the e2e suite reuses one seeded user across
    # every browser context, so its opens are additive against this single
    # per-user budget in a way production traffic across many real users
    # never is.
    resource_event_stream_open_limit: int = 12
    # Raises webauth's sign-in budget (start, callback, logout) to this many requests in its
    # own window; unset keeps webauth's. Only the throwaway browser stack, which signs in
    # many times from one address, sets it. webauth refuses a non-positive value at start.
    sign_in_rate_limit: int | None = None
    # Concurrency lease for GET /api/jobs/{id}/stream (#331 Finding 2, and
    # review rounds 2026-09-01/02 on Finding 1 below). The endpoint takes no
    # request-scoped `Depends()` at all -- not `get_db_session`, and not
    # `get_current_user` either, because that dependency itself takes
    # `Depends(get_db_session)` and a first attempt that only dropped the
    # former still pinned a pool connection through the latter for the
    # whole stream. Auth and the access check instead run as plain function
    # calls against one short-lived `ctx.db()` session that closes before
    # the lease is acquired or the StreamingResponse exists (see
    # api_stream_job, which follows resource_event_api.py's
    # api_stream_resource_events exactly); every poll does the same (see
    # fetch_job_response). So no single job stream pins a pool connection
    # for its lifetime, and this lease is NOT a share of
    # database_pool_size/max_overflow the way the resource-event lease is;
    # it is a flat, hard concurrency cap against a runaway client (bug or
    # storm) opening far more job streams than any real page load does.
    # max_per_user mirrors max_user_active_jobs above (a user cannot
    # legitimately watch more job streams than active jobs); max_global
    # matches the already-vetted worst case in stream_rate_limit's comment
    # (one resource stream + one job stream per active job, several page
    # loads within a minute).
    job_stream_lease_max_per_user: int = 10
    job_stream_lease_max_global: int = 40

    # ── workers ─────────────────────────────────────────────────────
    # The limit per take: a generate job gets it once for each take it makes, every other job once,
    # except voice training, which gets its own limit (lora_training_job_timeout) once for each
    # recording of the voice.
    worker_job_timeout: int = 1000
    # Platform's grace period for music-worker and scoring-worker must stay above this drain plus
    # the stop work, or a stop kills running jobs; a change here moves both.
    worker_drain_timeout: int = 300
    max_user_loras: int = Field(default=10, ge=1)
    max_queued_lora_training_jobs: int = Field(default=2, ge=1)
    lora_training_job_timeout: int = Field(default=3600, gt=0)
    lora_training_lokr_linear_dim: int = Field(default=64, ge=1, le=256)
    lora_training_lokr_linear_alpha: int = Field(default=128, ge=1, le=512)
    lora_training_lokr_factor: int = -1
    lora_training_lokr_decompose_both: bool = False
    lora_training_lokr_use_tucker: bool = False
    lora_training_lokr_use_scalar: bool = False
    lora_training_lokr_weight_decompose: bool = True
    lora_training_learning_rate: float = Field(default=0.03, gt=0.0)
    lora_training_epochs: int = Field(default=500, ge=1)
    lora_training_batch_size: int = Field(default=1, ge=1)
    lora_training_gradient_accumulation: int = Field(default=4, ge=1)
    lora_training_save_every_n_epochs: int = Field(default=5, ge=1)
    lora_training_training_shift: float = Field(default=3.0, ge=0.0)
    lora_training_training_seed: int = 42
    lora_training_gradient_checkpointing: bool = False
    lora_training_poll_interval_seconds: float = Field(default=5.0, gt=0.0)
    music_max_jobs: int = 2
    scoring_max_jobs: int = 1
    scoring_device: str = "cpu"
    # Where the scoring worker's image keeps the pinned model files; unset in every other
    # service, and the scorers fail naming the setting at their first load.
    scoring_whisper_model_dir: Path | None = None
    scoring_audiobox_checkpoint: Path | None = None
    scorer_timeout_seconds: int = SCORER_TIMEOUT_SECONDS

    text_accuracy_timeout_seconds: int = TEXT_ACCURACY_TIMEOUT_SECONDS

    @property
    def lora_training_config(self) -> LoraTrainingJobConfig:
        return LoraTrainingJobConfig(
            lokr_linear_dim=self.lora_training_lokr_linear_dim,
            lokr_linear_alpha=self.lora_training_lokr_linear_alpha,
            lokr_factor=self.lora_training_lokr_factor,
            lokr_decompose_both=self.lora_training_lokr_decompose_both,
            lokr_use_tucker=self.lora_training_lokr_use_tucker,
            lokr_use_scalar=self.lora_training_lokr_use_scalar,
            lokr_weight_decompose=self.lora_training_lokr_weight_decompose,
            learning_rate=self.lora_training_learning_rate,
            train_epochs=self.lora_training_epochs,
            train_batch_size=self.lora_training_batch_size,
            gradient_accumulation=self.lora_training_gradient_accumulation,
            save_every_n_epochs=self.lora_training_save_every_n_epochs,
            training_shift=self.lora_training_training_shift,
            training_seed=self.lora_training_training_seed,
            gradient_checkpointing=self.lora_training_gradient_checkpointing,
            poll_interval_seconds=self.lora_training_poll_interval_seconds,
        )

    # ── Final deletion ────────────────────────────────────────────────
    # Days until the trash is purged, until an archived take is hard-deleted
    # (files + row) and until an unused, unkept reference recording is deleted.
    final_deletion_days: int = Field(
        default=30, ge=1, alias="FINAL_DELETION_DAYS",
    )

    # Days until an audit-log entry is deleted.
    audit_log_retention_days: int = Field(
        default=90, ge=1, alias="AUDIT_LOG_RETENTION_DAYS",
    )

    # ── Generation retention ──────────────────────────────────────────
    # Generations that are neither picked nor kept are auto-archived
    # after `generation_retention_days`.
    generation_retention_days: int = Field(
        default=7, alias="GENERATION_RETENTION_DAYS",
    )

    # ── Release (written into the image by the build arguments) ───────
    service_version: str = ""
    songmaker_commit: str = UNKNOWN_COMMIT

    # ── Filesystem roots (override via env for Docker volume mounts) ──
    audio_dir: str = "data/audio"
    data_dir: str = "data"

    # ── Secrets read outside the app's own fields ──────────────────────
    # postgres_password is joined to `database_url` by `db/database_url.py`;
    # hf_token is declared so extra="forbid" accepts the HF_TOKEN that
    # scripts/download_models.sh reads from the same .env.
    postgres_password: Annotated[SecretStr, Field(min_length=1)] | None = None
    hf_token: SecretStr | None = None


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide ``Settings`` singleton.

    First call constructs from env + .env. Subsequent calls return the
    cached instance. Tests should call ``get_settings.cache_clear()``
    between cases when they manipulate the environment.
    """
    return Settings()
