"""The gateway and the realm behind a co-writer turn, as one in-process stand-in.

``attach_cowriter_gateway`` gives a test app what a deployed web has around the turn: a signed-in
session that holds a refresh token, a Keycloak that renews it and names the person's groups, and
a ``GatewayBackend`` over songmaker's own hand tools whose only fake is the gateway transport
(``FakeGateway``). ``ScriptedBackend`` replaces the backend where a test needs a turn the gateway
cannot script: one held open, one that raises, one that stops short.
"""

from __future__ import annotations

import asyncio
import socket
import threading
from collections.abc import AsyncGenerator, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING

import httpx2
from agents.agent_file import TurnRequest
from agents.backend import TurnEvent, TurnPerson, TurnStopped
from agents.backend.fake_gateway import FakeGateway, Reply, completion
from agents.backend.gateway import GatewayBackend
from agents.config import AgentConfig, ChatGateway
from agents.turn import RejectionCode
from agents.turn_events import AssistantTextEvent, FinalEvent
from support.fake_oidc_issuer import FakeIssuer, Person, a_fake_issuer
from support.realm import AI_GROUP
from support.session_ids import a_session_id
from support.web_app import issued_cookies

from songmaker_cli.agent.tools import cowriter_hand_tools

if TYPE_CHECKING:
    from fastapi.testclient import TestClient

A_REFRESH_TOKEN = "fake-refresh-token"
GATEWAY_ORIGIN = "http://gateway.test:4000"
_KEY_FILE_NAME = "gateway.key"
_DUMMY_KEY = "dummy-key-for-tests"
MEMBER_GROUPS = ("/apps/songmaker", AI_GROUP)

Behavior = Callable[[TurnRequest, TurnPerson], AsyncGenerator[TurnEvent, None]]


def agent_config(directory: Path, *, origin: str = GATEWAY_ORIGIN) -> AgentConfig:
    """The library's config for a gateway at ``origin``, its dummy key written in ``directory``."""
    key_file = directory / _KEY_FILE_NAME
    key_file.write_text(_DUMMY_KEY + "\n", encoding="ascii")
    return AgentConfig(
        gateway=ChatGateway(origin=origin, key_file=key_file),
        api_group=AI_GROUP,
    )


class Release:
    """A flag any thread sets, which wakes the requests held on their own event loops."""

    def __init__(self) -> None:
        self._flag = threading.Event()
        self._lock = threading.Lock()
        self._waiters: list[tuple[asyncio.AbstractEventLoop, asyncio.Event]] = []

    def set(self) -> None:
        with self._lock:
            self._flag.set()
            waiters, self._waiters = self._waiters, []
        for loop, woken in waiters:
            loop.call_soon_threadsafe(woken.set)

    def clear(self) -> None:
        self._flag.clear()

    async def wait(self) -> None:
        waiter = (asyncio.get_running_loop(), asyncio.Event())
        with self._lock:
            if self._flag.is_set():
                return
            self._waiters.append(waiter)
        try:
            await waiter[1].wait()
        finally:
            with self._lock:
                if waiter in self._waiters:
                    self._waiters.remove(waiter)


class HeldGateway(FakeGateway):
    """A gateway that holds each request until ``released`` is set, then answers ``replies``.

    ``received`` is set when a request arrives, ``closed`` when a held request is cancelled.
    """

    def __init__(self, *replies: Reply) -> None:
        super().__init__(*(replies or (Reply(status=500),)))
        self.received = threading.Event()
        self.released = Release()
        self.closed = threading.Event()

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        self.received.set()
        try:
            await self.released.wait()
        except asyncio.CancelledError:
            self.closed.set()
            raise
        return await super().handle_async_request(request)


def closed_port_origin() -> str:
    """An origin on this machine where nothing listens, so a connection to it is refused."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


class ScriptedBackend:
    """An ``AgentBackend`` whose turn is a test's own async generator."""

    def __init__(self, behavior: Behavior) -> None:
        self.run = behavior

    async def admission(self, _person: TurnPerson) -> RejectionCode | None:
        return None

    async def aclose(self) -> None:
        """Hold nothing to release."""


def held_until(release, text: str) -> Behavior:
    """Say a first word, wait for ``release``, then finish with ``text``."""

    async def run(_request: TurnRequest, _person: TurnPerson) -> AsyncGenerator[TurnEvent, None]:
        yield AssistantTextEvent(text="working on it")
        await release.wait()
        yield FinalEvent(text=text)

    return run


def raises(error: Exception) -> Behavior:
    async def run(_request: TurnRequest, _person: TurnPerson) -> AsyncGenerator[TurnEvent, None]:
        raise error
        yield  # makes this an async generator

    return run


def stops(stopped: TurnStopped) -> Behavior:
    return raises(stopped)


@dataclass(frozen=True)
class RecordedTurn:
    """One turn as the backend received it."""

    request: TurnRequest
    person: TurnPerson

    @property
    def messages(self) -> list[dict[str, str]]:
        return [
            {"role": message.role.value, "text": message.text}
            for message in self.request.turn.messages
        ]


