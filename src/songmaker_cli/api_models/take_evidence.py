"""The answer of a take's evidence check: whether its files and recipe still match the record."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class EvidencePart(StrEnum):
    RAW = "raw"
    MASTER = "master"
    MP3 = "mp3"
    RECIPE = "recipe"
    RECORD = "record"


class EvidenceStatus(StrEnum):
    INTACT = "intact"
    CHANGED = "changed"
    UNRECORDED = "unrecorded"


class AnchorState(StrEnum):
    UNANCHORED = "unanchored"
    PENDING = "pending"
    COMPLETE = "complete"


@dataclass(frozen=True)
class TakeAnchor:
    state: AnchorState
    day: str | None = None
    record_document: str | None = None
    proof_base64: str | None = None
    calendar_claimed_bitcoin_block_height: int | None = None


@dataclass(frozen=True)
class EvidenceVerdict:
    status: EvidenceStatus
    changed_parts: tuple[EvidencePart, ...]
    anchor: TakeAnchor


class TakeAnchorResponse(BaseModel):
    """Where the take's record stands in the day's public timestamp.

    unanchored: no day holds the record yet, and the other fields are empty. pending: the day is
    stamped at calendars, which have not yet put it in a Bitcoin block. complete: the day's proof
    holds a Bitcoin attestation. A record changed since its day was stamped keeps the state and
    the day, and answers no document or proof.
    """

    # Pydantic's mypy plugin rejects from_orm on a model without from_attributes.
    model_config = ConfigDict(from_attributes=True)

    state: AnchorState
    day: str | None = Field(
        description="The UTC day, as YYYY-MM-DD, whose Merkle root holds the record.",
    )
    record_document: str | None = Field(
        description="The document whose SHA-256 is the record's leaf of that root.",
    )
    proof_base64: str | None = Field(
        description=(
            "The base64 of a detached OpenTimestamps proof of the record document, which "
            "`ots verify` reads outside songmaker."
        ),
    )
    calendar_claimed_bitcoin_block_height: int | None = Field(
        description=(
            "Complete only: the lowest Bitcoin block height the proof claims. Songmaker has not "
            "checked it against a block; `ots verify` with a Bitcoin node does."
        ),
    )

    @classmethod
    def from_orm(cls, anchor: TakeAnchor) -> TakeAnchorResponse:
        return cls(
            state=anchor.state,
            day=anchor.day,
            record_document=anchor.record_document,
            proof_base64=anchor.proof_base64,
            calendar_claimed_bitcoin_block_height=anchor.calendar_claimed_bitcoin_block_height,
        )


class TakeEvidenceResponse(BaseModel):
    # Pydantic's mypy plugin rejects from_orm on a model without from_attributes.
    model_config = ConfigDict(from_attributes=True)

    status: EvidenceStatus
    changed_parts: list[EvidencePart]
    anchor: TakeAnchorResponse

    @classmethod
    def from_orm(cls, verdict: EvidenceVerdict) -> TakeEvidenceResponse:
        return cls(
            status=verdict.status,
            changed_parts=list(verdict.changed_parts),
            anchor=TakeAnchorResponse.from_orm(verdict.anchor),
        )
