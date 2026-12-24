"""The agent runs songmaker makes through the gateway backend: a co-writer turn, a summary of
the conversation and a cover picture.

``compose_agent_backend`` builds the ``GatewayBackend`` once at startup and holds it on the
app's state as a ``HeldAgentBackend``; ``run_cowriter_turn`` runs a turn on it,
``summarize_conversation`` folds a conversation into a summary, ``run_cover_picture`` draws one
cover and ``close_agent_backend`` closes it at shutdown.
Each yields songmaker-owned outcomes and never calls a model itself: every refusal or failure
is one typed problem from the one classifier here. The person's groups come from a fresh refresh
grant at the issuer, so the API group the gateway demands is checked against the realm's current
answer, never a cached one.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from importlib.resources import files
from typing import TYPE_CHECKING, Final, assert_never

from agents import turn_events
from agents.agent_file import AgentDefinition, AgentFileError, TurnRequest, load_agent
from agents.backend import (
    AgentBackend,
    GroupSource,
    HeldAgentBackend,
    TurnEvent,
    TurnPerson,
    TurnStopped,
)
from agents.backend.gateway import GatewayBackend
from agents.config import AgentConfig
from agents.tools import Principal
from agents.turn import StopOutcome, TurnMessage, TurnRole
from webauth.config import installed_web_auth_config
from webauth.oidc_login import AccessTokenRefusal, AccessTokenRefusalReason, current_groups

from songmaker_cli.agent.tools import cowriter_hand_tools, cowriter_tool_declarations
from songmaker_cli.api_models import (
    AgentProblem,
    AssistantTextEvent,
    ToolCallEvent,
    ToolResultEvent,
)
from songmaker_cli.auth_stores import DatabaseStoredKeyTransaction
from songmaker_cli.oidc_client import normalised_oidc_issuer
from songmaker_cli.settings import RealmSettings, Settings, get_settings

if TYPE_CHECKING:
    from fastapi import FastAPI
    from webauth.ports import AuthenticatedUser

log = logging.getLogger(__name__)

_AGENT_FILE: Final = "cowriter.md"
_COVER_AGENT_FILE: Final = "cover.md"
_SUMMARIZER_AGENT_FILE: Final = "summarizer.md"
_NO_AGENT_CONFIGURED: Final = "no agent configured"


@dataclass(frozen=True)
class TurnAnswer:
    """The turn finished; ``text`` is the answer it stores."""

    text: str


@dataclass(frozen=True)
class TurnProblem:
    """The turn did not run to an answer. ``detail`` is a closed name, safe to log and store."""

    problem: AgentProblem
    detail: str
    retry_after_seconds: int | None = None


TurnOutcome = AssistantTextEvent | ToolCallEvent | ToolResultEvent | TurnAnswer | TurnProblem


@dataclass(frozen=True)
class TurnCaller:
    """Whose turn it is and what the turn needs from the web app: its realm and its database."""

    app: FastAPI
    session_key: str = field(repr=False)
    user: AuthenticatedUser


class _GroupsRefusedError(Exception):
    def __init__(self, refusal: AccessTokenRefusal) -> None:
        super().__init__(refusal.reason.value)
        self.refusal = refusal


def compose_agent_backend(app: FastAPI, settings: Settings, realm: RealmSettings) -> None:
    """Hold the gateway backend on the app's state; no ``agent`` holds none.

    The group is the realm's ``REALM_AI_GROUP``, which a configured gateway requires.
    """
    agent = settings.agent
    backend: HeldAgentBackend | None = None
    if agent is not None:
        config = AgentConfig(gateway=agent.gateway, api_group=str(realm.require_ai_group()))
        backend = GatewayBackend(config, tools=cowriter_hand_tools(app.state.ctx.db))
    app.state.agent_backend = backend


def held_agent_backend(app: FastAPI) -> HeldAgentBackend | None:
    """The backend ``compose_agent_backend`` holds; none while none is composed."""
    backend: HeldAgentBackend | None = getattr(app.state, "agent_backend", None)
    return backend


async def close_agent_backend(app: FastAPI) -> None:
    """Close the held backend; call it once, after the app's last turn has ended."""
    backend = held_agent_backend(app)
    if backend is not None:
        await backend.aclose()


