"""A person keeps at most one unarchived conversation when two writers of a new one meet:
a start behind a start, and a chat turn's first conversation behind a start (REQ-COWRITER-01)."""

from __future__ import annotations

import pytest
from agents.backend.fake_gateway import completion
from support.conversation_world import final_event, seed_thunder_album, stream_events
from support.postgres_lock_harness import CommitPause, race, wrote_to_tables

from songmaker_cli.db.models import Conversation

pytestmark = pytest.mark.integration


def _seed_signed_in_person(session, user_id: str) -> None:
    seed_thunder_album(session, user_id, thunder_lyrics="verse")
    session.commit()


@pytest.fixture
def conversation_seed():
    return _seed_signed_in_person


def _holding_a_conversation_write() -> CommitPause:
    return CommitPause(lambda session: wrote_to_tables(session, "conversations"))


def _unarchived_ids(factory) -> list[str]:
    with factory() as session:
        return [
            conversation.id
            for conversation in session.query(Conversation).filter_by(archived_at=None)
        ]


def test_two_starts_beside_an_active_conversation_leave_the_later_one_active(client) -> None:
    web, factory = client
    assert web.post("/api/conversations/new").status_code == 200

    answers = race(
        factory,
        lambda: web.post("/api/conversations/new"),
        lambda: web.post("/api/conversations/new"),
        _holding_a_conversation_write(),
    )

    assert answers["first"].status_code == 200
    assert answers["second"].status_code == 200
    assert _unarchived_ids(factory) == [answers["second"].json()["id"]]


def test_a_turn_beside_a_start_without_an_active_conversation_writes_to_the_started_one(
    client, service,
) -> None:
    web, factory = client
    service.replies(completion("ok"))

    answers = race(
        factory,
        lambda: web.post("/api/conversations/new"),
        lambda: web.post("/api/chat/turn", json={"message": "hey"}),
        _holding_a_conversation_write(),
    )

    started_id = answers["first"].json()["id"]
    assert answers["second"].status_code == 200
    assert final_event(stream_events(answers["second"]))["conversation_id"] == started_id
    assert _unarchived_ids(factory) == [started_id]
