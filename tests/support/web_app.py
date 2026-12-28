"""The songmaker web app for tests: full app, bare router, their client, accounts and Redis."""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Final

import fakeredis
import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from support.issuer_slot import IssuerSlot
from support.job_owner import an_owner
from support.object_store import an_object_store
from support.redis_server import aged_epochs
from tandem.testing import settle_epoch
from webauth.config import installed_web_auth_config
from webauth.ports import AuthenticatedUser
from webauth.testing import SignedInSession, signed_in_session

from songmaker_acestep_engine.constants import admitted_key, lm_failure_key, worker_state_key
from songmaker_cli.app_context import AppContext
from songmaker_cli.auth_stores import DatabaseSignInTransaction
from songmaker_cli.constants import REDIS_KEY_PREFIX
from songmaker_cli.db.models import User
from songmaker_cli.job_types import WorkerLivenessSignal
from songmaker_cli.words import SOURCE_LANGUAGE, Key, text
from songmaker_cli.worker_liveness import WORKER_KINDS, worker_kind_leases

if TYPE_CHECKING:
    from redis import Redis
    from support.issuer_slot import RealmIssuer

    from songmaker_cli.object_store import ObjectStore

TEST_SECRET = b"a" * 64
TEST_ORIGIN: Final = "https://testserver"
BUILT_SHELL: Final = '<html lang="en">Songmaker</html>'
ANNOUNCER_CHUNK: Final = "_app/immutable/announcer.js"
# The route announcer's style as SvelteKit's client bundles it, inside a string.
_ANNOUNCER_SCRIPT: Final = (
    """const announcer = '<div id="svelte-announcer" style="position: absolute"></div>';\n"""
)


def write_web_build(project_root: Path, index_html: str = BUILT_SHELL) -> Path:
    """Write a build the page shell loads below `project_root`, beside any file already there."""
    build = project_root / "frontend" / "build"
    announcer = build / ANNOUNCER_CHUNK
    announcer.parent.mkdir(parents=True, exist_ok=True)
    announcer.write_text(_ANNOUNCER_SCRIPT)
    (build / "index.html").write_text(index_html)
    return build


def make_fake_redis() -> fakeredis.FakeRedis:
    return fakeredis.FakeRedis(decode_responses=True)


class _KeyView:
    """The keys of a fake Redis server, read and written from the test's own thread."""

    def __init__(self, server: fakeredis.FakeServer) -> None:
        self._view = fakeredis.FakeRedis(server=server, decode_responses=True)

    def __contains__(self, key: str) -> bool:
        return bool(self._view.exists(key))

    def __getitem__(self, key: str) -> str:
        return self._view.get(key)

    def __setitem__(self, key: str, value: str) -> None:
        self._view.set(key, value)

    def add_members(self, key: str, *members: str) -> None:
        if members:
            self._view.sadd(key, *members)


class SettledFakeAsyncRedis(fakeredis.FakeAsyncRedis):
    """A process's asyncio client on a server that has run longer than any lock or lease lasts.

    ``store`` reads and writes the server's keys from the test's thread; ``another_process`` is a
    second client on the same server.
    """

    def __init__(self) -> None:
        self.server = fakeredis.FakeServer()
        super().__init__(server=self.server)
        self.store = _KeyView(self.server)
        for epoch_key, epoch_ms in aged_epochs().items():
            self.store[epoch_key] = str(epoch_ms)

    def another_process(self) -> fakeredis.FakeAsyncRedis:
        return fakeredis.FakeAsyncRedis(server=self.server)

    async def execute_command(self, *args, **options):
        """Run the command on a fresh connection, then free the idle one: a request of a
        ``TestClient`` that is not entered runs on a loop of its own, a fake's connection serves
        only its first, and a background task that the ending loop cancelled can leave its
        connection idle without having freed it."""
        await self.connection_pool.disconnect(inuse_connections=False)
        try:
            return await super().execute_command(*args, **options)
        finally:
            await self.connection_pool.disconnect(inuse_connections=False)


