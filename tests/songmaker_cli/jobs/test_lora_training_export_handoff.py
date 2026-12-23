"""The adapter a worker reports is handed over only when it is the training output folder."""

from __future__ import annotations

from pathlib import Path

import pytest

from songmaker_acestep_engine.constants import LOKR_WEIGHTS_FILENAME
from songmaker_cli.audio_paths import USER_LORAS_DIRNAME
from songmaker_cli.constants import USER_LORA_TRAINING_TMP_DIRNAME
from songmaker_cli.jobs.lora_training import (
    TrainLoraTaskResultDTO,
    sanitize_training_error,
    validated_lora_adapter_handoff,
)
from songmaker_cli.messages import message

pytestmark = pytest.mark.integration


USER_ID = "u1"


@pytest.fixture
def audio_dir(tmp_path: Path) -> Path:
    return tmp_path / "audio"


@pytest.fixture
def user_folder(audio_dir: Path) -> Path:
    folder = audio_dir / USER_LORAS_DIRNAME / USER_ID
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def tmp_output(user_folder: Path) -> Path:
    output = user_folder / "L1" / USER_LORA_TRAINING_TMP_DIRNAME / "final"
    output.mkdir(parents=True)
    (output / LOKR_WEIGHTS_FILENAME).write_bytes(b"weights")
    return output


def _handoff(audio_dir: Path, tmp_output: Path, reported: str | Path) -> Path:
    result = TrainLoraTaskResultDTO(mode="sft", adapter_dir=str(reported))
    return validated_lora_adapter_handoff(audio_dir, USER_ID, tmp_output, result)


def test_the_reported_training_output_is_handed_over(
    audio_dir: Path,
    tmp_output: Path,
) -> None:
    assert _handoff(audio_dir, tmp_output, tmp_output) == tmp_output.resolve()


def test_a_training_output_without_its_weights_fails_the_handoff(
    audio_dir: Path,
    tmp_output: Path,
) -> None:
    (tmp_output / LOKR_WEIGHTS_FILENAME).unlink()
    with pytest.raises(RuntimeError):
        _handoff(audio_dir, tmp_output, tmp_output)


def test_another_folder_inside_the_user_folder_fails_the_handoff(
    audio_dir: Path,
    user_folder: Path,
    tmp_output: Path,
) -> None:
    other = user_folder / "L2" / "final"
    other.mkdir(parents=True)
    with pytest.raises(RuntimeError):
        _handoff(audio_dir, tmp_output, other)


def test_the_user_folder_itself_fails_the_handoff(
    audio_dir: Path,
    user_folder: Path,
    tmp_output: Path,
) -> None:
    with pytest.raises(RuntimeError):
        _handoff(audio_dir, tmp_output, user_folder)


def test_a_path_outside_the_user_folder_fails_the_handoff_as_an_internal_error(
    audio_dir: Path,
    tmp_output: Path,
) -> None:
    with pytest.raises(RuntimeError) as failure:
        _handoff(audio_dir, tmp_output, "/etc")
    assert sanitize_training_error(failure.value, "job-1") == message("jobFailure.internal")


def test_a_link_inside_that_leads_out_fails_the_handoff(
    audio_dir: Path,
    user_folder: Path,
    tmp_output: Path,
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    link = user_folder / "L1" / "link"
    link.symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError):
        _handoff(audio_dir, tmp_output, link)


def test_a_missing_training_output_fails_the_handoff(
    audio_dir: Path,
    tmp_output: Path,
) -> None:
    reported = tmp_output
    for child in tmp_output.iterdir():
        child.unlink()
    tmp_output.rmdir()
    with pytest.raises(RuntimeError):
        _handoff(audio_dir, reported, reported)


def test_a_training_output_that_is_a_file_fails_the_handoff(
    audio_dir: Path,
    tmp_output: Path,
) -> None:
    for child in tmp_output.iterdir():
        child.unlink()
    tmp_output.rmdir()
    tmp_output.write_text("not a folder")
    with pytest.raises(RuntimeError):
        _handoff(audio_dir, tmp_output, tmp_output)


def test_a_training_output_that_is_itself_a_link_leading_out_fails_the_handoff(
    audio_dir: Path,
    user_folder: Path,
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    linked_output = user_folder / "L1" / USER_LORA_TRAINING_TMP_DIRNAME
    linked_output.parent.mkdir(parents=True)
    linked_output.symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError):
        _handoff(audio_dir, linked_output, linked_output)
