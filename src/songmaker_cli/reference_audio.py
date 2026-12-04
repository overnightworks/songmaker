"""Owner-scoped reference-audio path resolution."""

from __future__ import annotations

import hashlib
import logging
import os
import stat
import uuid
from collections.abc import Collection
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Final

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from songmaker_cli.audio_files import read_audio_duration
from songmaker_cli.audio_paths import is_plain_path_component
from songmaker_cli.constants import REFERENCE_AUDIO_DIR, REFERENCE_AUDIO_EXTENSIONS
from songmaker_cli.db.advisory_locks import lock_until_transaction_ends
from songmaker_cli.db.models import ReferenceRecording
from songmaker_cli.db.queries.auth import get_user, list_user_ids
from songmaker_cli.db.queries.reference_recordings import (
    CountdownPublication,
    CountdownRowUnusable,
    StampedReference,
    clear_stamps_on_used_or_kept,
    create_reference_recording,
    delete_reference_recording,
    get_countdown_publication,
    get_owned_reference_recording,
    list_stamped_unkept_references,
    list_unstamped_unkept_reference_ids,
    mark_newly_unused,
    owned_reference_storage_paths,
    owner_reference_usage,
    reference_link_counts,
)
from songmaker_cli.settings import Settings
from songmaker_cli.timestamps import aware_timestamp

REFERENCE_AUDIO_NOT_OWNED_DETAIL: Final = "reference audio path is not owned"


def reference_deletes_at(
    unused_since: datetime | None,
    published: datetime | None,
    now: datetime,
    days: int,
    hour: int,
) -> datetime | None:
    """The first daily run at or after the countdown's end; None without a stamp (kept or in use).

    The end is the later of the stamp and the publication (``now`` until published) plus ``days``.
    """
    if unused_since is None:
        return None
    counted = max(aware_timestamp(unused_since), published or now) + timedelta(days=days)
    counted = counted.astimezone(timezone.utc)
    run = counted.replace(hour=hour, minute=0, second=0, microsecond=0)
    return run if run >= counted else run + timedelta(days=1)


class ReferenceAudioRejected(ValueError):
    pass


def owner_reference_audio_root(audio_dir: Path, user_id: str) -> Path:
    return audio_dir / user_id / REFERENCE_AUDIO_DIR


def resolve_owned_reference_audio(
    audio_dir: Path,
    user_id: str,
    stored_relative: str,
) -> Path:
    if not is_owner_storage_path(user_id, stored_relative):
        raise ReferenceAudioRejected(REFERENCE_AUDIO_NOT_OWNED_DETAIL)
    root = owner_reference_audio_root(audio_dir, user_id).resolve()
    raw = audio_dir / stored_relative
    if raw.is_symlink():
        raise ReferenceAudioRejected(REFERENCE_AUDIO_NOT_OWNED_DETAIL)
    candidate = raw.resolve()
    if not candidate.is_relative_to(root):
        raise ReferenceAudioRejected(REFERENCE_AUDIO_NOT_OWNED_DETAIL)
    if not candidate.is_file():
        raise ReferenceAudioRejected(REFERENCE_AUDIO_NOT_OWNED_DETAIL)
    if candidate.suffix.lower() not in REFERENCE_AUDIO_EXTENSIONS:
        raise ReferenceAudioRejected(REFERENCE_AUDIO_NOT_OWNED_DETAIL)
    return candidate


def resolve_linked_reference_audio(
    factory: sessionmaker[Session],
    audio_dir: Path,
    user_id: str,
    reference_recording_id: str | None,
) -> str:
    """The absolute file behind a version's link, or "" for none.

    The job user's own row is required: a missing or foreign row is rejected.
    """
    if reference_recording_id is None:
        return ""
    with factory() as session:
        recording = get_owned_reference_recording(session, user_id, reference_recording_id)
        if recording is None:
            raise ReferenceAudioRejected(REFERENCE_AUDIO_NOT_OWNED_DETAIL)
        storage_path = recording.storage_path
    return str(resolve_owned_reference_audio(audio_dir, user_id, storage_path))


