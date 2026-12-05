"""The evidence row of a take, and the days whose records are anchored in a public timestamp.

A day's anchor, its proofs and the links of its records are insert-only: only
``db/queries/take_evidence.py`` writes them, and nothing there changes or deletes a row.
"""

from __future__ import annotations

import uuid
from datetime import date, datetime

from sqlalchemy import JSON, Date, ForeignKey, LargeBinary, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from songmaker_cli.db.models import GENERATIONS_ID, Base, TZDateTime
from songmaker_cli.timestamps import utcnow

SHA256_HEX_LENGTH = 64
EVIDENCE_ANCHOR_DAY = "evidence_anchors.day"


class TakeEvidence(Base):
    """One append-only record of a take as it was written; it goes with its take."""

    __tablename__ = "take_evidence"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4()),
    )
    generation_id: Mapped[str] = mapped_column(
        ForeignKey(GENERATIONS_ID, ondelete="CASCADE"), nullable=False, index=True,
    )
    raw_sha256: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH))
    master_sha256: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH))
    mp3_sha256: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH))
    recipe_document: Mapped[str] = mapped_column(Text)
    recipe_sha256: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH))
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class EvidenceAnchor(Base):
    """One UTC day's Merkle root over its records' leaf digests, stamped once."""

    __tablename__ = "evidence_anchors"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    root_sha256: Mapped[str] = mapped_column(String(SHA256_HEX_LENGTH))
    leaf_sha256s: Mapped[list[str]] = mapped_column(JSON)
    """The leaf digests in tree order, ``(created_at, id)`` of their records."""
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class EvidenceAnchorProof(Base):
    """One OpenTimestamps proof of a day's root; the newest row of a day is its current proof."""

    __tablename__ = "evidence_anchor_proofs"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4()),
    )
    day: Mapped[date] = mapped_column(ForeignKey(EVIDENCE_ANCHOR_DAY), index=True)
    proof: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(TZDateTime, default=utcnow)


class TakeEvidenceAnchor(Base):
    """The day whose root holds a record as a leaf; it goes with its record."""

    __tablename__ = "take_evidence_anchors"

    evidence_id: Mapped[str] = mapped_column(
        ForeignKey("take_evidence.id", ondelete="CASCADE"), primary_key=True,
    )
    day: Mapped[date] = mapped_column(ForeignKey(EVIDENCE_ANCHOR_DAY), index=True)
