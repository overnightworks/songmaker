"""Token-budgeted conversation history: what a turn sends and when the oldest part folds."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from songmaker_cli.constants import (
    COWRITER_CONVERSATION_TAG,
    COWRITER_MAX_SUMMARY_CHARS,
    COWRITER_PREVIOUS_SUMMARY_TAG,
    COWRITER_SUMMARY_TAG,
)
from songmaker_cli.cowriter.rolling_summary import summary_instruction
from songmaker_cli.cowriter.tagged_block import TaggedBlock

# What stays after a fold is about half the budget, so the summary changes only
# every half budget of conversation and the messages between two folds stay byte-identical.
_TAIL_SHARE: Final = 2


@dataclass(frozen=True)
class HistoryMessage:
    id: str
    role: str
    content: str


@dataclass(frozen=True)
class StoredSummary:
    """The model's summary and the last message it covers; none covers it when the id is lost."""

    text: str
    boundary_id: str | None


class SummaryFailed(Exception):
    """The summarizer gave no usable summary; the turn continues on its fallback."""


# Takes the summarizer's request text and returns its checked summary text.
Summarizer = Callable[[str], Awaitable[str]]


class SummarySource(StrEnum):
    NONE = "none"
    STORED = "stored"
    FOLDED = "folded"
    FALLBACK = "fallback"


def count_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


@dataclass(frozen=True)
class CompactedHistory:
    """What a turn sends of the stored conversation, in the order it is sent.

    ``summary`` is the model's summary, ``earlier`` the deterministic words of messages no
    summary covers, ``carried`` the newest piece of those messages word for word and ``tail``
    the newest messages. ``folded`` is the summary this turn made and the caller stores.
    """

    source: SummarySource
    summary: str | None
    earlier: str | None
    carried: tuple[HistoryMessage, ...]
    tail: tuple[HistoryMessage, ...]
    folded: StoredSummary | None

    def to_api_messages(self) -> list[dict[str, str]]:
        blocks = [
            TaggedBlock(COWRITER_SUMMARY_TAG, text).render()
            for text in (self.summary, self.earlier)
            if text
        ]
        messages = [{"role": "user", "content": block} for block in blocks]
        messages.extend(
            {"role": message.role, "content": message.content}
            for message in (*self.carried, *self.tail)
        )
        return messages


def _message_tokens(messages: Sequence[HistoryMessage]) -> int:
    return sum(count_tokens(message.content) for message in messages)


def _leading_within(messages: Sequence[HistoryMessage], budget: int) -> list[HistoryMessage]:
    """The first messages whose tokens fit ``budget``; the first alone when it is larger."""
    selected: list[HistoryMessage] = []
    tokens = 0
    for message in messages:
        cost = count_tokens(message.content)
        if selected and tokens + cost > budget:
            break
        selected.append(message)
        tokens += cost
    return selected


def _newest_within(messages: Sequence[HistoryMessage], budget: int) -> list[HistoryMessage]:
    return _leading_within(messages[::-1], budget)[::-1]


async def compact_conversation(
    messages: Sequence[HistoryMessage],
    *,
    budget: int,
    stored: StoredSummary | None,
    summarize: Summarizer,
) -> CompactedHistory:
    """Cover every historical message once: a summary, then messages word for word.

    A history within ``budget`` is sent word for word without any summary. Past that, the
    messages after the stored boundary stay as they are while they fit ``budget``. Beyond it,
    the oldest fold into the summary, in one piece of up to ``budget`` tokens a turn, until
    about half the budget is left. The newest piece of what is still unfolded then rides word
    for word before the tail, and anything older in a deterministic block. When the summarizer
    fails, the stored summary stays whole and the block holds the newest words of everything
    unfolded, up to ``COWRITER_MAX_SUMMARY_CHARS`` characters.
    """
    if _message_tokens(messages) <= budget:
        return _unfolded(messages, None)
    remainder = _after_boundary(messages, stored)
    previous = stored.text if stored else None
    if _message_tokens(remainder) <= budget:
        return _unfolded(remainder, previous)
    tail = _newest_within(remainder, budget // _TAIL_SHARE)
    to_fold = remainder[: len(remainder) - len(tail)]
    if not to_fold:
        return _unfolded(tail, previous)
    piece = _leading_within(to_fold, budget)
    try:
        summary = await summarize(_summary_request(previous, piece))
    except SummaryFailed:
        return CompactedHistory(
            SummarySource.FALLBACK, previous, fold_summary(to_fold), (), tuple(tail), None,
        )
    unfolded = to_fold[len(piece):]
    carried = _newest_within(unfolded, budget)
    rest = unfolded[: len(unfolded) - len(carried)]
    return CompactedHistory(
        SummarySource.FOLDED,
        summary,
        fold_summary(rest) if rest else None,
        tuple(carried),
        tuple(tail),
        StoredSummary(summary, piece[-1].id),
    )


def _unfolded(tail: Sequence[HistoryMessage], previous: str | None) -> CompactedHistory:
    source = SummarySource.NONE if previous is None else SummarySource.STORED
    return CompactedHistory(source, previous, None, (), tuple(tail), None)


def _after_boundary(
    messages: Sequence[HistoryMessage], stored: StoredSummary | None,
) -> Sequence[HistoryMessage]:
    if stored is None or stored.boundary_id is None:
        return messages
    for index, message in enumerate(messages):
        if message.id == stored.boundary_id:
            return messages[index + 1:]
    return messages


def _transcript(messages: Sequence[HistoryMessage]) -> list[str]:
    return [f"{message.role}: {message.content.strip()}" for message in messages]


def _summary_request(previous: str | None, piece: Sequence[HistoryMessage]) -> str:
    blocks = []
    if previous:
        blocks.append(TaggedBlock(COWRITER_PREVIOUS_SUMMARY_TAG, previous.strip()).render())
    blocks.append(TaggedBlock(COWRITER_CONVERSATION_TAG, "\n".join(_transcript(piece))).render())
    blocks.append(summary_instruction())
    return "\n\n".join(blocks)


def fold_summary(messages: Sequence[HistoryMessage]) -> str:
    """Deterministic words of the older messages, the newest characters within the cap."""
    folded = "\n".join(_transcript(messages))
    if len(folded) <= COWRITER_MAX_SUMMARY_CHARS:
        return folded
    return folded[-COWRITER_MAX_SUMMARY_CHARS:]