REFERENCE_AUDIO_QUOTA_DETAIL: Final = "Reference audio storage limit reached."
REFERENCE_AUDIO_STORAGE_DETAIL: Final = "Reference audio storage could not be checked."
_REFERENCE_LOCK_NAMESPACE: Final = "songmaker.reference-audio:"
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class StoredReference:
    id: str
    storage_path: str


class ReferenceAudioQuotaExceeded(ValueError):
    pass


class StorageFailure(StrEnum):
    """Why reference storage was refused or failed, as the closed `reason` of its log lines."""

    MISSING_OWNER = "missing_owner"
    SYMLINK_ANCESTOR = "symlink_ancestor"
    NON_DIRECTORY_ANCESTOR = "non_directory_ancestor"
    INVALID_OWNER = "invalid_owner"
    NON_CONFORMING_ROW_PATH = "non_conforming_row_path"
    OWNER_DIRECTORY = "owner_directory"
    UPLOAD_FILE = "upload_file"
    DATABASE = "database"


class ReferenceAudioStorageError(OSError):
    """Raised with a `StorageFailure` for a refusal, or with the storage detail around a cause."""

    @property
    def reason(self) -> StorageFailure | None:
        [first, *_] = self.args
        return first if isinstance(first, StorageFailure) else None


def _storage_reason(exc: Exception, step: StorageFailure) -> StorageFailure:
    """The refusal an error carries, else the database for a SQL error, else the failing step."""
    if isinstance(exc, ReferenceAudioStorageError) and exc.reason is not None:
        return exc.reason
    return StorageFailure.DATABASE if isinstance(exc, SQLAlchemyError) else step


def _log_storage_refusal(user_id: str, exc: Exception, step: StorageFailure) -> None:
    """Logs the user id, reason and error kind; the error text and traceback can carry paths."""
    log.error(
        "reference_audio_storage.refused",
        extra={
            "sub": user_id,
            "reason": _storage_reason(exc, step),
            "error_type": type(exc).__name__,
        },
    )


def _lock_reference_owner(session: Session, user_id: str) -> None:
    """Serializes one owner's reference work: upload admission and remnant reconciliation.

    The lock lasts until the caller commits or rolls back.
    """
    digest = hashlib.sha256((_REFERENCE_LOCK_NAMESPACE + user_id).encode()).digest()
    lock_id = int.from_bytes(digest[:8], "big", signed=True)
    lock_until_transaction_ends(session, lock_id)
    if get_user(session, user_id) is None:
        raise ReferenceAudioStorageError(StorageFailure.MISSING_OWNER)


def _open_component(stack: ExitStack, parent: int, part: str, *, create: bool) -> int:
    """Opens one directory below ``parent`` without following a symlink."""
    if create:
        with suppress(FileExistsError):
            os.mkdir(part, dir_fd=parent)
    try:
        descriptor = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    except FileNotFoundError:
        raise
    except OSError:
        mode = os.stat(part, dir_fd=parent, follow_symlinks=False).st_mode
        if stat.S_ISDIR(mode):
            raise
        reason = StorageFailure.NON_DIRECTORY_ANCESTOR
        if stat.S_ISLNK(mode):
            reason = StorageFailure.SYMLINK_ANCESTOR
        raise ReferenceAudioStorageError(reason) from None
    stack.callback(os.close, descriptor)
    return descriptor


def _walk_reference_directory(
    stack: ExitStack, audio_dir: Path, user_id: str, *, create: bool,
) -> int:
    if not is_plain_path_component(user_id):
        raise ReferenceAudioStorageError(StorageFailure.INVALID_OWNER)
    root = owner_reference_audio_root(audio_dir.absolute(), user_id)
    descriptor = os.open(root.anchor, os.O_RDONLY | os.O_DIRECTORY)
    stack.callback(os.close, descriptor)
    for part in root.parts[1:]:
        descriptor = _open_component(stack, descriptor, part, create=create)
    return descriptor


def _reference_directory(stack: ExitStack, audio_dir: Path, user_id: str) -> int:
    return _walk_reference_directory(stack, audio_dir, user_id, create=True)


