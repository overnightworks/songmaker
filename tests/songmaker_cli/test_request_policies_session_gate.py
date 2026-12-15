"""The session gate: which request needs a session, what a refusal answers, and the public paths.

Every case drives the app `create_app` builds, through the real gate. A session is dead when its
cookie is validly signed but its row is gone, forged when the signature fails.
"""

from __future__ import annotations

import contextlib
import inspect
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from support.mcp_world import McpWorld
from support.token_world import TokenWorld, make_token_world
from support.web_app import hold_session_cookies, seed_user, sign_in_session, web_client
from webauth.dependencies import admin_user, current_user
from webauth.sign_in_routes import SignInPaths

from songmaker_cli.api_models.songs import SHARE_PAGE_PREFIXES
from songmaker_cli.constants import (
    INTERNAL_TOKEN_HEADER,
    NO_ACCESS_PATH,
    RESOURCE_EVENT_STREAM_PATH,
    ROOT_STATIC_FILES,
    SIGNED_OUT_PATH,
)
from songmaker_cli.db.models import User, UserSession
from songmaker_cli.request_policies import (
    APP_SHELL_PATH,
    HEALTH_DETAILS_PATH,
    HEALTH_PATH,
    METRICS_PATH,
    SHARED_PATH_PREFIX,
    STATIC_ASSET_PREFIX,
    build_session_gate,
)
from songmaker_cli.settings import get_settings

pytestmark = pytest.mark.integration

NAVIGATION = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
FETCH = {"Accept": "application/json"}
EVENT_STREAM = {"Accept": "text/event-stream"}
GERMAN = {"Accept-Language": "de"}
DEEP_LINK = "/albums/a-song?tab=lyrics"
GATED_ADDRESSES = {
    "page": "/",
    "deep link": DEEP_LINK,
    "unknown address": "/no/such/address",
    "api": "/api/songs",
    "media": "/audio/someone/take.mp3",
}
REFUSED_ADDRESSES = {"deep link": DEEP_LINK, "api": "/api/songs"}
MONITORING_TOKEN = "scratch-monitoring-token"
INTERNAL_TOKEN = "scratch-internal-token"
SHARED_ADDRESSES = [
    f"{SHARED_PATH_PREFIX}album-slug",
    f"{SHARED_PATH_PREFIX}song/song-slug",
    f"{SHARED_PATH_PREFIX}album-slug/audio/take.mp3",
]
SHARED_MANIFEST_ADDRESSES = [
    f"{SHARED_PATH_PREFIX}album-slug/stream",
    f"{SHARED_PATH_PREFIX}playlist/list-slug/stream",
]
PUBLIC_PAGES = {
    "signed-out page": SIGNED_OUT_PATH,
    "no-access page": NO_ACCESS_PATH,
    "app shell": APP_SHELL_PATH,
    **{f"share page of a {kind}": f"{page}a-slug" for kind, page in SHARE_PAGE_PREFIXES.items()},
}
MONITORING_PROBES = {
    "readiness": HEALTH_PATH, "metrics": METRICS_PATH, "monitoring details": HEALTH_DETAILS_PATH,
}
# What each probe answers without a monitoring token: readiness is open, the others refuse.
MONITORING_PROBE_STATUS = {"readiness": 200, "metrics": 401, "monitoring details": 401}
REFUSING_MONITORING_PROBES = [
    address for name, address in MONITORING_PROBES.items() if MONITORING_PROBE_STATUS[name] == 401
]
# The methods each opened path refuses: a page opens for reading, a probe for GET alone.
REFUSED_METHODS = [
    pytest.param(address, method, id=f"{name}-{method}")
    for paths, methods in (
        (PUBLIC_PAGES, ("POST", "PUT", "DELETE")), (MONITORING_PROBES, ("POST", "HEAD")),
    )
    for name, address in paths.items()
    for method in methods
]
SHELL_MARK = "Songmaker"
FORGED_VALUE = "no-signature-at-all"
RENEWAL_CLOCK_ADVANCE_SECONDS = 10


def _language_of(html: str) -> str:
    found = re.search(r'<html lang="([^"]+)"', html)
    assert found, html
    return found.group(1)