def make_fake_async_redis() -> fakeredis.FakeAsyncRedis:
    """The asyncio client of a process's leases; it holds nothing the sync fake holds."""
    return fakeredis.FakeAsyncRedis()


def arrange_fake_async_redis(
    target: fakeredis.FakeAsyncRedis | TestClient,
    arrangement: Callable[[fakeredis.FakeAsyncRedis], Awaitable[object]],
) -> None:
    """Run ``arrangement`` on a fake, or on the app's fake of a client that is entered.

    A fake takes ``arrangement`` in its own event loop and frees its connection of that loop: a
    connection a fake keeps after the loop ended cannot serve the next loop. An entered client's
    app runs it on the loop that serves its requests, which the app's connections stay on.
    """
    if isinstance(target, TestClient):
        async_redis = target.app.state.ctx.async_redis
        if target.portal is not None:
            target.portal.call(arrangement, async_redis)
            return
        target = async_redis

    async def arrange_and_disconnect() -> None:
        try:
            await arrangement(target)
        finally:
            await target.connection_pool.disconnect()

    asyncio.run(arrange_and_disconnect())


def hold_a_worker_lease(
    target: fakeredis.FakeAsyncRedis | TestClient,
    kind: WorkerLivenessSignal = WorkerLivenessSignal.MUSIC,
) -> None:
    """Make a worker of ``kind``, a music worker by default, hold a live lease on the fake."""
    arrange_fake_async_redis(
        target,
        lambda redis: worker_kind_leases(redis, kind).renew(WORKER_KINDS[kind].lease_family),
    )


def publish_worker_heartbeat(
    target: fakeredis.FakeAsyncRedis | TestClient,
    worker_id: str,
    state: Mapping[str, object] | None,
    *,
    queue_depth: int | None = None,
) -> None:
    """Make the GPU worker ``worker_id`` publish ``state`` as its heartbeat on the fake.

    No state means the worker publishes none: a heartbeat it published earlier is gone.
    """

    async def publish(redis: fakeredis.FakeAsyncRedis) -> None:
        if state is None:
            await redis.delete(worker_state_key(worker_id))
        else:
            await redis.set(worker_state_key(worker_id), json.dumps(dict(state)))
        if queue_depth:
            await redis.sadd(admitted_key(worker_id), *(f"job-{n}" for n in range(queue_depth)))

    arrange_fake_async_redis(target, publish)


def record_lm_failure(
    target: fakeredis.FakeAsyncRedis | TestClient, worker_id: str, value: bytes | None = b"sft",
) -> None:
    """Make the GPU worker ``worker_id`` leave ``value`` as its LM-failure marker on the fake.

    No value means the marker is gone.
    """
    arrange_fake_async_redis(
        target,
        lambda redis: (
            redis.delete(lm_failure_key(worker_id)) if value is None
            else redis.set(lm_failure_key(worker_id), value)
        ),
    )


async def settle_owner_leases(async_redis: fakeredis.FakeAsyncRedis) -> None:
    """Settle the app's epoch, so an absent lease reads GONE."""
    await settle_epoch(async_redis, key_prefix=REDIS_KEY_PREFIX)


def refusal_body(key: Key, **values: str) -> dict[str, object]:
    """The body a `Refusal` of this key answers, its sentence read from the catalog."""
    return {
        "detail": text(SOURCE_LANGUAGE, key, **values),
        "message": {"key": key, "values": values},
    }


class _SettledReleasesTestClient(TestClient):
    """A client whose request that is not entered ends only after its stream slot releases ran.

    That request runs on a loop of its own, which cancels a background release not yet done."""

    @contextlib.contextmanager
    def _portal_factory(self):
        with super()._portal_factory() as portal:
            yield portal
            if self.portal is None:
                ctx = getattr(self.app.state, "ctx", None)
                if ctx is not None:
                    portal.call(ctx.slot_releases.drain)


