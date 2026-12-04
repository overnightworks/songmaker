"""The answer of a take's evidence check: whether its files and recipe still match the record."""

from __future__ import annotations

from enum import StrEnum

from pydantic import BaseModel, ConfigDict


class EvidencePart(StrEnum):
    RAW = "raw"
    MASTER = "master"
    MP3 = "mp3"
    RECIPE = "recipe"


class EvidenceStatus(StrEnum):
    INTACT = "intact"
    CHANGED = "changed"
    UNRECORDED = "unrecorded"


class TakeEvidenceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    status: EvidenceStatus
    changed_parts: list[EvidencePart]

    @classmethod
    def from_orm(cls, verdict: object) -> TakeEvidenceResponse:
        """`verdict` carries a `status` and its `changed_parts`."""
        return cls.model_validate(verdict)
