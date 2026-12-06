"""Record the SQL statements an engine runs, to prove a request's query count."""

from __future__ import annotations

from collections.abc import Callable

from sqlalchemy import event


def count_queries(engine, *substrings: str) -> tuple[list[str], Callable]:
    """Register a query-count probe; caller removes it via the returned handle.

    It records the statements naming every substring."""
    queries: list[str] = []

    def _record(conn, cursor, statement, parameters, context, executemany) -> None:
        lowered = statement.lower()
        if all(s.lower() in lowered for s in substrings):
            queries.append(statement)

    event.listen(engine, "before_cursor_execute", _record)
    return queries, _record
