"""Tests for the Phase 3 co-writer endpoints."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from agents.backend.fake_gateway import Reply, completion, tool_call, tool_round
from agents.turn_events import FinalEvent
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from support.conversation_world import final_event, seed_owned_thunder_album, stream_events
from support.cowriter_gateway import (
    attach_cowriter_gateway,
    held_until,
    raises,
    signed_in_request,
)
from support.log_fields import logged_field_values
from support.web_app import (
    make_authenticated_user,
    make_router_app,
    make_router_ctx,
    web_client,
)

from songmaker_cli.constants import (
    COWRITER_MAX_SUMMARY_CHARS,
    COWRITER_MIN_TAIL_TOKEN_BUDGET,
    COWRITER_SUMMARY_TAG,
    CURRENT_SONG_FRESHNESS_NOTE,
)
from songmaker_cli.cowriter.rolling_summary import SummarySection
from songmaker_cli.db.models import (
    ChatMessage,
    Conversation,
    ConversationSummary,
    Generation,
    Job,
    Song,
    User,
)
from songmaker_cli.db.queries.conversations import create_conversation
from songmaker_cli.db.queries.settings import set_cowriter_tail_token_budget
from songmaker_cli.timestamps import utcnow

pytestmark = pytest.mark.integration


# ── fixtures ──────────────────────────────────────────────────────────


@pytest.fixture
def conversation_seed():
    return seed_owned_thunder_album


@pytest.fixture
def stranger_client(tmp_path: Path, pg_factory) -> tuple[TestClient, sessionmaker[Session]]:
    with pg_factory() as session:
        seed_owned_thunder_album(session, "u-owner")
        session.add(User(
            id="u-spy", username="spy", role="user",
        ))
        session.commit()

    app = make_router_app(
        make_router_ctx(tmp_path, db=pg_factory),
        user=make_authenticated_user("u-spy", username="u-u-spy"),
    )
    return web_client(app), pg_factory


# ── /api/chat/turn ────────────────────────────────────────────────────


def test_chat_turn_streams_sse_and_stores_messages(client, service):
    c, factory = client
    service.replies(completion("ok"))

    resp = c.post("/api/chat/turn", json={"message": "hey"})

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = stream_events(resp)
    # At least one streaming (assistant_text) event + a final frame.
    assert any(e["type"] == "assistant_text" for e in events)
    final = final_event(events)
    assert final["user_message"]["content"] == "hey"
    assert final["assistant_message"]["content"] == "ok"
    conv_id = final["conversation_id"]

    with factory() as session:
        convs = session.query(Conversation).all()
        assert len(convs) == 1
        assert convs[0].id == conv_id
        assert convs[0].user_id == "u-test"
        assert convs[0].archived_at is None
        msgs = session.query(ChatMessage).order_by(ChatMessage.created_at).all()
        assert [m.role for m in msgs] == ["user", "assistant"]
        assert all(m.conversation_id == conv_id for m in msgs)
        job = session.query(Job).filter_by(type="chat").one()
        assert job.status == "completed"


_RETURNING_USER = make_authenticated_user("u-test", username="u-u-test")


def _while_a_turn_runs(client, service, look):
    """Hold one turn open on "Ja bitte", return what ``look`` sees meanwhile, then let it finish."""
    import asyncio

    from songmaker_cli.api_models import ChatTurnV2Request
    from songmaker_cli.conversation_api import api_chat_turn

    c, factory = client

    async def _exercise():
        reply_released = asyncio.Event()
        service.behaves(held_until(reply_released, "done"))
        request = signed_in_request(c)
        with factory() as session:
            response = await api_chat_turn(
                ChatTurnV2Request(message="Ja bitte"), request, _RETURNING_USER, session,
            )
            stream = response.body_iterator
            await anext(stream)
            seen_mid_turn = await look()
            reply_released.set()
            async for _frame in stream:
                pass
            return seen_mid_turn

    return asyncio.run(_exercise())


def _conversation_seen_by_a_returning_panel(factory) -> tuple[list[tuple[str, str]], bool]:
    from songmaker_cli.conversation_api import api_conversation_messages, api_list_conversations

    with factory() as reader:
        active = api_list_conversations(_RETURNING_USER, reader).conversations[0]
        conversation = api_conversation_messages(active.id, _RETURNING_USER, reader)
        messages = [(message.role, message.content) for message in conversation.messages]
        return messages, conversation.turn_running


def test_a_running_turn_already_shows_its_user_message_in_the_conversation(client, service):
    """A panel opened while the reply is still streaming finds the message sent (#1014)."""
    _c, factory = client

    async def _look():
        return _conversation_seen_by_a_returning_panel(factory)

    assert _while_a_turn_runs(client, service, _look) == ([("user", "Ja bitte")], True)
    assert _conversation_seen_by_a_returning_panel(factory) == (
        [("user", "Ja bitte"), ("assistant", "done")],
        False,
    )


def test_a_turn_sent_while_another_runs_is_refused_and_the_message_answered_once(client, service):
    """Try again or a second tab cannot start a second turn on the same message (#1014)."""
    from fastapi import HTTPException

    from songmaker_cli.api_models import ChatTurnV2Request
    from songmaker_cli.conversation_api import api_chat_turn

    c, factory = client

    async def _send_it_again():
        turn = ChatTurnV2Request(message="Ja bitte")
        request = signed_in_request(c)
        with factory() as session, pytest.raises(HTTPException) as refused:
            await api_chat_turn(turn, request, _RETURNING_USER, session)
        return refused.value.status_code

    assert _while_a_turn_runs(client, service, _send_it_again) == 409
    assert _conversation_seen_by_a_returning_panel(factory) == (
        [("user", "Ja bitte"), ("assistant", "done")],
        False,
    )
    assert len(service.turns) == 1
    with factory() as session:
        assert [job.status for job in session.query(Job).filter_by(type="chat")] == ["completed"]


@pytest.mark.parametrize(
    ("chat_job_status", "archived", "turn_running"),
    [
        ("running", False, True),
        ("failed", False, False),
        ("running", True, False),
    ],
    ids=["job-running", "job-reaped-after-process-death", "archived-conversation"],
)
def test_the_chat_job_decides_whether_a_turn_is_running(
    client, chat_job_status, archived, turn_running,
):
    """A message left behind by a dead turn is not a running turn once the reaper ends its job."""
    from datetime import UTC, datetime

    c, factory = client
    with factory() as session:
        session.add(Conversation(
            id="conv-1",
            user_id="u-test",
            archived_at=datetime.now(UTC) if archived else None,
        ))
        session.add(ChatMessage(conversation_id="conv-1", role="user", content="Ja bitte"))
        session.add(Job(type="chat", user_id="u-test", status=chat_job_status))
        session.commit()

    body = c.get("/api/conversations/conv-1").json()

    assert [m["content"] for m in body["messages"]] == ["Ja bitte"]
    assert body["turn_running"] is turn_running


def test_a_chat_turn_names_this_process_as_the_owner_of_its_job(client, service):
    c, factory = client
    service.replies(completion("ok"))

    assert c.post("/api/chat/turn", json={"message": "hey"}).status_code == 200

    with factory() as session:
        [job] = session.query(Job).filter_by(type="chat")
        assert job.owner_id == c.app.state.ctx.owner_id


def test_chat_turn_completes_when_its_heartbeat_task_fails(client, service):
    c, factory = client
    service.replies(completion("ok"))

    async def _failed_heartbeat(*_args, **_kwargs) -> None:
        raise RuntimeError("database unavailable")

    with patch("songmaker_cli.conversation_api.keep_chat_job_heartbeat", _failed_heartbeat):
        response = c.post("/api/chat/turn", json={"message": "hey"})

    assert response.status_code == 200
    assert final_event(stream_events(response))["assistant_message"]["content"] == "ok"
    with factory() as session:
        job = session.query(Job).filter_by(type="chat").one()
        assert job.status == "completed"


def test_a_turn_that_cannot_open_its_stream_no_longer_counts_as_running(client, service):
    """A turn failing before its first event still ends its job, so no panel waits on it forever."""
    c, factory = client
    service.behaves(raises(RuntimeError("the client could not be built")))

    c.post("/api/chat/turn", json={"message": "hey"})

    with factory() as session:
        conversation_id = session.query(Conversation).one().id
    assert c.get(f"/api/conversations/{conversation_id}").json()["turn_running"] is False


async def _leave_mid_reply(response) -> None:
    import asyncio

    first_frame_sent = asyncio.Event()

    async def _receive() -> dict:
        await first_frame_sent.wait()
        return {"type": "http.disconnect"}

    async def _send(message) -> None:
        if message["type"] == "http.response.body":
            first_frame_sent.set()

    await response({"type": "http", "asgi": {"spec_version": "2.3"}}, _receive, _send)


async def _leave_before_the_reply_starts(response) -> None:
    import asyncio

    from starlette.requests import ClientDisconnect

    async def _receive() -> dict:
        await asyncio.Future()

    async def _send(message) -> None:
        if message["type"] == "http.response.start":
            raise OSError("client disconnected before stream start")

    with pytest.raises(ClientDisconnect):
        await response({"type": "http", "asgi": {"spec_version": "2.4"}}, _receive, _send)


async def _stop_reading_the_reply(response) -> None:
    stream = response.body_iterator
    await anext(stream)
    await stream.aclose()


@pytest.mark.parametrize(
    "leave",
    [_leave_mid_reply, _leave_before_the_reply_starts, _stop_reading_the_reply],
    ids=["disconnect-mid-reply", "disconnect-before-start", "stream-closed"],
)
def test_a_turn_whose_client_leaves_runs_to_completion_and_keeps_its_reply(
    client, service, leave,
):
    """Head ruling on #1014: a started turn finishes; a client that leaves only stops listening."""
    import asyncio

    from songmaker_cli.api_models import ChatTurnV2Request
    from songmaker_cli.conversation_api import api_chat_turn

    c, factory = client

    async def _exercise() -> None:
        reply_released = asyncio.Event()
        service.behaves(held_until(reply_released, "Erledigt."))
        user = make_authenticated_user("u-test", username="u-u-test")
        with factory() as session:
            response = await api_chat_turn(
                ChatTurnV2Request(message="Ja bitte"), signed_in_request(c), user, session,
            )
            await leave(response)
            reply_released.set()
            await asyncio.gather(
                *(asyncio.all_tasks() - {asyncio.current_task()}), return_exceptions=True,
            )

    asyncio.run(_exercise())

    with factory() as session:
        job = session.query(Job).filter_by(type="chat").one()
        assert job.status == "completed"
        messages = session.query(ChatMessage).order_by(ChatMessage.created_at).all()
        assert [(m.role, m.content) for m in messages] == [
            ("user", "Ja bitte"),
            ("assistant", "Erledigt."),
        ]


def test_chat_turn_closing_after_completion_keeps_job_completed(client, service):
    import asyncio

    from songmaker_cli.api_models import ChatTurnV2Request
    from songmaker_cli.conversation_api import api_chat_turn

    c, factory = client
    service.replies(completion("ok"))

    async def _exercise() -> None:
        user = make_authenticated_user("u-test", username="u-u-test")
        with factory() as session:
            response = await api_chat_turn(
                ChatTurnV2Request(message="hey"), signed_in_request(c), user, session,
            )
            stream = response.body_iterator
            await anext(stream)
            await anext(stream)
            await stream.aclose()

    asyncio.run(_exercise())

    with factory() as session:
        job = session.query(Job).filter_by(type="chat").one()
        assert job.status == "completed"
        assert job.error_message is None
        assert job.error_type is None


def test_chat_turn_reuses_active_conversation_across_turns(client, service):
    """Spec: REQ-COWRITER-01 -- consecutive turns share the one active conversation."""
    c, factory = client
    service.replies(completion("ok"))

    r1 = c.post("/api/chat/turn", json={"message": "one"})
    r2 = c.post("/api/chat/turn", json={"message": "two"})

    f1 = final_event(stream_events(r1))
    f2 = final_event(stream_events(r2))
    assert f1["conversation_id"] == f2["conversation_id"]
    with factory() as session:
        assert session.query(Conversation).count() == 1
        assert session.query(ChatMessage).count() == 4


def test_switching_the_open_song_continues_the_same_conversation(client, service):
    """Spec: REQ-COWRITER-03 -- a turn on another song neither starts nor archives a
    conversation."""
    c, factory = client
    with factory() as session:
        session.add(Song(id="s2", title="Rain", album_id="alb1", track_number=2, slug="rain"))
        session.commit()
    service.replies(completion("ok"))

    first = c.post("/api/chat/turn", json={"message": "one", "current_song_id": "s1"})
    second = c.post("/api/chat/turn", json={"message": "two", "current_song_id": "s2"})

    first_final = final_event(stream_events(first))
    second_final = final_event(stream_events(second))
    assert first_final["conversation_id"] == second_final["conversation_id"]
    with factory() as session:
        conversation = session.query(Conversation).one()
        assert conversation.archived_at is None


def test_chat_turn_carries_history_memory_mentions_and_take_into_the_next_turn(client, service):
    """Spec: REQ-COWRITER-05, REQ-COWRITER-33 -- the next turn receives the earlier messages
    verbatim, and the musician's memory, the song's memory and the album's notes."""
    c, factory = client
    with factory() as session:
        session.add(Generation(
            id="gen1",
            song_id="s1",
            version_id="v1",
            generation_number=1,
            mp3_path="take.mp3",
            whisper_text="a sung take",
        ))
        session.commit()

    assert c.put("/api/memory/user", json={"body": "prefers vivid imagery"}).status_code == 200
    assert c.put("/api/memory/songs/s1", json={"body": "chorus is locked"}).status_code == 200
    assert c.put("/api/memory/albums/alb1", json={"body": "album is nocturnal"}).status_code == 200

    first_request = {
        "message": "remember the verse",
        "current_song_id": "s1",
        "mentioned_version_ids": ["v1"],
        "current_generation_id": "gen1",
    }
    service.replies(completion("first answer"))
    first = c.post("/api/chat/turn", json=first_request)
    first_final = final_event(stream_events(first))
    service.replies(completion("second answer"))
    second = c.post("/api/chat/turn", json={**first_request, "message": "continue the verse"})

    second_final = final_event(stream_events(second))
    assert second_final["conversation_id"] == first_final["conversation_id"]
    second_messages = service.last_turn.messages
    second_context = "\n".join(m["text"] for m in second_messages if m["role"] == "user")
    assert "prefers vivid imagery" in second_context
    assert "chorus is locked" in second_context
    assert "album is nocturnal" in second_context
    assert "v1" in second_context
    assert "gen1" in second_context
    assert [message["text"] for message in second_messages[:2]] == [
        "remember the verse",
        "first answer",
    ]
    assert "continue the verse" in second_messages[2]["text"]

    with factory() as session:
        messages = session.query(ChatMessage).order_by(ChatMessage.created_at).all()
        assert [message.content for message in messages] == [
            "remember the verse",
            "first answer",
            "continue the verse",
            "second answer",
        ]


def test_chat_turn_injects_current_song_block(client, service):
    """Spec: REQ-COWRITER-18 -- the open song's title, style prompt and lyrics reach the turn."""
    c, _ = client

    resp = c.post(
        "/api/chat/turn",
        json={"message": "rewrite the chorus", "current_song_id": "s1"},
    )

    assert resp.status_code == 200
    last_user = service.last_turn.messages[-1]["text"]
    assert f"{CURRENT_SONG_FRESHNESS_NOTE}\n<current_song>" in last_user
    assert "title: Thunder" in last_user
    assert "style: rock" in last_user
    assert "lyrics:\nverse" in last_user


def test_chat_turn_forwards_tool_call_events(client, service):
    c, _ = client
    service.replies(
        tool_round(tool_call("tu-1", "get_song", {"song_id": "s1"})), completion("here"),
    )

    resp = c.post("/api/chat/turn", json={"message": "call a tool"})

    events = stream_events(resp)
    types = [e["type"] for e in events]
    assert "tool_call" in types
    tool_event = next(e for e in events if e["type"] == "tool_call")
    assert tool_event["name"] == "get_song"
    tool_result = next(e for e in events if e["type"] == "tool_result")
    assert tool_result["tool_use_id"] == "tu-1"


def test_chat_turn_rejects_other_users_song(stranger_client, tmp_path):
    c, factory = stranger_client
    stack = attach_cowriter_gateway(c, factory, tmp_path, "u-spy")

    resp = c.post(
        "/api/chat/turn",
        json={"message": "spy", "current_song_id": "s1"},
    )

    assert resp.status_code == 404
    assert stack.turns == []


def test_chat_turn_unexpected_error_emits_error_frame_and_marks_job_failed(client, service):
    c, factory = client
    service.behaves(raises(RuntimeError("kaboom")))

    resp = c.post("/api/chat/turn", json={"message": "oops"})

    assert resp.status_code == 200
    events = stream_events(resp)
    assert any(
        e.get("type") == "error" and e.get("status") == 500 for e in events
    )

    with factory() as session:
        from songmaker_cli.db.models import Job

        jobs = session.query(Job).all()
        assert len(jobs) == 1
        assert jobs[0].status == "failed"
        assert [(m.role, m.content) for m in session.query(ChatMessage)] == [("user", "oops")]


@pytest.mark.parametrize(
    ("next_message", "expected_history"),
    [
        ("oops", [("user", "oops"), ("assistant", "ok")]),
        ("never mind", [("user", "oops"), ("user", "never mind"), ("assistant", "ok")]),
    ],
    ids=["try-again-answers-the-kept-message", "a-new-message-follows-it"],
)
def test_a_turn_after_an_unanswered_one_keeps_the_message_it_left(
    client, service, next_message, expected_history,
):
    c, factory = client
    service.behaves(raises(RuntimeError("kaboom")))
    c.post("/api/chat/turn", json={"message": "oops"})
    service.replies(completion("ok"))

    final = final_event(stream_events(
        c.post("/api/chat/turn", json={"message": next_message}),
    ))

    assert final["user_message"]["content"] == next_message
    with factory() as session:
        messages = session.query(ChatMessage).order_by(ChatMessage.created_at).all()
        assert [(m.role, m.content) for m in messages] == expected_history


# ── the rolling summary ───────────────────────────────────────────────

BUDGET = COWRITER_MIN_TAIL_TOKEN_BUDGET
THE_TAIL_BUDGET = BUDGET // 2
CHARS_PER_TOKEN = 4
SUMMARIZER = "summarizer"
THE_STORED_SUMMARY = "the stored summary of the first two messages"


def _text_of_tokens(label: str, tokens: int) -> str:
    """Text of exactly ``tokens`` tokens that starts with the unique ``label``."""
    return f"{label} ".ljust(tokens * CHARS_PER_TOKEN, "x")


def _a_summary(album_concept: str = "a lullaby album") -> str:
    sections = {section: "kept" for section in SummarySection}
    sections[SummarySection.ALBUM_CONCEPT] = album_concept
    return "\n".join(f"<{name}>\n{body}\n</{name}>" for name, body in sections.items())


def _seed_conversation(
    factory, contents: Sequence[str], *, stored_through: int | None = None,
) -> None:
    """Store ``contents`` as the active conversation, a user message first, answering in turn.

    A ``stored_through`` index makes ``THE_STORED_SUMMARY`` cover the messages up to it.
    """
    with factory() as session:
        conversation = create_conversation(session, "u-test")
        started = utcnow() - timedelta(hours=1)
        rows = [
            ChatMessage(
                conversation_id=conversation.id,
                role="assistant" if index % 2 else "user",
                content=content,
                created_at=started + timedelta(seconds=index),
            )
            for index, content in enumerate(contents)
        ]
        session.add_all(rows)
        session.flush()
        if stored_through is not None:
            session.add(ConversationSummary(
                conversation_id=conversation.id,
                summary_text=THE_STORED_SUMMARY,
                last_summarized_message_id=rows[stored_through].id,
                message_count=stored_through + 1,
                token_count=0,
            ))
        set_cowriter_tail_token_budget(session, BUDGET)
        session.commit()


def _long_history(count: int = 10, tokens: int = 250) -> list[str]:
    return [_text_of_tokens(f"<<{index:02d}>>", tokens) for index in range(count)]


def _stored_summary(factory) -> tuple[str, str | None] | None:
    with factory() as session:
        row = session.query(ConversationSummary).one_or_none()
        return None if row is None else (row.summary_text, row.last_summarized_message_id)


def _stored_message_ids(factory) -> list[str]:
    with factory() as session:
        return [m.id for m in session.query(ChatMessage).order_by(ChatMessage.created_at)]


def _a_turn(client, message: str = "next") -> dict:
    return final_event(stream_events(client.post("/api/chat/turn", json={"message": message})))


def _what_the_summarizer_read(service, content: str) -> int:
    (turn,) = service.turns_of(SUMMARIZER)
    return sum(message["text"].count(content) for message in turn.messages)


def test_a_long_history_reaches_the_turn_as_a_summary_and_a_tail_that_cover_it_once(
    client, service,
):
    """Spec: REQ-COWRITER-06 -- over the token budget the turn gets a rolling summary and a
    tail that together cover every historical message once."""
    c, factory = client
    history = _long_history()
    _seed_conversation(factory, history)
    service.replies(completion(_a_summary()), completion("ok"))

    _a_turn(c)

    folded, tail = history[:6], history[6:]
    for content in folded:
        assert _what_the_summarizer_read(service, content) == 1
    for content in tail:
        assert _what_the_summarizer_read(service, content) == 0
    turn_messages = [message["text"] for message in service.turns_of("cowriter")[-1].messages]
    assert turn_messages[0].startswith(f"<{COWRITER_SUMMARY_TAG}>\n{_a_summary()}")
    assert turn_messages[1:-1] == tail
    assert "next" in turn_messages[-1]


def test_a_turn_within_the_budget_after_a_fold_sends_the_same_summary_and_first_tail_message(
    client, service,
):
    """The summary block and the first tail message stay byte-identical between two folds."""
    c, factory = client
    _seed_conversation(factory, _long_history())
    gateway = service.replies(completion(_a_summary()), completion("ok"))
    _a_turn(c)
    first = service.turns_of("cowriter")[-1].messages
    second_gateway = service.replies(completion("ok again"))

    _a_turn(c, "and then")

    second = service.turns_of("cowriter")[-1].messages
    assert (first[0], first[1]) == (second[0], second[1])
    assert len(second_gateway.requests) == 1
    assert len(gateway.requests) == 2


def test_a_second_fold_reads_the_summary_so_far(client, service):
    """Spec: REQ-COWRITER-08 -- the summarizer merges the previous summary with the new
    messages."""
    c, factory = client
    _seed_conversation(factory, _long_history(12), stored_through=1)
    service.replies(completion(_a_summary()), completion("ok"))

    _a_turn(c)

    (turn,) = service.turns_of(SUMMARIZER)
    assert THE_STORED_SUMMARY in turn.messages[0]["text"]


def test_a_complete_summary_is_stored_and_every_section_reaches_the_turn(client, service):
    """Spec: REQ-COWRITER-08 -- the summary keeps the album concept, the locked and the open
    decisions, the names and the characters, and the open questions."""
    c, factory = client
    _seed_conversation(factory, _long_history())
    service.replies(completion(_a_summary()), completion("ok"))

    _a_turn(c)

    block = service.turns_of("cowriter")[-1].messages[0]["text"]
    assert all(f"<{section}>" in block for section in SummarySection)
    stored = _stored_summary(factory)
    assert stored is not None
    assert stored[0] == _a_summary()


def test_a_section_with_nothing_in_it_is_accepted(client, service):
    c, factory = client
    _seed_conversation(factory, _long_history())
    empty = "\n".join(f"<{section}>\n\n</{section}>" for section in SummarySection)
    service.replies(completion(empty), completion("ok"))

    _a_turn(c)

    stored = _stored_summary(factory)
    assert stored is not None
    assert stored[0] == empty


def _without(section: SummarySection) -> str:
    return _a_summary().replace(f"<{section}>", "").replace(f"</{section}>", "")


SUMMARIZER_FAILURES = {
    "gateway 500": (Reply(status=500), ["unavailable"]),
    "gateway busy": (Reply(status=429, headers={"Retry-After": "7"}), ["busy"]),
    "budget spent": (
        Reply(status=422, body=b'{"error": {"type": "budget_exceeded", "code": "422"}}'),
        ["budget_spent"],
    ),
    **{
        f"without {section.value.replace('_', ' ')}": (completion(_without(section)), [])
        for section in SummarySection
    },
    "over the cap": (completion(_a_summary("x" * COWRITER_MAX_SUMMARY_CHARS)), []),
}


@pytest.mark.parametrize(
    ("failing_reply", "logged_problems"),
    SUMMARIZER_FAILURES.values(),
    ids=list(SUMMARIZER_FAILURES),
)
def test_a_summary_that_fails_leaves_a_limited_tail_with_the_stored_summary_and_the_folded_words(
    client, service, caplog, failing_reply, logged_problems,
):
    """Spec: REQ-COWRITER-07, REQ-COWRITER-08 -- the turn answers on a limited tail, a summary
    that lacks a section is not kept, and the next turn asks the summarizer again."""
    c, factory = client
    history = _long_history(12)
    _seed_conversation(factory, history, stored_through=1)
    service.replies(failing_reply, completion("ok"))

    with caplog.at_level(logging.WARNING):
        final = _a_turn(c)

    assert final["assistant_message"]["content"] == "ok"
    assert logged_field_values(
        caplog, "problem", event="cowriter_summary.failed",
    ) == logged_problems
    [reason] = logged_field_values(caplog, "reason", event="cowriter_summary.failed")
    assert reason
    sent = service.turns_of("cowriter")[-1].messages
    leading = "".join(message["text"] for message in sent if message["text"] not in history)
    assert THE_STORED_SUMMARY in leading
    assert all(content in leading for content in history[2:8])
    verbatim = [message["text"] for message in sent if message["text"] in history]
    assert verbatim == history[8:]
    assert sum(len(text) for text in verbatim) // CHARS_PER_TOKEN <= THE_TAIL_BUDGET
    assert _stored_summary(factory) == (THE_STORED_SUMMARY, _stored_message_ids(factory)[1])

    service.replies(completion(_a_summary()), completion("ok"))
    _a_turn(c, "once more")
    assert len(service.turns_of(SUMMARIZER)) == 2


def test_a_paste_larger_than_the_budget_is_carried_word_for_word_and_folded_next_turn(
    client, service,
):
    """Folding in pieces: no fold is skipped, and every earlier message is covered once."""
    c, factory = client
    smalls = [_text_of_tokens(f"<<{index:02d}>>", 100) for index in range(6)]
    paste = _text_of_tokens("<<paste>>", 3_000)
    reply = _text_of_tokens("<<reply>>", 25)
    _seed_conversation(factory, [*smalls, paste, reply])
    service.replies(
        completion(_a_summary("first")), completion("ok"),
        completion(_a_summary("second")), completion("ok"),
    )

    _a_turn(c)

    (first_fold,) = service.turns_of(SUMMARIZER)
    assert all(first_fold.messages[0]["text"].count(small) == 1 for small in smalls)
    assert paste not in first_fold.messages[0]["text"]
    sent = [message["text"] for message in service.turns_of("cowriter")[-1].messages]
    assert sent[1:3] == [paste, reply]
    first_boundary = _stored_summary(factory)
    assert first_boundary is not None
    assert first_boundary[1] == _stored_message_ids(factory)[5]

    _a_turn(c, "after the paste")

    second_fold = service.turns_of(SUMMARIZER)[1]
    assert paste in second_fold.messages[0]["text"]
    assert _stored_summary(factory) == (_a_summary("second"), _stored_message_ids(factory)[6])
    after = [message["text"] for message in service.turns_of("cowriter")[-1].messages]
    assert sum(len(text) for text in after[1:-1]) // CHARS_PER_TOKEN <= THE_TAIL_BUDGET


def test_an_answered_turn_logs_where_its_summary_came_from_and_what_it_carried(
    client, service, caplog,
):
    c, factory = client
    paste = _text_of_tokens("<<paste>>", 3_000)
    _seed_conversation(factory, [_text_of_tokens("<<00>>", 100), paste, "noted", "agreed"])
    service.replies(completion(_a_summary()), completion("ok"))

    with caplog.at_level(logging.INFO):
        _a_turn(c)

    assert logged_field_values(caplog, "summary_source", event="chat_turn.answered") == ["folded"]
    assert logged_field_values(caplog, "carried_messages", event="chat_turn.answered") == [1]


def test_a_streak_of_failures_keeps_every_request_bounded_and_a_success_catches_up(
    client, service,
):
    """No fold is skipped: a summarizer that fails for many turns costs a bounded request each
    time, and its first success carries the newest piece and keeps the older rest in a block."""
    c, factory = client
    _seed_conversation(factory, _long_history(14, tokens=150))
    failing_turns = 12
    replies: list[Reply] = []
    for number in range(failing_turns):
        replies += [Reply(status=500), completion(_text_of_tokens(f"<<reply-{number:02d}>>", 150))]
    replies += [completion(_a_summary()), completion("done")]
    service.replies(*replies)

    for number in range(failing_turns):
        _a_turn(c, _text_of_tokens(f"<<ask-{number:02d}>>", 150))
    _a_turn(c, "finally")

    bound = (
        2 * COWRITER_MAX_SUMMARY_CHARS
        + (BUDGET + THE_TAIL_BUDGET + 150) * CHARS_PER_TOKEN
    )
    cowriter_turns = service.turns_of("cowriter")
    assert len(cowriter_turns) == failing_turns + 1
    for turn in cowriter_turns:
        assert sum(len(message["text"]) for message in turn.messages[:-1]) <= bound
    final = [message["text"] for message in cowriter_turns[-1].messages]
    with factory() as session:
        history = [m.content for m in session.query(ChatMessage).order_by(ChatMessage.created_at)]
    history = history[:-2]
    piece = service.turns_of(SUMMARIZER)[-1].messages[0]["text"]
    rest = final[1]
    verbatim = final[2:-1]
    assert rest.startswith(f"<{COWRITER_SUMMARY_TAG}>")
    assert sum(len(text) for text in verbatim) // CHARS_PER_TOKEN <= BUDGET + THE_TAIL_BUDGET
    folded = [content for content in history if content in piece]
    in_the_rest = [content for content in history if content in rest]
    carried_and_tail = [content for content in history if content in verbatim]
    assert in_the_rest
    assert folded + in_the_rest + carried_and_tail == history


def test_a_turn_that_cannot_fold_for_an_unexpected_reason_ends_with_a_named_error(
    client, service,
):
    c, factory = client
    _seed_conversation(factory, _long_history())
    service.behaves(raises(RuntimeError("kaboom")))

    events = stream_events(c.post("/api/chat/turn", json={"message": "next"}))

    assert any(e.get("type") == "error" and e.get("status") == 500 for e in events)
    assert len(service.turns_of(SUMMARIZER)) == 1
    assert service.turns_of("cowriter") == []
    with factory() as session:
        assert session.query(Job).filter_by(type="chat").one().status == "failed"
    assert _stored_summary(factory) is None


def test_the_summarizer_runs_while_no_database_connection_is_held(client, service):
    c, factory = client
    _seed_conversation(factory, _long_history())
    held: list[int] = []

    async def _answer(request, _person):
        if request.agent == SUMMARIZER:
            held.append(factory.kw["bind"].pool.checkedout())
        yield FinalEvent(text=_a_summary())

    service.behaves(_answer)

    _a_turn(c)

    assert held == [0]


def test_the_last_stored_message_ends_the_cached_prefix_and_the_new_one_does_not(
    client, service,
):
    c, factory = client
    _a_turn(c, "first")

    _a_turn(c, "second")

    messages = service.last_turn.request.turn.messages
    assert [(m.text, m.ends_cached_prefix) for m in messages[:2]] == [
        ("first", False), ("ok", True),
    ]
    assert messages[2].ends_cached_prefix is False
    with factory() as session:
        stored = session.query(ChatMessage).order_by(ChatMessage.created_at).all()
        assert stored[1].content == messages[1].text


def test_the_first_message_of_a_conversation_marks_no_cached_prefix(client, service):
    c, _factory = client

    _a_turn(c, "first")

    assert [m.ends_cached_prefix for m in service.last_turn.request.turn.messages] == [False]


def test_a_turn_after_a_blank_reply_marks_the_last_message_that_has_text(client, service):
    c, factory = client
    _seed_conversation(factory, ["first", ""])

    final = _a_turn(c, "second")

    assert final["assistant_message"]["content"] == "ok"
    messages = service.last_turn.request.turn.messages
    assert [(m.text, m.ends_cached_prefix) for m in messages[:2]] == [("first", True), ("", False)]


def test_a_folded_turn_marks_its_last_stored_message(client, service):
    c, factory = client
    history = _long_history()
    _seed_conversation(factory, history)
    service.replies(completion(_a_summary()), completion("ok"))

    _a_turn(c)

    messages = service.turns_of("cowriter")[-1].request.turn.messages
    assert [m.ends_cached_prefix for m in messages] == [False] * (len(messages) - 2) + [True, False]
    assert messages[-2].text == history[-1]


# ── /api/conversations ────────────────────────────────────────────────


def test_list_conversations_scoped_to_user(client):
    c, factory = client
    with factory() as session:
        session.add(Conversation(id="mine-1", user_id="u-test", title="mine"))
        session.add(User(
            id="u-other", username="other", role="user",
        ))
        session.flush()
        session.add(Conversation(id="not-mine", user_id="u-other", title="no"))
        session.commit()

    resp = c.get("/api/conversations")
    assert resp.status_code == 200
    ids = [conv["id"] for conv in resp.json()["conversations"]]
    assert ids == ["mine-1"]


def test_list_conversations_includes_counts(client, service):
    c, factory = client
    c.post("/api/chat/turn", json={"message": "a"})

    resp = c.get("/api/conversations")
    conv = resp.json()["conversations"][0]
    assert conv["message_count"] == 2
    assert conv["last_message_at"] is not None


def test_get_conversation_returns_messages(client, service):
    c, _ = client
    service.replies(completion("reply!"))
    turn = c.post("/api/chat/turn", json={"message": "question?"})
    conv_id = final_event(stream_events(turn))["conversation_id"]

    resp = c.get(f"/api/conversations/{conv_id}")
    assert resp.status_code == 200
    body = resp.json()
    assert body["conversation_id"] == conv_id
    assert [m["role"] for m in body["messages"]] == ["user", "assistant"]
    assert body["messages"][0]["content"] == "question?"
    assert body["messages"][1]["content"] == "reply!"


def test_get_conversation_rejects_other_user(client):
    c, factory = client
    with factory() as session:
        session.add(User(
            id="u-owner2", username="o", role="user",
        ))
        session.flush()
        session.add(Conversation(id="not-mine", user_id="u-owner2", title="x"))
        session.commit()
    resp = c.get("/api/conversations/not-mine")
    assert resp.status_code == 404


def test_get_conversation_404_when_unknown(client):
    c, _ = client
    assert c.get("/api/conversations/bogus").status_code == 404


def test_new_conversation_archives_active(client, service):
    """Spec: REQ-COWRITER-01 -- a new conversation archives the old one, leaving one active."""
    c, factory = client
    turn = c.post("/api/chat/turn", json={"message": "hi"})
    old_id = final_event(stream_events(turn))["conversation_id"]

    resp = c.post("/api/conversations/new")
    assert resp.status_code == 200
    new_id = resp.json()["id"]
    assert new_id != old_id

    with factory() as session:
        old = session.query(Conversation).filter_by(id=old_id).one()
        new = session.query(Conversation).filter_by(id=new_id).one()
        assert old.archived_at is not None
        assert new.archived_at is None
        assert session.query(Conversation).filter_by(archived_at=None).count() == 1


def test_new_conversation_without_active(client):
    c, _ = client
    resp = c.post("/api/conversations/new")
    assert resp.status_code == 200
    body = resp.json()
    assert body["archived_at"] is None
    assert body["message_count"] == 0


def test_delete_conversation_removes_messages(client, service):
    c, factory = client
    turn = c.post("/api/chat/turn", json={"message": "bye"})
    conv_id = final_event(stream_events(turn))["conversation_id"]

    resp = c.delete(f"/api/conversations/{conv_id}")
    assert resp.status_code == 200

    with factory() as session:
        assert session.query(Conversation).filter_by(id=conv_id).count() == 0
        assert session.query(ChatMessage).count() == 0


def test_delete_conversation_rejects_other_user(client):
    c, factory = client
    with factory() as session:
        session.add(User(id="u-owner3", username="o", role="user"))
        session.flush()
        session.add(Conversation(
            id="not-mine-2", user_id="u-owner3", title="x",
        ))
        session.commit()
    resp = c.delete("/api/conversations/not-mine-2")
    assert resp.status_code == 404
    with factory() as session:
        assert session.query(Conversation).filter_by(id="not-mine-2").count() == 1
