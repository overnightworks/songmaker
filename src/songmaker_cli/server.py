"""Songmaker server -- FastAPI backend for the web UI.

Serves the SvelteKit frontend, audio files, and REST API backed by PostgreSQL.

Usage:
    songmaker server [--port 8080] [--open]
"""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import partial
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from logline import configure, set_route
from starlette.middleware import Middleware
from webauth.page_shell import PageShell
from webauth.ports import WallClock
from webauth.web_auth import (
    IssuerCalls,
    OidcSignIn,
    WebAuth,
    WebAuthSettings,
    WebAuthStores,
)

from songmaker_cli.agent.backend import close_agent_backend, compose_agent_backend
from songmaker_cli.agent.mcp import (
    build_protected_resource,
    collect_route_tools,
    mount_mcp_front,
    running_mcp_front,
)
from songmaker_cli.app_context import (
    AppContext,
    build_web_auth_config,
    naming_refused_webauth_setting,
    parse_trusted_proxies,
)
from songmaker_cli.audio_paths import AudioPathRejectedError
from songmaker_cli.auth_api import sign_in_pages
from songmaker_cli.auth_stores import DatabaseSessionTransaction, DatabaseSignInTransaction
from songmaker_cli.config import find_project_root
from songmaker_cli.constants import (
    APP_NAME,
    GZIP_COMPRESS_LEVEL,
    GZIP_MINIMUM_SIZE_BYTES,
    HTTP_NOT_FOUND,
    ROOT_STATIC_FILES,
    ROOT_STATIC_PATHS,
    RootStaticFile,
)
from songmaker_cli.conversation_api import end_running_chat_turns
from songmaker_cli.cover_runner import cover_runner_loop, reconcile_reaped_cover_jobs
from songmaker_cli.health_types import BackgroundLoopName, BackgroundLoopRegistry
from songmaker_cli.lifecycle import (
    cleanup_expired_resource_events,
    cleanup_sessions,
    fail_jobs_of_dead_owners,
    owner_gone_reaper_loop,
    owner_lapse_loop,
    reap_stale_jobs,
    reconcile_crashed_loras,
    reconcile_ended_covers,
    resource_event_cleanup_loop,
    score_backfill_loop,
    session_cleanup_loop,
    stale_job_reaper_loop,
)
from songmaker_cli.middleware.gzip import SelectiveGZipMiddleware
from songmaker_cli.middleware.http_metrics import HttpMetricsMiddleware
from songmaker_cli.middleware.resource_stream_deadline import ResourceStreamDeadlineMiddleware
from songmaker_cli.object_store import ObjectStoreUnavailableError
from songmaker_cli.oidc_client import (
    build_admission_config,
    build_bearer_gate,
    build_oidc_client_config,
)
from songmaker_cli.page_language import APP_LANGUAGES, request_language
from songmaker_cli.refusals import (
    Refusal,
    install_refusal_handler,
    not_found_response,
    refusal_handler,
)
from songmaker_cli.request_policies import (
    API_PATH_PREFIX,
    MEDIA_PATH_PREFIX,
    SHARED_PATH_PREFIX,
    SIGN_IN_PATHS,
    STATIC_ASSET_PREFIX,
    build_body_size_policy,
    build_csrf_origin_policy,
    build_rate_limit_policy,
    build_security_headers_policy,
    build_session_gate,
)
from songmaker_cli.settings import DEFAULT_SERVER_PORT, RealmSettings, Settings, get_settings
from songmaker_cli.timestamps import utcnow
from songmaker_cli.worker_liveness import keep_owner_lease, read_kind_rosters

WEB_SERVICE_NAME = "songmaker-web"

log = logging.getLogger(__name__)


def _record_background_loop_completion(
    task: asyncio.Task[None],
    name: BackgroundLoopName,
    registry: BackgroundLoopRegistry,
) -> None:
    if registry.shutting_down:
        return
    if task.cancelled():
        registry.mark_dead(name, asyncio.CancelledError())
    else:
        exception = task.exception()
        registry.mark_dead(name, exception)
        if exception is not None:
            log.error("background_loop.failed", extra={"loop_name": name}, exc_info=exception)
            return
    log.error("background_loop.stopped", extra={"loop_name": name})


