"""OpenTimestamps proofs of a day's evidence leaves: stamp a Merkle root, upgrade its proof.

The only module that imports the `opentimestamps` library. It takes leaf digests and the proof
bytes a day stores, and answers bytes, counts and block heights. A calendar is reached through a
client that a factory makes from the calendar's URI; the default factory is the library's own
HTTP client, so a test brings its calendars as fakes behind the same factory.

A calendar's answer counts only when every attestation in it is a pending one whose URI the
library's calendar whitelist names, and a pending attestation outside that whitelist is never
requested, so a calendar cannot send this process to an address of its choosing.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Final, Protocol

from opentimestamps.calendar import (
    DEFAULT_AGGREGATORS,
    DEFAULT_CALENDAR_WHITELIST,
    CommitmentNotFoundError,
    RemoteCalendar,
)
from opentimestamps.core.notary import BitcoinBlockHeaderAttestation, PendingAttestation
from opentimestamps.core.op import OpSHA256
from opentimestamps.core.serialize import BytesDeserializationContext, BytesSerializationContext
from opentimestamps.core.timestamp import DetachedTimestampFile, Timestamp, make_merkle_tree

CALENDAR_TIMEOUT_SECONDS: Final = 15
MINIMUM_CALENDARS: Final = 2
"""How many calendars must answer before a day counts as stamped."""


class CalendarClient(Protocol):
    def submit(self, digest: bytes, timeout: float) -> Timestamp: ...

    def get_timestamp(self, commitment: bytes, timeout: float) -> Timestamp: ...


type CalendarClientFactory = Callable[[str], CalendarClient]


@dataclass(frozen=True)
class DayStamp:
    root_sha256: str
    proof: bytes | None
    """The root's proof, None when fewer than ``MINIMUM_CALENDARS`` calendars answered."""
    calendar_errors: int


@dataclass(frozen=True)
class ProofUpgrade:
    proof: bytes | None
    """The proof with what the calendars added, None when they added nothing."""
    complete: bool
    """Whether the proof, upgraded or not, holds a Bitcoin attestation."""
    calendar_errors: int


def public_calendars() -> tuple[str, ...]:
    """The aggregators the library names for stamping a digest."""
    return tuple(DEFAULT_AGGREGATORS)


def remote_calendar(uri: str) -> CalendarClient:
    return RemoteCalendar(uri)


def stamp_day(
    leaf_sha256s: Sequence[str],
    calendars: Sequence[str],
    client_for: CalendarClientFactory = remote_calendar,
) -> DayStamp:
    """Stamp the Merkle root of `leaf_sha256s` (hex, in tree order) at every calendar."""
    _, root = _day_tree(leaf_sha256s)
    answered = 0
    errors = 0
    for uri in calendars:
        try:
            answer = client_for(uri).submit(root.msg, CALENDAR_TIMEOUT_SECONDS)
        except Exception:  # the library raises a bare Exception for an oversized answer
            errors += 1
            continue
        if not _is_whitelisted_pending(answer):
            errors += 1
            continue
        root.merge(answer)
        answered += 1
    proof = _serialized(root) if answered >= MINIMUM_CALENDARS else None
    return DayStamp(root.msg.hex(), proof, errors)


def upgrade_proof(
    proof: bytes, client_for: CalendarClientFactory = remote_calendar,
) -> ProofUpgrade:
    """Ask each whitelisted calendar of a pending attestation for what it holds now.

    A calendar that has not got the commitment yet is no error; one that cannot be reached or
    read is counted and skipped.
    """
    timestamp = _deserialized(proof)
    known = _attestations(timestamp)
    errors = 0
    for node, attestation in _pending_nodes(timestamp):
        if attestation.uri not in DEFAULT_CALENDAR_WHITELIST:
            continue
        try:
            answer = client_for(attestation.uri).get_timestamp(node.msg, CALENDAR_TIMEOUT_SECONDS)
        except CommitmentNotFoundError:
            continue
        except Exception:  # the library raises a bare Exception for an oversized answer
            errors += 1
            continue
        node.merge(answer)
    gained = _attestations(timestamp) != known
    return ProofUpgrade(_serialized(timestamp) if gained else None, _is_complete(timestamp), errors)


def has_bitcoin_attestation(proof: bytes) -> bool:
    return _is_complete(_deserialized(proof))


def lowest_bitcoin_height(proof: bytes) -> int | None:
    """The lowest block height a Bitcoin attestation of the proof claims, None without one.

    The height is the calendar's claim: no block header is read to check it.
    """
    return _lowest_height(_deserialized(proof))


def record_proof(day_proof: bytes, leaf_sha256s: Sequence[str], leaf_sha256: str) -> bytes | None:
    """The detached proof of one leaf: the day's proof, reached through the leaf's Merkle path.

    `leaf_sha256s` are the day's leaves in tree order, as they were stamped; `ots verify` reads
    the answer against the document whose SHA-256 is `leaf_sha256`. None when the leaf is not
    one of them or the leaves do not reach the root the proof stamps.
    """
    if leaf_sha256 not in leaf_sha256s:
        return None
    leaves, root = _day_tree(leaf_sha256s)
    own = leaves[leaf_sha256s.index(leaf_sha256)]
    day_timestamp = _deserialized(day_proof)
    if root.msg != day_timestamp.msg:
        return None
    root.merge(day_timestamp)
    return _serialized(own)


def _day_tree(leaf_sha256s: Sequence[str]) -> tuple[list[Timestamp], Timestamp]:
    """The leaves of a day as timestamps and the root of the Merkle tree they form."""
    leaves = [Timestamp(bytes.fromhex(leaf)) for leaf in leaf_sha256s]
    return leaves, make_merkle_tree(leaves)


def _is_whitelisted_pending(answer: Timestamp) -> bool:
    attestations = _attestations(answer)
    return bool(attestations) and all(
        isinstance(attestation, PendingAttestation)
        and attestation.uri in DEFAULT_CALENDAR_WHITELIST
        for attestation in attestations
    )


def _attestations(timestamp: Timestamp) -> set[object]:
    return {attestation for _, attestation in timestamp.all_attestations()}


def _bitcoin_heights(timestamp: Timestamp) -> set[int]:
    return {
        attestation.height
        for attestation in _attestations(timestamp)
        if isinstance(attestation, BitcoinBlockHeaderAttestation)
    }


def _lowest_height(timestamp: Timestamp) -> int | None:
    heights = _bitcoin_heights(timestamp)
    return min(heights) if heights else None


def _is_complete(timestamp: Timestamp) -> bool:
    return _lowest_height(timestamp) is not None


def _pending_nodes(timestamp: Timestamp) -> list[tuple[Timestamp, PendingAttestation]]:
    nodes = [
        (timestamp, attestation)
        for attestation in timestamp.attestations
        if isinstance(attestation, PendingAttestation)
    ]
    for child in timestamp.ops.values():
        nodes.extend(_pending_nodes(child))
    return nodes


def _serialized(timestamp: Timestamp) -> bytes:
    context = BytesSerializationContext()
    DetachedTimestampFile(OpSHA256(), timestamp).serialize(context)
    return context.getbytes()


def _deserialized(proof: bytes) -> Timestamp:
    return DetachedTimestampFile.deserialize(BytesDeserializationContext(proof)).timestamp