def _existing_reference_directory(stack: ExitStack, audio_dir: Path, user_id: str) -> int | None:
    try:
        return _walk_reference_directory(stack, audio_dir, user_id, create=False)
    except FileNotFoundError:
        return None


def _remove_unrecorded_file(directory: int, name: str, user_id: str) -> None:
    """Best effort: a file that stays is a remnant, which counts nowhere until the daily run."""
    failure_kind = None
    try:
        os.unlink(name, dir_fd=directory)
    except OSError as exc:
        failure_kind = type(exc).__name__
    if failure_kind is not None:
        log.error(
            "reference_audio_remnant.kept",
            extra={"sub": user_id, "error_type": failure_kind},
        )


def _storage_path(user_id: str, name: str) -> str:
    return str(Path(user_id) / REFERENCE_AUDIO_DIR / name)


def _write_reference(directory: int, name: str, content: bytes, user_id: str) -> None:
    descriptor = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory,
    )
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(content)
    except BaseException:
        _remove_unrecorded_file(directory, name, user_id)
        raise


def _record_reference(
    session: Session,
    directory: int,
    audio_dir: Path,
    user_id: str,
    name: str,
    original_filename: str,
    size_bytes: int,
) -> StoredReference:
    """Insert the row for the file just written; a failure before the commit removes the file."""
    storage_path = _storage_path(user_id, name)
    try:
        recording = create_reference_recording(
            session,
            user_id=user_id,
            storage_path=storage_path,
            original_filename=original_filename,
            size_bytes=size_bytes,
            duration_sec=read_audio_duration(audio_dir / storage_path),
        )
    except BaseException:
        _remove_unrecorded_file(directory, name, user_id)
        raise
    try:
        session.commit()
    except BaseException as exc:
        # The commit may have succeeded with its confirmation lost: keep the file.
        _log_commit_failure(user_id, exc)
        raise
    log.info(
        "reference_audio.stored",
        extra={"sub": user_id, "reference_id": recording.id, "size_bytes": size_bytes},
    )
    return StoredReference(id=recording.id, storage_path=storage_path)


def _log_commit_failure(user_id: str, failure: BaseException) -> None:
    """Log the user and the error kind only: the message and traceback can carry paths."""
    log.error(
        "reference_audio_commit.failed",
        extra={"sub": user_id, "error_type": type(failure).__name__},
    )


def commit_unused_stamps(session: Session, candidates: Collection[str]) -> int:
    """Stamp the candidates that lost their last link, in a transaction of their own.

    Call after the detaching site's commit. A failure is logged with counts and error kind
    only; the SQLAlchemy failure is not re-raised: the caller's answer and file removal stand.
    Returns how many rows were stamped, 0 after a failure.
    """
    if not candidates:
        return 0
    try:
        stamped = mark_newly_unused(session, candidates)
        session.commit()
    except SQLAlchemyError as failure:
        session.rollback()
        log.error(  # NOSONAR(S8572) A traceback would name the path.
            "reference_stamps.failed",
            extra={"candidate_count": len(candidates), "error_type": type(failure).__name__},
        )
        return 0
    log.info(
        "reference_stamps.applied",
        extra={"stamped_count": stamped, "candidate_count": len(candidates)},
    )
    return stamped


@dataclass(frozen=True)
class ReconciledStamps:
    stamped: int = 0
    cleared: int = 0


def _log_reconciliation_failure(reason: str, failure: SQLAlchemyError) -> None:
    """Log the failed half and the error kind only: a traceback would name the path."""
    log.error(  # NOSONAR(S8572) A traceback would name the path.
        "reference_stamps_reconciliation.failed",
        extra={"reason": reason, "error_type": type(failure).__name__},
    )


def _clear_used_or_kept_stamps(factory: sessionmaker[Session]) -> int:
    """The clear half in a transaction of its own; a failure is logged and counts as 0."""
    try:
        with factory() as session:
            cleared = clear_stamps_on_used_or_kept(session)
            session.commit()
    except SQLAlchemyError as failure:
        _log_reconciliation_failure("clear_stamps", failure)
        return 0
    return cleared