class _RecordingBackend:
    def __init__(self, inner: GatewayBackend | ScriptedBackend, turns: list[RecordedTurn]) -> None:
        self._inner = inner
        self._turns = turns

    async def run(
        self, request: TurnRequest, person: TurnPerson
    ) -> AsyncGenerator[TurnEvent, None]:
        self._turns.append(RecordedTurn(request, person))
        async with aclosing(self._inner.run(request, person)) as events:
            async for event in events:
                yield event

    async def admission(self, person: TurnPerson) -> RejectionCode | None:
        return await self._inner.admission(person)

    async def aclose(self) -> None:
        await self._inner.aclose()


@dataclass
class CowriterStack:
    app: object
    issuer: FakeIssuer
    session_id: str
    config: AgentConfig
    turns: list[RecordedTurn] = field(default_factory=list)
    gateways: list[FakeGateway] = field(default_factory=list)

    @property
    def last_turn(self) -> RecordedTurn:
        return self.turns[-1]

    @property
    def gateway_requests(self) -> list:
        return [request for gateway in self.gateways for request in gateway.requests]

    def replies(self, *replies: Reply) -> FakeGateway:
        """Answer the following gateway requests with ``replies`` (the last one repeats)."""
        return self.uses(FakeGateway(*replies))

    def uses(self, gateway: FakeGateway) -> FakeGateway:
        """Run the following turns through ``gateway``, a ``FakeGateway`` or a subclass of it."""
        self.gateways.append(gateway)
        backend = GatewayBackend(
            self.config,
            tools=cowriter_hand_tools(self.app.state.ctx.db),
            transport=gateway,
        )
        self._compose(_RecordingBackend(backend, self.turns))
        return gateway

    def behaves(self, behavior: Behavior) -> None:
        """Run the following turns as ``behavior`` instead of through a gateway."""
        self._compose(_RecordingBackend(ScriptedBackend(behavior), self.turns))

    def unset(self) -> None:
        """Leave the app as a deployment without ``agent`` composes it."""
        self.app.state.agent_backend = None

    def _compose(self, backend: _RecordingBackend) -> None:
        self.app.state.agent_backend = backend


def attach_cowriter_gateway(
    client: TestClient,
    factory,
    directory: Path,
    user_id: str,
    *,
    refresh_token: str | None = A_REFRESH_TOKEN,
    groups: tuple[str, ...] = MEMBER_GROUPS,
) -> CowriterStack:
    """Wire a test app so ``POST /chat/turn`` runs through a gateway that answers "ok".

    The client leaves signed in as ``user_id`` with a session that holds ``refresh_token``, and
    the realm names ``groups`` for that person at every renewal. An app that already serves a realm
    keeps it, so the tokens that realm signed stay valid.
    """
    from webauth.config import installed_web_auth_config

    app = client.app
    issuer = app.state.issuer_slot.issuer or a_fake_issuer()
    issuer.person = Person(subject=user_id, groups=groups)
    issuer.serve(app)

    config = installed_web_auth_config(app)
    session_id = open_session(app, factory, user_id, refresh_token)
    for name, value in issued_cookies(session_id, config).items():
        client.cookies.set(name, value)
    stack = CowriterStack(app, issuer, session_id, agent_config(directory))
    stack.replies(completion("ok"))
    return stack


def open_session(app, factory, user_id: str, refresh_token: str | None = A_REFRESH_TOKEN) -> str:
    """Write one more signed-in session row for ``user_id`` and return its id."""
    from pydantic import SecretStr
    from webauth.config import installed_web_auth_config

    from songmaker_cli.auth_stores import DatabaseSessionRecordStore

    config = installed_web_auth_config(app)
    now = datetime.now(timezone.utc)
    with factory() as session:
        record = DatabaseSessionRecordStore(session).create(
            user_id,
            session_id=a_session_id(),
            now=now,
            expires_at=now + timedelta(seconds=config.session_lifetime.idle_seconds),
            refresh_token=None if refresh_token is None else SecretStr(refresh_token),
            id_token=None, account_language=None,
        )
        session.commit()
        return record.id


def request_in_session(app, session_id: str):
    """A request that carries the cookies of ``session_id``, for calling an endpoint directly."""
    from webauth.config import installed_web_auth_config

    return _request_with_cookies(app, issued_cookies(session_id, installed_web_auth_config(app)))


def signed_in_request(client: TestClient):
    """A request that carries the client's cookies, for tests that call an endpoint directly."""
    return _request_with_cookies(client.app, dict(client.cookies.items()))


def _request_with_cookies(app, cookies: dict[str, str]):
    from starlette.requests import Request

    cookie_header = "; ".join(f"{name}={value}" for name, value in cookies.items())
    return Request({
        "type": "http",
        "app": app,
        "headers": [(b"cookie", cookie_header.encode())],
    })
