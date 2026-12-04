"""Take evidence queries: a record is added and read, never changed."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from songmaker_cli.db.take_evidence_model import TakeEvidence


def add_take_evidence(
    session: Session,
    *,
    generation_id: str,
    raw_sha256: str,
    master_sha256: str,
    mp3_sha256: str,
    recipe_document: str,
    recipe_sha256: str,
) -> TakeEvidence:
    """Add the record of a take's files and recipe; the caller's transaction commits it."""
    evidence = TakeEvidence(
        generation_id=generation_id,
        raw_sha256=raw_sha256,
        master_sha256=master_sha256,
        mp3_sha256=mp3_sha256,
        recipe_document=recipe_document,
        recipe_sha256=recipe_sha256,
    )
    session.add(evidence)
    session.flush()
    return evidence


def latest_take_evidence(session: Session, generation_id: str) -> TakeEvidence | None:
    """The newest record of the take, None for a take written before records existed."""
    return session.scalars(
        select(TakeEvidence)
        .where(TakeEvidence.generation_id == generation_id)
        .order_by(TakeEvidence.created_at.desc(), TakeEvidence.id)
        .limit(1),
    ).first()