def _refusal_kind(accept: Mapping[str, str]) -> int:
    return 302 if accept is NAVIGATION else 401


@contextlib.contextmanager
def store_down(factory: sessionmaker[Session], refused_port: int) -> Iterator[None]:
    """Point the sessions of `factory` at a port nothing listens on, and back afterwards."""
    reachable = factory.kw["bind"]
    unreachable = create_engine(reachable.url.set(host="127.0.0.1", port=refused_port))
    factory.configure(bind=unreachable)
    try:
        yield
    finally:
        factory.configure(bind=reachable)
        unreachable.dispose()


@dataclass
class GateWorld:
    """The full app on a fake realm, and the sessions a test opens on it."""

    tokens: TokenWorld
    build_dir: Path
    refused_port: int

    @property
    def app(self) -> FastAPI:
        return self.tokens.client.app

    @property
    def factory(self) -> sessionmaker[Session]:
        return self.tokens.factory

    def client(self, cookies: Mapping[str, str] | None = None) -> TestClient:
        return web_client(
            self.app, cookies=dict(cookies or {}), follow_redirects=False,
            raise_server_exceptions=False,
        )

    def open_session(self) -> Mapping[str, str]:
        with self.factory() as session:
            account = session.query(User).filter_by(username="felix").one_or_none()
            if account is None:
                account = seed_user(session, "felix", "user")
                session.commit()
            account_id = account.id
        return sign_in_session(self.app, account_id).cookies

    def cookies(self, state: str) -> Mapping[str, str]:
        """The cookies of a person with no session, a live, a dead or a forged one."""
        if state == "none":
            return {}
        opened = self.open_session()
        if state == "live":
            return opened
        if state == "dead":
            self.end_sessions()
            return opened
        return dict.fromkeys(opened, FORGED_VALUE)

    def end_sessions(self) -> None:
        with self.factory() as session:
            session.query(UserSession).delete()
            session.commit()

    def stored_expiries(self) -> list[object]:
        with self.factory() as session:
            return sorted(row.expires_at for row in session.query(UserSession).all())

    def advance_clock(self) -> None:
        """Move the clock past the opening second of a session: renewal counts whole seconds."""
        self.tokens.issuer.now += RENEWAL_CLOCK_ADVANCE_SECONDS

    def store_down(self) -> contextlib.AbstractContextManager[None]:
        return store_down(self.factory, self.refused_port)


@pytest.fixture
def gate_world(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_factory, refused_port: int,
) -> GateWorld:
    monkeypatch.setenv("TOKEN_CLIENTS", TokenWorld.HAL)
    monkeypatch.setenv("SONGMAKER_MONITORING_TOKEN", MONITORING_TOKEN)
    monkeypatch.setenv("SONGMAKER_INTERNAL_TOKEN", INTERNAL_TOKEN)
    build_dir = tmp_path / "frontend" / "build"
    (build_dir / "_app").mkdir(parents=True)
    (build_dir / "_app" / "asset.js").write_text("export {};")
    world = GateWorld(make_token_world(tmp_path, factory=pg_factory), build_dir, refused_port)
    for root_file in ROOT_STATIC_FILES:
        (build_dir / root_file.path.lstrip("/")).write_bytes(b"root file")
    get_settings.cache_clear()
    return world


def _sign_in_address(response) -> tuple[str, str]:
    location = urlsplit(response.headers["location"])
    return location.path, parse_qs(location.query)["next"][0]


# -- A: a gated page ----------------------------------------------------------------------


@pytest.mark.parametrize("address", GATED_ADDRESSES.values(), ids=GATED_ADDRESSES)
def test_a_signed_out_navigation_goes_to_sign_in_and_back_to_the_address_it_asked_for(
    gate_world: GateWorld, address: str,
) -> None:
    response = gate_world.client().get(address, headers=NAVIGATION)

    assert response.status_code == 302
    assert _sign_in_address(response) == (SignInPaths.start, address)
    assert SHELL_MARK not in response.text


@pytest.mark.parametrize("address", GATED_ADDRESSES.values(), ids=GATED_ADDRESSES)
def test_a_signed_out_fetch_of_a_gated_address_is_401_json(
    gate_world: GateWorld, address: str,
) -> None:
    response = gate_world.client().get(address, headers=FETCH)

    assert response.status_code == 401
    assert "detail" in response.json()


