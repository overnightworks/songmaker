"""Token-budgeted co-writer history: the fold rule, with a summarizer that needs no gateway."""

from __future__ import annotations

import asyncio

import pytest

from songmaker_cli.constants import COWRITER_MAX_SUMMARY_CHARS, COWRITER_SUMMARY_TAG
from songmaker_cli.cowriter.history import (
    HistoryMessage,
    StoredSummary,
    SummaryFailed,
    SummarySource,
    compact_conversation,
    count_tokens,
)

BUDGET = 100
THE_TAIL_BUDGET = BUDGET // 2


def _msg(i: int, tokens: int = 20, role: str = "user") -> HistoryMessage:
    """A message of exactly ``tokens`` tokens whose words name it."""
    head = f"message-{i}-"
    return HistoryMessage(f"m{i}", role, head + "x" * (tokens * 4 - len(head)))


def _messages(count: int, tokens: int = 20) -> list[HistoryMessage]:
    return [_msg(i, tokens) for i in range(count)]


class _Summarizer:
    """Answers each request with ``answer`` or fails with ``failure``, and keeps the requests."""

    def __init__(self, answer: str = "a summary", failure: Exception | None = None) -> None:
        self.answer = answer
        self.failure = failure
        self.requests: list[str] = []

    async def __call__(self, request: str) -> str:
        self.requests.append(request)
        if self.failure is not None:
            raise self.failure
        return self.answer


def _compact(messages, *, summarizer: _Summarizer, stored: StoredSummary | None = None):
    return asyncio.run(compact_conversation(
        messages, budget=BUDGET, stored=stored, summarize=summarizer,
    ))


def _ids(messages) -> list[str]:
    return [message.id for message in messages]


def _tokens(messages) -> int:
    return sum(count_tokens(message.content) for message in messages)


@pytest.mark.parametrize(
    "stored",
    [None, StoredSummary("earlier talk", "m1")],
    ids=["without a stored summary", "with a stored summary"],
)
def test_history_within_the_budget_is_rendered_message_for_message(stored):
    """Spec: REQ-COWRITER-05 -- history within the token budget is rendered message for
    message."""
    summarizer = _Summarizer()
    messages = [HistoryMessage("m1", "user", "hello"), HistoryMessage("m2", "assistant", "world")]

    compacted = _compact(messages, stored=stored, summarizer=summarizer)

    assert compacted.source is SummarySource.NONE
    assert compacted.folded is None
    assert compacted.to_api_messages() == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "world"},
    ]
    assert summarizer.requests == []


def test_history_over_the_budget_folds_the_oldest_until_the_tail_is_about_half_the_budget():
    """Spec: REQ-COWRITER-06 -- the summary and the tail together cover every message once."""
    summarizer = _Summarizer()
    messages = _messages(10)

    compacted = _compact(messages, summarizer=summarizer)

    assert compacted.source is SummarySource.FOLDED
    assert _tokens(compacted.tail) <= THE_TAIL_BUDGET
    assert _ids(compacted.tail) == ["m8", "m9"]
    assert compacted.folded == StoredSummary("a summary", "m4")
    (request,) = summarizer.requests
    for message in messages[:5]:
        assert request.count(message.content) == 1
    assert [entry["content"] for entry in compacted.to_api_messages()[1:]] == [
        message.content for message in messages[5:]
    ]


def test_a_remainder_within_the_budget_keeps_the_stored_summary_and_folds_nothing():
    summarizer = _Summarizer()
    stored = StoredSummary("earlier talk", "m3")

    compacted = _compact(_messages(8), stored=stored, summarizer=summarizer)

    assert compacted.source is SummarySource.STORED
    assert compacted.folded is None
    assert compacted.to_api_messages()[0] == {
        "role": "user",
        "content": f"<{COWRITER_SUMMARY_TAG}>\nearlier talk\n</{COWRITER_SUMMARY_TAG}>",
    }
    assert _ids(compacted.tail) == ["m4", "m5", "m6", "m7"]
    assert summarizer.requests == []


def test_the_newest_message_stays_in_the_tail_however_large():
    summarizer = _Summarizer()
    messages = [*_messages(2), _msg(2, tokens=300)]

    compacted = _compact(messages, summarizer=summarizer)

    assert _ids(compacted.tail) == ["m2"]
    assert compacted.source is SummarySource.FOLDED
    assert summarizer.requests


def test_a_message_over_the_budget_with_nothing_older_folds_nothing():
    summarizer = _Summarizer()

    compacted = _compact(
        _messages(2) + [_msg(2, tokens=300)],
        stored=StoredSummary("earlier talk", "m1"),
        summarizer=summarizer,
    )

    assert compacted.source is SummarySource.STORED
    assert _ids(compacted.tail) == ["m2"]
    assert compacted.summary == "earlier talk"
    assert summarizer.requests == []