def _stamp_unstamped_unkept(factory: sessionmaker[Session]) -> int:
    """The stamp half; the commit wrapper owns its transaction and its counted failure log.

    A failure of the listing itself names no count: none is known.
    """
    with factory() as session:
        try:
            candidates = list_unstamped_unkept_reference_ids(session)
        except SQLAlchemyError as failure:
            _log_reconciliation_failure("list_stamp_candidates", failure)
            return 0
        return commit_unused_stamps(session, candidates)


def reconcile_unused_stamps(factory: sessionmaker[Session]) -> ReconciledStamps:
    """Clear the stamps of kept or linked rows, then stamp the unlinked, unkept rows without one.

    Each half locks only reference rows in id order, in its own transaction; a failed half is
    logged with its error kind and leaves the other half running. A row stamped here is stamped
    late, never early.
    """
    cleared = _clear_used_or_kept_stamps(factory)
    stamped = _stamp_unstamped_unkept(factory)
    log.info(
        "reference_stamps.reconciled",
        extra={"stamped_count": stamped, "cleared_count": cleared},
    )
    return ReconciledStamps(stamped=stamped, cleared=cleared)


def store_reference_audio(
    factory: sessionmaker[Session],
    audio_dir: Path,
    user_id: str,
    extension: str,
    content: bytes,
    settings: Settings,
    original_filename: str,
) -> StoredReference:
    """Own the session and lock from the row count through the commit of the new row."""
    with factory() as session:
        step = StorageFailure.OWNER_DIRECTORY
        try:
            _lock_reference_owner(session, user_id)
            with ExitStack() as stack:
                directory = _reference_directory(stack, audio_dir, user_id)
                usage = owner_reference_usage(session, user_id)
                if (
                    usage.files + 1 > settings.reference_audio_quota_files
                    or usage.bytes + len(content) > settings.reference_audio_quota_bytes
                ):
                    raise ReferenceAudioQuotaExceeded(REFERENCE_AUDIO_QUOTA_DETAIL)
                name = f"{uuid.uuid4()}{extension}"
                step = StorageFailure.UPLOAD_FILE
                _write_reference(directory, name, content, user_id)
                return _record_reference(
                    session, directory, audio_dir, user_id, name, original_filename, len(content),
                )
        except (OSError, SQLAlchemyError) as exc:
            _log_storage_refusal(user_id, exc, step)
            raise ReferenceAudioStorageError(REFERENCE_AUDIO_STORAGE_DETAIL) from exc


@dataclass(frozen=True)
class RemnantReport:
    removed: int = 0
    refused: int = 0
    failed_owners: int = 0

    def __add__(self, other: RemnantReport) -> RemnantReport:
        return RemnantReport(
            self.removed + other.removed,
            self.refused + other.refused,
            self.failed_owners + other.failed_owners,
        )


def is_owner_storage_path(user_id: str, storage_path: str) -> bool:
    """True for exactly ``{user}/refs/{one name}``, the only path an upload ever stores."""
    parts = PurePosixPath(storage_path).parts
    return (
        len(parts) == 3 and parts[2] != ".." and _storage_path(user_id, parts[2]) == storage_path
    )


class RemovalOutcome(StrEnum):
    REMOVED = "removed"
    ALREADY_GONE = "already_gone"
    FAILED = "failed"


def remove_reference_file(
    audio_dir: Path, user_id: str, storage_path: str,
) -> RemovalOutcome:
    """Unlink the owner's file through the ``O_NOFOLLOW`` walk, by descriptor.

    A symlinked ancestor, an invalid owner and any other ``OSError`` are ``FAILED``; the
    daily reconciliation removes what stays. The object in the bucket is the web route's to
    delete, through ``delete_stored_file_object``.
    """
    if not is_owner_storage_path(user_id, storage_path):
        return RemovalOutcome.FAILED
    try:
        with ExitStack() as stack:
            directory = _walk_reference_directory(stack, audio_dir, user_id, create=False)
            os.unlink(PurePosixPath(storage_path).name, dir_fd=directory)
    except FileNotFoundError:
        return RemovalOutcome.ALREADY_GONE
    except OSError:
        return RemovalOutcome.FAILED
    return RemovalOutcome.REMOVED