@pytest.mark.parametrize("address", REFUSED_ADDRESSES.values(), ids=REFUSED_ADDRESSES)
@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
@pytest.mark.parametrize("state", ["dead", "forged"])
def test_a_dead_or_forged_session_is_refused_as_signed_out(
    gate_world: GateWorld, state: str, accept: Mapping[str, str], address: str,
) -> None:
    response = gate_world.client(gate_world.cookies(state)).get(address, headers=accept)

    assert response.status_code == _refusal_kind(accept)


@pytest.mark.parametrize("address", REFUSED_ADDRESSES.values(), ids=REFUSED_ADDRESSES)
@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
@pytest.mark.parametrize("state", ["forged", "none"])
def test_a_request_with_no_signed_cookie_is_refused_without_reaching_the_store(
    gate_world: GateWorld, state: str, accept: Mapping[str, str], address: str,
) -> None:
    cookies = gate_world.cookies(state)
    with gate_world.store_down():
        response = gate_world.client(cookies).get(address, headers=accept)

    assert response.status_code == _refusal_kind(accept)


@pytest.mark.parametrize("address", REFUSED_ADDRESSES.values(), ids=REFUSED_ADDRESSES)
@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
@pytest.mark.parametrize("state", ["live", "dead"])
def test_a_store_outage_answers_503_with_retry_after_and_no_shell_on_a_gated_address(
    gate_world: GateWorld, state: str, accept: Mapping[str, str], address: str,
) -> None:
    cookies = gate_world.cookies(state)
    with gate_world.store_down():
        response = gate_world.client(cookies).get(address, headers=accept)

    assert response.status_code == 503
    assert response.headers["retry-after"]
    assert response.headers["content-type"].startswith("application/json")
    assert SHELL_MARK not in response.text


# -- B: the gated API and media -----------------------------------------------------------


@pytest.mark.parametrize("address", [RESOURCE_EVENT_STREAM_PATH, "/api/jobs/a-job/stream"])
def test_a_signed_out_event_stream_is_refused_with_401_and_never_redirected(
    gate_world: GateWorld, address: str,
) -> None:
    response = gate_world.client().get(address, headers=EVENT_STREAM)

    assert response.status_code == 401


def test_a_person_token_still_needs_the_store_for_its_account_and_answers_503_while_it_is_down(
    gate_world: GateWorld,
) -> None:
    headers = gate_world.tokens.bearer(TokenWorld.ALICE)

    with gate_world.store_down():
        response = gate_world.client().get("/api/songs", headers=headers)

    assert response.status_code == 503
    assert response.headers["retry-after"]


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"Authorization": f"Bearer {MONITORING_TOKEN}"}, id="monitoring-bearer"),
        pytest.param({INTERNAL_TOKEN_HEADER: INTERNAL_TOKEN}, id="internal-header"),
    ],
)
def test_a_monitoring_or_internal_token_opens_no_other_path(
    gate_world: GateWorld, headers: Mapping[str, str],
) -> None:
    response = gate_world.client().get("/api/songs", headers={**FETCH, **headers})

    assert response.status_code == 401


# -- C: the session probe -----------------------------------------------------------------


def test_a_live_session_gets_204_without_a_body_at_the_probe(gate_world: GateWorld) -> None:
    response = gate_world.client(gate_world.cookies("live")).get(SignInPaths.session_path)

    assert (response.status_code, response.content) == (204, b"")


@pytest.mark.parametrize("state", ["none", "dead", "forged"])
@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
def test_a_probe_without_a_live_session_is_401_and_never_a_redirect(
    gate_world: GateWorld, state: str, accept: Mapping[str, str],
) -> None:
    response = gate_world.client(gate_world.cookies(state)).get(
        SignInPaths.session_path, headers=accept,
    )

    assert response.status_code == 401
    assert "location" not in response.headers


@pytest.mark.parametrize("state", ["live", "dead"])
def test_the_probe_answers_503_with_retry_after_while_the_store_is_down(
    gate_world: GateWorld, state: str,
) -> None:
    cookies = gate_world.cookies(state)
    with gate_world.store_down():
        response = gate_world.client(cookies).get(SignInPaths.session_path)

    assert response.status_code == 503
    assert response.headers["retry-after"]


