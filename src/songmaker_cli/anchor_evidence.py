"""The daily anchor: ``python -m songmaker_cli.anchor_evidence``.

One run upgrades every pending day proof, then stamps, oldest first, every past UTC day without
an anchor whose leaves are not empty. A day's leaves are the evidence records created before the
day's end that no stamped day holds yet, so a record committed after its day was stamped is a leaf
of the next stamped day and each record is anchored exactly once.

Calendar calls run with no transaction open; each day's anchor, links and first proof are one
transaction. The run ends with one ``cron_job.ended`` line and exits 1 only after stamping has run,
and only when a calendar error left a day without a Bitcoin attestation or a due day got fewer than
``MINIMUM_CALENDARS`` answers; the next run tries again.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

from logline import configure
from sqlalchemy.orm import Session, sessionmaker

from songmaker_cli.db.database_url import connection_url_from_settings
from songmaker_cli.db.engine import init_db
from songmaker_cli.db.queries.take_evidence import (
    add_anchor,
    add_anchor_proof,
    anchored_days,
    latest_anchor_proofs,
    unanchored_evidence,
)
from songmaker_cli.settings import get_settings
from songmaker_cli.take_evidence import anchored_record_document
from songmaker_cli.timestamp_proofs import (
    CalendarClientFactory,
    has_bitcoin_attestation,
    public_calendars,
    remote_calendar,
    stamp_day,
    upgrade_proof,
)
from songmaker_cli.timestamps import utcnow
from songmaker_cli.worker_base import cron_timer

SERVICE_NAME = "songmaker-anchor-evidence"
CRON_NAME = "anchor_evidence"
STUCK_DAY_REASON = "day_without_bitcoin_attestation"
UNSTAMPED_DAY_REASON = "day_without_enough_calendars"


@dataclass(frozen=True)
class Upgrades:
    upgraded: int
    """Days that gained attestations."""
    pending: int
    """Days still without a Bitcoin attestation."""
    stuck: int
    """Pending days a calendar error left so."""
    calendar_errors: int


@dataclass(frozen=True)
class Stamps:
    stamped: int
    calendar_errors: int
    short_of_calendars: bool
    """A due day got fewer answers than it needs; the days after it wait."""


@dataclass(frozen=True)
class AnchorReport:
    upgrades: Upgrades
    stamps: Stamps

    @property
    def failure_reason(self) -> str | None:
        if self.upgrades.stuck:
            return STUCK_DAY_REASON
        if self.stamps.short_of_calendars:
            return UNSTAMPED_DAY_REASON
        return None


@dataclass(frozen=True)
class DueDay:
    day: date
    evidence_ids: tuple[str, ...]
    leaf_sha256s: tuple[str, ...]


def run_anchor(
    factory: sessionmaker[Session],
    *,
    now: datetime,
    calendars: tuple[str, ...],
    client_for: CalendarClientFactory,
) -> AnchorReport:
    upgrades = upgrade_pending_days(factory, client_for)
    stamps = stamp_due_days(
        factory, today=now.astimezone(UTC).date(), calendars=calendars, client_for=client_for,
    )
    return AnchorReport(upgrades, stamps)


def upgrade_pending_days(
    factory: sessionmaker[Session], client_for: CalendarClientFactory,
) -> Upgrades:
    with factory() as session:
        pending = [
            (row.day, row.proof)
            for row in latest_anchor_proofs(session)
            if not has_bitcoin_attestation(row.proof)
        ]
    upgraded = still_pending = stuck = calendar_errors = 0
    for day, proof in pending:
        upgrade = upgrade_proof(proof, client_for)
        calendar_errors += upgrade.calendar_errors
        if upgrade.proof is not None:
            with factory.begin() as session:
                add_anchor_proof(session, day=day, proof=upgrade.proof)
            upgraded += 1
        if not upgrade.complete:
            still_pending += 1
            stuck += bool(upgrade.calendar_errors)
    return Upgrades(upgraded, still_pending, stuck, calendar_errors)


def stamp_due_days(
    factory: sessionmaker[Session],
    *,
    today: date,
    calendars: tuple[str, ...],
    client_for: CalendarClientFactory,
) -> Stamps:
    stamped = calendar_errors = 0
    while True:
        with factory() as session:
            due = _oldest_due_day(session, today)
        if due is None:
            return Stamps(stamped, calendar_errors, short_of_calendars=False)
        stamp = stamp_day(due.leaf_sha256s, calendars, client_for)
        calendar_errors += stamp.calendar_errors
        if stamp.proof is None:
            return Stamps(stamped, calendar_errors, short_of_calendars=True)
        with factory.begin() as session:
            add_anchor(
                session,
                day=due.day,
                root_sha256=stamp.root_sha256,
                leaf_sha256s=due.leaf_sha256s,
                proof=stamp.proof,
                evidence_ids=due.evidence_ids,
            )
        stamped += 1


def _oldest_due_day(session: Session, today: date) -> DueDay | None:
    """The first past day without an anchor on or after the oldest unlinked record's day, with
    every unlinked record created before its end; none when that day is not past yet."""
    unlinked = unanchored_evidence(session, before=_start_of(today))
    if not unlinked:
        return None
    anchored = anchored_days(session)
    day = unlinked[0].created_at.astimezone(UTC).date()
    while day in anchored:
        day += timedelta(days=1)
    if day >= today:
        return None
    day_end = _start_of(day + timedelta(days=1))
    leaves = [record for record in unlinked if record.created_at < day_end]
    return DueDay(
        day,
        tuple(record.id for record in leaves),
        tuple(anchored_record_document(record)[1] for record in leaves),
    )


def _start_of(day: date) -> datetime:
    return datetime.combine(day, time.min, tzinfo=UTC)


def main(client_for: CalendarClientFactory = remote_calendar) -> int:
    """Run the anchor once; the exit status is 1 when the run failed."""
    configure(SERVICE_NAME)
    with cron_timer(CRON_NAME) as timer:
        factory = init_db(connection_url_from_settings(get_settings()))
        try:
            report = run_anchor(
                factory, now=utcnow(), calendars=public_calendars(), client_for=client_for,
            )
        finally:
            factory.kw["bind"].dispose()
        timer.add(
            stamped=report.stamps.stamped,
            upgraded=report.upgrades.upgraded,
            pending=report.upgrades.pending + report.stamps.stamped,
            calendar_errors=report.upgrades.calendar_errors + report.stamps.calendar_errors,
        )
        failure = report.failure_reason
        if failure is not None:
            timer.fail(failure)
    return 0 if failure is None else 1


if __name__ == "__main__":
    sys.exit(main())