@functools.cache
def cowriter_agent() -> AgentDefinition:
    return load_agent(files("songmaker_cli") / "agents" / _AGENT_FILE, cowriter_tool_declarations())


@functools.cache
def _cover_agent() -> AgentDefinition:
    return load_agent(files("songmaker_cli") / "agents" / _COVER_AGENT_FILE, [])


@functools.cache
def _summarizer_agent() -> AgentDefinition:
    return load_agent(files("songmaker_cli") / "agents" / _SUMMARIZER_AGENT_FILE, [])


async def cover_admission(caller: TurnCaller) -> TurnProblem | None:
    """Whether ``caller`` may ask for a cover now: none, or the problem that refuses the click.

    The backend decides by the rule a turn decides by; the job's run checks again at its start.
    Call it with no transaction open on the caller's session row: it renews the session at the
    issuer on a worker thread.
    """
    backend = held_agent_backend(caller.app)
    if backend is None:
        return TurnProblem(AgentProblem.UNAVAILABLE, _NO_AGENT_CONFIGURED)
    try:
        rejection = await backend.admission(_person_of(caller))
    except _GroupsRefusedError as refused:
        return _problem_of_refusal(refused.refusal)
    if rejection is None:
        return None
    return TurnProblem(AgentProblem.NOT_ENABLED, "outside api group")


async def run_cover_picture(caller: TurnCaller, album_data: str) -> bytes | TurnProblem:
    """Draw one cover from ``album_data`` for ``caller``: its bytes, or why there are none."""
    final = await _final_event_of(
        caller, _cover_agent, "cover", [TurnMessage(role=TurnRole.USER, text=album_data)],
    )
    if isinstance(final, TurnProblem):
        return final
    if not final.files:
        return TurnProblem(AgentProblem.UNAVAILABLE, "no picture")
    return final.files[0].content


async def summarize_conversation(caller: TurnCaller, request_text: str) -> str | TurnProblem:
    """Run the summarizer on ``request_text`` as ``caller``: its answer, or why there is none.

    The answer is the model's text unchecked; it holds no tools and reads only the request.
    """
    final = await _final_event_of(
        caller,
        _summarizer_agent,
        "summarizer",
        [TurnMessage(role=TurnRole.USER, text=request_text)],
    )
    return final if isinstance(final, TurnProblem) else final.text


async def _final_event_of(
    caller: TurnCaller,
    agent: Callable[[], AgentDefinition],
    agent_name: str,
    messages: list[TurnMessage],
) -> turn_events.FinalEvent | TurnProblem:
    prepared = _prepared_turn(caller.app, agent, agent_name, messages)
    if isinstance(prepared, TurnProblem):
        return prepared
    backend, request = prepared
    async with aclosing(backend.run(request, _person_of(caller))) as events:
        try:
            # A run the library does not stop ends with its final event.
            return await anext(
                event async for event in events if isinstance(event, turn_events.FinalEvent)
            )
        except (TurnStopped, _GroupsRefusedError) as failure:
            return _problem_of_failure(failure)


async def run_cowriter_turn(
    caller: TurnCaller, messages: list[TurnMessage],
) -> AsyncIterator[TurnOutcome]:
    """Run one turn; the stream ends with exactly one ``TurnAnswer`` or ``TurnProblem``."""
    prepared = _prepared_turn(caller.app, cowriter_agent, "co-writer", messages)
    if isinstance(prepared, TurnProblem):
        yield prepared
    else:
        backend, request = prepared
        async for outcome in _run(backend, request, caller):
            yield outcome