@pytest.mark.parametrize(
    "credential",
    ["person", "monitoring", "internal"],
)
def test_the_probe_reads_no_bearer_credential(gate_world: GateWorld, credential: str) -> None:
    headers = {
        "person": gate_world.tokens.bearer(TokenWorld.ALICE),
        "monitoring": {"Authorization": f"Bearer {MONITORING_TOKEN}"},
        "internal": {INTERNAL_TOKEN_HEADER: INTERNAL_TOKEN},
    }[credential]

    response = gate_world.client().get(SignInPaths.session_path, headers=headers)

    assert response.status_code == 401


# -- D: public pages ----------------------------------------------------------------------


@pytest.mark.parametrize("address", PUBLIC_PAGES.values(), ids=PUBLIC_PAGES)
def test_a_public_page_answers_the_shell_in_the_browsers_language_signed_out(
    gate_world: GateWorld, address: str,
) -> None:
    response = gate_world.client().get(address, headers={**NAVIGATION, **GERMAN})

    assert (response.status_code, _language_of(response.text)) == (200, "de")
    assert "location" not in response.headers


def test_a_public_page_follows_the_account_language_and_leaves_the_stored_expiry_alone(
    gate_world: GateWorld,
) -> None:
    cookies = gate_world.cookies("live")
    with gate_world.factory() as session:
        session.query(UserSession).update({UserSession.account_language: "de"})
        session.commit()
    expiries = gate_world.stored_expiries()
    gate_world.advance_clock()

    response = gate_world.client(cookies).get(SIGNED_OUT_PATH, headers={"Accept-Language": "en"})

    assert (response.status_code, _language_of(response.text)) == (200, "de")
    assert gate_world.stored_expiries() == expiries


@pytest.mark.parametrize("state", ["dead", "forged"])
def test_a_public_page_answers_the_shell_whatever_the_session_is(
    gate_world: GateWorld, state: str,
) -> None:
    response = gate_world.client(gate_world.cookies(state)).get(SIGNED_OUT_PATH)

    assert response.status_code == 200


@pytest.mark.parametrize("state", ["live", "dead"])
def test_a_public_page_answers_in_the_browsers_language_while_the_store_is_down(
    gate_world: GateWorld, state: str,
) -> None:
    cookies = gate_world.cookies(state)
    with gate_world.store_down():
        response = gate_world.client(cookies).get(SIGNED_OUT_PATH, headers=GERMAN)

    assert (response.status_code, _language_of(response.text)) == (200, "de")


@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
@pytest.mark.parametrize(("address", "method"), REFUSED_METHODS)
def test_a_path_open_for_reading_refuses_the_methods_it_does_not_open(
    gate_world: GateWorld, address: str, method: str, accept: Mapping[str, str],
) -> None:
    response = gate_world.client().request(method, address, headers=accept)

    assert response.status_code == _refusal_kind(accept)


@pytest.mark.parametrize("address", PUBLIC_PAGES.values(), ids=PUBLIC_PAGES)
def test_a_public_page_answers_head_signed_out(gate_world: GateWorld, address: str) -> None:
    assert gate_world.client().head(address).status_code == 200


@pytest.mark.parametrize("address", ["/loginx", "/login/", "/share", "/no-access/x", "/shared"])
def test_an_address_beside_a_public_one_is_gated(gate_world: GateWorld, address: str) -> None:
    response = gate_world.client().get(address, headers=NAVIGATION)

    assert response.status_code == 302


# -- E: public static files ---------------------------------------------------------------


@pytest.mark.parametrize("state", ["none", "forged"])
@pytest.mark.parametrize(
    "root_file", ROOT_STATIC_FILES, ids=[root_file.path for root_file in ROOT_STATIC_FILES],
)
def test_a_root_static_file_answers_with_its_media_type_without_a_session(
    gate_world: GateWorld, root_file, state: str,
) -> None:
    response = gate_world.client(gate_world.cookies(state)).get(root_file.path)

    assert response.status_code == 200
    assert response.headers["content-type"].split(";")[0] == root_file.media_type


