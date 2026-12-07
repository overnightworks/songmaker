"""How songmaker assembles the configuration the auth library reads."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from support.object_store import an_object_store
from support.web_app import TEST_SECRET, make_fake_async_redis, make_fake_redis
from webauth.config import WebAuthSettingError
from webauth.proxies import TrustedProxies

from songmaker_cli.app_context import (
    AppContext,
    allowed_hosts,
    build_web_auth_config,
    naming_refused_webauth_setting,
    parse_trusted_proxies,
)
from songmaker_cli.constants import (
    REDIS_RL_IP_PREFIX,
)
from songmaker_cli.settings import get_settings

pytestmark = pytest.mark.integration


@pytest.fixture
def ctx(tmp_path: Path, pg_factory) -> AppContext:
    return AppContext(
        object_store=an_object_store(),
        db=pg_factory,
        audio_dir=tmp_path / "audio",
        data_dir=tmp_path / "data",
        signing_key=TEST_SECRET,
        redis=make_fake_redis(),
        async_redis=make_fake_async_redis(),
        wake_redis=make_fake_async_redis(),
    )


def test_the_configuration_carries_the_deployments_own_facts(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch, fresh_settings,
) -> None:
    monkeypatch.setenv("ALLOWED_HOSTS", "songmaker.example, localhost")

    config = build_web_auth_config(ctx, get_settings())

    assert config.signing_key == TEST_SECRET
    assert config.allowed_hosts_exact == frozenset({"songmaker.example", "localhost"})


def test_the_allowed_hosts_are_the_origin_allowlist(
    ctx: AppContext, monkeypatch: pytest.MonkeyPatch, fresh_settings,
) -> None:
    monkeypatch.setenv("ALLOWED_HOSTS", " a.example,,b.example ,localhost")
    settings = get_settings()

    assert allowed_hosts(settings) == ("a.example", "b.example", "localhost")
    assert build_web_auth_config(ctx, settings).allowed_hosts_exact == frozenset(
        allowed_hosts(settings),
    )


def test_the_rate_backend_spends_the_budget_in_songmakers_redis(ctx: AppContext) -> None:
    config = build_web_auth_config(ctx, get_settings())

    assert config.rate_limits.is_allowed("x", limit=1, window_seconds=60)
    assert not config.rate_limits.is_allowed("x", limit=1, window_seconds=60)
    assert ctx.redis.zcard(f"{REDIS_RL_IP_PREFIX}:x") == 1


def test_the_session_lifetime_comes_from_settings(ctx: AppContext) -> None:
    settings = get_settings().model_copy(
        update={"session_idle_seconds": 600, "session_absolute_max_age_seconds": 1200},
    )

    lifetime = build_web_auth_config(ctx, settings).session_lifetime

    assert (lifetime.idle_seconds, lifetime.absolute_max_age_seconds) == (600, 1200)


def test_trusted_proxies_are_read_from_the_configured_networks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TRUSTED_PROXIES", "10.0.0.1, 172.16.0.0/12")

    proxies = parse_trusted_proxies(get_settings())

    assert "10.0.0.1" in proxies
    assert "172.20.3.4" in proxies
    assert "203.0.113.9" not in proxies


def test_no_configured_proxy_trusts_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)

    proxies = parse_trusted_proxies(get_settings())

    assert proxies == TrustedProxies()
    assert "172.18.0.1" not in proxies


@pytest.mark.parametrize(
    ("field", "setting"),
    [
        pytest.param("client_secret", "OIDC_CLIENT_SECRET_FILE", id="client-secret-file"),
        pytest.param("cookie_secure", "COOKIE_SECURE", id="cookie-secure"),
        pytest.param("authorization_endpoint", "OIDC_ISSUER", id="issuer-endpoint"),
        pytest.param("post_logout_redirect_uri", "PUBLIC_BASE_URL", id="logout-redirect"),
    ],
)
def test_a_refused_field_with_no_startup_trigger_is_named_by_its_setting(
    field: str, setting: str,
) -> None:
    refusal = WebAuthSettingError(field, "must be sound")

    with pytest.raises(ValueError, match=f"^{setting} is refused: must be sound$"):
        with naming_refused_webauth_setting():
            raise refusal


@pytest.mark.parametrize(
    ("field", "peer", "sentence"),
    [
        pytest.param(
            "admin_group", "login_group",
            "REALM_ADMIN_GROUP is refused: must relate to REALM_LOGIN_GROUP",
            id="both-have-a-setting",
        ),
        pytest.param(
            "idle_seconds", "oidc.client.issuer",
            "SESSION_IDLE_SECONDS is refused: must relate to oidc.client.issuer",
            id="the-peer-has-none",
        ),
        pytest.param(
            "session_secret", "login_group",
            "webauth refused session_secret: must relate to REALM_LOGIN_GROUP",
            id="the-field-has-none",
        ),
    ],
)
def test_a_refused_relation_names_the_setting_of_each_value_it_has(
    field: str, peer: str, sentence: str,
) -> None:
    refusal = WebAuthSettingError(field, "must relate to", peer=peer)

    with pytest.raises(ValueError, match=f"^{re.escape(sentence)}$"):
        with naming_refused_webauth_setting():
            raise refusal


def test_a_refused_field_without_a_setting_is_named_as_webauths() -> None:
    refusal = WebAuthSettingError("session_secret", "must be sound")

    with pytest.raises(ValueError, match="^webauth refused session_secret: must be sound$"):
        with naming_refused_webauth_setting():
            raise refusal
