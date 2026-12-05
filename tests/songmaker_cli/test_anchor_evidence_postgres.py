"""The daily anchor stamps each evidence record once, upgrades day proofs and fails loud."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
from urllib.error import URLError

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker
from support.fake_calendars import (
    ALICE,
    BLOCK_HEIGHT,
    BOB,
    CAROL,
    DAVE,
    FakeCalendar,
    FakeCalendars,
    bitcoin_heights_in,
)
from support.library_rows import a_song, a_take, an_album
from support.log_fields import logged_field_values
from support.take_evidence_builder import an_evidence_record

from songmaker_cli import anchor_evidence
from songmaker_cli.anchor_evidence import AnchorReport, run_anchor
from songmaker_cli.db.queries.take_evidence import latest_anchor_proofs
from songmaker_cli.db.take_evidence_model import (
    EvidenceAnchor,
    EvidenceAnchorProof,
    TakeEvidence,
    TakeEvidenceAnchor,
)
from songmaker_cli.take_evidence import anchored_record_document
from songmaker_cli.timestamp_proofs import public_calendars
from songmaker_cli.worker_base import CRON_ENDED_EVENT

TAKE = "take-1"
NOW = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
FIRST_DAY = date(2026, 12, 3)
SECOND_DAY = date(2026, 12, 4)
THIRD_DAY = date(2026, 12, 5)
TODAY = NOW.date()


def _created_at(day: date, hour: int = 12, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


@dataclass
class World:
    factory: sessionmaker[Session]
    calendars: FakeCalendars

    def add_record(self, record_id: str, created_at: datetime) -> None:
        with self.factory.begin() as session:
            session.add(TakeEvidence(id=record_id, created_at=created_at, generation_id=TAKE,
                                     **asdict(an_evidence_record())))

    def run(self, now: datetime = NOW) -> AnchorReport:
        return run_anchor(
            self.factory, now=now, calendars=self.calendars.aggregators, client_for=self.calendars,
        )

    def anchors(self) -> dict[date, EvidenceAnchor]:
        with self.factory() as session:
            return {anchor.day: anchor for anchor in session.scalars(select(EvidenceAnchor))}

    def proofs(self, day: date) -> list[bytes]:
        with self.factory() as session:
            return list(session.scalars(
                select(EvidenceAnchorProof.proof)
                .where(EvidenceAnchorProof.day == day)
                .order_by(EvidenceAnchorProof.created_at, EvidenceAnchorProof.id),
            ))

    def current_proof(self, day: date) -> bytes:
        with self.factory() as session:
            return next(row.proof for row in latest_anchor_proofs(session) if row.day == day)

    def linked_days(self) -> dict[str, date]:
        with self.factory() as session:
            return {link.evidence_id: link.day for link in session.scalars(
                select(TakeEvidenceAnchor))}

    def leaf_of(self, record_id: str) -> str:
        with self.factory() as session:
            return anchored_record_document(session.get(TakeEvidence, record_id))[1]

    def submissions(self) -> int:
        return sum(len(calendar.submitted) for calendar in self.calendars.calendars)

    def row_counts(self) -> tuple[int, int, int]:
        with self.factory() as session:
            return tuple(
                session.scalar(select(func.count()).select_from(model))
                for model in (EvidenceAnchor, EvidenceAnchorProof, TakeEvidenceAnchor)
            )


@pytest.fixture
def world(pg_factory: sessionmaker[Session]) -> World:
    with pg_factory.begin() as session:
        an_album(session, "album")
        a_song(session, "song", "album")
        a_take(session, TAKE, "song", owner="owner")
    pending_uris = (ALICE, BOB, CAROL, DAVE)
    return World(
        pg_factory,
        FakeCalendars(*(FakeCalendar(uri) for uri in pending_uris[: len(public_calendars())])),
    )


def test_a_past_day_is_stamped_once_with_its_records_in_order_and_each_linked(
    world: World,
) -> None:
    world.add_record("b", _created_at(FIRST_DAY, 9))
    world.add_record("a", _created_at(FIRST_DAY, 9, 30))
    world.add_record("c", _created_at(FIRST_DAY, 9))

    report = world.run()

    anchor = world.anchors()[FIRST_DAY]
    assert anchor.leaf_sha256s == [world.leaf_of(each) for each in ("b", "c", "a")]
    assert world.linked_days() == {"a": FIRST_DAY, "b": FIRST_DAY, "c": FIRST_DAY}
    assert report.stamps.stamped == 1
    assert [len(calendar.submitted) for calendar in world.calendars.calendars] == [1] * len(
        world.calendars.calendars,
    )


def test_the_calendars_receive_the_stored_root(world: World) -> None:
    world.add_record("a", _created_at(FIRST_DAY))

    world.run()

    assert world.calendars.calendars[0].submitted == [
        bytes.fromhex(world.anchors()[FIRST_DAY].root_sha256),
    ]


def test_today_is_not_stamped(world: World) -> None:
    world.add_record("a", _created_at(TODAY, 1))

    report = world.run()

    assert (report.stamps.stamped, world.row_counts()) == (0, (0, 0, 0))


def test_a_second_run_writes_and_submits_nothing(world: World) -> None:
    world.add_record("a", _created_at(FIRST_DAY))
    world.run()
    submissions, rows = world.submissions(), world.row_counts()

    report = world.run()

    assert (report.stamps.stamped, world.submissions(), world.row_counts()) == (
        0, submissions, rows,
    )


def test_missed_days_are_stamped_oldest_first(world: World) -> None:
    world.add_record("second", _created_at(SECOND_DAY))
    world.add_record("first", _created_at(FIRST_DAY))

    report = world.run()

    anchors = world.anchors()
    assert report.stamps.stamped == 2
    assert world.calendars.calendars[0].submitted == [
        bytes.fromhex(anchors[FIRST_DAY].root_sha256),
        bytes.fromhex(anchors[SECOND_DAY].root_sha256),
    ]


def test_a_record_committed_after_its_day_was_stamped_joins_the_next_stamped_day(
    world: World,
) -> None:
    world.add_record("early", _created_at(FIRST_DAY))
    world.run(_created_at(SECOND_DAY, 1))
    world.add_record("late", _created_at(FIRST_DAY, 23, 59))
    world.add_record("next", _created_at(SECOND_DAY))

    world.run()

    assert world.linked_days() == {"early": FIRST_DAY, "late": SECOND_DAY, "next": SECOND_DAY}
    assert world.anchors()[SECOND_DAY].leaf_sha256s == [
        world.leaf_of("late"), world.leaf_of("next"),
    ]


def test_a_late_record_of_a_stamped_day_is_stamped_in_the_next_day_without_records(
    world: World,
) -> None:
    world.add_record("early", _created_at(FIRST_DAY))
    world.run(_created_at(SECOND_DAY, 1))
    world.add_record("late", _created_at(FIRST_DAY, 23, 59))

    world.run()

    assert world.linked_days() == {"early": FIRST_DAY, "late": SECOND_DAY}


def test_a_record_of_a_later_day_waits_for_its_own_day(world: World) -> None:
    world.add_record("first", _created_at(FIRST_DAY))
    world.add_record("third", _created_at(THIRD_DAY))

    world.run()

    assert world.linked_days() == {"first": FIRST_DAY, "third": THIRD_DAY}
    assert set(world.anchors()) == {FIRST_DAY, THIRD_DAY}


def test_a_record_deleted_while_its_day_is_stamped_does_not_fail_the_day(world: World) -> None:
    world.add_record("gone", _created_at(FIRST_DAY, 9))
    world.add_record("kept", _created_at(FIRST_DAY, 10))

    def delete_the_record() -> None:
        with world.factory.begin() as session:
            session.delete(session.get(TakeEvidence, "gone"))

    world.calendars.calendars[0].on_submit = delete_the_record

    world.run()

    assert world.linked_days() == {"kept": FIRST_DAY}
    assert len(world.anchors()[FIRST_DAY].leaf_sha256s) == 2


def test_fewer_than_two_answering_calendars_write_nothing_and_the_next_run_stamps(
    world: World,
) -> None:
    world.add_record("a", _created_at(FIRST_DAY))
    for calendar in world.calendars.calendars[1:]:
        calendar.failure = URLError("unreachable")

    failed = world.run()
    for calendar in world.calendars.calendars:
        calendar.failure = None
    retried = world.run()

    assert (failed.failure_reason is not None, retried.failure_reason) == (True, None)
    assert (failed.stamps.stamped, retried.stamps.stamped) == (0, 1)
    assert world.linked_days() == {"a": FIRST_DAY}


def test_a_short_day_stops_the_run_so_a_later_day_is_not_stamped_first(world: World) -> None:
    world.add_record("first", _created_at(FIRST_DAY))
    world.add_record("second", _created_at(SECOND_DAY))
    for calendar in world.calendars.calendars[1:]:
        calendar.failure = URLError("unreachable")

    world.run()

    assert world.row_counts() == (0, 0, 0)


def _stamped_day_with_a_confirmation(world: World, *, confirmed_by: FakeCalendar) -> None:
    world.add_record("a", _created_at(FIRST_DAY))
    world.run(_created_at(SECOND_DAY, 1))
    confirmed_by.confirmed_in_block = BLOCK_HEIGHT


def test_an_upgrade_appends_a_proof_and_leaves_the_first_byte_identical(world: World) -> None:
    _stamped_day_with_a_confirmation(world, confirmed_by=world.calendars.calendars[0])
    first = world.proofs(FIRST_DAY)

    report = world.run()

    proofs = world.proofs(FIRST_DAY)
    assert (proofs[0], len(proofs), report.upgrades.upgraded) == (first[0], 2, 1)
    assert bitcoin_heights_in(world.current_proof(FIRST_DAY)) == {BLOCK_HEIGHT}


def test_a_complete_day_is_not_asked_again_and_a_rerun_adds_nothing(world: World) -> None:
    _stamped_day_with_a_confirmation(world, confirmed_by=world.calendars.calendars[0])
    world.run()
    rows = world.row_counts()
    asked = [len(calendar.asked_for) for calendar in world.calendars.calendars]

    report = world.run()

    assert (world.row_counts(), report.upgrades.pending) == (rows, 0)
    assert [len(calendar.asked_for) for calendar in world.calendars.calendars] == asked


def test_a_day_nobody_confirmed_yet_adds_no_proof_and_no_failure(world: World) -> None:
    world.add_record("a", _created_at(FIRST_DAY))
    world.run(_created_at(SECOND_DAY, 1))

    report = world.run()

    assert (len(world.proofs(FIRST_DAY)), report.upgrades.pending, report.failure_reason) == (
        1, 1, None,
    )


def test_an_unreachable_calendar_leaves_a_pending_day_failed_and_stamping_still_runs(
    world: World,
) -> None:
    world.add_record("a", _created_at(FIRST_DAY))
    world.run(_created_at(SECOND_DAY, 1))
    world.calendars.calendars[0].failure = URLError("unreachable")
    world.add_record("b", _created_at(SECOND_DAY))

    report = world.run()

    assert report.failure_reason is not None
    assert (len(world.proofs(FIRST_DAY)), SECOND_DAY in world.anchors()) == (1, True)


def test_an_unreachable_calendar_does_not_fail_a_day_another_calendar_completed(
    world: World,
) -> None:
    _stamped_day_with_a_confirmation(world, confirmed_by=world.calendars.calendars[1])
    world.calendars.calendars[0].failure = URLError("unreachable")

    report = world.run()

    assert (report.failure_reason, report.upgrades.calendar_errors) == (None, 1)


def test_a_deleted_records_link_goes_and_the_day_stays_as_it_was(world: World) -> None:
    world.add_record("a", _created_at(FIRST_DAY))
    world.add_record("b", _created_at(FIRST_DAY, 13))
    world.run()
    anchor, proofs = world.anchors()[FIRST_DAY].leaf_sha256s, world.proofs(FIRST_DAY)

    with world.factory.begin() as session:
        session.delete(session.get(TakeEvidence, "a"))

    assert world.linked_days() == {"b": FIRST_DAY}
    assert (world.anchors()[FIRST_DAY].leaf_sha256s, world.proofs(FIRST_DAY)) == (anchor, proofs)


@pytest.fixture
def main_runs_on(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> World:
    """``main`` reads this test's database, reports through ``caplog`` and asks the fakes."""
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(anchor_evidence, "configure", lambda _service: None)
    monkeypatch.setattr(anchor_evidence, "init_db", lambda _url: world.factory)
    monkeypatch.setattr(anchor_evidence, "connection_url_from_settings", lambda _settings: "")
    monkeypatch.setattr(anchor_evidence, "utcnow", lambda: NOW)
    return world


