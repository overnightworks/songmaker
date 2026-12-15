"""What the co-writer conversation tests share: the turn stream, the Rock album, the client and
the gateway behind its turns.

A module that uses the ``client`` fixture defines ``conversation_seed``, the function that writes
its world into the throwaway database for the signed-in person ``u-test``.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from support.cowriter_gateway import CowriterStack, attach_cowriter_gateway
from support.web_app import make_authenticated_user, make_router_app, make_router_ctx, web_client

from songmaker_cli.db.models import Album, AvailableModel, Song, User, Version

ConversationSeed = Callable[[Session, str], None]


def stream_events(response) -> list[dict]:
    """Parse the server-sent frames of a turn response into their JSON events."""
    events: list[dict] = []
    for line in response.iter_lines():
        if not line:
            continue
        if line.startswith("data: "):
            events.append(json.loads(line[len("data: "):]))
    return events


def final_event(events: list[dict]) -> dict:
    """The turn's closing event."""
    for event in events:
        if event.get("type") == "final":
            return event
    raise AssertionError(f"no final event in {events!r}")


def seed_thunder_album(session: Session, user_id: str, *, thunder_lyrics: str) -> None:
    """Add the user, their album "Rock" with song "Thunder" and one version, and the active
    models; the caller commits."""
    session.add(User(id=user_id, username=f"user-{user_id}", role="user"))
    session.flush()
    session.add(Album(id="alb1", title="Rock", artist="B", created_by=user_id))
    session.add(
        Song(id="s1", title="Thunder", album_id="alb1", track_number=1, slug="thunder"),
    )
    session.add(Version(
        id="v1", song_id="s1", version_number=1,
        lyrics=thunder_lyrics, prompt="rock", bpm=120, key_scale="Am", audio_duration=180,
    ))
    session.query(AvailableModel).filter(
        AvailableModel.id.in_(["turbo", "sft"]),
    ).update({"is_active": True}, synchronize_session=False)


def seed_owned_thunder_album(session: Session, user_id: str) -> None:
    """Write the user's album "Rock" with song "Thunder", then commit."""
    seed_thunder_album(session, user_id, thunder_lyrics="verse")
    session.commit()


def seed_rock_album(
    session: Session, user_id: str, *, thunder_lyrics: str, rain_lyrics: str,
) -> None:
    """Write the album "Rock" with songs "Thunder" and "Rain", one version each, then commit."""
    seed_thunder_album(session, user_id, thunder_lyrics=thunder_lyrics)
    session.add(
        Song(id="s2", title="Rain", album_id="alb1", track_number=2, slug="rain"),
    )
    session.add(Version(
        id="v2", song_id="s2", version_number=1,
        lyrics=rain_lyrics, prompt="ballad", bpm=80, key_scale="C", audio_duration=200,
    ))
    session.commit()


@pytest.fixture
def client(
    tmp_path: Path, pg_factory, conversation_seed: ConversationSeed,
) -> tuple[TestClient, sessionmaker[Session]]:
    with pg_factory() as session:
        conversation_seed(session, "u-test")
    app = make_router_app(
        make_router_ctx(tmp_path, db=pg_factory),
        user=make_authenticated_user("u-test", username="u-u-test"),
    )
    return web_client(app), pg_factory


@pytest.fixture
def service(client, tmp_path: Path) -> CowriterStack:
    """The gateway and the realm behind the signed-in musician's turns."""
    c, factory = client
    return attach_cowriter_gateway(c, factory, tmp_path, "u-test")
