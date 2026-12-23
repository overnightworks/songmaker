"""Signing in, refusals and signing out against a fake Keycloak realm.

The routes run the real relying party; only its token request and key set are
the fake issuer's, so every ID token is verified as in production.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import Response
from support.issuer_slot import Person
from support.mcp_world import MCP_ENVIRONMENT
from support.oidc_client import TEST_CLIENT_SECRET
from support.oidc_world import World
from support.realm import REALM_ENVIRONMENT
from support.web_app import TEST_ORIGIN, make_test_app, sign_in_as, web_client

from songmaker_cli.db.models import USERNAME_MAX_LENGTH, AuditLog, UserSession
from songmaker_cli.request_policies import SIGN_IN_PATHS

pytestmark = pytest.mark.integration


MEMBER = "/apps/songmaker"
ADMIN = "/apps/songmaker/admin"
SUBJECT = "6f1d2c3b-aaaa-4bbb-8ccc-0123456789ab"
OTHER_SUBJECT = "0a9b8c7d-dddd-4eee-8fff-ba9876543210"
SESSION_COOKIE = "__Host-session_id"
PENDING_PREFIX = "__Host-oidc_pending_"
SHELL = '<html lang="en">Songmaker</html>'
SIGN_IN_ROUTES = (SIGN_IN_PATHS.start, SIGN_IN_PATHS.callback, SIGN_IN_PATHS.logout_path)


def _set_cookies(response: Response) -> dict[str, str]:
    return {
        header.split("=", 1)[0]: header for header in response.headers.get_list("set-cookie")
    }


def _cleared(response: Response, name_prefix: str) -> bool:
    return any(
        name.startswith(name_prefix) and "Max-Age=0" in header
        for name, header in _set_cookies(response).items()
    )


def _member(subject: str = SUBJECT, username: str = "felix", *groups: str) -> Person:
    return Person(subject, username, groups or (MEMBER,))


# -- M2 / M3: who the account is -------------------------------------------------


def test_the_operator_is_admitted_into_the_existing_row_and_made_admin_by_the_group(
    oidc_world: World,
) -> None:
    oidc_world.seed(SUBJECT, "felix", "user")

    response = oidc_world.sign_in(_member(SUBJECT, "felix-in-keycloak", MEMBER, ADMIN))

    assert (response.status_code, response.headers["location"]) == (303, "/")
    assert oidc_world.users() == [(SUBJECT, "felix", "admin")]
    assert oidc_world.client.get("/api/auth/me").json()["role"] == "admin"


def test_a_new_member_gets_a_fresh_account_even_when_the_username_is_taken(
    oidc_world: World,
) -> None:
    oidc_world.seed(SUBJECT, "felix", "admin")

    response = oidc_world.sign_in(_member(OTHER_SUBJECT, "felix"))

    assert response.status_code == 303
    assert oidc_world.users() == [
        (OTHER_SUBJECT, "felix", "user"),
        (SUBJECT, "felix", "admin"),
    ]
    assert oidc_world.client.get("/api/auth/me").json()["id"] == OTHER_SUBJECT


def test_a_username_longer_than_the_column_is_cut_and_the_sign_in_succeeds(
    oidc_world: World,
) -> None:
    response = oidc_world.sign_in(_member(OTHER_SUBJECT, "n" * 250))

    assert response.status_code == 303
    assert oidc_world.users() == [(OTHER_SUBJECT, "n" * USERNAME_MAX_LENGTH, "user")]


def test_creating_an_account_and_changing_a_role_are_audited_without_a_person(
    oidc_world: World,
) -> None:
    oidc_world.sign_in(_member(SUBJECT, "felix", MEMBER))
    oidc_world.sign_in(_member(SUBJECT, "felix", MEMBER, ADMIN))

    with oidc_world.factory() as session:
        entries = [(e.user_id, e.action, e.detail) for e in session.query(AuditLog).all()]
    assert entries == [(None, "create", "role=user"), (None, "update", "role=admin")]


# -- M4: outsiders ---------------------------------------------------------------


@pytest.mark.parametrize("groups", [(), ("/apps/other",), ("/apps/songmaker2",)])
def test_an_outsider_is_sent_to_no_access_and_leaves_nothing_behind(
    oidc_world: World, groups: tuple[str, ...],
) -> None:
    response = oidc_world.sign_in(Person(SUBJECT, "stranger", groups))

    assert (response.status_code, response.headers["location"]) == (303, "/no-access")
    assert oidc_world.users() == []
    assert oidc_world.session_count() == 0
    assert SESSION_COOKIE not in _set_cookies(response)
    assert _cleared(response, PENDING_PREFIX)


# -- M5: refusals ----------------------------------------------------------------


def _assert_the_failure_page(oidc_world: World, response: Response) -> None:
    assert response.status_code == 403
    assert response.text == SHELL
    assert response.headers["content-type"].startswith("text/html")
    assert SESSION_COOKIE not in _set_cookies(response)
    assert oidc_world.users() == []
    assert oidc_world.session_count() == 0


def test_a_foreign_issuer_gets_the_failure_page_and_writes_nothing(oidc_world: World) -> None:
    person = _member()

    response = oidc_world.callback(
        person, oidc_world.start(), claims={**person.claims, "iss": "https://evil.test/realms/test"},
    )

    _assert_the_failure_page(oidc_world, response)
    assert _cleared(response, PENDING_PREFIX)


def test_a_state_mismatch_gets_the_failure_page_and_keeps_the_real_pending_login(
    oidc_world: World,
) -> None:
    started = oidc_world.start()

    response = oidc_world.callback(_member(), started, state="not-the-state-we-issued")

    _assert_the_failure_page(oidc_world, response)
    real_pending_login = {
        name for name in _set_cookies(started) if name.startswith(PENDING_PREFIX)
    }
    cleared = {
        name for name, header in _set_cookies(response).items() if "Max-Age=0" in header
    }
    assert real_pending_login
    assert not real_pending_login & cleared
    assert oidc_world.callback(_member(), started).status_code == 303


def test_an_expired_pending_login_gets_the_failure_page_and_clears_the_pending_login(
    oidc_world: World,
) -> None:
    started = oidc_world.start()
    oidc_world.issuer.now += 601

    response = oidc_world.callback(_member(), started)

    _assert_the_failure_page(oidc_world, response)
    assert _cleared(response, PENDING_PREFIX)


def test_a_callback_without_a_pending_login_gets_the_failure_page(oidc_world: World) -> None:
    response = oidc_world.client.get(
        "/auth/callback", params={"code": "c", "state": "s"}, follow_redirects=False,
    )

    _assert_the_failure_page(oidc_world, response)


# -- M6: a failing commit --------------------------------------------------------


def test_a_commit_failure_leaves_no_cookie_account_or_session(
    oidc_world: World, session_commit_failure,
) -> None:
    commits = 0

    def fail_the_commit_that_would_persist_the_account(_session) -> bool:
        nonlocal commits
        commits += 1
        return commits == 2

    failing = oidc_world.in_a_new_browser(raise_server_exceptions=False)
    started = failing.start()
    query = failing.authorized(_member(), started)

    with session_commit_failure(
        oidc_world.factory, message="commit failed",
        when=fail_the_commit_that_would_persist_the_account,
    ):
        response = failing.client.get("/auth/callback", params=query, follow_redirects=False)

    assert (response.status_code, response.headers["content-type"]) == (
        500, "text/plain; charset=utf-8",
    )
    assert SESSION_COOKIE not in _set_cookies(response)
    assert oidc_world.users() == []
    assert oidc_world.session_count() == 0


def test_a_refusal_without_the_page_shell_answers_the_json_failure(oidc_world: World) -> None:
    oidc_world.client.app.state.page_shell = None

    response = oidc_world.client.get("/auth/callback", follow_redirects=False)

    assert response.status_code == 403
    assert response.json() == {"detail": "Login failed"}
    assert response.headers["content-type"].startswith("application/json")
    assert oidc_world.session_count() == 0


def _session_ids(oidc_world: World) -> set[str]:
    with oidc_world.factory() as session:
        return {row.id for row in session.query(UserSession)}


def test_signing_in_past_the_session_limit_keeps_only_the_limit_and_the_newest_works(
    oidc_world: World,
) -> None:
    from songmaker_cli.settings import get_settings

    limit = get_settings().max_concurrent_sessions_per_user
    last_browser = oidc_world.client
    for _ in range(limit + 1):
        last_browser = oidc_world.in_a_new_browser()
        last_browser.sign_in(_member())

    assert oidc_world.session_count() == limit
    assert last_browser.client.get("/api/auth/me").status_code == 200


def test_signing_in_again_in_the_same_browser_ends_its_previous_session(oidc_world: World) -> None:
    oidc_world.sign_in(_member())
    before = _session_ids(oidc_world)

    oidc_world.sign_in(_member())

    after = _session_ids(oidc_world)
    assert len(after) == 1
    assert not before & after


# -- M7: where the sign-in returns -----------------------------------------------


@pytest.mark.parametrize(
    ("next_path", "lands_on"),
    [
        ("/albums/x", "/albums/x"),
        ("/albums/x?tab=songs", "/albums/x?tab=songs"),
        ("//evil.example", "/"),
        ("https://evil.example/", "/"),
        ("/\\evil.example", "/"),
        (None, "/"),
    ],
)
def test_the_sign_in_returns_to_a_page_of_this_app_only(
    oidc_world: World, next_path: str | None, lands_on: str,
) -> None:
    response = oidc_world.sign_in(_member(), next_path)

    assert (response.status_code, response.headers["location"]) == (303, lands_on)


# -- M8: the groups decide at every sign-in --------------------------------------


@pytest.mark.parametrize(
    ("first", "second"),
    [((MEMBER, ADMIN), (MEMBER,)), ((MEMBER,), (MEMBER, ADMIN))],
)
def test_an_admin_change_in_the_realm_applies_at_the_next_sign_in(
    oidc_world: World, first: tuple[str, ...], second: tuple[str, ...],
) -> None:
    """Spec: REQ-ADMIN-01 -- the account holds one role, admin or user, and the groups pick it."""
    oidc_world.sign_in(Person(SUBJECT, "felix", first))
    role_before = oidc_world.client.get("/api/auth/me").json()["role"]

    oidc_world.sign_in(Person(SUBJECT, "felix", second))

    role_after = oidc_world.client.get("/api/auth/me").json()["role"]
    assert {role_before, role_after} == {"admin", "user"}
    assert role_after == ("admin" if ADMIN in second else "user")


def test_a_member_removed_from_the_group_is_refused_at_the_next_sign_in(oidc_world: World) -> None:
    oidc_world.sign_in(_member())

    response = oidc_world.sign_in(Person(SUBJECT, "felix", ()))

    assert response.headers["location"] == "/no-access"
    assert oidc_world.users() == [(SUBJECT, "felix", "user")]


# -- M19: logging out ------------------------------------------------------------


def _same_origin() -> dict[str, str]:
    return {"origin": TEST_ORIGIN}


def _stored_id_token(oidc_world: World) -> str:
    with oidc_world.factory() as session:
        return session.query(UserSession).one().id_token.get_secret_value()


def _hidden_fields(page: Response) -> dict[str, str]:
    return dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', page.text))


def test_logging_out_ends_the_session_and_answers_the_page_that_posts_the_stored_token(
    oidc_world: World,
) -> None:
    """K2, cell 15."""
    oidc_world.sign_in(_member())
    session_cookie = oidc_world.client.cookies.get(SESSION_COOKIE)
    stored_token = _stored_id_token(oidc_world)

    response = oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers=_same_origin())

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert (
        'action="https://issuer.test/realms/test/protocol/openid-connect/logout"' in response.text
    )
    assert _hidden_fields(response) == {
        "client_id": "songmaker-test",
        "post_logout_redirect_uri": "https://songmaker.test/login",
        "id_token_hint": stored_token,
    }
    assert '<html lang="en"' in response.text
    assert _cleared(response, SESSION_COOKIE)
    assert oidc_world.session_count() == 0
    reused = web_client(oidc_world.client.app, cookies={SESSION_COOKIE: session_cookie})
    assert reused.get("/api/auth/me").status_code == 401


def test_a_logout_database_failure_answers_a_plain_500_and_clears_no_cookie(
    oidc_world: World, session_commit_failure,
) -> None:
    oidc_world.sign_in(_member())
    failing = web_client(
        oidc_world.client.app, raise_server_exceptions=False,
        cookies={SESSION_COOKIE: oidc_world.client.cookies.get(SESSION_COOKIE)},
    )

    with session_commit_failure(oidc_world.factory, message="commit failed"):
        response = failing.post(SIGN_IN_PATHS.logout_path, headers=_same_origin())

    assert (response.status_code, response.headers["content-type"]) == (
        500, "text/plain; charset=utf-8",
    )
    assert not _cleared(response, SESSION_COOKIE)
    assert oidc_world.session_count() == 1


def test_logging_out_without_a_session_still_clears_the_cookie_and_posts_no_hint(
    oidc_world: World,
) -> None:
    """E2, cell 21."""
    response = oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers=_same_origin())

    assert response.status_code == 200
    assert "id_token_hint" not in _hidden_fields(response)
    assert _cleared(response, SESSION_COOKIE)


def test_logging_out_a_row_from_before_the_upgrade_posts_no_hint(oidc_world: World) -> None:
    """E1, cell 22."""
    oidc_world.sign_in(_member())
    with oidc_world.factory() as session:
        session.query(UserSession).one().stored_id_token = None
        session.commit()

    response = oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers=_same_origin())

    assert "id_token_hint" not in _hidden_fields(response)
    assert oidc_world.session_count() == 0


def test_the_logout_answer_is_not_stored_and_carries_its_own_policy(oidc_world: World) -> None:
    """cell 15."""
    oidc_world.sign_in(_member())

    response = oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers=_same_origin())

    assert response.headers["cache-control"] == "no-store"
    assert "form-action https://issuer.test https://songmaker.test" in (
        response.headers["content-security-policy"]
    )


def test_a_cross_origin_logout_is_refused_and_keeps_the_session(oidc_world: World) -> None:
    oidc_world.sign_in(_member())

    response = oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers={"origin": "https://evil.example"})

    assert response.status_code == 403
    assert oidc_world.session_count() == 1


def test_logging_out_is_post_only(oidc_world: World) -> None:
    oidc_world.seed(SUBJECT, "felix", "user")
    sign_in_as(oidc_world.client, "felix")

    assert oidc_world.client.get(SIGN_IN_PATHS.logout_path).status_code == 405


def test_a_write_needs_the_browser_to_say_it_is_same_origin_and_no_token(oidc_world: World) -> None:
    """Cell 11 through the whole app: a real session and route, not the middleware probe."""
    oidc_world.seed(SUBJECT, "felix", "admin")
    sign_in_as(oidc_world.client, "felix")

    same_origin = oidc_world.client.post("/api/albums", json={"title": "A"})
    cross_site = oidc_world.client.post(
        "/api/albums", json={"title": "A"}, headers={"Sec-Fetch-Site": "cross-site"},
    )
    no_site = oidc_world.client.post(
        "/api/albums", json={"title": "A"}, headers={"Sec-Fetch-Site": "none"},
    )

    assert same_origin.status_code != 403
    assert (cross_site.status_code, no_site.status_code) == (403, 403)


# -- M18: callers without a session ----------------------------------------------


def test_a_worker_call_with_the_internal_token_passes_the_csrf_checks(
    oidc_world: World, internal_token: str,
) -> None:
    response = oidc_world.client.post(
        "/api/internal/workers/register", json={}, headers={"X-Internal-Token": internal_token},
    )

    assert response.status_code == 422


@pytest.mark.parametrize(("role", "expected_status"), [(None, 401), ("user", 403)])
def test_a_same_origin_admin_write_is_refused_by_the_auth_check_not_the_job_pool(
    oidc_world: World, role: str | None, expected_status: int,
) -> None:
    """defect:#1907 (found in the build): an anonymous same-origin write answers 401, a non-admin
    403, never a server error; the admin check runs before the job pool."""
    if role:
        oidc_world.seed(SUBJECT, "felix", role)
        sign_in_as(oidc_world.client, "felix")

    response = oidc_world.client.post(
        "/api/admin/registry/sft/download", headers={"Sec-Fetch-Site": "same-origin"},
    )

    assert response.status_code == expected_status


# -- M21 / M23: headers and cookies ----------------------------------------------


def test_the_three_routes_answer_no_store_even_when_they_refuse(oidc_world: World) -> None:
    started = oidc_world.start()
    refused = oidc_world.client.get("/auth/callback", follow_redirects=False)
    admitted = oidc_world.callback(_member(), started)
    logged_out = oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers=_same_origin())

    for response in (started, refused, admitted, logged_out):
        assert response.headers["cache-control"] == "no-store"


def test_the_cookies_carry_the_flags_the_library_defines(oidc_world: World) -> None:
    started = oidc_world.start()
    admitted = oidc_world.callback(_member(), started)

    pending = next(h for n, h in _set_cookies(started).items() if n.startswith(PENDING_PREFIX))
    cookies = _set_cookies(admitted)
    assert {"Secure", "HttpOnly", "SameSite=lax", "Path=/"} <= _flags(pending)
    assert {"Secure", "HttpOnly", "SameSite=strict", "Path=/"} <= _flags(cookies[SESSION_COOKIE])
    assert not [name for name in cookies if not name.startswith((SESSION_COOKIE, PENDING_PREFIX))]


def _flags(set_cookie: str) -> set[str]:
    return {part.strip().replace("samesite", "SameSite") for part in set_cookie.split(";")[1:]}


def test_the_start_route_answers_a_redirect_to_the_realm(oidc_world: World) -> None:
    started = oidc_world.start("/albums/x")

    assert started.status_code == 303
    assert started.headers["location"].startswith(
        "https://issuer.test/realms/test/protocol/openid-connect/auth?",
    )


def test_the_sign_in_asks_for_openid_alone(tmp_path: Path, fresh_settings, pg_factory) -> None:
    client, _ = make_test_app(tmp_path, factory=pg_factory)

    started = client.get(SIGN_IN_PATHS.start, follow_redirects=False)

    query = parse_qs(urlsplit(started.headers["location"]).query)
    assert query["scope"] == ["openid"]


# -- M24: the issuer is down -----------------------------------------------------


def test_with_the_issuer_down_signed_in_requests_work_and_a_new_sign_in_shows_the_failure(
    oidc_world: World,
) -> None:
    oidc_world.sign_in(_member())
    oidc_world.issuer.become_unreachable()

    assert oidc_world.client.get("/api/auth/me").status_code == 200

    failed = oidc_world.in_a_new_browser().sign_in(_member())
    assert (failed.status_code, failed.text) == (403, SHELL)
    assert SESSION_COOKIE not in _set_cookies(failed)


# -- M20: the client secret -------------------------------------------------------


@pytest.mark.parametrize("fault", ["missing", "empty", "directory"])
def test_an_unusable_secret_file_stops_the_web_app_and_names_only_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str, pg_factory, fresh_settings,
) -> None:
    secret_file = tmp_path / "keycloak_client_secret"
    if fault == "empty":
        secret_file.write_text("")
    elif fault == "directory":
        secret_file.mkdir()
    monkeypatch.setenv("OIDC_CLIENT_SECRET_FILE", str(secret_file))

    with pytest.raises(ValueError, match=str(secret_file)) as stopped:
        make_test_app(tmp_path, factory=pg_factory)

    assert TEST_CLIENT_SECRET not in str(stopped.value)


@pytest.mark.parametrize(
    "missing", ["OIDC_ISSUER", "REALM_CLIENT_ID", "OIDC_CLIENT_SECRET_FILE", "PUBLIC_BASE_URL"],
)
def test_a_missing_sign_in_setting_stops_the_web_app_but_not_the_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing: str, pg_factory, fresh_settings,
) -> None:
    from songmaker_cli.settings import get_settings

    monkeypatch.delenv(missing)

    assert get_settings().oidc_issuer is None or missing != "OIDC_ISSUER"
    with pytest.raises(ValueError, match=missing):
        make_test_app(tmp_path, factory=pg_factory)


@pytest.mark.parametrize(
    ("variables", "sentence_start", "offending_text"),
    [
        pytest.param(
            {"PUBLIC_BASE_URL": "http://songmaker.example"},
            "PUBLIC_BASE_URL is refused: ", "songmaker.example", id="public-base-url",
        ),
        pytest.param(
            {"OIDC_ISSUER": "http://issuer.example/realms/test"},
            "OIDC_ISSUER is refused: ", "issuer.example", id="issuer",
        ),
        pytest.param(
            {"SESSION_IDLE_SECONDS": "7200", "SESSION_ABSOLUTE_MAX_AGE": "3600"},
            "SESSION_IDLE_SECONDS is refused: ", "7200", id="session-lifetime",
        ),
        pytest.param(
            {"SESSION_ABSOLUTE_MAX_AGE": "99999999"},
            "SESSION_ABSOLUTE_MAX_AGE is refused: ", "99999999", id="session-absolute-max-age",
        ),
        pytest.param(
            {"ALLOWED_HOSTS": "Songmaker.Example"},
            "ALLOWED_HOSTS is refused: ", "Songmaker.Example", id="allowed-hosts-upper-case",
        ),
        pytest.param(
            {"ALLOWED_HOSTS": "localhost,*.example.org"},
            "ALLOWED_HOSTS is refused: ", "example.org", id="allowed-hosts-wildcard",
        ),
        pytest.param(
            {"ALLOWED_HOSTS": " , "},
            "ALLOWED_HOSTS is refused: ", " , ", id="allowed-hosts-empty",
        ),
        pytest.param(
            {**MCP_ENVIRONMENT, "REALM_MCP_SCOPE": "songmaker mcp"},
            "webauth refused scope: ", "songmaker mcp", id="protected-resource-scope",
        ),
        pytest.param(
            {"REALM_ADMIN_GROUP": "/apps/other/admin"},
            "REALM_ADMIN_GROUP is refused: ", "/apps/other/admin", id="admin-group-outside-login",
        ),
        pytest.param(
            {"TRUSTED_PROXIES": "10.0.0.1,not-an-ip"},
            "TRUSTED_PROXIES is refused: ", "not-an-ip", id="trusted-proxies",
        ),
    ],
)
def test_a_setting_webauth_refuses_stops_the_web_app_naming_the_setting_not_the_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variables: dict[str, str],
    sentence_start: str, offending_text: str, pg_factory, fresh_settings,
) -> None:
    for name, value in variables.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(ValueError) as stopped:
        make_test_app(tmp_path, factory=pg_factory)

    sentence = str(stopped.value)
    assert sentence.startswith(sentence_start)
    assert offending_text not in sentence


def test_the_music_and_scoring_workers_start_without_any_realm_variable_or_secret_file(
    monkeypatch: pytest.MonkeyPatch, fresh_settings, readiness_file: Path,
) -> None:
    for variable in ("OIDC_ISSUER", *REALM_ENVIRONMENT, "OIDC_CLIENT_SECRET_FILE"):
        monkeypatch.delenv(variable)
    # A worker reads the settings when it is built, not when its module is imported.
    from songmaker_cli.music_worker import MusicWorker
    from songmaker_cli.scoring_worker import ScoringWorker
    from songmaker_cli.settings import get_settings

    get_settings.cache_clear()
    settings = get_settings()

    assert (settings.oidc_issuer, settings.oidc_client_secret_file) == (None, None)
    assert MusicWorker(settings, readiness_file=readiness_file).queue
    assert ScoringWorker(settings, readiness_file=readiness_file).queue


def test_the_secret_is_in_no_log_and_no_response_of_the_sign_in(oidc_world: World, caplog) -> None:
    with caplog.at_level("DEBUG"):
        responses = [
            oidc_world.sign_in(_member()),
            oidc_world.client.get("/api/auth/me"),
            oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers=_same_origin()),
        ]

    assert TEST_CLIENT_SECRET not in caplog.text
    for response in responses:
        assert TEST_CLIENT_SECRET not in response.text
        assert TEST_CLIENT_SECRET not in str(response.headers)


def test_the_refresh_token_is_stored_with_the_session_and_reaches_no_log_or_response(
    oidc_world: World, caplog,
    monitoring_headers,
) -> None:
    refresh_token = "rt-0123456789-never-shown"
    oidc_world.issuer.code_answer_members["refresh_token"] = refresh_token

    with caplog.at_level("DEBUG"):
        responses = [
            oidc_world.sign_in(_member()),
            oidc_world.client.get("/api/auth/me"),
            oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers=_same_origin()),
        ]
        with oidc_world.client:
            responses.append(oidc_world.client.get("/health/details", headers=monitoring_headers))

    assert responses[-1].status_code == 200
    assert refresh_token not in caplog.text
    for response in responses:
        assert refresh_token not in response.text
        assert refresh_token not in str(response.headers)


def test_a_sign_in_keeps_the_issued_refresh_token_in_the_session_row(oidc_world: World) -> None:
    oidc_world.sign_in(_member())

    with oidc_world.factory() as session:
        stored = session.query(UserSession).one().refresh_token
    (issued,) = oidc_world.issuer.refresh_tokens
    assert stored is not None
    assert stored.get_secret_value() == issued
    assert issued not in repr(stored)


def test_a_sign_in_keeps_the_id_token_in_the_session_row_and_sets_only_the_session_cookie(
    oidc_world: World,
) -> None:
    """acceptance 1, cell 16."""
    response = oidc_world.sign_in(_member())

    with oidc_world.factory() as session:
        stored = session.query(UserSession).one().id_token
    assert stored is not None
    assert stored.get_secret_value().count(".") == 2
    assert "eyJ" not in repr(stored)
    assert set(_set_cookies(response)) == {SESSION_COOKIE, next(
        name for name in _set_cookies(response) if name.startswith(PENDING_PREFIX)
    )}


@pytest.mark.parametrize(
    ("claimed", "stored"),
    [
        pytest.param({"theme": "dark"}, "dark", id="the claim is kept"),
        pytest.param({"theme": "light"}, "light", id="either choice is kept"),
        pytest.param({}, None, id="without the claim the session has no choice"),
    ],
)
def test_a_sign_in_keeps_the_theme_of_the_id_token_in_the_session_row(
    oidc_world: World, claimed: dict[str, object], stored: str | None,
) -> None:
    person = _member()

    response = oidc_world.callback(person, oidc_world.start(), claims=person.claims | claimed)

    assert response.status_code == 303
    with oidc_world.factory() as session:
        assert session.query(UserSession).one().account_theme == stored


def test_the_id_token_is_in_no_log_and_no_url_of_the_sign_in_and_the_sign_out(
    oidc_world: World, caplog,
) -> None:
    """cell 35."""
    with caplog.at_level("DEBUG"):
        signed_in = oidc_world.sign_in(_member())
        token = _stored_id_token(oidc_world)
        signed_out = oidc_world.client.post(SIGN_IN_PATHS.logout_path, headers=_same_origin())

    assert token not in caplog.text
    assert token not in str(signed_in.headers)
    assert token not in str(signed_out.headers)
    assert token not in str(signed_out.url)
    assert token in signed_out.text


def test_health_carries_neither_the_secret_nor_the_path_it_is_read_from(
    oidc_world: World, monitoring_headers,
) -> None:
    with oidc_world.client:
        response = oidc_world.client.get("/health/details", headers=monitoring_headers)

    assert response.status_code == 200
    assert TEST_CLIENT_SECRET not in response.text
    assert os.environ["OIDC_CLIENT_SECRET_FILE"] not in response.text


# -- M22: the Host header ---------------------------------------------------------


@pytest.mark.parametrize("host", ["songmaker.hallucinai.de", "localhost:8080", "evil.example"])
def test_an_anonymous_request_gets_the_routes_401_whatever_the_host(
    tmp_path: Path, host: str, pg_factory, fresh_settings,
) -> None:
    hosts = "songmaker.hallucinai.de,localhost,127.0.0.1,songmaker-web"
    with patch.dict("os.environ", {"ALLOWED_HOSTS": hosts}):
        client, _ = make_test_app(tmp_path, factory=pg_factory)

    assert client.get("/api/auth/me", headers={"host": host}).status_code == 401


def test_the_realm_endpoints_are_derived_from_the_issuer() -> None:
    from songmaker_cli.oidc_client import build_oidc_client_config
    from songmaker_cli.settings import RealmSettings, get_settings

    config = build_oidc_client_config(get_settings(), RealmSettings())

    realm = "https://issuer.test/realms/test/protocol/openid-connect"
    assert (config.authorization_endpoint, config.token_endpoint, config.jwks_url) == (
        f"{realm}/auth", f"{realm}/token", f"{realm}/certs",
    )
    assert config.end_session_endpoint == f"{realm}/logout"
    assert config.redirect_uri == "https://songmaker.test/auth/callback"
    assert config.post_logout_redirect_uri == "https://songmaker.test/login"


# -- M10: the cookies of the password era -----------------------------------------


def test_a_cookie_with_a_bare_session_hmac_is_refused_even_for_a_live_session(
    oidc_world: World,
) -> None:
    import hashlib
    import hmac

    from support.web_app import TEST_SECRET

    oidc_world.sign_in(_member())
    with oidc_world.factory() as session:
        session_id = session.query(UserSession).one().id
    legacy_signature = hmac.new(TEST_SECRET, session_id.encode(), hashlib.sha256).hexdigest()
    old = web_client(
        oidc_world.client.app,
        cookies={SESSION_COOKIE: f"{session_id}.{legacy_signature}"},
    )

    assert old.get("/api/auth/me").status_code == 401
