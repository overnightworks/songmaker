"""A take's evidence record: SHA-256 of its three files and of its recipe, and the check of both.

The record is written once, in the take's own commit, from the files as they were stored.
Checking recomputes the digests from the files as they are read now. The recipe is the context
the generator was given, kept as a canonical document (sorted keys, UTF-8 JSON) beside its digest,
so the digest's preimage stays with the record and no later change to a joined row alters it.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from songmaker_cli.api_models import EvidencePart, EvidenceStatus
from songmaker_cli.audio_files import read_file_chunks
from songmaker_cli.audio_paths import AudioFileNotFoundError
from songmaker_cli.db.take_evidence_model import TakeEvidence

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
class EvidenceVerdict:
    status: EvidenceStatus
    changed_parts: tuple[EvidencePart, ...] = ()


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
    stored: TakeEvidence | None, read_file: Callable[[EvidencePart], Iterable[bytes]],
) -> EvidenceVerdict:
    """Compare the take's latest record, None for a take without one, with the files `read_file`
    yields now.

    A file that is gone counts as changed; any other read failure propagates, so an unreachable
    store is never answered as a change.
    """
    if stored is None:
        return EvidenceVerdict(EvidenceStatus.UNRECORDED)
    recorded = {
        EvidencePart.RAW: stored.raw_sha256,
        EvidencePart.MASTER: stored.master_sha256,
        EvidencePart.MP3: stored.mp3_sha256,
    }
    changed = [part for part in FILE_PARTS if _file_digest(read_file, part) != recorded[part]]
    if recipe_digest(stored.recipe_document) != stored.recipe_sha256:
        changed.append(EvidencePart.RECIPE)
    status = EvidenceStatus.CHANGED if changed else EvidenceStatus.INTACT
    return EvidenceVerdict(status, tuple(changed))


def _file_digest(
    read_file: Callable[[EvidencePart], Iterable[bytes]], part: EvidencePart,
) -> str | None:
    try:
        return sha256_of(read_file(part))
    except AudioFileNotFoundError:
        return None
