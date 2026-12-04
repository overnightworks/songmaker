"""An evidence record for a take whose files are not on disk."""

from __future__ import annotations

from songmaker_cli.take_evidence import EvidenceRecord, canonical_recipe

PLACEHOLDER_DIGEST = "0" * 64


def an_evidence_record(**overrides: str) -> EvidenceRecord:
    """A record with placeholder file digests and a recipe whose digest matches its document."""
    recipe_document, recipe_sha256 = canonical_recipe({"seed": 1})
    fields = {
        "raw_sha256": PLACEHOLDER_DIGEST,
        "master_sha256": PLACEHOLDER_DIGEST,
        "mp3_sha256": PLACEHOLDER_DIGEST,
        "recipe_document": recipe_document,
        "recipe_sha256": recipe_sha256,
    }
    return EvidenceRecord(**{**fields, **overrides})
