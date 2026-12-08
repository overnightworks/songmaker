"""A day's root is stamped at the calendars and its proof upgraded, with fake calendars."""

from __future__ import annotations

import hashlib
from urllib.error import URLError

import pytest
from opentimestamps.calendar import DEFAULT_AGGREGATORS
from opentimestamps.core.notary import PendingAttestation
from opentimestamps.core.op import OpSHA256
from opentimestamps.core.serialize import BytesSerializationContext
from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp
from support.fake_calendars import (
    ALICE,
    BLOCK_HEIGHT,
    BOB,
    CAROL,
    OUTSIDE_THE_WHITELIST,
    FakeCalendar,
    FakeCalendars,
    bitcoin_heights_in,
    pending_uris_in,
)

from songmaker_cli.timestamp_proofs import (
    MINIMUM_CALENDARS,
    has_bitcoin_attestation,
    public_calendars,
    stamp_day,
    upgrade_proof,
)

pytestmark = pytest.mark.integration


LEAVES = [hashlib.sha256(bytes([number])).hexdigest() for number in range(2)]
WHITELISTED_CALENDARS = (ALICE, BOB, CAROL)


def _three_calendars(**failures: Exception) -> FakeCalendars:
    return FakeCalendars(*(
        FakeCalendar(uri, failure=failures.get(name))
        for name, uri in zip(("alice", "bob", "carol"), WHITELISTED_CALENDARS, strict=True)
    ))


def _stamped_proof(calendars: FakeCalendars | None = None) -> bytes:
    calendars = calendars or _three_calendars()
    proof = stamp_day(LEAVES, calendars.aggregators, calendars).proof
    assert proof is not None
    return proof


def test_the_root_of_two_leaves_is_the_hash_of_both() -> None:
    calendars = _three_calendars()

    stamp = stamp_day(LEAVES, calendars.aggregators, calendars)

    expected = hashlib.sha256(bytes.fromhex(LEAVES[0]) + bytes.fromhex(LEAVES[1])).hexdigest()
    assert stamp.root_sha256 == expected


def test_the_root_of_one_leaf_is_the_leaf() -> None:
    calendars = _three_calendars()

    assert stamp_day(LEAVES[:1], calendars.aggregators, calendars).root_sha256 == LEAVES[0]


def test_every_calendar_receives_the_stored_root() -> None:
    calendars = _three_calendars()

    stamp = stamp_day(LEAVES, calendars.aggregators, calendars)

    assert [calendar.submitted for calendar in calendars.calendars] == [
        [bytes.fromhex(stamp.root_sha256)],
    ] * 3


def test_the_proof_of_a_day_holds_the_pending_attestation_of_each_answering_calendar() -> None:
    calendars = _three_calendars()

    proof = _stamped_proof(calendars)

    assert pending_uris_in(proof) == set(WHITELISTED_CALENDARS)


def test_two_answering_calendars_are_enough_and_the_third_is_counted_as_an_error() -> None:
    calendars = _three_calendars(carol=URLError("unreachable"))

    stamp = stamp_day(LEAVES, calendars.aggregators, calendars)

    assert stamp.proof is not None
    assert (pending_uris_in(stamp.proof), stamp.calendar_errors) == ({ALICE, BOB}, 1)


def test_one_answering_calendar_is_too_few_for_a_proof() -> None:
    calendars = _three_calendars(bob=URLError("unreachable"), carol=URLError("unreachable"))

    stamp = stamp_day(LEAVES, calendars.aggregators, calendars)

    assert (stamp.proof, stamp.calendar_errors) == (None, MINIMUM_CALENDARS)


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(TimeoutError("timed out"), id="a timeout is an unreachable calendar"),
        pytest.param(URLError("refused"), id="a refused connection"),
        pytest.param(Exception("Calendar response exceeded size limit"), id="an oversized answer"),
    ],
)
def test_a_calendar_that_fails_to_answer_does_not_count(failure: Exception) -> None:
    calendars = _three_calendars(carol=failure)

    stamp = stamp_day(LEAVES, calendars.aggregators, calendars)

    assert stamp.calendar_errors == 1


