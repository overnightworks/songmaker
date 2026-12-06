"""The realm's back-channel logout ends the sessions of the subject it names."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from httpx import Response
from sqlalchemy.orm import Session
from support.fake_oidc_issuer import Person, a_fake_issuer
from support.oidc_world import World
from support.web_app import make_test_app, web_client

from songmaker_cli.app_context import allowed_hosts
from songmaker_cli.auth_stores import DatabaseAuditSink
from songmaker_cli.db.models import AuditLog, UserSession
from songmaker_cli.request_policies import SIGN_IN_PATHS
from songmaker_cli.settings import get_settings

if TYPE_CHECKING:
    from pathlib import Path

    from fastapi import FastAPI

MEMBER = "/apps/songmaker"
SUBJECT = "6f1d2c3b-aaaa-4bbb-8ccc-0123456789ab"
OTHER_SUBJECT = "0a9b8c7d-dddd-4eee-8fff-ba9876543210"

BACKCHANNEL_PATH = SIGN_IN_PATHS.backchannel_logout
FORM = {"content-type": "application/x-www-form-urlencoded"}
BACKCHANNEL_MAX_BODY_BYTES = 32 * 1024


# The listed Hosts bare and with the port the realm and Compose post to, and a Host no list names:
# the route's decision does not read the Host.
POSTED_HOSTS = [
    *(f"{host}{port}" for host in allowed_hosts(get_settings()) for port in ("", ":8080")),
    "evil.example:8080",
]


def _member(subject: str) -> Person:
    return Person(subject, "felix", (MEMBER,))


def _post_as_the_realm(
    app: FastAPI, path: str, data: dict[str, str] | None = None, **headers: str,
) -> Response:
    sent = {**FORM, **headers}
    # The library answers a failing transaction with 400 and then re-raises it.
    realm = web_client(app, raise_server_exceptions=False, cookies={})
    return realm.post(path, data=data, headers=sent)


def _backchannel(oidc_world: World, token: str | None, **headers: str) -> Response:
    data = None if token is None else {"logout_token": token}
    return _post_as_the_realm(oidc_world.client.app, BACKCHANNEL_PATH, data, **headers)


def _sign_in_twice(oidc_world: World, subject: str = SUBJECT) -> None:
    """Two browsers, so the subject holds two sessions."""
    oidc_world.sign_in(_member(subject))
    other_browser = World(
        web_client(oidc_world.client.app, cookies={}),
        oidc_world.factory,
        oidc_world.issuer,
    )
    other_browser.sign_in(_member(subject))


@pytest.mark.parametrize("host", POSTED_HOSTS)
def test_a_valid_logout_token_ends_every_session_of_its_subject(
    oidc_world: World, host: str,
) -> None:
    _sign_in_twice(oidc_world)
    _sign_in_twice(oidc_world, OTHER_SUBJECT)

    response = _backchannel(oidc_world, oidc_world.issuer.logout_token(SUBJECT), host=host)

    assert response.status_code == 200
    with oidc_world.factory() as session:
        remaining = {row.user_id for row in session.query(UserSession).all()}
        audited = session.query(AuditLog).filter_by(resource_id=SUBJECT, action="delete").count()
    assert remaining == {OTHER_SUBJECT}
    assert audited == 1


def test_a_failing_deleting_transaction_answers_400_and_keeps_the_sessions(
    oidc_world: World, session_commit_failure,
) -> None:
    _sign_in_twice(oidc_world)

    def ends_the_sessions(session: Session) -> bool:
        """False for the lock's empty pre-commit, true only in the deleting transaction."""
        return session.query(UserSession).filter_by(user_id=SUBJECT).count() == 0

    with session_commit_failure(oidc_world.factory, when=ends_the_sessions):
        response = _backchannel(oidc_world, oidc_world.issuer.logout_token(SUBJECT))

    assert response.status_code == 400
    assert oidc_world.session_count() == 2
    with oidc_world.factory() as session:
        assert session.query(AuditLog).filter_by(resource_id=SUBJECT, action="delete").count() == 0