@pytest.mark.parametrize("state", ["none", "dead"])
def test_a_built_asset_answers_without_a_session_and_a_missing_one_its_own_404(
    gate_world: GateWorld, state: str,
) -> None:
    client = gate_world.client(gate_world.cookies(state))

    asset = client.get(f"{STATIC_ASSET_PREFIX}asset.js", headers=NAVIGATION)
    missing = client.get(f"{STATIC_ASSET_PREFIX}missing.js", headers=NAVIGATION)

    assert (asset.status_code, missing.status_code) == (200, 404)
    assert SHELL_MARK not in missing.text


@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
def test_a_root_static_file_opens_for_get_only_while_a_built_asset_opens_for_head(
    gate_world: GateWorld, accept: Mapping[str, str],
) -> None:
    client = gate_world.client()

    root = client.head(ROOT_STATIC_FILES[0].path, headers=accept)
    asset = client.head(f"{STATIC_ASSET_PREFIX}asset.js", headers=accept)

    assert (root.status_code, asset.status_code) == (_refusal_kind(accept), 200)


# -- F: the public share API --------------------------------------------------------------


@pytest.mark.parametrize("state", ["none", "dead", "forged"])
@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
@pytest.mark.parametrize("address", SHARED_ADDRESSES)
def test_a_share_answers_its_own_404_whatever_the_session_and_the_accept(
    gate_world: GateWorld, address: str, accept: Mapping[str, str], state: str,
) -> None:
    response = gate_world.client(gate_world.cookies(state)).get(address, headers=accept)

    assert response.status_code == 404


def test_a_share_leaves_the_stored_expiry_of_a_live_session_alone(gate_world: GateWorld) -> None:
    cookies = gate_world.cookies("live")
    expiries = gate_world.stored_expiries()
    gate_world.advance_clock()

    response = gate_world.client(cookies).get(SHARED_ADDRESSES[0], headers=FETCH)

    assert response.status_code == 404
    assert gate_world.stored_expiries() == expiries


@pytest.mark.parametrize("address", [*SHARED_ADDRESSES, *SHARED_MANIFEST_ADDRESSES])
def test_head_on_a_share_address_is_refused(gate_world: GateWorld, address: str) -> None:
    assert gate_world.client().head(address, headers=FETCH).status_code == 401


@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
@pytest.mark.parametrize("address", SHARED_ADDRESSES)
def test_a_write_on_a_share_address_is_refused(
    gate_world: GateWorld, address: str, method: str,
) -> None:
    assert gate_world.client().request(method, address, headers=FETCH).status_code == 401


@pytest.mark.parametrize("address", SHARED_MANIFEST_ADDRESSES)
def test_the_two_manifest_routes_of_a_share_open_for_post_alone(
    gate_world: GateWorld, address: str,
) -> None:
    client = gate_world.client()

    posted = client.post(address, headers=FETCH)
    deleted = client.delete(address, headers=FETCH)

    assert (posted.status_code, deleted.status_code) == (404, 401)


# -- G, H, I: readiness, monitoring and worker registration ------------------------------


@pytest.mark.parametrize(
    ("address", "status"),
    [
        pytest.param(address, MONITORING_PROBE_STATUS[name], id=name)
        for name, address in MONITORING_PROBES.items()
    ],
)
def test_readiness_and_monitoring_leave_the_stored_expiry_of_a_live_session_alone(
    gate_world: GateWorld, address: str, status: int,
) -> None:
    cookies = gate_world.cookies("live")
    expiries = gate_world.stored_expiries()
    gate_world.advance_clock()

    response = gate_world.client(cookies).get(address)

    assert response.status_code == status
    assert gate_world.stored_expiries() == expiries


@pytest.mark.parametrize("state", ["none", "live"])
@pytest.mark.parametrize("address", REFUSING_MONITORING_PROBES)
def test_monitoring_answers_its_own_401_to_a_navigation_and_a_session_is_no_proof(
    gate_world: GateWorld, address: str, state: str,
) -> None:
    cookies = gate_world.cookies(state)

    response = gate_world.client(cookies).get(address, headers=NAVIGATION)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE"])
