"""Take evidence queries: a record, a day's anchor and its proofs are added and read, never
changed; a record's link to its day goes only with the record."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime

from sqlalchemy import Date, insert, literal, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from songmaker_cli.db.take_evidence_model import (
    EvidenceAnchor,
    EvidenceAnchorProof,
    TakeEvidence,
    TakeEvidenceAnchor,
)

_NEWEST_PROOF_FIRST = (EvidenceAnchorProof.created_at.desc(), EvidenceAnchorProof.id)
"""The order of a day's proofs whose first is its current one."""


def add_take_evidence(
    session: Session,
    *,
    generation_id: str,
    raw_sha256: str,
    master_sha256: str,
    mp3_sha256: str,
    recipe_document: str,
    recipe_sha256: str,
) -> None:
    """Add the record of a take's files and recipe; the caller's transaction commits it."""
    session.add(
        TakeEvidence(
            generation_id=generation_id,
            raw_sha256=raw_sha256,
            master_sha256=master_sha256,
            mp3_sha256=mp3_sha256,
            recipe_document=recipe_document,
            recipe_sha256=recipe_sha256,
        ),
    )
    session.flush()


def latest_take_evidence(session: Session, generation_id: str) -> TakeEvidence | None:
    """The newest record of the take, None for a take written before records existed."""
    return session.scalars(
        select(TakeEvidence)
        .where(TakeEvidence.generation_id == generation_id)
        .order_by(TakeEvidence.created_at.desc(), TakeEvidence.id)
        .limit(1),
    ).first()


def unanchored_evidence(session: Session, *, before: datetime) -> list[TakeEvidence]:
    """Every record created before `before` that no day holds yet, ordered ``(created_at, id)``."""
    return list(
        session.scalars(
            select(TakeEvidence)
            .outerjoin(TakeEvidenceAnchor)
            .where(TakeEvidenceAnchor.evidence_id.is_(None), TakeEvidence.created_at < before)
            .order_by(TakeEvidence.created_at, TakeEvidence.id),
        ),
    )


def record_anchor(
    session: Session, evidence_id: str,
) -> tuple[EvidenceAnchor, EvidenceAnchorProof] | None:
    """The day holding the record with that day's current proof, None while no day holds it."""
    row = session.execute(
        select(EvidenceAnchor, EvidenceAnchorProof)
        .join(TakeEvidenceAnchor, TakeEvidenceAnchor.day == EvidenceAnchor.day)
        .join(EvidenceAnchorProof, EvidenceAnchorProof.day == EvidenceAnchor.day)
        .where(TakeEvidenceAnchor.evidence_id == evidence_id)
        .order_by(*_NEWEST_PROOF_FIRST)
        .limit(1),
    ).first()
    return None if row is None else (row[0], row[1])


def anchored_days(session: Session) -> set[date]:
    return set(session.scalars(select(EvidenceAnchor.day)))


def latest_anchor_proofs(session: Session) -> list[EvidenceAnchorProof]:
    """Each stamped day's current proof, its newest row, oldest day first."""
    return list(
        session.scalars(
            select(EvidenceAnchorProof)
            .ext(distinct_on(EvidenceAnchorProof.day))
            .order_by(EvidenceAnchorProof.day, *_NEWEST_PROOF_FIRST),
        ),
    )


def add_anchor(
    session: Session,
    *,
    day: date,
    root_sha256: str,
    leaf_sha256s: Sequence[str],
    proof: bytes,
    evidence_ids: Sequence[str],
) -> None:
    """Add a day's anchor with its first proof, and link the records of `evidence_ids` that
    still exist to it; the caller's transaction commits them together."""
    session.add(
        EvidenceAnchor(day=day, root_sha256=root_sha256, leaf_sha256s=list(leaf_sha256s)),
    )
    session.add(EvidenceAnchorProof(day=day, proof=proof))
    session.flush()
    session.execute(
        insert(TakeEvidenceAnchor).from_select(
            ["evidence_id", "day"],
            select(TakeEvidence.id, literal(day, Date)).where(TakeEvidence.id.in_(evidence_ids)),
        ),
    )


def add_anchor_proof(session: Session, *, day: date, proof: bytes) -> None:
    """Append a day's upgraded proof; earlier proofs stay."""
    session.add(EvidenceAnchorProof(day=day, proof=proof))
    session.flush()