def start_background_loops(
    app: FastAPI, registry: BackgroundLoopRegistry,
) -> list[tuple[BackgroundLoopName, asyncio.Task]]:
    loop_tasks = [
        (BackgroundLoopName.SESSION_CLEANUP, asyncio.create_task(session_cleanup_loop(app))),
        (
            BackgroundLoopName.RESOURCE_EVENT_CLEANUP,
            asyncio.create_task(resource_event_cleanup_loop(app)),
        ),
        (BackgroundLoopName.SCORE_BACKFILL, asyncio.create_task(score_backfill_loop(app))),
        (BackgroundLoopName.STALE_JOB_REAPER, asyncio.create_task(stale_job_reaper_loop(app))),
        (BackgroundLoopName.OWNER_LAPSES, asyncio.create_task(owner_lapse_loop(app))),
        (
            BackgroundLoopName.OWNER_GONE_REAPER,
            asyncio.create_task(owner_gone_reaper_loop(app)),
        ),
        (
            BackgroundLoopName.COVER_RUNNER,
            asyncio.create_task(cover_runner_loop(app, registry)),
        ),
    ]
    app.state.background_loop_tasks = dict(loop_tasks)
    for name, task in loop_tasks:
        task.add_done_callback(
            lambda completed, loop_name=name: _record_background_loop_completion(
                completed,
                loop_name,
                registry,
            ),
        )
    return loop_tasks


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
    ctx: AppContext = app.state.ctx
    registry = ctx.background_loops
    deleted = cleanup_sessions(ctx)
    if deleted:
        log.info("startup_sessions.cleaned", extra={"deleted_count": deleted})

    await fail_jobs_of_dead_owners(ctx)
    await asyncio.to_thread(reconcile_reaped_cover_jobs, ctx.db, ctx.audio_dir)
    reap_stale_jobs(ctx, rosters=await read_kind_rosters(ctx.kind_leases))
    reconcile_crashed_loras(ctx)
    await asyncio.to_thread(cleanup_expired_resource_events, ctx)

    app.state.startup_time = utcnow()
    try:
        async with keep_owner_lease(
            ctx.owner_leases, ctx.owner_id,
            on_new_start=partial(reconcile_ended_covers, ctx),
        ) as ctx.owner:
            loop_tasks = start_background_loops(app, registry)
            try:
                async with running_mcp_front(app):
                    yield
            finally:
                registry.begin_shutdown()
                await end_running_chat_turns(
                    get_settings().web_drain_seconds - registry.seconds_since_shutdown_began(),
                )
                for _name, task in loop_tasks:
                    task.cancel()
                await asyncio.gather(*(task for _name, task in loop_tasks), return_exceptions=True)
    finally:
        await ctx.slot_releases.drain()
        await ctx.async_redis.aclose()
        await close_agent_backend(app)


def audio_path_rejected_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    """Answer a rejected audio path exactly like a missing resource."""
    return JSONResponse({"detail": HTTP_NOT_FOUND}, status_code=404)


def object_store_unavailable_handler(
    request: Request,
    exc: Exception,
) -> JSONResponse:
    """Answer any route that reached an unreachable object store with the one 503 refusal."""
    return refusal_handler(
        request, Refusal(503, "objectStoreRefusal.unavailable"),
    )


def _install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(AudioPathRejectedError, audio_path_rejected_handler)
    app.add_exception_handler(ObjectStoreUnavailableError, object_store_unavailable_handler)
    install_refusal_handler(app)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        fields = sorted({".".join(str(loc) for loc in e["loc"]) for e in exc.errors()})
        return JSONResponse(
            {"detail": f"Validation error on: {', '.join(fields)}"},
            status_code=422,
        )


def _install_root_static_files(app: FastAPI, sveltekit_dir: Path) -> None:
    """Serve each root static file of the build under its own path."""

    def register(root_file: RootStaticFile) -> None:
        file_path = sveltekit_dir / root_file.path.lstrip("/")

        @app.get(root_file.path, include_in_schema=False)
        async def serve_root_static_file() -> FileResponse:
            if not file_path.exists():
                raise HTTPException(status_code=404, detail=HTTP_NOT_FOUND)  # unread: media
            return FileResponse(
                file_path, media_type=root_file.media_type, headers=dict(root_file.headers)
            )

    for root_file in ROOT_STATIC_FILES:
        register(root_file)