def web_client(app, **kwargs) -> TestClient:
    """Build a TestClient that reaches a songmaker web app over its real HTTPS origin.

    A request naming neither `Origin` nor `Sec-Fetch-Site` carries what a same-origin
    browser sends; one naming either goes out as written. Unless the caller passes `cookies`, the
    client holds the session cookies of the person `make_router_app` signed the app in as."""
    client = _SettledReleasesTestClient(app, base_url=TEST_ORIGIN, **kwargs)
    client.event_hooks = {"request": [_add_same_origin_fetch_metadata]}
    if "cookies" not in kwargs:
        hold_session_cookies(client, getattr(app.state, "signed_in_cookies", {}))
    return client


def _add_same_origin_fetch_metadata(request: httpx.Request) -> None:
    if "origin" not in request.headers and "sec-fetch-site" not in request.headers:
        request.headers["Sec-Fetch-Site"] = "same-origin"


def install_app_context(app, ctx) -> None:
    """Give a bare test app what ``create_app`` installs on the real one: the context and the
    composition call, whose stack answers every request.

    Call it after the app's last route. The realm is unreachable until a test calls
    ``RealmIssuer.serve(app)``. The settings are read uncached, so a test that shapes its
    environment after building its app still gets its own values back from ``get_settings()``.
    """
    from songmaker_cli.redis_client import RedisHttpMetrics
    from songmaker_cli.server import build_web_auth
    from songmaker_cli.settings import RealmSettings, Settings

    slot = IssuerSlot()
    app.state.ctx = ctx
    app.state.issuer_slot = slot
    app.state.http_metrics = RedisHttpMetrics(ctx.redis)
    auth = build_web_auth(
        ctx, Settings(), RealmSettings(),
        script_hashes=(), issuer_calls=slot.calls(), wall_clock=slot.clock,
    )
    app.state.web_auth = auth
    auth.install(app, bearer=None, people=None)


def make_app_context(
    *, db: sessionmaker[Session], audio_dir: Path, data_dir: Path, redis=None,
    async_redis=None, signing_key: bytes = TEST_SECRET,
    object_store: ObjectStore | None = None,
) -> AppContext:
    """A context on fakes for the asyncio side, over the caller's database and Redis fakes."""
    if redis is None:
        redis = make_fake_redis()
    if async_redis is None:
        async_redis = make_fake_async_redis()
    ctx = AppContext(
        object_store=an_object_store() if object_store is None else object_store,
        db=db, audio_dir=audio_dir, data_dir=data_dir, signing_key=signing_key, redis=redis,
        async_redis=async_redis,
    )
    ctx.owner = an_owner(ctx.owner_id)
    return ctx


def make_router_ctx(
    tmp_path: Path,
    *,
    db: sessionmaker[Session],
    seed_db: Callable[[Session], None] | None = None,
    object_store: ObjectStore | None = None,
) -> AppContext:
    """Build a router context on the required ``db``, committing seed data.

    The caller passes its database; no default builds one. Its store is ``object_store``, else
    the run's."""
    ctx = make_app_context(
        db=db, audio_dir=tmp_path / "audio", data_dir=tmp_path / "data", redis=make_fake_redis(),
        object_store=object_store,
    )
    if seed_db is not None:
        with ctx.db() as session:
            seed_db(session)
            session.commit()
    return ctx


def make_router_app(ctx: AppContext, *, user: AuthenticatedUser | None = None) -> FastAPI:
    """Mount the API router on an existing context, without middleware or lifecycle.

    With a ``user``, the app opens a real session for that account, creating the account when the
    context has none, and the clients ``web_client`` builds on the app send its cookies. Requests
    pass the real gate either way; without a ``user`` they are signed out.
    """
    from songmaker_cli.api import router
    from songmaker_cli.audio_paths import AudioPathRejectedError
    from songmaker_cli.refusals import install_refusal_handler
    from songmaker_cli.server import audio_path_rejected_handler

    app = FastAPI()
    app.add_exception_handler(AudioPathRejectedError, audio_path_rejected_handler)
    install_refusal_handler(app)
    app.include_router(router)
    install_app_context(app, ctx)
    if user is not None:
        app.state.signed_in_cookies = _sign_in_account(ctx, app, user).cookies
    return app


