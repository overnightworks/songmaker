"""An agent that signs in with its own client reaches ``/mcp`` as an account of its own.

The world is `support.mcp_world`: a fake realm, the real app, and header-exact requests.
"""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path

import pytest
from agents.mcp_server import relayed_call
from agents.member import CallMeta, Party, PartyKind, RelayedCallRefusal
from agents.tools import ToolFacts, ToolKind
from agents.turn import Principal
from fastapi import APIRouter, FastAPI, Request
from pydantic import BaseModel
from sqlalchemy.orm import sessionmaker
from support.mcp_world import (
    AGENT_SUBJECT,
    McpWorld,
    agent_claims,
    build_mcp_world,
)
from support.realm import ADMIN_GROUP, AGENT_GROUP, LOGIN_GROUP, MCP_GROUP
from support.token_world import TokenWorld
from webauth.ports import AccountKind

from songmaker_cli import server
from songmaker_cli.agent.mcp import ToolEffect, agent_tool
from songmaker_cli.db.models import AuditLog, User

RELAY_TOOL = "tell_relayed_call"


def _account_kinds(mcp: McpWorld) -> dict[str, AccountKind]:
    return dict(mcp.rows_of(User, "id", "kind"))


def test_an_agent_token_creates_an_agent_account_and_a_tool_runs_as_it(
    mcp: McpWorld,
) -> None:
    reply = mcp.call(
        "create_album", {"title": "Agent Album"}, subject=AGENT_SUBJECT, **agent_claims(),
    )

    created = reply.json()
    assert (reply.is_error, _account_kinds(mcp)[AGENT_SUBJECT]) == (False, AccountKind.AGENT)
    assert mcp.world.albums() == [("Agent Album", AGENT_SUBJECT)]
    assert (AGENT_SUBJECT, "create", "album", created["id"]) in mcp.world.audits()
    assert (None, "create", "user", AGENT_SUBJECT) in mcp.world.audits()


def test_an_agent_is_admitted_as_user_whatever_role_a_stored_account_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_factory: sessionmaker,
    lifespans: ExitStack,
) -> None:
    monkeypatch.setenv("TOKEN_CLIENTS", TokenWorld.HAL)
    world = build_mcp_world(tmp_path, monkeypatch, pg_factory, lifespans, alice_role="admin")

    world.world.seed_take(TokenWorld.ALICE, "alices")
    world.world.seed_take(TokenWorld.BOB, "bobs")
    groups = (LOGIN_GROUP, ADMIN_GROUP, MCP_GROUP, AGENT_GROUP)

    songs = world.call("list_songs", **agent_claims(username="alice", groups=groups))
    others = world.call("get_song", {"song_id": "song-bobs"},
                        **agent_claims(username="alice", groups=groups))

    assert [item["title"] for item in songs.json()["items"]] == ["Song alices"]
    assert others.is_error
    assert _account_kinds(world)[TokenWorld.ALICE] == AccountKind.AGENT


def test_a_stored_person_account_met_by_an_agent_token_becomes_an_agent_and_is_audited(
    mcp: McpWorld,
) -> None:
    mcp.call("list_albums", {}, subject=TokenWorld.ALICE, **agent_claims(username="alice"))

    details = [
        detail
        for (detail,) in mcp.rows_of(AuditLog, "detail")
        if detail and detail.startswith("kind=")
    ]
    assert _account_kinds(mcp)[TokenWorld.ALICE] == AccountKind.AGENT
    assert details == ["kind=person->agent"]


@pytest.mark.parametrize(
    "claims",
    [
        {"agent_owner": None},
        {"agent_owner": ""},
        {"agent_name": None},
        {"agent_name": ""},
        {"agent_name": "x" * 65},
        {"agent_name": "bad\nname"},
    ],
    ids=["no-owner", "empty-owner", "no-name", "empty-name", "name-too-long", "unprintable-name"],
)
def test_an_agent_token_with_bad_agent_claims_is_refused_and_creates_no_account(
    mcp: McpWorld, claims: dict[str, object],
) -> None:
    reply = mcp.rpc(
        "tools/list", headers=mcp.agent(AGENT_SUBJECT, **agent_claims(**claims)),
    )

    assert reply.status_code == 401
    assert AGENT_SUBJECT not in _account_kinds(mcp)


def test_agent_claims_outside_the_agent_group_keep_a_person_account_a_person(mcp: McpWorld) -> None:
    mcp.call("list_albums", {}, **agent_claims(groups=(LOGIN_GROUP, MCP_GROUP)))

    assert _account_kinds(mcp)[TokenWorld.ALICE] == AccountKind.PERSON


class _RelayedPeople(BaseModel):
    subs: list[str]


@pytest.fixture
def relaying(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pg_factory: sessionmaker,
    lifespans: ExitStack,
) -> McpWorld:
    """The MCP world whose app also serves a tool that declares facts and tells the relayed call."""
    router = APIRouter()

    @router.get(
        f"/api/{RELAY_TOOL}",
        description="Tell whom the relayed call says were present.",
        openapi_extra=agent_tool(
            name=RELAY_TOOL, effect=ToolEffect.READ_ONLY,
            facts=ToolFacts(kind=ToolKind.FROM_ARGUMENTS),
        ),
    )
    def tell_relayed_call(request: Request) -> _RelayedPeople:
        call = relayed_call(request.scope)
        assert call is not None
        return _RelayedPeople(subs=[party.principal.sub for party in call.told_present])

    include_routers = server._include_routers

    def include_routers_and_relay(app: FastAPI) -> None:
        include_routers(app)
        app.include_router(router)

    monkeypatch.setattr(server, "_include_routers", include_routers_and_relay)
    monkeypatch.setenv("TOKEN_CLIENTS", TokenWorld.HAL)
    return build_mcp_world(tmp_path, monkeypatch, pg_factory, lifespans)


def _call_meta_of(world: McpWorld, subject: str) -> CallMeta:
    principal = Principal(iss=world.world.issuer.issuer, sub=subject)
    return CallMeta(told_present=(Party(principal=principal, kind=PartyKind.AGENT),))


def test_an_agent_accounts_relayed_call_reaches_a_tool_that_declares_facts(
    relaying: McpWorld,
) -> None:
    meta = _call_meta_of(relaying, AGENT_SUBJECT)

    reply = relaying.call(RELAY_TOOL, subject=AGENT_SUBJECT, call_meta=meta, **agent_claims())

    assert (reply.is_error, reply.json()) == (False, {"subs": [AGENT_SUBJECT]})


def test_a_persons_relayed_call_is_refused_as_no_agent_account(relaying: McpWorld) -> None:
    meta = _call_meta_of(relaying, TokenWorld.ALICE)

    reply = relaying.call(RELAY_TOOL, call_meta=meta)

    assert (reply.is_error, reply.json()) == (
        True, {"refused": RelayedCallRefusal.NOT_AN_AGENT_ACCOUNT.value},
    )
