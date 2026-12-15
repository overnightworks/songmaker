"""Songmaker's answers to the request policies `webauth` asks for.

The library owns what a rate limit, a CSRF check, a body cap, and a response
header are. Which of songmaker's own paths each of them applies to is a
product decision and lives here, built once at startup and handed to the
middleware in `server.create_app`.
"""

from __future__ import annotations

import dataclasses
import re
from http import HTTPMethod
from typing import TYPE_CHECKING, Final

from webauth.middleware.session_gate import SessionGate
from webauth.policies import (
    BodySizePolicy,
    BodySizeRule,
    CacheControlRule,
    CspDirective,
    CsrfPolicy,
    PathRules,
    PathShape,
    PublicRule,
    RateLimitBudget,
    RateLimitPolicy,
    RateLimitRule,
    SecurityHeadersPolicy,
    default_content_security_policy,
)
from webauth.sign_in_routes import SignInPaths

from songmaker_cli.api_models.songs import SHARE_PAGE_PREFIXES
from songmaker_cli.constants import (
    NO_ACCESS_PATH,
    RESOURCE_EVENT_STREAM_PATH,
    ROOT_STATIC_PATHS,
    SIGNED_OUT_PATH,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from songmaker_cli.settings import Settings

IP_RATE_LIMIT_WINDOW_SECONDS: Final = 60
API_BUDGET_NAME: Final = "api"
MEDIA_BUDGET_NAME: Final = "media"
STREAM_BUDGET_NAME: Final = "stream"

API_PATH_PREFIX: Final = "/api/"
INTERNAL_API_PREFIX: Final = "/api/internal/"
STATIC_ASSET_PREFIX: Final = "/_app/"
# The service worker precaches the page shell under this name, signed out (`APP_SHELL_URL` in
# `frontend/src/service-worker.ts` is its twin).
APP_SHELL_PATH: Final = "/index.html"
SHARED_PATH_PREFIX: Final = "/shared/"
MEDIA_PATH_PREFIX: Final = "/audio/"
JOB_STREAM_PATH: Final = PathShape(starts_with="/api/jobs/", ends_with="/stream")

# Every Range-served audio endpoint outside `/audio/*`, one regex per
# literal route in sharing_api.py and reference_api.py -- each requires
# the `audio` segment at the exact position that route defines, so a slug
# that literally reads "audio" cannot slide a real metadata route
# (`/shared/{slug}`, `/shared/{slug}/cover`, the `/stream` manifest POSTs)
# into the Media class by shape alone (issue #257 review finding:
# `/shared/song/audio`, `/shared/audio/cover`, etc. must stay API).
# `[^/]+` pins the slug/id to exactly one segment; the trailing `/.+` on
# the filename routes requires an actual filename segment, so a bare
# `.../audio` with nothing after it (what a same-shaped metadata slug
# produces) does not match. The bare-slug pattern additionally excludes
# the `song/`, `gen/`, `playlist/`, and `queue-streams/` prefixes via a
# negative lookahead -- without it, `/shared/playlist/audio/stream`
# ([^/]+="playlist", filename="stream") would misclassify the
# `/shared/playlist/{slug}/stream` manifest POST (slug="audio") as Media;
# the router resolves that path to the metadata handler, not the bare-slug
# audio route, and the four sibling routes already have their own patterns
# below, so excluding their prefixes here costs the bare-slug pattern
# nothing. All are `FileResponse`, which serves Range requests -- the same
# seek/scrub pattern as `/audio/*`, just for a stranger listening to a
# public share instead of the owner's own player. A public share is the operator's
# public face: a listener range-requesting a shared album must not be
# locked out by the same API budget that locked out the operator's own
# player.
AUDIO_ROUTE_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(r"^/shared/(?!song/|gen/|playlist/|queue-streams/)[^/]+/audio/.+$"),
    re.compile(r"^/shared/song/[^/]+/audio/.+$"),        # /shared/song/{slug}/audio/{filename}
    re.compile(r"^/shared/gen/[^/]+/audio/.+$"),         # /shared/gen/{slug}/audio/{filename}
    re.compile(r"^/shared/playlist/[^/]+/audio/.+$"),    # /shared/playlist/{slug}/audio/{filename}
    re.compile(r"^/shared/queue-streams/[^/]+/audio$"),  # /shared/queue-streams/{id}/audio
    re.compile(r"^/api/references/[^/]+/audio\Z"),       # reference_api.api_reference_audio
)