def _remove_if_remnant(
    directory: int, user_id: str, name: str, named_paths: set[str],
) -> RemnantReport:
    try:
        mode = os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode
        if not stat.S_ISREG(mode):
            return RemnantReport(refused=1)
        if _storage_path(user_id, name) in named_paths:
            return RemnantReport()
        os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        return RemnantReport()
    return RemnantReport(removed=1)


def _remove_owner_remnants(session: Session, audio_dir: Path, user_id: str) -> RemnantReport:
    named_paths = owned_reference_storage_paths(session, user_id)
    if not all(is_owner_storage_path(user_id, path) for path in named_paths):
        raise ReferenceAudioStorageError(StorageFailure.NON_CONFORMING_ROW_PATH)
    report = RemnantReport()
    with ExitStack() as stack:
        directory = _existing_reference_directory(stack, audio_dir, user_id)
        if directory is None:
            return report
        try:
            for name in os.listdir(directory):
                report += _remove_if_remnant(directory, user_id, name, named_paths)
        except OSError as exc:
            _log_owner_failure(user_id, exc)
            return report + RemnantReport(failed_owners=1)
    return report


def _log_owner_failure(user_id: str, exc: Exception) -> None:
    log.error(
        "reference_audio_reconciliation.failed",
        extra={
            "sub": user_id,
            "reason": _storage_reason(exc, StorageFailure.OWNER_DIRECTORY),
            "error_type": type(exc).__name__,
        },
    )


def _reconcile_owner(
    factory: sessionmaker[Session], audio_dir: Path, user_id: str,
) -> RemnantReport:
    """Holds the owner lock from the membership read through the last unlink."""
    try:
        with factory() as session:
            _lock_reference_owner(session, user_id)
            report = _remove_owner_remnants(session, audio_dir, user_id)
            session.commit()
    except (OSError, SQLAlchemyError) as exc:
        _log_owner_failure(user_id, exc)
        return RemnantReport(failed_owners=1)
    if report.refused:
        log.warning(
            "reference_audio_entries.refused",
            extra={"sub": user_id, "refused_count": report.refused},
        )
    return report


def reconcile_reference_remnants(factory: sessionmaker[Session], audio_dir: Path) -> RemnantReport:
    """Removes every regular file under an owner's refs directory that no row of the owner names.

    One owner's failure is logged and leaves the other owners running; a failure to list the
    owners ends the run.
    """
    with factory() as session:
        user_ids = list_user_ids(session)
    report = RemnantReport()
    for user_id in user_ids:
        report += _reconcile_owner(factory, audio_dir, user_id)
    log.info(
        "reference_audio_remnants.reconciled",
        extra={
            "removed_count": report.removed,
            "refused_count": report.refused,
            "failed_owner_count": report.failed_owners,
        },
    )
    return report


@dataclass(frozen=True)
class AnnouncedDeletionReport:
    deleted: int = 0
    skipped: int = 0
    failed: int = 0
    files_not_removed: int = 0

    def __add__(self, other: AnnouncedDeletionReport) -> AnnouncedDeletionReport:
        return AnnouncedDeletionReport(
            self.deleted + other.deleted,
            self.skipped + other.skipped,
            self.failed + other.failed,
            self.files_not_removed + other.files_not_removed,
        )


_SKIPPED = AnnouncedDeletionReport(skipped=1)
_FAILED = AnnouncedDeletionReport(failed=1)


def _log_deletion_failure(reference: StampedReference, failure: SQLAlchemyError) -> None:
    """Log the row's ids and the error kind only: the driver's message can name the file."""
    log.error(  # NOSONAR(S8572) The driver's message can name the file.
        "announced_reference_deletion.failed",
        extra={
            "reference_id": reference.id,
            "sub": reference.user_id,
            "error_type": type(failure).__name__,
        },
    )


