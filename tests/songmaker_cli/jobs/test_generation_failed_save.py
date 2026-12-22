"""A take that is not saved leaves no file, and a take that may be saved loses none."""

from __future__ import annotations

import logging
from functools import partial
from pathlib import Path

import numpy as np
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from support.ffmpeg_binary import put_ffmpeg_stand_in_on_path
from support.generation_job_world import (
    files_under_audio,
    job_outcome,
    make_generation_dto,
    post_process_with_stubbed_audio,
    run_async,
    run_generation_with_doubles,
    saved_takes,
)
from support.postgres_lock_harness import holding_a_generation_write, race

from songmaker_audio_engine import master_audio, write_stereo_wav
from songmaker_cli.db.models import Generation
from songmaker_cli.errors import GenerationError
from songmaker_cli.jobs.generation import post_process_generation

pytestmark = pytest.mark.integration

SAMPLE_RATE = 48000


def _tone(frames: int) -> np.ndarray:
    return 0.2 * np.sin(2 * np.pi * 220 * np.arange(frames) / SAMPLE_RATE)


def _fetching_takes(tmp_path: Path, *, frames: int = SAMPLE_RATE):
    """A dispatch whose every call hands over ``frames`` of a tone as the fetched take."""
    fetched: list[Path] = []

    async def dispatch(**_kwargs):
        path = tmp_path / f"music-take-{len(fetched)}.wav"
        tone = _tone(frames)
        write_stereo_wav(str(path), tone, tone.copy(), SAMPLE_RATE)
        fetched.append(path)
        return make_generation_dto(audio_path=str(path))

    return dispatch


_ENCODES_ONLY_ONCE = """\
for output; do :; done
[ -e "$0.ran" ] && exit 1
: > "$0.ran"
echo mp3 > "$output"
"""


def _files_of(tmp_path: Path, take: Generation) -> set[Path]:
    """The take's raw WAV, master WAV and MP3."""
    mp3 = tmp_path / "audio" / take.mp3_path
    return {mp3, tmp_path / "audio" / take.wav_path, mp3.with_suffix(".raw.wav")}


def _unreachable_database() -> OperationalError:
    return OperationalError("SELECT", None, ConnectionRefusedError())


def _losing_the_commit_answer(factory: sessionmaker[Session]):
    """Sessions whose commit lands and then raises, as when the connection drops mid-answer."""
    def open_session() -> Session:
        session = factory()
        commit = session.commit

        def commit_then_lose_the_answer() -> None:
            commit()
            raise _unreachable_database()

        session.commit = commit_then_lose_the_answer
        return session

    return open_session


def _never_answering() -> Session:
    raise _unreachable_database()


def _save_through(db_factory):
    """The real post-processing of stubbed audio, reaching the database through ``db_factory``."""
    def post_process(**kwargs):
        return post_process_with_stubbed_audio(
            on_outputs_written=lambda _written: None, **(kwargs | {"db_factory": db_factory}),
        )

    return post_process


@pytest.mark.parametrize(
    ("frames", "ffmpeg_script"),
    [(0, None), (SAMPLE_RATE, "exit 1")],
    ids=["mastering fails", "the encode fails"],
)
def test_a_take_that_fails_after_its_first_file_leaves_no_file_and_no_row(
    frames: int, ffmpeg_script: str | None, seeded_db, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if ffmpeg_script is not None:
        put_ffmpeg_stand_in_on_path(tmp_path, monkeypatch, ffmpeg_script)
    files_before = files_under_audio(tmp_path)

    run_generation_with_doubles(
        seeded_db, tmp_path, _fetching_takes(tmp_path, frames=frames),
        post_process=post_process_generation,
    )

    assert files_under_audio(tmp_path) == files_before
    assert saved_takes(seeded_db) == []
    assert job_outcome(seeded_db)[0] == "failed"


def test_a_take_whose_commit_answer_was_lost_keeps_its_three_files(
    seeded_db, tmp_path: Path,
) -> None:
    files_before = files_under_audio(tmp_path)

    run_generation_with_doubles(
        seeded_db, tmp_path, _fetching_takes(tmp_path),
        post_process=_save_through(_losing_the_commit_answer(seeded_db)),
    )

    [take] = saved_takes(seeded_db)
    audio_dir = tmp_path / "audio"
    assert {audio_dir / take.mp3_path, audio_dir / take.wav_path} < files_under_audio(tmp_path)
    assert len(files_under_audio(tmp_path) - files_before) == 3


def test_a_take_whose_check_the_database_cannot_answer_keeps_its_files_and_says_so(
    seeded_db, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    files_before = files_under_audio(tmp_path)

    with caplog.at_level(logging.ERROR):
        run_generation_with_doubles(
            seeded_db, tmp_path, _fetching_takes(tmp_path),
            post_process=_save_through(_never_answering),
        )

    assert len(files_under_audio(tmp_path) - files_before) == 3
    assert "unsaved_take.check_failed" in [record.getMessage() for record in caplog.records]
    assert job_outcome(seeded_db)[0] == "failed"


def test_a_saved_take_keeps_its_files_when_the_jobs_next_take_fails(
    seeded_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    put_ffmpeg_stand_in_on_path(tmp_path, monkeypatch, _ENCODES_ONLY_ONCE)

    run_generation_with_doubles(
        seeded_db, tmp_path, _fetching_takes(tmp_path), count=2,
        post_process=post_process_generation,
    )

    [take] = saved_takes(seeded_db)
    assert _files_of(tmp_path, take) <= files_under_audio(tmp_path)
    assert job_outcome(seeded_db)[0] == "partial"


def test_a_clean_up_waits_for_the_save_still_committing_and_keeps_its_files(
    seeded_db, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    put_ffmpeg_stand_in_on_path(tmp_path, monkeypatch, _ENCODES_ONLY_ONCE)
    fetch = _fetching_takes(tmp_path)
    saves: list[dict] = []

    def save_and_remember(**kwargs):
        saves.append(kwargs)
        return post_process_generation(**kwargs)

    def fail_the_same_take_again() -> None:
        [first_save] = saves
        fetched_again = run_async(fetch()).audio_path
        with pytest.raises(GenerationError):
            post_process_generation(**first_save | {"worker_audio_path": fetched_again})

    # A process compiles its mastering code on the first call, which can outlast the race's wait.
    master_audio(_tone(SAMPLE_RATE), _tone(SAMPLE_RATE), SAMPLE_RATE)

    race(
        seeded_db,
        partial(
            run_generation_with_doubles, seeded_db, tmp_path, fetch,
            post_process=save_and_remember,
        ),
        fail_the_same_take_again,
        holding_a_generation_write(),
    )

    [take] = saved_takes(seeded_db)
    assert _files_of(tmp_path, take) <= files_under_audio(tmp_path)
