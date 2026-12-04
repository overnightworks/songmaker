"""Delete the bucket objects of stored files, for callers that must not import the web layer."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING

from songmaker_cli.audio_paths import AudioPathRejectedError, stored_file_key

if TYPE_CHECKING:
    from songmaker_cli.object_store import ObjectStore

log = logging.getLogger(__name__)


def stored_object_keys(relative_path: str, names_of: Callable[[str], Iterable[str]]) -> list[str]:
    """The bucket keys of the files `names_of` names for the path; none when it is refused."""
    try:
        return [stored_file_key(name) for name in names_of(relative_path)]
    except AudioPathRejectedError:
        log.warning("stored_file_object.delete_blocked", extra={"stored_path": relative_path})
        return []


def delete_stored_file_object(store: ObjectStore, relative_path: str) -> None:
    """Remove the object of one stored file, leaving an orphan the log names on a refusal."""
    delete_stored_objects(store, stored_object_keys(relative_path, lambda path: (path,)))


def delete_stored_objects(store: ObjectStore, keys: list[str]) -> None:
    """Remove the keys; one the store refuses, or a store that cannot answer, leaves orphans the
    log names, because the caller has committed its rows first."""
    try:
        refused = store.delete(keys)
    except Exception:
        log.warning("Orphaned objects after delete: %s", keys, exc_info=True)
        return
    if refused:
        log.warning("Orphaned objects after delete: %s", refused)