def _is_due_and_unused(
    session: Session, reference: StampedReference, publication: CountdownPublication,
    now: datetime, days: int, hour: int,
) -> ReferenceRecording | None:
    """The locked row when it is still unkept, stamped, unlinked and past its announced date.

    Every fact is read again under the row lock by fresh statements; the publication must read
    as it did when the run listed. A publication that has become unusable raises.
    """
    recording = get_owned_reference_recording(
        session, reference.user_id, reference.id, lock=True,
    )
    if recording is None or recording.is_kept or recording.unused_since is None:
        return None
    if not reference_link_counts(session, [recording.id])[recording.id].is_unlinked:
        return None
    if get_countdown_publication(session) != publication:
        return None
    due = reference_deletes_at(recording.unused_since, publication.published, now, days, hour)
    return recording if due is not None and due <= now else None


def _delete_if_announced(
    factory: sessionmaker[Session], audio_dir: Path, reference: StampedReference,
    publication: CountdownPublication, now: datetime, days: int, hour: int,
) -> AnnouncedDeletionReport:
    """One row in one transaction: re-check under its lock, delete, commit, then unlink."""
    try:
        with factory() as session:
            recording = _is_due_and_unused(session, reference, publication, now, days, hour)
            if recording is None:
                return _SKIPPED
            if not is_owner_storage_path(reference.user_id, recording.storage_path):
                log.error(
                    "reference.kept",
                    extra={
                        "reference_id": reference.id,
                        "sub": reference.user_id,
                        "reason": "corrupt_path",
                    },
                )
                return _FAILED
            try:
                storage_path = delete_reference_recording(session, recording)
            except IntegrityError:
                session.rollback()
                log.info(
                    "reference.kept",
                    extra={
                        "reference_id": reference.id,
                        "sub": reference.user_id,
                        "reason": "in_use",
                    },
                )
                return _SKIPPED
            session.commit()
    except SQLAlchemyError as failure:
        _log_deletion_failure(reference, failure)
        return _FAILED
    outcome = remove_reference_file(audio_dir, reference.user_id, storage_path)
    log.log(
        logging.WARNING if outcome is RemovalOutcome.FAILED else logging.INFO,
        "announced_reference.deleted",
        extra={
            "reference_id": reference.id,
            "sub": reference.user_id,
            "file_outcome": outcome.value,
        },
    )
    return AnnouncedDeletionReport(
        deleted=1, files_not_removed=int(outcome is RemovalOutcome.FAILED),
    )


def _publication_and_candidates(
    factory: sessionmaker[Session],
) -> tuple[CountdownPublication, list[StampedReference]] | None:
    """Both in one session; None, after an ERROR log, when either cannot be read."""
    try:
        with factory() as session:
            return get_countdown_publication(session), list_stamped_unkept_references(session)
    except CountdownRowUnusable:
        return None
    except SQLAlchemyError as failure:
        log.error(  # NOSONAR(S8572) The driver's message can name the file.
            "announced_reference_candidates.list_failed",
            extra={"error_type": type(failure).__name__},
        )
        return None


def delete_announced_references(
    factory: sessionmaker[Session], audio_dir: Path, *, days: int, hour: int, now: datetime,
) -> AnnouncedDeletionReport:
    """Delete each stamped, unkept, unlinked row whose announced date has passed, row before file.

    Nothing goes without a published countdown: an unusable publication row or a failed
    listing ends the run at ERROR, and a countdown no page has shown ends it at INFO. A row
    that fails its own transaction is logged and counted, and the others run on. A
    publication that turns unusable mid-run ends it with the report so far.
    """
    listed = _publication_and_candidates(factory)
    if listed is None:
        return AnnouncedDeletionReport()
    publication, candidates = listed
    if publication.published is None:
        log.info(
            "announced_reference_deletion.skipped", extra={"reason": "countdown_not_shown"},
        )
        return AnnouncedDeletionReport()
    report = AnnouncedDeletionReport()
    for reference in candidates:
        try:
            report += _delete_if_announced(
                factory, audio_dir, reference, publication, now, days, hour,
            )
        except CountdownRowUnusable:
            break
    log.info(
        "announced_reference_deletion.completed",
        extra={
            "deleted_count": report.deleted,
            "skipped_count": report.skipped,
            "failed_count": report.failed,
            "files_not_removed_count": report.files_not_removed,
        },
    )
    return report
