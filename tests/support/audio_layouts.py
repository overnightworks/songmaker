"""Layouts of an audio folder, each with the take file a path request reaches or misses."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest


@dataclass(frozen=True)
class AudioLayout:
    audio_dir: Path
    requested: str
    take_file: Path
    is_confined: bool
    stored_name: str = "u1/g1.mp3"


def _child_file(tmp_path: Path, requested: str | None = None) -> AudioLayout:
    audio_dir = tmp_path / "audio"
    take_file = audio_dir / "u1" / "g1.mp3"
    take_file.parent.mkdir(parents=True)
    take_file.write_bytes(b"fake")
    return AudioLayout(audio_dir, requested or "u1/g1.mp3", take_file, is_confined=True)


def _root_itself(tmp_path: Path, requested: str) -> AudioLayout:
    layout = _child_file(tmp_path)
    stem_file_of_root = layout.audio_dir / "..mp3"
    stem_file_of_root.write_bytes(b"fake")
    return AudioLayout(layout.audio_dir, requested, stem_file_of_root, is_confined=False)


def _escape(tmp_path: Path) -> AudioLayout:
    layout = _child_file(tmp_path)
    outside = tmp_path / "outside" / "g1.mp3"
    outside.parent.mkdir()
    outside.write_bytes(b"fake")
    return AudioLayout(layout.audio_dir, "../outside/g1.mp3", outside, is_confined=False)


def _link_inside_to_outside(tmp_path: Path) -> AudioLayout:
    layout = _child_file(tmp_path)
    outside = tmp_path / "outside" / "g2.mp3"
    outside.parent.mkdir()
    outside.write_bytes(b"fake")
    (layout.audio_dir / "u1" / "link.mp3").symlink_to(outside)
    return AudioLayout(layout.audio_dir, "u1/link.mp3", outside, is_confined=False)


def _link_inside_to_inside(tmp_path: Path) -> AudioLayout:
    layout = _child_file(tmp_path)
    (layout.audio_dir / "u1" / "link.mp3").symlink_to(layout.take_file)
    return AudioLayout(layout.audio_dir, "u1/link.mp3", layout.take_file, is_confined=True)


def _symlinked_audio_folder(tmp_path: Path) -> AudioLayout:
    layout = _child_file(tmp_path)
    linked_folder = tmp_path / "audio-link"
    linked_folder.symlink_to(layout.audio_dir)
    return AudioLayout(linked_folder, "u1/g1.mp3", layout.take_file, is_confined=True)


LAYOUTS = {
    "child": lambda tmp_path: _child_file(tmp_path),
    "empty-name": lambda tmp_path: _root_itself(tmp_path, ""),
    "dot": lambda tmp_path: _root_itself(tmp_path, "."),
    "dotdot-escape": _escape,
    "link-inside-to-outside": _link_inside_to_outside,
    "link-inside-to-inside": _link_inside_to_inside,
    "symlinked-audio-folder": _symlinked_audio_folder,
}


@pytest.fixture(params=LAYOUTS)
def layout(request: pytest.FixtureRequest, tmp_path: Path) -> AudioLayout:
    return LAYOUTS[request.param](tmp_path)