def test_a_single_message_above_the_cap_is_folded_alone():
    summarizer = _Summarizer()
    messages = [_msg(0, tokens=300), *_messages(6)[1:]]

    compacted = _compact(messages, summarizer=summarizer)

    (request,) = summarizer.requests
    assert messages[0].content in request
    assert messages[1].content not in request
    assert compacted.folded == StoredSummary("a summary", "m0")


def test_a_fold_cut_at_the_cap_carries_the_newest_piece_and_keeps_the_rest_in_a_block():
    summarizer = _Summarizer()
    messages = _messages(8, tokens=40)

    compacted = _compact(messages, summarizer=summarizer)

    (request,) = summarizer.requests
    assert [message.id for message in messages if message.content in request] == ["m0", "m1"]
    assert compacted.folded == StoredSummary("a summary", "m1")
    assert _ids(compacted.carried) == ["m5", "m6"]
    assert _ids(compacted.tail) == ["m7"]
    assert compacted.earlier is not None
    for message in messages[2:5]:
        assert message.content in compacted.earlier
    assert _tokens(compacted.carried) <= BUDGET
    rendered = compacted.to_api_messages()
    assert rendered[0]["content"].startswith(f"<{COWRITER_SUMMARY_TAG}>\na summary")
    assert messages[2].content in rendered[1]["content"]
    assert [entry["content"] for entry in rendered[2:]] == [
        message.content for message in [*compacted.carried, *compacted.tail]
    ]


def test_a_second_fold_gives_the_summarizer_the_summary_so_far():
    summarizer = _Summarizer()

    stored = StoredSummary("the album is a lullaby", "m1")

    _compact(_messages(10), stored=stored, summarizer=summarizer)

    (request,) = summarizer.requests
    assert "the album is a lullaby" in request


def test_folds_one_after_the_other_cover_every_message_once():
    summarizer = _Summarizer()
    messages = _messages(6)
    first = _compact(messages[:6], summarizer=summarizer)
    assert first.folded is not None
    grown = [*messages, *_messages(10)[6:]]

    second = _compact(grown, stored=first.folded, summarizer=summarizer)

    folded_first = {message.id for message in messages if message.content in summarizer.requests[0]}
    assert second.folded is not None
    folded_second = {m.id for m in grown if m.content in summarizer.requests[1]}
    covered = [*folded_first, *folded_second, *_ids(second.carried), *_ids(second.tail)]
    assert sorted(covered) == sorted(_ids(grown))


def test_a_stored_boundary_that_is_gone_counts_every_message_as_unfolded():
    summarizer = _Summarizer()

    compacted = _compact(
        _messages(6), stored=StoredSummary("old", "gone"), summarizer=summarizer,
    )

    (request,) = summarizer.requests
    assert "old" in request
    assert _msg(0).content in request
    assert compacted.folded is not None


@pytest.mark.parametrize(
    "stored",
    [None, StoredSummary("the stored summary", "m1")],
    ids=["without a stored summary", "with a stored summary"],
)
def test_a_failed_summary_keeps_a_limited_tail_and_stores_nothing(stored):
    """Spec: REQ-COWRITER-07 -- a failing summarizer leaves a turn with the stored summary whole,
    the folded words and a tail within half the budget, never the full history."""
    summarizer = _Summarizer(failure=SummaryFailed("unavailable"))
    messages = _messages(10)

    compacted = _compact(messages, stored=stored, summarizer=summarizer)

    assert compacted.source is SummarySource.FALLBACK
    assert compacted.folded is None
    assert _tokens(compacted.tail) <= THE_TAIL_BUDGET
    assert len(compacted.tail) < len(messages)
    unfolded = messages[2:8] if stored else messages[:8]
    assert compacted.earlier is not None
    assert all(message.content in compacted.earlier for message in unfolded)
    expected_summary = stored.text if stored else None
    assert compacted.summary == expected_summary


def test_a_failure_the_summarizer_does_not_name_is_not_swallowed():
    summarizer = _Summarizer(failure=RuntimeError("kaboom"))

    messages = _messages(10)

    with pytest.raises(RuntimeError, match="kaboom"):
        _compact(messages, summarizer=summarizer)


def test_the_words_of_an_unfolded_fallback_keep_their_cap_and_the_newest_characters():
    """Spec: REQ-COWRITER-07 -- a failing summarizer does not send the full history."""
    summarizer = _Summarizer(failure=SummaryFailed("unavailable"))
    messages = [_msg(0, tokens=COWRITER_MAX_SUMMARY_CHARS // 4), *_messages(10)[1:]]

    compacted = _compact(messages, summarizer=summarizer)

    assert compacted.earlier is not None
    assert len(compacted.earlier) == COWRITER_MAX_SUMMARY_CHARS
    assert messages[0].content not in compacted.earlier
    assert compacted.earlier.endswith(messages[7].content)
