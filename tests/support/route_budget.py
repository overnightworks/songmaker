"""Statement budgets for routes, measured on the SQL a request issued."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Final

_SESSION_READ: Final = "select sessions."


def queries_without_session_auth(statements: Sequence[str]) -> list[str]:
    """defect:#1590: route budgets exclude DB session lookup and touch SQL.

    Session authentication owns this per-request cost independently of the
    route's row count; all other statements remain in the route budget. webauth
    reads the session, then its account, so the account read that follows the
    session read belongs to it too.
    """
    removed, kept = [], []
    previous = ""
    for statement in statements:
        normalized = " ".join(statement.lower().split())
        reads_the_account = (
            normalized.startswith("select users.") and previous.startswith(_SESSION_READ)
        )
        if reads_the_account or normalized.startswith((_SESSION_READ, "update sessions set ")):
            removed.append(normalized)
        else:
            kept.append(statement)
        previous = normalized
    expected = (_SESSION_READ, "select users.", "update sessions set expires_at")
    assert len(removed) == len(expected) and all(
        sum(statement.startswith(prefix) for statement in removed) == 1 for prefix in expected
    ), f"Expected exactly one statement of each of {expected!r}; removed: {removed!r}"
    return kept
