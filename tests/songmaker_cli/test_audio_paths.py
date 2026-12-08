"""Which stored or requested audio paths count as lying below the audio folder."""

from __future__ import annotations

from pathlib import Path

import pytest
from support.audio_layouts import AudioLayout

from songmaker_cli.audio_paths import (
    AudioFileNotFoundError,
    AudioPathRejectedError,
    canonical_audio_filename,
    confined_under,
    resolve_audio_path,
)


def test_serving_a_path_answers_only_for_one_below_the_audio_folder(layout: AudioLayout) -> None:
    if layout.is_confined:
        assert resolve_audio_path(layout.audio_dir, layout.requested) == layout.take_file
    else:
        with pytest.raises(AudioPathRejectedError):
            resolve_audio_path(layout.audio_dir, layout.requested)


def test_confined_under_returns_the_resolved_path_only_for_one_below_the_root(
    layout: AudioLayout,
) -> None:
    confined = confined_under(layout.audio_dir, layout.audio_dir / layout.requested)

    assert confined == (layout.take_file if layout.is_confined else None)


def test_storing_a_path_keeps_only_one_below_the_audio_folder(layout: AudioLayout) -> None:
    stored = canonical_audio_filename(layout.audio_dir, layout.requested)

    if layout.is_confined:
        assert stored == layout.stored_name
    else:
        assert stored is None


def test_serving_a_missing_child_is_not_found(tmp_path: Path) -> None:
    audio_dir = tmp_path / "audio"
    audio_dir.mkdir()

    with pytest.raises(AudioFileNotFoundError):
        resolve_audio_path(audio_dir, "u1/missing.mp3")
