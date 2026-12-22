"""The rolling summary's contract: its sections, its request instruction and its check."""

from __future__ import annotations

from enum import StrEnum

from songmaker_cli.constants import COWRITER_MAX_SUMMARY_CHARS


class SummarySection(StrEnum):
    """The tagged sections every summary holds, so that none of what the person decided is lost."""

    ALBUM_CONCEPT = "album_concept"
    LOCKED_DECISIONS = "locked_decisions"
    OPEN_DECISIONS = "open_decisions"
    NAMES_AND_CHARACTERS = "names_and_characters"
    OPEN_QUESTIONS = "open_questions"


class SummaryRejected(ValueError):
    """The summarizer's answer breaks the summary's contract; the turn falls back."""


def summary_instruction() -> str:
    """The request's closing instruction: the sections to answer in and the cap on the answer."""
    sections = ", ".join(f"<{section}>...</{section}>" for section in SummarySection)
    return (
        "Merge the previous summary with the conversation. Answer only with these tagged "
        f"sections, each present and empty when there is nothing to say: {sections}. "
        f"Use at most {COWRITER_MAX_SUMMARY_CHARS} characters in all."
    )


def checked_summary(text: str) -> str:
    """The summarizer's ``text`` unchanged, or ``SummaryRejected`` when it breaks the contract."""
    if len(text) > COWRITER_MAX_SUMMARY_CHARS:
        raise SummaryRejected("over the cap")
    for section in SummarySection:
        if f"<{section}>" not in text or f"</{section}>" not in text:
            raise SummaryRejected(f"without {section.value}")
    return text
