"""The evidence row of a take: the digests of its files and the recipe it was made from."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import ForeignKey, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from songmaker_cli.db.models import GENERATIONS_ID, Base, TZDateTime
from songmaker_cli.timestamps import utcnow

SHA256_HEX_LENGTH = 64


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