def _prepared_turn(
    app: FastAPI,
    agent: Callable[[], AgentDefinition],
    agent_name: str,
    messages: list[TurnMessage],
) -> tuple[AgentBackend, TurnRequest] | TurnProblem:
    backend = held_agent_backend(app)
    if backend is None:
        return TurnProblem(AgentProblem.UNAVAILABLE, _NO_AGENT_CONFIGURED)
    try:
        return backend, agent().request(messages)
    except AgentFileError:
        log.exception("agent_file.refused", extra={"agent_name": agent_name})
        return TurnProblem(AgentProblem.UNAVAILABLE, "agent file refused")


async def _run(
    backend: AgentBackend, request: TurnRequest, caller: TurnCaller,
) -> AsyncIterator[TurnOutcome]:
    # Closing this generator must end the backend's turn at once, so its cleanup runs now.
    async with aclosing(backend.run(request, _person_of(caller))) as events:
        try:
            async for event in events:
                yield _outcome_of(event)
        except (TurnStopped, _GroupsRefusedError) as failure:
            yield _problem_of_failure(failure)


def _person_of(caller: TurnCaller) -> TurnPerson:
    issuer = normalised_oidc_issuer(get_settings().oidc_issuer) or ""
    principal = Principal(iss=issuer, sub=caller.user.id)
    return TurnPerson(principal, caller.user.role, _groups_of(caller))


def _groups_of(caller: TurnCaller) -> GroupSource:
    async def groups() -> frozenset[str]:
        return await asyncio.to_thread(_read_groups, caller)

    return groups


def _read_groups(caller: TurnCaller) -> frozenset[str]:
    app = caller.app
    found = current_groups(
        app.state.web_auth.relying_party,
        caller.session_key,
        session_transaction=DatabaseStoredKeyTransaction(app.state.ctx.db),
        config=installed_web_auth_config(app),
    )
    if isinstance(found, AccessTokenRefusal):
        raise _GroupsRefusedError(found)
    return frozenset(found)


def _outcome_of(event: TurnEvent) -> TurnOutcome:
    if isinstance(event, turn_events.AssistantTextEvent):
        return AssistantTextEvent(text=event.text)
    if isinstance(event, turn_events.ToolCallEvent):
        return ToolCallEvent(tool_use_id=event.tool_use_id, name=event.name, input=event.input)
    if isinstance(event, turn_events.ToolResultEvent):
        return ToolResultEvent(
            tool_use_id=event.tool_use_id, content=event.content, is_error=event.is_error,
        )
    if isinstance(event, turn_events.FinalEvent):
        return TurnAnswer(event.text)
    assert_never(event)


def _problem_of_failure(failure: TurnStopped | _GroupsRefusedError) -> TurnProblem:
    if isinstance(failure, _GroupsRefusedError):
        return _problem_of_refusal(failure.refusal)
    return _problem_of_stop(failure)


def _problem_of_stop(stopped: TurnStopped) -> TurnProblem:
    detail = f"{stopped} {stopped.detail}" if stopped.detail else str(stopped)
    match stopped.outcome:
        case StopOutcome.NOT_ENABLED:
            return TurnProblem(AgentProblem.NOT_ENABLED, detail)
        case StopOutcome.BUSY:
            return TurnProblem(AgentProblem.BUSY, detail, stopped.retry_after_s)
        case StopOutcome.BUDGET_SPENT:
            return TurnProblem(AgentProblem.BUDGET_SPENT, detail)
        case StopOutcome.UNAVAILABLE:
            return TurnProblem(AgentProblem.UNAVAILABLE, detail)
        case _:
            assert_never(stopped.outcome)


def _problem_of_refusal(refusal: AccessTokenRefusal) -> TurnProblem:
    if refusal.reason is AccessTokenRefusalReason.ISSUER_UNAVAILABLE:
        return TurnProblem(AgentProblem.UNAVAILABLE, "issuer unavailable")
    return TurnProblem(AgentProblem.SIGN_IN_AGAIN, refusal.reason.value)