def test_an_audit_failure_after_the_deletion_answers_400_and_keeps_the_sessions(
    oidc_world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sign_in_twice(oidc_world)

    def fail(*_args, **_kwargs) -> None:
        raise RuntimeError("audit sink failed")

    monkeypatch.setattr(DatabaseAuditSink, "account_event", fail)
    response = _backchannel(oidc_world, oidc_world.issuer.logout_token(SUBJECT))

    assert (response.status_code, response.content) == (400, b"")
    assert oidc_world.session_count() == 2


def test_a_failure_to_build_the_database_session_answers_400_and_keeps_the_sessions(
    oidc_world: World, monkeypatch: pytest.MonkeyPatch,
) -> None:
    _sign_in_twice(oidc_world)
    valid_token = oidc_world.issuer.logout_token(SUBJECT)

    def fail(*_args, **_kwargs) -> None:
        raise RuntimeError("database session failed")

    with monkeypatch.context() as failing:
        failing.setattr(Session, "__init__", fail)
        response = _backchannel(oidc_world, valid_token)

    assert (response.status_code, response.content) == (400, b"")
    assert oidc_world.session_count() == 2


def test_a_logout_for_a_subject_without_an_account_is_accepted_and_ends_nothing(
    oidc_world: World,
) -> None:
    _sign_in_twice(oidc_world)

    response = _backchannel(oidc_world, oidc_world.issuer.logout_token(OTHER_SUBJECT))

    assert response.status_code == 200
    assert oidc_world.session_count() == 2


def _forged(oidc_world: World) -> str:
    from cryptography.hazmat.primitives.asymmetric import rsa

    return oidc_world.issuer.sign(
        {
            "iss": oidc_world.issuer.issuer, "aud": oidc_world.issuer.client_id, "sub": SUBJECT,
            "iat": int(oidc_world.issuer.now), "exp": int(oidc_world.issuer.now) + 60,
            "events": {"http://schemas.openid.net/event/backchannel-logout": {}},
        },
        key=rsa.generate_private_key(65537, 2048),
    )


@pytest.mark.parametrize(
    ("make_token", "headers"),
    [
        pytest.param(_forged, {}, id="forged-signature"),
        pytest.param(lambda w: w.issuer.logout_token(SUBJECT, aud="other"), {}, id="wrong-aud"),
        pytest.param(
            lambda w: w.issuer.logout_token(SUBJECT, iss="https://evil"), {}, id="wrong-iss",
        ),
        pytest.param(
            lambda w: w.issuer.sign(
                {"iss": w.issuer.issuer, "aud": w.issuer.client_id, "sub": SUBJECT,
                 "iat": int(w.issuer.now), "exp": int(w.issuer.now) + 60,
                 "events": {"http://schemas.openid.net/event/backchannel-logout": {}}},
                token_type="JWT",
            ),
            {},
            id="wrong-typ",
        ),
        pytest.param(lambda w: w.issuer.logout_token(None, sid="a-session"), {}, id="sid-only"),
        pytest.param(lambda w: w.issuer.logout_token(SUBJECT, nonce="n"), {}, id="nonce"),
        pytest.param(lambda w: w.issuer.logout_token(SUBJECT, events={}), {}, id="no-event"),
        pytest.param(lambda _world: "not-a-jwt", {}, id="malformed"),
        pytest.param(
            lambda _world: "not-a-jwt", {"host": POSTED_HOSTS[0]}, id="malformed-listed-host",
        ),
        pytest.param(
            lambda _world: "not-a-jwt", {"host": POSTED_HOSTS[-1]}, id="malformed-foreign-host",
        ),
    ],
)
def test_a_refused_logout_token_answers_400_and_ends_nothing(
    oidc_world: World, make_token, headers: dict[str, str],
) -> None:
    _sign_in_twice(oidc_world)

    response = _backchannel(oidc_world, make_token(oidc_world), **headers)

    assert (response.status_code, response.content) == (400, b"")
    assert oidc_world.session_count() == 2


@pytest.mark.parametrize(
    ("headers", "body"),
    [
        pytest.param({"content-type": "application/json"}, b'{"logout_token": "x"}', id="json"),
        pytest.param(FORM, b"", id="empty"),
        pytest.param(FORM, b"logout_token=a&logout_token=b", id="twice"),
    ],
)
def test_a_body_that_is_not_one_logout_token_form_answers_400(
    oidc_world: World, headers: dict[str, str], body: bytes,
) -> None:
    _sign_in_twice(oidc_world)

    response = oidc_world.client.post(BACKCHANNEL_PATH, content=body, headers=headers)

    assert (response.status_code, response.content) == (400, b"")
    assert oidc_world.session_count() == 2


def test_a_body_over_32_kib_gets_413(oidc_world: World) -> None:
    response = oidc_world.client.post(
        BACKCHANNEL_PATH,
        content=b"logout_token=" + b"a" * BACKCHANNEL_MAX_BODY_BYTES,
        headers=FORM,
    )

    assert response.status_code == 413


def test_every_answer_of_the_back_channel_carries_no_store(oidc_world: World) -> None:
    _sign_in_twice(oidc_world)
    big = b"logout_token=" + b"a" * BACKCHANNEL_MAX_BODY_BYTES

    answers = [
        _backchannel(oidc_world, oidc_world.issuer.logout_token(SUBJECT)),
        _backchannel(oidc_world, "garbage"),
        oidc_world.client.post(BACKCHANNEL_PATH, content=big, headers=FORM),
    ]

    assert [answer.status_code for answer in answers] == [200, 400, 413]
    assert {answer.headers["cache-control"] for answer in answers} == {"no-store"}


def test_the_back_channel_is_exempt_from_the_origin_check(
    oidc_world: World,
) -> None:
    """K7, K8."""
    _sign_in_twice(oidc_world)

    response = _backchannel(
        oidc_world, oidc_world.issuer.logout_token(SUBJECT), origin="https://evil.example",
    )

    assert response.status_code == 200
    assert oidc_world.session_count() == 0


@pytest.mark.parametrize(
    "path", [BACKCHANNEL_PATH + "x", BACKCHANNEL_PATH + "/", SIGN_IN_PATHS.logout],
)
def test_the_exemptions_are_exact_to_the_back_channel_path(oidc_world: World, path: str) -> None:
    response = oidc_world.client.post(
        path,
        data={"logout_token": oidc_world.issuer.logout_token(SUBJECT)},
        headers={"origin": "https://evil.example", **FORM},
    )

    assert response.status_code == 403


@pytest.fixture
def limits_at_one(tmp_path: Path, pg_factory, fresh_settings, monkeypatch: pytest.MonkeyPatch):
    for limit in ("IP_RATE_LIMIT", "MEDIA_RATE_LIMIT", "STREAM_RATE_LIMIT"):
        monkeypatch.setenv(limit, "1")
    client, _ = make_test_app(
        tmp_path, factory=pg_factory, issuer=a_fake_issuer(),
    )
    return client.app


def test_the_back_channel_path_is_never_rate_limited(limits_at_one: FastAPI) -> None:
    """K7, K8."""
    answers = [
        _post_as_the_realm(limits_at_one, BACKCHANNEL_PATH).status_code for _ in range(3)
    ]

    assert 429 not in answers


@pytest.mark.parametrize("path", [BACKCHANNEL_PATH + "x", BACKCHANNEL_PATH + "/"])
def test_the_rate_limit_exemption_is_exact(limits_at_one: FastAPI, path: str) -> None:
    """K7, K8."""
    _post_as_the_realm(limits_at_one, path)

    assert _post_as_the_realm(limits_at_one, path).status_code == 429


def test_a_logout_completed_after_the_callback_commit_ends_the_new_session(
    oidc_world: World,
) -> None:
    oidc_world.sign_in(_member(SUBJECT))
    assert oidc_world.session_count() == 1

    assert _backchannel(oidc_world, oidc_world.issuer.logout_token(SUBJECT)).status_code == 200

    assert oidc_world.session_count() == 0


def test_a_logout_that_completed_before_a_later_sign_in_does_not_end_that_session(
    oidc_world: World,
) -> None:
    oidc_world.seed(SUBJECT, "felix")
    assert _backchannel(oidc_world, oidc_world.issuer.logout_token(SUBJECT)).status_code == 200

    oidc_world.sign_in(_member(SUBJECT))

    assert oidc_world.session_count() == 1