def _ended_line(caplog: pytest.LogCaptureFixture) -> dict[str, object]:
    lines = [r for r in caplog.records if r.getMessage() == CRON_ENDED_EVENT]
    assert len(lines) == 1
    return lines[0].__dict__


def test_main_with_nothing_due_exits_zero_asks_no_calendar_and_writes_one_ended_line(
    main_runs_on: World, caplog: pytest.LogCaptureFixture,
) -> None:
    status = anchor_evidence.main(client_for=main_runs_on.calendars)

    line = _ended_line(caplog)
    assert (status, main_runs_on.calendars.requested) == (0, [])
    assert (line["outcome"], line["stamped"], line["pending"]) == ("ok", 0, 0)
    assert logged_field_values(caplog, "job_function", event=CRON_ENDED_EVENT) == [
        anchor_evidence.CRON_NAME,
    ]


def test_main_stamps_a_due_day_and_ends_ok_with_its_counts(
    main_runs_on: World, caplog: pytest.LogCaptureFixture,
) -> None:
    main_runs_on.add_record("a", _created_at(FIRST_DAY))

    status = anchor_evidence.main(client_for=main_runs_on.calendars)

    line = _ended_line(caplog)
    assert (status, line["outcome"], line["stamped"], line["pending"]) == (0, "ok", 1, 1)