def build_web_auth(
    ctx: AppContext,
    settings: Settings,
    realm: RealmSettings,
    script_hashes: Sequence[str],
    issuer_calls: IssuerCalls | None,
    wall_clock: WallClock,
) -> WebAuth:
    """The composition call: webauth's stack with songmaker's own layers in its two slots.

    Outermost first, the whole stack is: the request line and the client-address writer
    (`front`), `outside`, webauth's security headers, path refusal, body limit, rate limit, store
    outage, bearer gate, CSRF origin check and session gate, then `inside`. A layer in `outside`
    sees every refusal of the stack with its headers; one in `inside` sees only the requests the
    stack admitted. The session gate decides before routing which requests need a session
    (`build_session_gate`), so a refusal never costs a route and a write is origin-checked before
    it renews a session.
    WARNING: reordering the entries of the two slots changes security behavior.
    """
    client = build_oidc_client_config(settings, realm)
    return WebAuth.build(
        WebAuthSettings(
            config=replace(build_web_auth_config(ctx, settings), wall_clock=wall_clock),
            max_sessions=settings.max_concurrent_sessions_per_user,
            security_headers=build_security_headers_policy(script_hashes),
            csrf_origin=build_csrf_origin_policy(),
            body_size=build_body_size_policy(settings),
            rate_limit=build_rate_limit_policy(settings),
            languages=APP_LANGUAGES,
        ),
        stores=WebAuthStores(
            sign_in=DatabaseSignInTransaction(ctx.db),
            sessions=DatabaseSessionTransaction(ctx.db),
        ),
        front=parse_trusted_proxies(settings),
        gate=build_session_gate(),
        outside=(
            # The deadline bounds the whole raw exchange of the one SSE path it governs; gzip
            # compresses the finished response once and forwards `text/event-stream` untouched.
            Middleware(ResourceStreamDeadlineMiddleware),
            Middleware(
                SelectiveGZipMiddleware,
                minimum_size=GZIP_MINIMUM_SIZE_BYTES,
                compresslevel=GZIP_COMPRESS_LEVEL,
            ),
            Middleware(CORSMiddleware, **_cors_middleware_kwargs(settings.cors_origin)),
        ),
        inside=(Middleware(HttpMetricsMiddleware),),
        oidc=OidcSignIn(
            client=client,
            sign_in_paths=SIGN_IN_PATHS,
            keeps_id_token=True,
            groups=build_admission_config(client, realm),
            pages=sign_in_pages(),
            issuer_calls=issuer_calls,
        ),
    )


def _load_page_shell(build: Path) -> PageShell | None:
    """The built pages, or `None` without a build; a build webauth cannot serve stops the start."""
    if not (build / "index.html").exists():
        return None
    # No choice of theme is written: the page's own script applies the one this browser stores.
    return PageShell.load(
        build, APP_LANGUAGES, language_of=request_language, theme_of=lambda _request: None,
    )


def _report_the_full_route(request: Request) -> None:
    """Give the request line the route's template with the prefixes of the routers it sits in.

    FastAPI's route holds only its own path (`/songs/{song_id}`), while the rate-limit policy and
    an operator reading the log both speak of the whole one (`/api/songs/{song_id}`). The prefix is
    what the request path has before the route's own part.
    """
    route = request.scope["route"]
    own_path = route.path_format.format(**request.scope["path_params"])
    prefix = request.scope["path"].removesuffix(own_path)
    set_route(request.scope, prefix + route.path)


@naming_refused_webauth_setting()
def create_app(
    audio_dir: Path,
    data_dir: Path,
    project_root: Path,
    ctx: AppContext | None = None,
    issuer_calls: IssuerCalls | None = None,
    wall_clock: WallClock = time.time,
) -> FastAPI:
    app = FastAPI(
        title=APP_NAME,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan, dependencies=[Depends(_report_the_full_route)],
    )
    if ctx is None:
        ctx = create_default_context(audio_dir, data_dir)

    app.state.ctx = ctx
    from songmaker_cli.redis_client import RedisHttpMetrics

    settings = get_settings()
    realm = app.state.realm = RealmSettings()
    sveltekit_dir = project_root / "frontend" / "build"
    page_shell = app.state.page_shell = _load_page_shell(sveltekit_dir)
    script_hashes = () if page_shell is None else page_shell.script_hashes
    auth = build_web_auth(ctx, settings, realm, script_hashes, issuer_calls, wall_clock)
    app.state.web_auth = auth
    app.state.http_metrics = RedisHttpMetrics(ctx.redis)

    _include_routers(app)

    # Every route that appears in the schema is registered, so the marks are read from a
    # complete schema; the gate needs them before it is installed.
    agent_tools = collect_route_tools(app)
    mcp_resource = build_protected_resource(settings, realm, agent_tools.marks)
    # `/mcp` is a route of the host: it registers before `auth.install`.
    app.state.mcp_front = mount_mcp_front(
        app, agent_tools, mcp_resource, auth.admission.bound_issuer,
    )

    _install_error_handlers(app)
    if page_shell is not None:
        app.router.routes.append(page_shell.asset_mount)
    _install_root_static_files(app, sveltekit_dir)

    # The security-critical middleware order is the composition call's (`build_web_auth`): the
    # install after the last route places webauth's stack between the two slots.
    auth.install(app, bearer=build_bearer_gate(settings, mcp_resource), people=None)

    @app.exception_handler(404)
    def spa_fallback(request: Request, exc: HTTPException) -> Response:
        if request.url.path.startswith((API_PATH_PREFIX, MEDIA_PATH_PREFIX)):
            return not_found_response(request, exc)
        if (
            not request.url.path.startswith((STATIC_ASSET_PREFIX, SHARED_PATH_PREFIX))
            and request.url.path not in ROOT_STATIC_PATHS
            and page_shell is not None
        ):
            return page_shell.page(request)
        return JSONResponse({"detail": HTTP_NOT_FOUND}, status_code=404)

    return app


