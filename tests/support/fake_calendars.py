"""Fake OpenTimestamps calendars, built from the library's own timestamps and attestations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.error import URLError

from opentimestamps.calendar import CommitmentNotFoundError
from opentimestamps.core.notary import BitcoinBlockHeaderAttestation, PendingAttestation
from opentimestamps.core.serialize import BytesDeserializationContext
from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp

from songmaker_cli.timestamp_proofs import public_calendars

ALICE = "https://alice.btc.calendar.opentimestamps.org"
BOB = "https://bob.btc.calendar.opentimestamps.org"
CAROL = "https://finney.calendar.eternitywall.com"
DAVE = "https://btc.calendar.catallaxy.com"
OUTSIDE_THE_WHITELIST = "https://calendar.example.com"
BLOCK_HEIGHT = 912345


@dataclass
class FakeCalendar:
    """One calendar: what it answers to a submitted digest and to a later question for it."""

    pending_uri: str
    failure: Exception | None = None
    """Raised by every request."""
    confirmed_in_block: int | None = None
    """The block its answer to a later question names; none while it has not got it yet."""
    submitted: list[bytes] = field(default_factory=list)
    asked_for: list[bytes] = field(default_factory=list)
    timeouts: list[float] = field(default_factory=list)
    on_submit: Callable[[], None] = lambda: None
    """Runs when a digest arrives, for what happens elsewhere while the calendar is asked."""

    def submit(self, digest: bytes, timeout: float) -> Timestamp:
        self.timeouts.append(timeout)
        self.on_submit()
        if self.failure is not None:
            raise self.failure
        self.submitted.append(digest)
        answer = Timestamp(digest)
        answer.attestations.add(PendingAttestation(self.pending_uri))
        return answer

    def get_timestamp(self, commitment: bytes, timeout: float) -> Timestamp:
        self.timeouts.append(timeout)
        if self.failure is not None:
            raise self.failure
        self.asked_for.append(commitment)
        if self.confirmed_in_block is None:
            raise CommitmentNotFoundError("not yet")
        answer = Timestamp(commitment)
        answer.attestations.add(BitcoinBlockHeaderAttestation(self.confirmed_in_block))
        return answer


class FakeCalendars:
    """The calendar-client factory of a test: each calendar answers at its aggregator's address
    and, for a later question, at the address of the pending attestation it gave."""

    def __init__(self, *calendars: FakeCalendar) -> None:
        self.calendars = calendars
        self.requested: list[str] = []
        self._by_uri = {
            **dict(zip(public_calendars(), calendars, strict=False)),
            **{calendar.pending_uri: calendar for calendar in calendars},
        }

    @property
    def aggregators(self) -> tuple[str, ...]:
        """The public aggregators this world has a calendar for."""
        return public_calendars()[: len(self.calendars)]

    def __call__(self, uri: str) -> FakeCalendar:
        self.requested.append(uri)
        if uri not in self._by_uri:
            raise URLError(f"no calendar at {uri}")
        return self._by_uri[uri]


def attestations_in(proof: bytes) -> set[object]:
    """Every attestation of a stored proof, read with the library."""
    detached = DetachedTimestampFile.deserialize(BytesDeserializationContext(proof))
    return {attestation for _, attestation in detached.timestamp.all_attestations()}


def pending_uris_in(proof: bytes) -> set[str]:
    return {a.uri for a in attestations_in(proof) if isinstance(a, PendingAttestation)}


def bitcoin_heights_in(proof: bytes) -> set[int]:
    return {
        attestation.height
        for attestation in attestations_in(proof)
        if isinstance(attestation, BitcoinBlockHeaderAttestation)
    }

