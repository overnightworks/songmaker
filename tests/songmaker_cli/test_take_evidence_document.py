"""The document a day's root commits to for a record is a persisted format."""

from __future__ import annotations

import hashlib

import pytest

from songmaker_cli.db.take_evidence_model import TakeEvidence
from songmaker_cli.take_evidence import anchored_record_document

pytestmark = pytest.mark.integration


DIGEST = "ab" * 32
EXPECTED_DOCUMENT = (
    '{"generation_id":"take-1","id":"record-1","master_sha256":"%(d)s","mp3_sha256":"%(d)s",'
    '"raw_sha256":"%(d)s","recipe_sha256":"%(d)s"}' % {"d": DIGEST}
)


def _record() -> TakeEvidence:
    return TakeEvidence(
        id="record-1", generation_id="take-1", raw_sha256=DIGEST, master_sha256=DIGEST,
        mp3_sha256=DIGEST, recipe_document="{}", recipe_sha256=DIGEST,
    )


def test_the_anchored_document_of_a_record_is_its_ids_and_digests_in_sorted_key_order() -> None:
    document, _ = anchored_record_document(_record())

    assert document == EXPECTED_DOCUMENT


def test_the_leaf_is_the_sha256_of_the_document() -> None:
    document, leaf = anchored_record_document(_record())

    assert leaf == hashlib.sha256(document.encode()).hexdigest()


def test_the_recipe_document_is_not_part_of_the_leaf() -> None:
    other = _record()
    other.recipe_document = '{"seed":2}'

    assert anchored_record_document(other) == anchored_record_document(_record())