def _include_routers(app: FastAPI) -> None:
    from songmaker_cli.api import router as api_router
    from songmaker_cli.audio_api import router as audio_router
    from songmaker_cli.health_api import router as health_router
    from songmaker_cli.shared_views_api import router as shared_views_router
    from songmaker_cli.sharing_api import router as sharing_router

    # The file routes register before the views so that `/shared/song/cover` and its
    # siblings reach the album-cover route, as no slug can equal those words.
    for router in (api_router, audio_router, health_router, sharing_router, shared_views_router):
        app.include_router(router)


def create_default_context(audio_dir: Path, data_dir: Path) -> AppContext:
    from songmaker_cli.db.database_url import connection_url_from_settings
    from songmaker_cli.db.engine import init_db
    from songmaker_cli.object_store import object_store_of
    from songmaker_cli.redis_client import create_async_redis, create_redis, wait_for_redis

    settings = get_settings()
    object_store = object_store_of(settings)
    redis_instance = create_redis(settings.redis_url, settings.redis_password)
    try:
        wait_for_redis(redis_instance, settings.redis_url.split("@")[-1])
    except BaseException:
        redis_instance.close()
        raise
    return AppContext(
        db=init_db(connection_url_from_settings(settings)),
        audio_dir=audio_dir,
        data_dir=data_dir,
        signing_key=settings.session_secret.get_secret_value().encode(),
        redis=redis_instance,
        async_redis=create_async_redis(settings.redis_url, settings.redis_password),
        object_store=object_store,
    )


def _cors_middleware_kwargs(cors_origin: str | None) -> dict:
    if cors_origin and ("*" in cors_origin or "," in cors_origin):
        raise ValueError(
            "Invalid CORS_ORIGIN: configure one literal origin; "
            "wildcards and lists are not allowed",
        )

    cors_kwargs: dict = {
        "allow_methods": ["GET", "POST", "PUT", "DELETE"],
        "allow_headers": ["Content-Type", "Cookie"],
        "allow_credentials": True,
    }
    if cors_origin:
        cors_kwargs["allow_origins"] = [cors_origin]
    else:
        cors_kwargs["allow_origin_regex"] = r"^https?://(localhost|127\.0\.0\.1)(:(8080|5173))?$"
    return cors_kwargs


class _DrainingServer(uvicorn.Server):
    """A uvicorn server that begins the app's shutdown before it closes its connections.

    uvicorn waits for every open connection, and a stream ignores its request to close; the
    streams end and the turns drain on the app's shutting-down state, which this sets first.
    """

    def __init__(self, config: uvicorn.Config, background_loops: BackgroundLoopRegistry) -> None:
        super().__init__(config)
        self._background_loops = background_loops

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._background_loops.begin_shutdown()
        await super().shutdown(sockets)


def run_server(
    project_root: Path | None = None,
    port: int = DEFAULT_SERVER_PORT,
    open_browser: bool = False,
) -> None:
    if project_root is None:
        project_root = find_project_root(Path.cwd()) or Path.cwd()

    settings = get_settings()
    audio_dir = project_root / settings.audio_dir
    data_dir = project_root / settings.data_dir

    configure(WEB_SERVICE_NAME)

    for d in (audio_dir, data_dir):
        if not d.exists():
            d.mkdir(parents=True)

    app = create_app(audio_dir, data_dir, project_root)
    compose_agent_backend(app, settings, app.state.realm)
    log.info("server.started", extra={"port": port})
    log.info("auth.enabled")

    if open_browser:
        import webbrowser

        webbrowser.open(f"http://localhost:{port}")

    # proxy_headers=False: uvicorn's own X-Forwarded-For/-Proto handling would
    # rewrite the peer address and the scheme before any application code sees
    # them, from *any* peer unless forwarded_allow_ips is kept in sync with
    # TRUSTED_PROXIES. TrustedProxies is the single owner of that decision (webauth's
    # client-address writer applies it), so uvicorn must hand over the connection as it is.
    config = uvicorn.Config(
        app,
        host=settings.host,
        port=port,
        timeout_keep_alive=settings.request_timeout_seconds,
        timeout_graceful_shutdown=settings.web_drain_seconds,
        proxy_headers=False,
        log_config=None,
    )
    _DrainingServer(config, app.state.ctx.background_loops).run()
