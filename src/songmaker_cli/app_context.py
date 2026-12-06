"""Application context — single owner of all shared state."""

from __future__ import annotations

import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import Request
from pydantic import SecretStr
from sqlalchemy.orm import Session, sessionmaker
from tandem import WakeChannel
from webauth.config import SessionLifetime, WebAuthConfig, WebAuthSettingError
from webauth.proxies import TrustedProxies
from webauth.rate_limit import RedisRateLimitBackend

from songmaker_cli.constants import REDIS_RL_IP_PREFIX
from songmaker_cli.health_types import BackgroundLoopName, BackgroundLoopRegistry
from songmaker_cli.job_queue import app_wake_channel
from songmaker_cli.redis_client import SlotReleases
from songmaker_cli.worker_liveness import JobOwner, every_worker_kind_leases, owner_leases

if TYPE_CHECKING:
    from collections.abc import Iterator

    from redis import Redis
    from redis.asyncio import Redis as AsyncRedis
    from tandem import Leases

    from songmaker_cli.job_types import WorkerLivenessSignal
    from songmaker_cli.object_store import ObjectStore
    from songmaker_cli.settings import Settings


@dataclass
class AppContext:
    db: sessionmaker[Session]
    audio_dir: Path
    data_dir: Path
    signing_key: bytes
    redis: Redis
    async_redis: AsyncRedis
    """The asyncio client of the leases; the sync ``redis`` serves everything else."""
    wake_redis: AsyncRedis
    """The client that follows the wake channel, with no socket timeout."""
    object_store: ObjectStore
    """The bucket that holds what more than one web process needs."""
    owner_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    """Names this process on the jobs it runs; its lease in Redis says whether it lives."""
    owner_leases: Leases = field(init=False)
    kind_leases: dict[WorkerLivenessSignal, Leases] = field(init=False)
    """The leases of the workers of each kind; a kind's roster says whether one of them lives."""
    owner: JobOwner = field(init=False)
    """This process as the owner of its jobs, set once its lease is held."""
    wake_channel: WakeChannel = field(init=False)
    """The app's wake channel on the bounded client: where a job's cancel, and a queue's due row,
    are published."""
    following_wake_channel: WakeChannel = field(init=False)
    """The same channel on the client that follows it: where this process hears a wake."""
    slot_releases: SlotReleases = field(default_factory=SlotReleases)
    """The stream slot releases still running; the lifespan drains them before its loop closes."""
    background_loops: BackgroundLoopRegistry = field(
        default_factory=lambda: BackgroundLoopRegistry(tuple(BackgroundLoopName)),
    )
    """The background loops' health and the process's one shutting-down state."""

    def __post_init__(self) -> None:
        self.owner_leases = owner_leases(self.async_redis)
        self.kind_leases = every_worker_kind_leases(self.async_redis)
        self.wake_channel = app_wake_channel(self.async_redis)
        self.following_wake_channel = app_wake_channel(self.wake_redis)


# The setting that supplies each webauth field songmaker's start path can have refused, as the
# field or as the other value of a relation (`peer`); a field absent here (the realm's client id,
# the signing key) has no songmaker setting of its own.
SETTING_OF_REFUSED_WEBAUTH_FIELD = {
    "redirect_uri": "PUBLIC_BASE_URL",
    "post_logout_redirect_uri": "PUBLIC_BASE_URL",
    "issuer": "OIDC_ISSUER",
    "authorization_endpoint": "OIDC_ISSUER",
    "token_endpoint": "OIDC_ISSUER",
    "jwks_url": "OIDC_ISSUER",
    "end_session_endpoint": "OIDC_ISSUER",
    "admin_group": "REALM_ADMIN_GROUP",
    "login_group": "REALM_LOGIN_GROUP",
    "client_secret": "OIDC_CLIENT_SECRET_FILE",
    "idle_seconds": "SESSION_IDLE_SECONDS",
    "absolute_max_age_seconds": "SESSION_ABSOLUTE_MAX_AGE",
    "allowed_hosts_exact": "ALLOWED_HOSTS",
    "cookie_secure": "COOKIE_SECURE",
    "raw": "TRUSTED_PROXIES",
}
REFUSED_SETTING_SENTENCE = "{setting} is refused: {rule}"
REFUSED_FIELD_SENTENCE = "webauth refused {field}: {rule}"


@contextmanager
def naming_refused_webauth_setting() -> Iterator[None]:
    """Stop with one sentence that names the setting webauth refused and its rule, never the
    value, in place of webauth's own parameter names, the other value of a relation included."""
    try:
        yield
    except WebAuthSettingError as refusal:
        rule = refusal.rule
        if refusal.peer is not None:
            peer = SETTING_OF_REFUSED_WEBAUTH_FIELD.get(refusal.peer, refusal.peer)
            rule = f"{rule} {peer}"
        setting = SETTING_OF_REFUSED_WEBAUTH_FIELD.get(refusal.field)
        if setting is None:
            sentence = REFUSED_FIELD_SENTENCE.format(field=refusal.field, rule=rule)
        else:
            sentence = REFUSED_SETTING_SENTENCE.format(setting=setting, rule=rule)
        raise ValueError(sentence) from None


def parse_trusted_proxies(settings: Settings) -> TrustedProxies:
    """Read TRUSTED_PROXIES. Raises at startup on an unparsable entry."""
    return TrustedProxies.parse(settings.trusted_proxies)


def allowed_hosts(settings: Settings) -> tuple[str, ...]:
    """ALLOWED_HOSTS entries: exact host names, the Origin allowlist."""
    return tuple(entry.strip() for entry in settings.allowed_hosts.split(",") if entry.strip())


def build_web_auth_config(ctx: AppContext, settings: Settings) -> WebAuthConfig:
    """The auth library's view of this deployment, assembled from songmaker's."""
    return WebAuthConfig(
        session_secret=SecretStr(ctx.signing_key.decode()),
        rate_limits=RedisRateLimitBackend(ctx.redis, key_prefix=REDIS_RL_IP_PREFIX),
        allowed_hosts_exact=frozenset(allowed_hosts(settings)),
        session_lifetime=SessionLifetime(
            idle_seconds=settings.session_idle_seconds,
            absolute_max_age_seconds=settings.session_absolute_max_age_seconds,
        ),
        cookie_secure=settings.cookie_secure,
    )


def get_app_context(request: Request) -> AppContext:
    """FastAPI dependency: extract AppContext from app state."""
    return request.app.state.ctx


def get_db_session(request: Request) -> Iterator[Session]:
    """FastAPI dependency: yield a SQLAlchemy session from AppContext."""
    ctx: AppContext = request.app.state.ctx
    session = ctx.db()
    try:
        yield session
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