# Static PWA root assets are fetched by the browser and the service worker
# outside of user-driven navigation, so they must not compete with `/api/*`
# calls for any class's budget. The set holds those static assets plus `/health/details`,
# justified below.
#
# `/health` is deliberately NOT here: it is the most expensive anonymous
# endpoint (a DB check and two DB queries, plus Redis reads that grow with
# the registered workers), the container healthcheck (every 30s), the CI smoke
# and CI's E2E are its callers --
# exempting it would let an anonymous caller hammer the priciest endpoint
# for free. It stays in the API class.
#
# `/health/details` is here: it does its work only for the monitoring token, so
# an anonymous caller gets a cheap 401, and the budget it spends would make it
# answer 503 while Redis is down, exactly when its body is needed to name the outage.
# No budget limits guesses at the monitoring token on this path; the token's entropy
# (the `monitoring-token` file the platform generates, no minimum length in code) is the bound.
HEALTH_PATH: Final = "/health"
HEALTH_DETAILS_PATH: Final = "/health/details"
METRICS_PATH: Final = "/metrics"

RATE_LIMIT_EXEMPT_PATHS: Final[frozenset[str]] = (
    frozenset({HEALTH_DETAILS_PATH}) | ROOT_STATIC_PATHS
)

# The fleet's sign-in routes, webauth's defaults; the webauth installer derives their CSRF,
# rate-limit, body-size and cache rules ahead of songmaker's own. The back-channel route's Logout
# Token signature is its only control, whatever the request's Host; keeping the path off the public
# internet is the deployment's duty.
SIGN_IN_PATHS: Final = SignInPaths()

# The two POST routes of a public share that answer its stream manifest, one pattern each.
SHARED_STREAM_MANIFEST_PATTERNS: Final[tuple[re.Pattern[str], ...]] = (
    re.compile(rf"^{re.escape(SHARED_PATH_PREFIX)}[^/]+/stream\Z"),
    re.compile(rf"^{re.escape(SHARED_PATH_PREFIX)}playlist/[^/]+/stream\Z"),
)

# Large multipart uploads are a path-exact allowlist, never a suffix match:
# an unrelated route ending in `/samples` must not inherit an upload budget.
REFERENCE_UPLOAD_PATH: Final = "/api/references"
LORA_SAMPLE_ROUTE: Final = re.compile(r"^/api/loras/[^/]+/samples\Z")
SONG_COVER_ROUTE: Final = re.compile(r"^/api/songs/[^/]+/cover\Z")
ALBUM_COVER_ROUTE: Final = re.compile(r"^/api/albums/[^/]+/cover\Z")
PLAYLIST_COVER_ROUTE: Final = re.compile(r"^/api/playlists/[^/]+/cover\Z")
SONG_COVER_UPLOAD_METHODS: Final[frozenset[str]] = frozenset({"POST"})
ALBUM_COVER_UPLOAD_METHODS: Final[frozenset[str]] = frozenset({"POST"})
PLAYLIST_COVER_UPLOAD_METHODS: Final[frozenset[str]] = frozenset({"PUT"})

RESOURCE_EVENT_STREAM_CACHE_CONTROL: Final = "no-cache, no-store"
API_CACHE_CONTROL: Final = "no-store"
# The shell names the current build's hashed files, which a deploy deletes, and its `<html lang>`
# follows the session's account and the browser's `Accept-Language`.
SPA_SHELL_HEADERS: Final = {"Cache-Control": "no-cache", "Vary": "Accept-Language, Cookie"}
STYLE_SOURCES_ADDED: Final = {CspDirective.STYLE_SRC: ("'unsafe-inline'",)}


def build_rate_limit_policy(settings: Settings) -> RateLimitPolicy:
    """The three per-IP budgets and the paths that spend from each, and webauth's sign-in budget,
    raised only when the settings ask for it."""
    policy = RateLimitPolicy(
        default=RateLimitBudget(
            API_BUDGET_NAME, settings.ip_rate_limit, IP_RATE_LIMIT_WINDOW_SECONDS,
        ),
        rules=(
            RateLimitRule(
                paths=PathRules(prefixes=(MEDIA_PATH_PREFIX,), patterns=AUDIO_ROUTE_PATTERNS),
                budget=RateLimitBudget(
                    MEDIA_BUDGET_NAME, settings.media_rate_limit, IP_RATE_LIMIT_WINDOW_SECONDS,
                ),
            ),
            RateLimitRule(
                paths=PathRules(
                    exact=frozenset({RESOURCE_EVENT_STREAM_PATH}), shapes=(JOB_STREAM_PATH,),
                ),
                budget=RateLimitBudget(
                    STREAM_BUDGET_NAME, settings.stream_rate_limit, IP_RATE_LIMIT_WINDOW_SECONDS,
                ),
            ),
        ),
        exempt=PathRules(
            exact=RATE_LIMIT_EXEMPT_PATHS,
            prefixes=(STATIC_ASSET_PREFIX,),
        ),
    )
    if settings.sign_in_rate_limit is None:
        return policy
    return dataclasses.replace(
        policy,
        sign_in=dataclasses.replace(policy.sign_in, max_requests=settings.sign_in_rate_limit),
    )


