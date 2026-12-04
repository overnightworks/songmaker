"""Resolve stored audio paths without exposing the server's filesystem."""

from __future__ import annotations

import logging
from pathlib import Path, PurePosixPath
from typing import Final

log = logging.getLogger(__name__)

USER_LORAS_DIRNAME: Final[str] = "user_loras"
STORED_FILE_KEY_PREFIX: Final = "files/"


class AudioPathRejectedError(Exception):
    """The path escapes the audio root or is not in canonical form."""


class AudioFileNotFoundError(FileNotFoundError):
    """The stored audio file is no longer present on disk."""


def _logged_root_escape() -> AudioPathRejectedError:
    log.warning("audio_path.rejected", extra={"reason": "escapes_root"})
    return AudioPathRejectedError("audio path escapes the audio root")


def _resolved_audio_root(audio_dir: Path) -> Path:
    return audio_dir.resolve()


def confined_under(root: Path, path: Path) -> Path | None:
    """Return ``path`` resolved when it lies strictly below the resolved ``root``.

    The root may itself be a symlink or a mount; a path counts where it resolves.
    The root itself is not below it.
    """
    resolved_root = root.resolve()
    resolved_path = path.resolve()
    if resolved_path == resolved_root or not resolved_path.is_relative_to(resolved_root):
        return None
    return resolved_path


def is_plain_path_component(name: str) -> bool:
    """Whether ``name`` is exactly one ordinary path component.

    Joining anything else onto a directory can leave it: an absolute name replaces the
    directory, and ``.``, ``..``, a slash or a leading ``./`` reach a sibling or a parent.
    """
    return name not in {"", ".", ".."} and "/" not in name


def _lora_owner_relative_root(user_id: str) -> PurePosixPath:
    return PurePosixPath(USER_LORAS_DIRNAME) / user_id


def all_loras_root(audio_dir: Path) -> Path:
    """The directory holding the voice directories of every person."""
    return audio_dir / USER_LORAS_DIRNAME


def lora_owner_root(audio_dir: Path, user_id: str) -> Path:
    """The directory holding every voice of one person."""
    return audio_dir / _lora_owner_relative_root(user_id)


def lora_relative_root(user_id: str, lora_id: str) -> PurePosixPath:
    """One voice's directory relative to the audio root, as its rows store it."""
    return _lora_owner_relative_root(user_id) / lora_id


def lora_root(audio_dir: Path, user_id: str, lora_id: str) -> Path:
    """The directory holding one voice's samples, work directories and adapter."""
    return audio_dir / lora_relative_root(user_id, lora_id)


def _resolved_within_root(audio_dir: Path, filename: str) -> Path | None:
    """Resolve ``filename`` and return it only when it stays below the root."""
    return confined_under(audio_dir, audio_dir / filename)


def require_canonical_audio_filename(filename: str) -> None:
    """Require a canonical relative filename without inspecting the filesystem."""
    audio_path = PurePosixPath(filename)
    if audio_path.is_absolute() or ".." in audio_path.parts:
        raise _logged_root_escape()
    if audio_path.as_posix() != filename:
        log.warning("audio_path.rejected", extra={"reason": "non_canonical"})
        raise AudioPathRejectedError("audio path is not in canonical form")


def stored_file_key(relative_path: str) -> str:
    """The bucket key of a row's stored relative path; refuses a path that is not canonical."""
    require_canonical_audio_filename(relative_path)
    return f"{STORED_FILE_KEY_PREFIX}{relative_path}"


def canonical_audio_filename(audio_dir: Path, filename: str) -> str | None:
    """Return the root-relative canonical filename, or ``None`` if it escapes."""
    audio_path = _resolved_within_root(audio_dir, filename)
    if audio_path is None:
        return None
    return audio_path.relative_to(_resolved_audio_root(audio_dir)).as_posix()


def resolve_audio_path(audio_dir: Path, relative_path: str) -> Path:
    """Return an existing regular audio file constrained to ``audio_dir``."""
    audio_path = _resolved_within_root(audio_dir, relative_path)
    if audio_path is None:
        raise _logged_root_escape()
    if not audio_path.is_file():
        raise AudioFileNotFoundError(relative_path)
    return audio_path


def canonical_audio_path(audio_dir: Path, filename: str) -> Path:
    """Return a canonical audio path constrained to ``audio_dir``."""
    audio_path = _resolved_within_root(audio_dir, filename)
    if audio_path is None:
        raise _logged_root_escape()
    if audio_path.relative_to(_resolved_audio_root(audio_dir)).as_posix() != filename:
        log.warning("audio_path.rejected", extra={"reason": "non_canonical"})
        raise AudioPathRejectedError("audio path is not in canonical form")
    return audio_path

