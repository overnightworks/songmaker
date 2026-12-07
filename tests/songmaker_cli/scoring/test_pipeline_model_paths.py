"""The two model scorers load their weights from the configured path and nowhere else."""

from __future__ import annotations

from pathlib import Path

import pytest
from support.model_scorers import MODEL_SCORERS, WHISPER, ModelScorer


@pytest.fixture(autouse=True)
def _empty_audiobox_predictor_cache(empty_audiobox_predictor_cache: None) -> None:
    return None


@MODEL_SCORERS
def test_scorer_loads_the_model_from_the_configured_path(
    scorer: ModelScorer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = scorer.make_path(tmp_path)

    library = scorer.stub_library(monkeypatch)
    scorer.score(tmp_path / "take.mp3", config=scorer.config(path))

    call = library.call_args
    assert str(path) in [str(argument) for argument in (*call.args, *call.kwargs.values())]


def test_whisper_never_resolves_a_model_through_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = WHISPER.make_path(tmp_path)

    library = WHISPER.stub_library(monkeypatch)
    WHISPER.score(tmp_path / "take.mp3", config=WHISPER.config(path))

    assert library.call_args.kwargs["local_files_only"] is True


@MODEL_SCORERS
def test_scorer_without_a_configured_path_fails_naming_the_setting(
    scorer: ModelScorer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    take = tmp_path / "take.mp3"
    config = scorer.config(None)

    library = scorer.stub_library(monkeypatch)
    with pytest.raises(ValueError, match=scorer.setting):
        scorer.score(take, config=config)

    library.assert_not_called()


@MODEL_SCORERS
def test_scorer_with_a_missing_path_fails_instead_of_asking_the_hub(
    scorer: ModelScorer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    take = tmp_path / "take.mp3"
    config = scorer.config(tmp_path / "absent")

    library = scorer.stub_library(monkeypatch)
    with pytest.raises(FileNotFoundError, match=scorer.setting):
        scorer.score(take, config=config)

    library.assert_not_called()


def test_whisper_directory_without_a_tokenizer_fails_instead_of_asking_the_hub(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()

    take = tmp_path / "take.mp3"
    config = WHISPER.config(incomplete)

    library = WHISPER.stub_library(monkeypatch)
    with pytest.raises(FileNotFoundError, match=WHISPER.setting):
        WHISPER.score(take, config=config)

    library.assert_not_called()