def test_an_answer_pointing_at_an_address_outside_the_whitelist_does_not_count() -> None:
    calendars = FakeCalendars(
        FakeCalendar(ALICE), FakeCalendar(BOB), FakeCalendar(OUTSIDE_THE_WHITELIST),
    )

    stamp = stamp_day(LEAVES, calendars.aggregators, calendars)

    assert stamp.proof is not None
    assert (pending_uris_in(stamp.proof), stamp.calendar_errors) == ({ALICE, BOB}, 1)


def test_every_calendar_request_carries_a_timeout() -> None:
    calendars = _three_calendars()
    proof = _stamped_proof(calendars)

    upgrade_proof(proof, calendars)

    timeouts = [timeout for calendar in calendars.calendars for timeout in calendar.timeouts]
    assert len(timeouts) == 2 * len(calendars.calendars)
    assert all(timeout > 0 for timeout in timeouts)


def test_the_public_calendars_are_the_librarys_aggregators() -> None:
    assert public_calendars() == tuple(DEFAULT_AGGREGATORS)


def test_a_calendar_that_has_not_got_the_commitment_yet_is_no_error_and_changes_nothing() -> None:
    calendars = _three_calendars()
    proof = _stamped_proof(calendars)

    upgrade = upgrade_proof(proof, calendars)

    assert (upgrade.proof, upgrade.complete, upgrade.calendar_errors) == (None, False, 0)


def test_a_calendar_that_holds_the_commitment_adds_its_bitcoin_attestation() -> None:
    calendars = _three_calendars()
    proof = _stamped_proof(calendars)
    calendars.calendars[0].confirmed_in_block = BLOCK_HEIGHT

    upgrade = upgrade_proof(proof, calendars)

    assert upgrade.proof is not None
    assert (bitcoin_heights_in(upgrade.proof), upgrade.complete) == ({BLOCK_HEIGHT}, True)
    assert pending_uris_in(upgrade.proof) == set(WHITELISTED_CALENDARS)


def test_an_unreachable_calendar_is_counted_and_another_one_still_completes_the_proof() -> None:
    calendars = _three_calendars()
    proof = _stamped_proof(calendars)
    calendars.calendars[0].failure = URLError("unreachable")
    calendars.calendars[1].confirmed_in_block = BLOCK_HEIGHT

    upgrade = upgrade_proof(proof, calendars)

    assert upgrade.proof is not None
    assert (bitcoin_heights_in(upgrade.proof), upgrade.calendar_errors) == ({BLOCK_HEIGHT}, 1)


def test_an_unreachable_calendar_leaves_the_proof_pending_and_unchanged() -> None:
    calendars = _three_calendars()
    proof = _stamped_proof(calendars)
    calendars.calendars[0].failure = URLError("unreachable")

    upgrade = upgrade_proof(proof, calendars)

    assert (upgrade.proof, upgrade.complete, upgrade.calendar_errors) == (None, False, 1)


def test_a_pending_attestation_outside_the_whitelist_is_never_requested() -> None:
    calendars = _three_calendars()
    root = bytes.fromhex(LEAVES[0])
    timestamp = Timestamp(root)
    timestamp.attestations.add(PendingAttestation(OUTSIDE_THE_WHITELIST))
    timestamp.attestations.add(PendingAttestation(ALICE))
    context = BytesSerializationContext()
    DetachedTimestampFile(OpSHA256(), timestamp).serialize(context)

    upgrade_proof(context.getbytes(), calendars)

    assert calendars.requested == [ALICE]


def test_a_proof_is_pending_until_it_holds_a_bitcoin_attestation() -> None:
    calendars = _three_calendars()
    proof = _stamped_proof(calendars)
    calendars.calendars[0].confirmed_in_block = BLOCK_HEIGHT
    upgraded = upgrade_proof(proof, calendars).proof
    assert upgraded is not None

    assert (has_bitcoin_attestation(proof), has_bitcoin_attestation(upgraded)) == (False, True)