def build_session_gate() -> SessionGate:
    """Every request needs a live session except the paths below, which no person's data answers.

    A public page is the shell, which holds no person's data; a share is public content; the
    probes and the worker registration prove themselves by a token of their own.
    A request the gate refuses is sent to sign-in when it asks for a page. A route that reads the
    person is never public: the structure test holds both directions.
    """
    read = frozenset({HTTPMethod.GET, HTTPMethod.HEAD})
    get = frozenset({HTTPMethod.GET})
    post = frozenset({HTTPMethod.POST})
    return SessionGate(
        login_redirect=SIGN_IN_PATHS.login_redirect,
        public=(
            PublicRule(
                PathRules(
                    exact=frozenset({SIGNED_OUT_PATH, NO_ACCESS_PATH, APP_SHELL_PATH}),
                    prefixes=(*SHARE_PAGE_PREFIXES.values(), STATIC_ASSET_PREFIX),
                ),
                methods=read,
            ),
            PublicRule(PathRules(exact=ROOT_STATIC_PATHS), methods=get),
            PublicRule(PathRules(prefixes=(SHARED_PATH_PREFIX,)), methods=get),
            PublicRule(PathRules(patterns=SHARED_STREAM_MANIFEST_PATTERNS), methods=post),
            PublicRule(
                PathRules(exact=frozenset({HEALTH_PATH, HEALTH_DETAILS_PATH, METRICS_PATH})),
                methods=get,
            ),
            PublicRule(PathRules(prefixes=(INTERNAL_API_PREFIX,)), methods=post),
        ),
    )


def build_csrf_origin_policy() -> CsrfPolicy:
    """Every state-changing request is checked for the same origin; it is the only CSRF guard.

    The workers on `/api/internal/*` have no session and no browser: the internal
    token is their proof.
    """
    return CsrfPolicy(exempt=PathRules(prefixes=(INTERNAL_API_PREFIX,)))


def build_body_size_policy(settings: Settings) -> BodySizePolicy:
    """A small JSON cap for every route, raised on the upload routes only."""
    return BodySizePolicy(
        default_max_bytes=settings.max_request_body_bytes,
        rules=(
            BodySizeRule(
                paths=PathRules(exact=frozenset({REFERENCE_UPLOAD_PATH})),
                max_bytes=settings.max_upload_body_bytes,
            ),
            BodySizeRule(
                paths=PathRules(patterns=(LORA_SAMPLE_ROUTE,)),
                max_bytes=settings.max_upload_body_bytes,
            ),
            BodySizeRule(
                paths=PathRules(patterns=(SONG_COVER_ROUTE,)),
                max_bytes=settings.max_cover_upload_body_bytes,
                methods=SONG_COVER_UPLOAD_METHODS,
            ),
            BodySizeRule(
                paths=PathRules(patterns=(ALBUM_COVER_ROUTE,)),
                max_bytes=settings.max_cover_upload_body_bytes,
                methods=ALBUM_COVER_UPLOAD_METHODS,
            ),
            BodySizeRule(
                paths=PathRules(patterns=(PLAYLIST_COVER_ROUTE,)),
                max_bytes=settings.max_cover_upload_body_bytes,
                methods=PLAYLIST_COVER_UPLOAD_METHODS,
            ),
        ),
    )


def build_security_headers_policy(script_hashes: Sequence[str]) -> SecurityHeadersPolicy:
    """The library's default policy, plus what may be cached: nothing under `/api/`.

    The SvelteKit build applies inline styles, which the default `style-src 'self'`
    blocks, so this is the one source the app adds.

    The resource-event stream additionally forbids caching its reconnect
    stream in an intermediary, which `no-store` alone does not.
    """
    return SecurityHeadersPolicy(
        content_security_policy=default_content_security_policy(
            script_hashes, added_sources=STYLE_SOURCES_ADDED,
        ),
        cache_control_rules=(
            CacheControlRule(
                paths=PathRules(exact=frozenset({RESOURCE_EVENT_STREAM_PATH})),
                value=RESOURCE_EVENT_STREAM_CACHE_CONTROL,
            ),
            CacheControlRule(
                paths=PathRules(prefixes=(API_PATH_PREFIX,)),
                value=API_CACHE_CONTROL,
            ),
        ),
    )
