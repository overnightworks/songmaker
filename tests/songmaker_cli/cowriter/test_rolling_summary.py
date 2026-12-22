"""The rolling summary's contract: its sections, its request instruction and its check."""

from __future__ import annotations

import pytest

from songmaker_cli.constants import COWRITER_MAX_SUMMARY_CHARS
from songmaker_cli.cowriter.rolling_summary import (
    SummaryRejected,
    SummarySection,
    checked_summary,
    summary_instruction,
)


def _summary(*, leaving_out: SummarySection | None = None, body: str = "kept") -> str:
    return "\n".join(
        f"<{section}>\n{body}\n</{section}>"
        for section in SummarySection
        if section is not leaving_out
    )


def test_a_complete_summary_is_returned_unchanged():
    """Spec: REQ-COWRITER-08 -- a summary with every section is the summary the turn gets."""
    text = _summary()

    assert checked_summary(text) == text


def test_a_section_with_nothing_in_it_is_valid():
    """Spec: REQ-COWRITER-08 -- a section the conversation has nothing for stays present."""
    text = _summary(body="")

    assert checked_summary(text) == text


@pytest.mark.parametrize(
    "section",
    list(SummarySection),
    ids=[f"without {section.value.replace('_', ' ')}" for section in SummarySection],
)
def test_a_summary_without_a_section_is_rejected(section):
    """Spec: REQ-COWRITER-08 -- the summary keeps the album concept, the locked and the open
    decisions, the names and the open questions."""
    incomplete = _summary(leaving_out=section)

    with pytest.raises(SummaryRejected):
        checked_summary(incomplete)


def test_a_section_that_is_never_closed_is_rejected():
    unclosed = _summary().replace(f"</{SummarySection.OPEN_QUESTIONS}>", "")

    with pytest.raises(SummaryRejected):
        checked_summary(unclosed)


def test_a_summary_over_the_cap_is_rejected():
    oversized = _summary(body="x" * COWRITER_MAX_SUMMARY_CHARS)

    with pytest.raises(SummaryRejected):
        checked_summary(oversized)


def test_the_instruction_names_every_section_and_the_cap():
    instruction = summary_instruction()

    assert all(section.value in instruction for section in SummarySection)
    assert str(COWRITER_MAX_SUMMARY_CHARS) in instruction
