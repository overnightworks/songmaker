"""The two model scorers, the library class each constructs and the setting each reads."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from support.fake_library import install_fake_library

from songmaker_cli.scoring import audiobox_aesthetics, text_accuracy
from songmaker_cli.scoring.pipeline import (
    SCORING_AUDIOBOX_CHECKPOINT_SETTING,
    SCORING_WHISPER_MODEL_DIR_SETTING,
    PipelineConfig,
)


@dataclass(frozen=True)
class ModelScorer:
    """One model scorer, the library class it constructs and the setting it reads."""

    setting: str
    library_module: str
    library_class: str
    config_field: str
    score: Callable[..., object]
    make_path: Callable[[Path], Path]

    def config(self, path: Path | None) -> PipelineConfig:
        return PipelineConfig(device="cpu", **{self.config_field: path})

    def stub_library(self, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        stub = install_fake_library(monkeypatch, self.library_module, self.library_class)
        stub.return_value.forward.return_value = [{"CE": 7.5, "CU": 6.0, "PC": 8.0, "PQ": 7.0}]
        stub.return_value.transcribe.return_value = (iter(()), MagicMock(language="en"))
        return stub


def _make_directory(parent: Path) -> Path:
    directory = parent / "whisper"
    directory.mkdir()
    (directory / "tokenizer.json").write_text("{}")
    return directory


def _make_file(parent: Path) -> Path:
    checkpoint = parent / "checkpoint.pt"
    checkpoint.write_bytes(b"weights")
    return checkpoint


WHISPER = ModelScorer(
    setting=SCORING_WHISPER_MODEL_DIR_SETTING,
    library_module="faster_whisper",
    library_class="WhisperModel",
    config_field="whisper_model_dir",
    score=text_accuracy.score_text_accuracy,
    make_path=_make_directory,
)
AUDIOBOX = ModelScorer(
    setting=SCORING_AUDIOBOX_CHECKPOINT_SETTING,
    library_module="audiobox_aesthetics.infer",
    library_class="AesPredictor",
    config_field="audiobox_checkpoint",
    score=audiobox_aesthetics.score_audiobox,
    make_path=_make_file,
)
MODEL_SCORERS = pytest.mark.parametrize(
    "scorer", [WHISPER, AUDIOBOX], ids=["whisper", "audiobox"],
)
