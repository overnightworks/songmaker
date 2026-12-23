"""A fake Keycloak realm in front of a full test app, for the sign-in and logout tests."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import parse_qs

import pytest
from support.issuer_slot import Person, RealmIssuer, a_fake_issuer
from support.stored_sessions import StoredSession, count_sessions, stored_sessions
from support.web_app import make_test_app, seed_user, web_client

from songmaker_cli.db.models import User
from songmaker_cli.request_policies import SIGN_IN_PATHS

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from fastapi.testclient import TestClient
    from httpx import Response
    from sqlalchemy.orm import sessionmaker


@dataclass
class World:
    client: TestClient
    factory: sessionmaker
    issuer: RealmIssuer

    def users(self) -> list[tuple[str, str, str]]:
        with self.factory() as session:
            return sorted((u.id, u.username, u.role) for u in session.query(User).all())

    def session_count(self) -> int:
        with self.factory() as session:
            return count_sessions(session)

    def sessions(self) -> list[StoredSession]:
        with self.factory() as session:
            return stored_sessions(session)

    def seed(self, user_id: str, username: str, role: str = "user") -> None:
        with self.factory() as session:
            seed_user(session, username, role, user_id=user_id)
            session.commit()

    def in_a_new_browser(self, **client_options: object) -> World:
        """The same app, realm and database, reached by a browser holding no cookies."""
        browser = web_client(self.client.app, cookies={}, **client_options)
        return World(browser, self.factory, self.issuer)

    def start(self, next_path: str | None = None) -> Response:
        query = {} if next_path is None else {"next": next_path}
        return self.client.get(SIGN_IN_PATHS.start, params=query, follow_redirects=False)

    def authorized(
        self, person: Person, started: Response, claims: Mapping[str, object] | None = None,
    ) -> dict[str, str]:
        """The query the realm sends the browser back with once ``person`` signs in at ``started``.

        The ID token carries ``claims`` where given, else the person's own."""
        answer = self.issuer.authorize(
            started.headers["location"], subject=person.subject,
            claims=person.claims if claims is None else claims,
        )
        return {name: values[0] for name, values in parse_qs(answer).items()}

    def callback(
        self, person: Person, started: Response, state: str | None = None,
        claims: Mapping[str, object] | None = None,
    ) -> Response:
        query = self.authorized(person, started, claims)
        if state is not None:
            query["state"] = state
        return self.client.get("/auth/callback", params=query, follow_redirects=False)

    def sign_in(self, person: Person, next_path: str | None = None) -> Response:
        return self.callback(person, self.start(next_path))


@pytest.fixture
def oidc_world(tmp_path: Path, pg_factory) -> World:
    client, factory = make_test_app(tmp_path, factory=pg_factory)
    issuer = a_fake_issuer()
    issuer.serve(client.app)
    return World(client, factory, issuer)