def test_only_a_post_is_open_under_the_internal_prefix(
    gate_world: GateWorld, method: str, accept: Mapping[str, str],
) -> None:
    response = gate_world.client().request(
        method, "/api/internal/workers/register",
        headers={**accept, INTERNAL_TOKEN_HEADER: INTERNAL_TOKEN},
    )

    assert response.status_code == _refusal_kind(accept)


# -- K: the agent front -------------------------------------------------------------------


def test_the_resource_metadata_document_is_open_to_a_signed_out_request(mcp: McpWorld) -> None:
    response = mcp.world.client.get("/.well-known/oauth-protected-resource/mcp")

    assert response.status_code == 200


@pytest.mark.parametrize("accept", [NAVIGATION, FETCH], ids=["navigation", "fetch"])
def test_the_agent_front_answers_the_bearer_challenge_to_a_session_cookie_and_never_redirects(
    mcp: McpWorld, accept: Mapping[str, str],
) -> None:
    gate_client = web_client(mcp.world.client.app, cookies={}, follow_redirects=False)
    with mcp.world.factory() as session:
        account_id = session.query(User).filter_by(username="alice").one().id
    hold_session_cookies(gate_client, sign_in_session(gate_client.app, account_id).cookies)

    response = gate_client.post("/mcp", json={"jsonrpc": "2.0", "id": 1}, headers=accept)

    assert response.status_code == 401
    assert "resource_metadata" in response.headers["www-authenticate"]


def test_the_probe_reads_no_resource_token(mcp: McpWorld) -> None:
    response = mcp.world.client.get(SignInPaths.session_path, headers=mcp.agent())

    assert response.status_code == 401


def test_a_resource_token_needs_the_store_for_its_account_and_answers_503_while_it_is_down(
    mcp: McpWorld, refused_port: int,
) -> None:
    with store_down(mcp.world.factory, refused_port):
        response = mcp.rpc("tools/list", headers=mcp.agent())

    assert response.status_code == 503
    assert response.headers["retry-after"]


# -- the structure: a route is opened exactly when it reads no person -----------------------


def _songmaker_routes(app: FastAPI) -> list[tuple[str, str, bool]]:
    """Each route of songmaker's own and each of its methods: its address, method and whether it
    reads the person."""
    person_readers = (current_user, admin_user)
    found = []
    for context in iter_route_contexts(app.routes):
        if not isinstance(context.original_route, APIRoute):
            continue
        if not context.endpoint.__module__.startswith("songmaker_cli"):
            continue
        address = context.path_format.format(**dict.fromkeys(context.param_convertors, "x"))
        names_a_reader = any(
            named is reader
            for named in inspect.getclosurevars(context.endpoint).globals.values()
            for reader in person_readers
        )
        reads_person = _depends_on(context.dependant, person_readers) or names_a_reader
        found.extend((address, method, reads_person) for method in sorted(context.methods))
    return found


def _depends_on(dependant, callables: tuple) -> bool:
    return any(
        node.call in callables or _depends_on(node, callables) for node in dependant.dependencies
    )


def _is_open(address: str, method: str) -> bool:
    return any(rule.applies_to(address, method) for rule in build_session_gate().public)


@pytest.fixture
def songmaker_routes(gate_world: GateWorld) -> list[tuple[str, str, bool]]:
    routes = _songmaker_routes(gate_world.app)
    assert routes
    return routes


def test_the_structure_test_sees_both_kinds_of_route(
    songmaker_routes: list[tuple[str, str, bool]],
) -> None:
    assert {reads_person for _, _, reads_person in songmaker_routes} == {True, False}


def test_a_route_the_gate_opens_reads_no_person(
    songmaker_routes: list[tuple[str, str, bool]],
) -> None:
    opened_and_reading = [
        (method, address) for address, method, reads_person in songmaker_routes
        if reads_person and _is_open(address, method)
    ]

    assert opened_and_reading == []


def test_a_route_that_reads_no_person_is_opened_by_the_gate(
    songmaker_routes: list[tuple[str, str, bool]],
) -> None:
    closed_and_anonymous = [
        (method, address) for address, method, reads_person in songmaker_routes
        if not reads_person and not _is_open(address, method)
    ]

    assert closed_and_anonymous == []

