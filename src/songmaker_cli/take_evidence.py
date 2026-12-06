"""A take's evidence record: SHA-256 of its three files and of its recipe, and the check of both.

The record is written once, in the take's own commit, from the files as they were stored.
Checking recomputes the digests from the files as they are read now. The recipe is the context
the generator was given, kept as a canonical document (sorted keys, UTF-8 JSON) beside its digest,
so the digest's preimage stays with the record and no later change to a joined row alters it.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from songmaker_cli.api_models import AnchorState, EvidencePart, EvidenceStatus
from songmaker_cli.audio_files import read_file_chunks
from songmaker_cli.audio_paths import AudioFileNotFoundError
from songmaker_cli.db.take_evidence_model import EvidenceAnchor, EvidenceAnchorProof, TakeEvidence
from songmaker_cli.timestamp_proofs import lowest_bitcoin_height, record_proof

FILE_PARTS: Final = (EvidencePart.RAW, EvidencePart.MASTER, EvidencePart.MP3)
_FILE_SUFFIXES: Final = {
    EvidencePart.RAW: ".raw.wav",
    EvidencePart.MASTER: ".wav",
    EvidencePart.MP3: ".mp3",
}


@dataclass(frozen=True)
class EvidenceRecord:
    raw_sha256: str
    master_sha256: str
    mp3_sha256: str
    recipe_document: str
    recipe_sha256: str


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


def take_file_suffix(part: EvidencePart) -> str:
    return _FILE_SUFFIXES[part]


def stored_stem(mp3_path: str) -> str:
    return mp3_path.removesuffix(take_file_suffix(EvidencePart.MP3))


def sha256_of(chunks: Iterable[bytes]) -> str:
    digest = hashlib.sha256()
    for chunk in chunks:
        digest.update(chunk)
    return digest.hexdigest()


def canonical_document(fields: Mapping[str, object]) -> tuple[str, str]:
    """The canonical document of `fields` (sorted keys, UTF-8 JSON) and its SHA-256."""
    document = json.dumps(fields, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return document, recipe_digest(document)


def anchored_record_document(record: TakeEvidence) -> tuple[str, str]:
    """The document a day's root commits to for `record`, and its SHA-256, the record's leaf.

    The record's random id is the nonce: a sibling digest in a proof reveals nothing about files.
    """
    return canonical_document({
        "id": record.id,
        "generation_id": record.generation_id,
        "raw_sha256": record.raw_sha256,
        "master_sha256": record.master_sha256,
        "mp3_sha256": record.mp3_sha256,
        "recipe_sha256": record.recipe_sha256,
    })


def _take_anchor(
    record: TakeEvidence, anchored: tuple[EvidenceAnchor, EvidenceAnchorProof] | None,
) -> tuple[TakeAnchor, bool]:
    """The record's anchor from the day holding it and that day's current proof, and whether the
    record still reaches that day's root; unanchored without a day.

    A record that no longer reaches its day's root has no document or proof to answer.
    """
    if anchored is None:
        return TakeAnchor(AnchorState.UNANCHORED), True
    day, day_proof = anchored
    document, leaf_sha256 = anchored_record_document(record)
    height = lowest_bitcoin_height(day_proof.proof)
    proof = record_proof(day_proof.proof, day.leaf_sha256s, leaf_sha256)
    anchor = TakeAnchor(
        state=AnchorState.PENDING if height is None else AnchorState.COMPLETE,
        day=day.day.isoformat(),
        calendar_claimed_bitcoin_block_height=height,
    )
    if proof is None:
        return anchor, False
    return replace(
        anchor, record_document=document, proof_base64=base64.b64encode(proof).decode("ascii"),
    ), True


def recipe_digest(document: str) -> str:
    return sha256_of([document.encode()])


def record_take_evidence(
    files: Mapping[EvidencePart, Path], recipe: Mapping[str, object],
) -> EvidenceRecord:
    """The record of the take's files and recipe; a file that cannot be read raises."""
    document, recipe_sha256 = canonical_document(recipe)
    digests = {part: sha256_of(read_file_chunks(files[part])) for part in FILE_PARTS}
    return EvidenceRecord(
        raw_sha256=digests[EvidencePart.RAW],
        master_sha256=digests[EvidencePart.MASTER],
        mp3_sha256=digests[EvidencePart.MP3],
        recipe_document=document,
        recipe_sha256=recipe_sha256,
    )


def check_take(
    stored: TakeEvidence | None,
    anchored: tuple[EvidenceAnchor, EvidenceAnchorProof] | None,
    read_file: Callable[[EvidencePart], Iterable[bytes]],
) -> EvidenceVerdict:
    """Compare the take's latest record, None for a take without one, with the files `read_file`
    yields now, and with the day `anchored` that holds the record, None while no day does.

    A record that no longer reaches its day's root counts as a changed record. A file that is gone
    counts as changed; any other read failure propagates, so an unreachable
    store is never answered as a change.
    """
    if stored is None:
        return EvidenceVerdict(EvidenceStatus.UNRECORDED, (), TakeAnchor(AnchorState.UNANCHORED))
    recorded = {
        EvidencePart.RAW: stored.raw_sha256,
        EvidencePart.MASTER: stored.master_sha256,
        EvidencePart.MP3: stored.mp3_sha256,
    }
    changed = [part for part in FILE_PARTS if _file_digest(read_file, part) != recorded[part]]
    if recipe_digest(stored.recipe_document) != stored.recipe_sha256:
        changed.append(EvidencePart.RECIPE)
    anchor, reaches_its_day = _take_anchor(stored, anchored)
    if not reaches_its_day:
        changed.append(EvidencePart.RECORD)
    status = EvidenceStatus.CHANGED if changed else EvidenceStatus.INTACT
    return EvidenceVerdict(status, tuple(changed), anchor)


def _file_digest(
    read_file: Callable[[EvidencePart], Iterable[bytes]], part: EvidencePart,
) -> str | None:
    try:
        return sha256_of(read_file(part))
    except AudioFileNotFoundError:
        return None
