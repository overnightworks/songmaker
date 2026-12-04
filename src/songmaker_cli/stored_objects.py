"""Delete the bucket objects of stored files, for callers that must not import the web layer."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from enum import StrEnum
from typing import TYPE_CHECKING

from songmaker_cli.audio_paths import AudioPathRejectedError, stored_file_key

if TYPE_CHECKING:
    from songmaker_cli.object_store import ObjectStore

log = logging.getLogger(__name__)


class ObjectRemoval(StrEnum):
    REMOVED = "removed"
    ORPHANED = "orphaned"
    BLOCKED = "blocked"


def stored_object_keys(relative_path: str, names_of: Callable[[str], Iterable[str]]) -> list[str]:
    """The bucket keys of the files `names_of` names for the path; none when it is refused."""
    try:
        return [stored_file_key(name) for name in names_of(relative_path)]
    except AudioPathRejectedError:
        log.warning("stored_file_object.delete_blocked", extra={"stored_path": relative_path})
        return []


def delete_stored_file_object(store: ObjectStore, relative_path: str) -> ObjectRemoval:
    """Remove the object of one stored file, leaving an orphan the log names on a refusal."""
    keys = stored_object_keys(relative_path, lambda path: (path,))
    return delete_stored_objects(store, keys) if keys else ObjectRemoval.BLOCKED


def delete_stored_objects(store: ObjectStore, keys: list[str]) -> ObjectRemoval:
    """Remove the keys; one the store refuses, or a store that cannot answer, leaves orphans the
    log names, because the caller has committed its rows first."""
    try:
        refused = store.delete(keys)
    except Exception:
        _log_orphans(keys, exc_info=True)
        return ObjectRemoval.ORPHANED
    if refused:
        _log_orphans(refused, exc_info=False)
        return ObjectRemoval.ORPHANED
    return ObjectRemoval.REMOVED


def _log_orphans(keys: list[str], *, exc_info: bool) -> None:
    """One line per key, because a line carries only scalar fields; the failure's traceback rides
    on the first line only."""
    for position, key in enumerate(keys):
        log.warning(
            "stored_objects.orphaned",
            extra={"object_key": key},
            exc_info=exc_info and position == 0,
        )