def _sign_in_account(ctx: AppContext, app: FastAPI, user: AuthenticatedUser) -> SignedInSession:
    with ctx.db() as session:
        if session.get(User, user.id) is None:
            seed_user(session, user.username, user.role, user_id=user.id)
            session.commit()
    return sign_in_session(app, user.id)


def seed_user(
    session: Session, username: str, role: str = "user", *, user_id: str | None = None,
):
    """Add an account the way admission would: its id is the issuer's subject."""
    import uuid

    from webauth.ports import AccountKind

    from songmaker_cli.db.queries.auth import create_user

    return create_user(
        session, user_id or str(uuid.uuid4()), username, role, AccountKind.PERSON,
    )


def make_test_app(
    tmp_path: Path,
    seed_db: Callable | None = None,
    index_html: str | None = BUILT_SHELL,
    *,
    factory: sessionmaker[Session],
    issuer: RealmIssuer | None = None,
    redis: Redis | None = None,
    object_store: ObjectStore | None = None,
) -> tuple:
    """Create a full test app with real middleware on the required ``factory``.

    The caller passes its database; no default builds one. ``redis`` replaces the
    fake sync client, for a test that needs a Redis that fails; ``object_store`` replaces the
    test run's store. ``issuer`` is the realm the
    app's relying party talks to; without it the realm is unreachable.

    Returns (TestClient, sessionmaker) so callers can seed data or log in.
    ``seed_db`` receives a Session to add models before the app starts;
    ``index_html`` is the built page whose inline scripts the policy hashes, or ``None`` for a
    checkout without a build.
    """
    from songmaker_cli.server import create_app

    audio_dir = tmp_path / "audio"
    audio_dir.mkdir(exist_ok=True)
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    project_root = tmp_path
    (project_root / "pyproject.toml").write_text("[project]\nname = 'test'\n")
    if index_html is not None:
        write_web_build(project_root, index_html)

    with factory() as session:
        if seed_db is not None:
            seed_db(session)
        session.commit()

    ctx = make_app_context(
        db=factory, audio_dir=audio_dir, data_dir=data_dir,
        redis=make_fake_redis() if redis is None else redis, async_redis=SettledFakeAsyncRedis(),
        object_store=object_store,
    )
    slot = IssuerSlot()
    app = create_app(
        audio_dir, data_dir, project_root, ctx=ctx,
        issuer_calls=slot.calls(), wall_clock=slot.clock,
    )
    app.state.issuer_slot = slot
    if issuer is not None:
        issuer.serve(app)
    client = web_client(app, cookies={})
    return client, factory


def make_authenticated_user(
    user_id: str,
    *,
    role: str = "user",
    username: str | None = None,
) -> AuthenticatedUser:
    """Build a user, using the ID as the default username."""
    return AuthenticatedUser(
        id=user_id,
        username=user_id if username is None else username,
        role=role,
        agent=None,
    )


def sign_in_session(app, account_id: str, **opened: object) -> SignedInSession:
    """Open a session for the existing ``account_id`` through the library's test kit."""
    return signed_in_session(
        DatabaseSignInTransaction(app.state.ctx.db), installed_web_auth_config(app), account_id,
        **opened,
    )


def hold_session_cookies(client: TestClient, cookies: Mapping[str, str]) -> None:
    """Make ``client`` send ``cookies``, as a browser holds them after sign-in."""
    for name, value in cookies.items():
        client.cookies.set(name, value)


def sign_in_as(client: TestClient, username: str) -> SignedInSession:
    """Open a session for the seeded ``username`` and make ``client`` send its cookies."""
    with client.app.state.ctx.db() as session:
        account_id = session.query(User).filter_by(username=username).one().id
    opened = sign_in_session(client.app, account_id)
    hold_session_cookies(client, opened.cookies)
    return opened


def authed_test_app(
    tmp_path: Path, factory: sessionmaker[Session], username: str, seed_db: Callable,
) -> tuple[TestClient, sessionmaker[Session]]:
    """A test app seeded by ``seed_db`` with an open session for ``username``."""
    client, factory = make_test_app(tmp_path, seed_db=seed_db, factory=factory)
    sign_in_as(client, username)
    return client, factory
