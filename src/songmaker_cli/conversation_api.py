"""Conversation + new-flow chat endpoints (co-writer redesign).

This module owns the Phase 3 conversation-scoped chat API:

- ``POST /chat/turn`` — one turn in the user's active conversation, run through the gateway backend.
- ``GET /conversations`` — list all the user's conversations.
- ``GET /conversations/{id}`` — full message history of one.
- ``POST /conversations/new`` — archive the active one and start fresh.
- ``DELETE /conversations/{id}`` — wipe a conversation.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Final

from agents.turn import TurnMessage
from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session, sessionmaker
from webauth.config import installed_web_auth_config
from webauth.dependencies import session_id_from_request
from webauth.ports import AuthenticatedUser

from songmaker_cli.agent.backend import (
    TurnAnswer,
    TurnCaller,
    TurnProblem,
    run_cowriter_turn,
    summarize_conversation,
)
from songmaker_cli.agent.mcp import Exclusion, ToolEffect, agent_tool, exclude_route
from songmaker_cli.agent.tools import CallingTurn, bound_to_turn
from songmaker_cli.api_helpers import (
    create_job_with_rate_limit,
)
from songmaker_cli.api_models import (
    AgentProblem,
    ChatMessageResponse,
    ChatTurnFailureFrame,
    ChatTurnFinalFrame,
    ChatTurnProblemFrame,
    ChatTurnV2Request,
    ConversationListResponse,
    ConversationMessagesResponse,
    ConversationResponse,
    StatusResponse,
)
from songmaker_cli.app_context import get_db_session
from songmaker_cli.auth_dependencies import get_current_user
from songmaker_cli.cover_runner import run_until_cancelled
from songmaker_cli.cowriter.history import (
    CompactedHistory,
    HistoryMessage,
    StoredSummary,
    Summarizer,
    SummaryFailed,
    compact_conversation,
    count_tokens,
)
from songmaker_cli.cowriter.rolling_summary import SummaryRejected, checked_summary
from songmaker_cli.cowriter.turn_context import TurnContextEnvelope, load_turn_context
from songmaker_cli.db.models import ChatMessage
from songmaker_cli.db.queries.conversations import (
    append_message,
    archive_conversation,
    create_conversation,
    delete_conversation,
    get_active_conversation,
    get_conversation,
    get_or_create_active_conversation,
    list_messages,
    recent_conversations,
    upsert_summary,
)
from songmaker_cli.db.queries.jobs import (
    JobStatusUpdate,
    count_user_active_jobs,
    lock_active_job,
    update_job_heartbeat,
    update_job_status,
)
from songmaker_cli.db.queries.settings import get_cowriter_tail_token_budget
from songmaker_cli.health_types import BackgroundLoopRegistry
from songmaker_cli.job_timing import JOB_HEARTBEAT_INTERVAL_SECONDS
from songmaker_cli.job_types import JobStatus, JobType
from songmaker_cli.messages import Message, message
from songmaker_cli.refusals import Refusal

log = logging.getLogger(__name__)

router = APIRouter()


# ── Chat turn ─────────────────────────────────────────────────────────


SSE_MEDIA_TYPE = "text/event-stream"


@dataclass(frozen=True)
class PreparedChatTurn:
    """What the request stored and read for a turn; the turn task folds the history from it."""

    history: tuple[HistoryMessage, ...]
    stored_summary: StoredSummary | None
    new_message: str
    tail_budget: int
    job_id: str
    conversation_id: str
    user_message: ChatMessageResponse


# ── Chat job heartbeat and failure ────────────────────────────────────


def write_chat_job_heartbeat(db_factory, job_id: str) -> None:
    with db_factory() as session:
        update_job_heartbeat(session, job_id)
        session.commit()


async def keep_chat_job_heartbeat(
    db_factory,
    job_id: str,
    *,
    interval_seconds: float = JOB_HEARTBEAT_INTERVAL_SECONDS,
) -> None:
    """Keep an inline chat request alive without using its request session."""
    while True:
        await asyncio.sleep(interval_seconds)
        try:
            write_chat_job_heartbeat(db_factory, job_id)
        except Exception:
            log.warning("chat_heartbeat.update_failed", extra={"job_id": job_id}, exc_info=True)


async def stop_chat_job_heartbeat(task: asyncio.Task[None], job_id: str) -> None:
    task.cancel()
    with suppress(asyncio.CancelledError):
        try:
            await task
        except Exception:
            log.warning("chat_heartbeat.task_failed", extra={"job_id": job_id}, exc_info=True)


async def cancel_chat_job(
    session: Session,
    heartbeat_task: asyncio.Task[None],
    job_id: str,
    failure: Message,
    error_type: str,
) -> None:
    try:
        fail_chat_job(session, job_id, failure, error_type)
    finally:
        await stop_chat_job_heartbeat(heartbeat_task, job_id)


def fail_chat_job(
    session: Session, job_id: str, error_message: Message, error_type: str,
) -> None:
    session.rollback()
    update_job_status(
        session,
        job_id,
        JobStatusUpdate(JobStatus.FAILED, error_message=error_message, error_type=error_type),
    )
    session.commit()


@dataclass
class ChatTurnLifecycle:
    session: Session
    job_id: str
    heartbeat_task: asyncio.Task[None]
    background_loops: BackgroundLoopRegistry

    async def finish(self, *, cancelled: bool) -> None:
        if cancelled:
            # A turn cancelled during the shutdown was cut by the restart, not by its client.
            if self.background_loops.shutting_down:
                failure, error_type = message("chatFailure.serverRestarted"), "server_restarted"
            else:
                failure, error_type = message("chatFailure.clientCancelled"), "cancelled"
            await cancel_chat_job(
                self.session, self.heartbeat_task, self.job_id, failure, error_type,
            )
            return
        await stop_chat_job_heartbeat(self.heartbeat_task, self.job_id)


class ChatTurnFrames:
    """Relay one running turn's SSE frames to its client for as long as it listens.

    A client that leaves ends the relay, never the turn: the turn runs to
    completion and persists its reply for the panel that returns (#1014).
    """

    def __init__(self) -> None:
        self._pending: asyncio.Queue[str | None] = asyncio.Queue()
        self._listening = True

    def publish(self, frame: str) -> None:
        if self._listening:
            self._pending.put_nowait(frame)

    def end(self) -> None:
        self._pending.put_nowait(None)

    async def relay(self) -> AsyncIterator[str]:
        try:
            while (frame := await self._pending.get()) is not None:
                yield frame
        finally:
            self._listening = False


_running_chat_turns: set[asyncio.Task[None]] = set()


def _start_chat_turn(
    req: ChatTurnV2Request, caller: TurnCaller, prepared: PreparedChatTurn,
) -> ChatTurnFrames:
    frames = ChatTurnFrames()
    turn = asyncio.create_task(_run_chat_turn(req, caller, prepared, frames))
    _running_chat_turns.add(turn)
    turn.add_done_callback(_forget_chat_turn)
    return frames


async def end_running_chat_turns(within_seconds: float) -> None:
    """Give the running turns up to ``within_seconds`` to finish, then cancel the rest."""
    running = set(_running_chat_turns)
    if not running:
        return
    _, unfinished = await asyncio.wait(running, timeout=max(within_seconds, 0))
    for turn in unfinished:
        turn.cancel()
    if unfinished:
        await asyncio.wait(unfinished)


def _forget_chat_turn(turn: asyncio.Task[None]) -> None:
    _running_chat_turns.discard(turn)
    if not turn.cancelled() and (crash := turn.exception()) is not None:
        log.error("chat_turn.failed", exc_info=crash)


async def _run_chat_turn(
    req: ChatTurnV2Request,
    caller: TurnCaller,
    prepared: PreparedChatTurn,
    frames: ChatTurnFrames,
) -> None:
    """Run a started turn on its own session, independent of the request that started it.

    A cancel of the chat job, sent to any web process, stops the turn here before it makes
    further tool edits; what the turn already committed stays.
    """
    try:
        turn = await run_until_cancelled(
            caller.app.state.ctx,
            prepared.job_id,
            lambda: _stream_chat_turn(req, caller, prepared, frames),
        )
        if not turn.cancelled():
            turn.result()
    finally:
        frames.end()


async def _stream_chat_turn(
    req: ChatTurnV2Request,
    caller: TurnCaller,
    prepared: PreparedChatTurn,
    frames: ChatTurnFrames,
) -> None:
    db_factory: sessionmaker[Session] = caller.app.state.ctx.db
    with bound_to_turn(CallingTurn(caller.session_id, prepared.job_id)), db_factory() as session:
        lifecycle = ChatTurnLifecycle(
            session,
            prepared.job_id,
            asyncio.create_task(keep_chat_job_heartbeat(db_factory, prepared.job_id)),
            caller.app.state.ctx.background_loops,
        )
        async for frame in _chat_event_generator(req, caller, session, prepared, lifecycle):
            frames.publish(frame)


_PROBLEM_STATUS: Final = {
    AgentProblem.UNAVAILABLE: 503,
    AgentProblem.BUSY: 429,
    AgentProblem.BUDGET_SPENT: 429,
    AgentProblem.NOT_ENABLED: 403,
    AgentProblem.SIGN_IN_AGAIN: 401,
}
_TURN_FAILED_STATUS: Final = 500


def sse_format(event: BaseModel) -> str:
    return f"data: {json.dumps(event.model_dump())}\n\n"


@router.post(
    "/chat/turn",
    responses={
        403: {"description": "The co-writer needs a browser login"},
        404: {
            "description": "A mentioned album, version, song or take, or the current song, "
            "does not exist",
        },
        409: {"description": "Another co-writer turn is still running"},
        422: {"description": "Chat context or co-writer configuration is invalid"},
    },
    openapi_extra=exclude_route(Exclusion.BROWSER_ONLY),
)
async def api_chat_turn(
    req: ChatTurnV2Request, request: Request,
    user: AuthenticatedUser = Depends(get_current_user), session: Session = Depends(get_db_session),
) -> StreamingResponse:
    session_id = session_id_from_request(request, installed_web_auth_config(request.app))
    if session_id is None:
        raise Refusal(403, "cowriterRefusal.browserLogin")
    prepared = await _prepare_chat_turn(req, request, user, session)
    frames = _start_chat_turn(req, TurnCaller(request.app, session_id, user), prepared)
    return StreamingResponse(
        frames.relay(), media_type=SSE_MEDIA_TYPE,
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


async def _prepare_chat_turn(
    req: ChatTurnV2Request,
    request: Request,
    user: AuthenticatedUser,
    session: Session,
) -> PreparedChatTurn:
    envelope = load_turn_context(req, user, session)
    ctx = request.app.state.ctx
    job = await create_job_with_rate_limit(
        session,
        user,
        JobType.CHAT,
        redis=ctx.redis, owner_leases=ctx.owner_leases, kind_leases=ctx.kind_leases,
        owner=ctx.owner,
    )
    _refuse_while_another_turn_runs(session, user)
    update_job_status(session, job.id, JobStatusUpdate(JobStatus.RUNNING))
    session.commit()
    return _prepare_chat_messages(req, user, session, envelope, job.id)


def _refuse_while_another_turn_runs(session: Session, user: AuthenticatedUser) -> None:
    """Refuse a turn while another one runs, so no message is ever answered twice.

    Runs once the new turn's own chat job exists, before the commit that
    releases the rate-limit lock, so two turns sent at once cannot both pass;
    the panel that is refused follows the running turn instead (#1014).
    """
    if _running_turn_count(session, user) > 1:
        session.rollback()
        raise Refusal(409, "cowriterRefusal.turnRunning")


def _prepare_chat_messages(
    req: ChatTurnV2Request,
    user: AuthenticatedUser,
    session: Session,
    envelope: TurnContextEnvelope,
    job_id: str,
) -> PreparedChatTurn:
    try:
        conversation = get_or_create_active_conversation(session, user.id)
        history = list_messages(session, conversation.id)
        retried = _unanswered_message_sent_again(history, req.message)
        if retried is not None:
            history = history[:-1]
        stored = conversation.summary
        user_message = retried or append_message(
            session,
            conversation.id,
            "user",
            req.message,
            song_id=req.current_song_id,
        )
        prepared = PreparedChatTurn(
            history=tuple(
                HistoryMessage(message.id, message.role, message.content) for message in history
            ),
            stored_summary=(
                StoredSummary(stored.summary_text, stored.last_summarized_message_id)
                if stored
                else None
            ),
            new_message=envelope.wrap_user_message(req.message),
            tail_budget=get_cowriter_tail_token_budget(session),
            job_id=job_id,
            conversation_id=conversation.id,
            user_message=ChatMessageResponse.from_orm(user_message),
        )
        session.commit()
    except asyncio.CancelledError:
        fail_chat_job(session, job_id, message("chatFailure.requestCancelled"), "cancelled")
        raise
    except Exception:
        log.exception("chat_setup.failed")
        fail_chat_job(session, job_id, message("chatFailure.setupFailed"), "setup_error")
        raise
    return prepared


def _unanswered_message_sent_again(
    history: Sequence[ChatMessage],
    message: str,
) -> ChatMessage | None:
    """Return the conversation's unanswered last message when this turn sends it again.

    A turn that ends without a reply keeps the message it was started with,
    and Try again resends that text; the new turn answers the retained
    message instead of repeating it (#1014). No other turn can still be
    answering it: a turn only starts while none runs.
    """
    last = history[-1] if history else None
    if last is not None and last.role == "user" and last.content == message:
        return last
    return None


def _gateway_summarizer(caller: TurnCaller, job_id: str) -> Summarizer:
    """The summarizer run as the person, which fails only as ``SummaryFailed``."""

    async def summarize(request_text: str) -> str:
        outcome = await summarize_conversation(caller, request_text)
        try:
            return _accepted_summary(outcome)
        except SummaryFailed as failed:
            log.warning("cowriter_summary.failed", extra={"reason": str(failed), "job_id": job_id})
            raise

    return summarize


def _accepted_summary(outcome: str | TurnProblem) -> str:
    if isinstance(outcome, TurnProblem):
        raise SummaryFailed(f"{outcome.problem.value} {outcome.detail}")
    try:
        return checked_summary(outcome)
    except SummaryRejected as rejected:
        raise SummaryFailed(str(rejected)) from rejected


async def _folded_history(
    caller: TurnCaller, session: Session, prepared: PreparedChatTurn,
) -> CompactedHistory:
    """Fold the history as the turn needs it and store the summary a fold made.

    The summarizer runs with no transaction open on ``session``.
    """
    compacted = await compact_conversation(
        prepared.history,
        budget=prepared.tail_budget,
        stored=prepared.stored_summary,
        summarize=_gateway_summarizer(caller, prepared.job_id),
    )
    if compacted.folded is not None:
        upsert_summary(
            session,
            prepared.conversation_id,
            compacted.folded.text,
            compacted.folded.boundary_id,
            message_count=len(prepared.history),
            token_count=count_tokens(compacted.folded.text),
        )
        session.commit()
    return compacted


def _turn_messages(compacted: CompactedHistory, new_message: str) -> list[TurnMessage]:
    """The stored history, marked where the cached prefix ends, then the turn's own message."""
    history = compacted.to_api_messages()
    # A stored reply can be blank, and the agents library refuses a cache mark on blank text.
    prefix_end = max(
        (index for index, entry in enumerate(history) if entry["content"].strip()), default=None,
    )
    messages = [
        TurnMessage(
            role=entry["role"],
            text=entry["content"],
            ends_cached_prefix=index == prefix_end,
        )
        for index, entry in enumerate(history)
    ]
    messages.append(TurnMessage(role="user", text=new_message))
    return messages


async def _chat_event_generator(
    req: ChatTurnV2Request,
    caller: TurnCaller,
    session: Session,
    prepared: PreparedChatTurn,
    lifecycle: ChatTurnLifecycle,
) -> AsyncIterator[str]:
    """Stream one turn's frames; whatever happens, even opening the stream, finishes its job."""
    started = time.monotonic()
    terminal = False
    try:
        try:
            compacted = await _folded_history(caller, session, prepared)
        except Exception as exc:
            terminal = True
            yield _chat_failure_event(session, prepared.job_id, exc)
            return
        stream = run_cowriter_turn(caller, _turn_messages(compacted, prepared.new_message))
        try:
            assistant_text = ""
            problem: TurnProblem | None = None
            try:
                async for outcome in stream:
                    if isinstance(outcome, TurnProblem):
                        problem = outcome
                        break
                    if isinstance(outcome, TurnAnswer):
                        assistant_text = outcome.text
                        break
                    yield sse_format(outcome)
                await stream.aclose()
            except Exception as exc:
                terminal = True
                yield _chat_failure_event(session, prepared.job_id, exc)
                return
            if problem is not None:
                terminal = True
                yield _turn_problem_event(session, prepared.job_id, problem)
                return
            _log_chat_turn(prepared, compacted, started)
            try:
                final_event = _complete_chat_turn(req, session, prepared, assistant_text)
            except Exception:
                terminal = True
                log.exception("chat_completion.failed")
                yield _fail_turn_event(
                    session,
                    prepared.job_id,
                    message("chatFailure.completionFailed"),
                    "completion_error",
                )
                return
            terminal = True
            yield sse_format(final_event)
        finally:
            await stream.aclose()
    finally:
        await lifecycle.finish(cancelled=not terminal)


def _log_chat_turn(prepared: PreparedChatTurn, compacted: CompactedHistory, started: float) -> None:
    log.info(
        "chat_turn.answered",
        extra={
            "summary_source": compacted.source.value,
            "carried_messages": len(compacted.carried),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "tail_budget_tokens": prepared.tail_budget,
        },
    )


def _turn_problem_event(session: Session, job_id: str, turn_problem: TurnProblem) -> str:
    problem = turn_problem.problem
    log.warning(
        "chat_turn.refused",
        extra={"reason": turn_problem.detail, "problem": problem.value, "job_id": job_id},
    )
    fail_chat_job(
        session,
        job_id,
        message("chatFailure.problem", problem=problem.value, detail=turn_problem.detail),
        problem.value,
    )
    return sse_format(
        ChatTurnProblemFrame(
            status=_PROBLEM_STATUS[problem],
            problem=problem,
            retry_after_seconds=turn_problem.retry_after_seconds,
        ),
    )


def _chat_failure_event(session: Session, job_id: str, exc: Exception) -> str:
    log.error("chat_turn.failed", extra={"error_type": type(exc).__name__, "job_id": job_id})
    return _fail_turn_event(session, job_id, message("chatFailure.requestFailed"), "chat_error")


def _fail_turn_event(session: Session, job_id: str, failure: Message, error_type: str) -> str:
    fail_chat_job(session, job_id, failure, error_type)
    return sse_format(
        ChatTurnFailureFrame(status=_TURN_FAILED_STATUS, message=failure.sentence()),
    )


def _complete_chat_turn(
    req: ChatTurnV2Request,
    session: Session,
    prepared: PreparedChatTurn,
    assistant_text: str,
) -> ChatTurnFinalFrame | ChatTurnFailureFrame:
    # Locked before the append: a job the reaper failed must not answer a re-sent message twice.
    if lock_active_job(session, prepared.job_id) is None:
        session.rollback()
        log.warning("chat_job.already_terminal", extra={"job_id": prepared.job_id})
        return ChatTurnFailureFrame(status=_TURN_FAILED_STATUS, message="Reply came too late")
    assistant_message = append_message(
        session,
        prepared.conversation_id,
        "assistant",
        assistant_text,
        song_id=req.current_song_id,
    )
    update_job_status(session, prepared.job_id, JobStatusUpdate(JobStatus.COMPLETED, progress=1.0))
    session.commit()
    return ChatTurnFinalFrame(
        conversation_id=prepared.conversation_id,
        user_message=prepared.user_message,
        assistant_message=ChatMessageResponse.from_orm(assistant_message),
    )


# ── Conversation CRUD ────────────────────────────────────────────────


def _verify_owns_conversation(
    session: Session,
    conversation_id: str,
    user: AuthenticatedUser,
):
    conv = get_conversation(session, conversation_id)
    if conv is None or conv.user_id != user.id:
        raise Refusal(404, "conversationRefusal.notFound")
    return conv


_LIST_CONVERSATIONS_DESCRIPTION = (
    "Lists the person's recent co-writer conversations, most recently active first, with "
    "the title and whether each is archived. Only the person's own conversations come back."
)
_GET_CONVERSATION_DESCRIPTION = (
    "Reads one of the person's own co-writer conversations: its title, whether it is "
    "archived, whether a turn is running now and every message. Another person's "
    "conversation id is not found."
)
_START_CONVERSATION_DESCRIPTION = (
    "Starts a new co-writer conversation for the person and archives their active one. "
    "The archived conversation stays readable; the co-writer continues in the new one."
)


@router.get(
    "/conversations",
    description=_LIST_CONVERSATIONS_DESCRIPTION,
    openapi_extra=agent_tool(name="list_conversations", effect=ToolEffect.READ_ONLY),
)
def api_list_conversations(
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> ConversationListResponse:
    rows = recent_conversations(session, user.id)
    return ConversationListResponse(
        conversations=[ConversationResponse.from_row(r) for r in rows],
    )


@router.get(
    "/conversations/{conversation_id}",
    description=_GET_CONVERSATION_DESCRIPTION,
    responses={404: {"description": "Conversation does not exist"}},
    openapi_extra=agent_tool(name="get_conversation", effect=ToolEffect.READ_ONLY),
)
def api_conversation_messages(
    conversation_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> ConversationMessagesResponse:
    conv = _verify_owns_conversation(session, conversation_id, user)
    messages = list_messages(session, conversation_id)
    return ConversationMessagesResponse(
        conversation_id=conv.id,
        title=conv.title,
        archived_at=conv.archived_at.isoformat() if conv.archived_at else None,
        messages=[ChatMessageResponse.from_orm(m) for m in messages],
        # A turn runs only in the active conversation, and only while its chat job is active.
        turn_running=conv.archived_at is None and _running_turn_count(session, user) > 0,
    )


def _running_turn_count(session: Session, user: AuthenticatedUser) -> int:
    """Each running co-writer turn holds an active chat job.

    A web-process restart fails the jobs its turns held; the stale-job reaper
    ends any other whose heartbeat stopped.
    """
    return count_user_active_jobs(session, user.id, JobType.CHAT)


@router.post(
    "/conversations/new",
    description=_START_CONVERSATION_DESCRIPTION,
    openapi_extra=agent_tool(name="start_conversation", effect=ToolEffect.SIDE_EFFECTING),
)
def api_new_conversation(
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> ConversationResponse:
    active = get_active_conversation(session, user.id)
    if active is not None:
        archive_conversation(session, active.id)
    new_conv = create_conversation(session, user.id)
    session.commit()
    return ConversationResponse.from_orm(new_conv)


@router.delete(
    "/conversations/{conversation_id}",
    responses={404: {"description": "Conversation does not exist"}},
    openapi_extra=exclude_route(Exclusion.FINAL_DELETION),
)
def api_delete_conversation(
    conversation_id: str,
    user: AuthenticatedUser = Depends(get_current_user),
    session: Session = Depends(get_db_session),
) -> StatusResponse:
    _verify_owns_conversation(session, conversation_id, user)
    delete_conversation(session, conversation_id)
    session.commit()
    return StatusResponse()