def test_main_with_a_due_day_and_too_few_calendars_exits_one_and_the_line_says_failed(
    main_runs_on: World, caplog: pytest.LogCaptureFixture,
) -> None:
    main_runs_on.add_record("a", _created_at(FIRST_DAY))
    for calendar in main_runs_on.calendars.calendars[1:]:
        calendar.failure = URLError("unreachable")

    status = anchor_evidence.main(client_for=main_runs_on.calendars)

    line = _ended_line(caplog)
    assert (status, line["outcome"], line["stamped"]) == (1, "failed", 0)
    assert line["calendar_errors"] == len(main_runs_on.calendars.calendars) - 1


def test_main_with_an_error_on_a_day_another_calendar_completed_exits_zero_counting_it(
    main_runs_on: World, caplog: pytest.LogCaptureFixture,
) -> None:
    main_runs_on.add_record("a", _created_at(FIRST_DAY))
    main_runs_on.run(_created_at(SECOND_DAY, 1))
    main_runs_on.calendars.calendars[0].failure = URLError("unreachable")
    main_runs_on.calendars.calendars[1].confirmed_in_block = BLOCK_HEIGHT

    status = anchor_evidence.main(client_for=main_runs_on.calendars)

    line = _ended_line(caplog)
    assert (status, line["outcome"], line["calendar_errors"], line["upgraded"]) == (0, "ok", 1, 1)


def test_main_with_an_error_that_leaves_a_day_pending_exits_one_after_stamping(
    main_runs_on: World, caplog: pytest.LogCaptureFixture,
) -> None:
    main_runs_on.add_record("a", _created_at(FIRST_DAY))
    main_runs_on.run(_created_at(SECOND_DAY, 1))
    main_runs_on.add_record("b", _created_at(SECOND_DAY))
    main_runs_on.calendars.calendars[0].failure = URLError("unreachable")

    status = anchor_evidence.main(client_for=main_runs_on.calendars)

    line = _ended_line(caplog)
    assert (status, line["outcome"], line["stamped"], line["pending"]) == (1, "failed", 1, 2)
