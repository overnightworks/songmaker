"""A take that is not saved leaves no file, and a take that may be saved loses none."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker
from support.generation_job_world import (
    files_under_audio,
    make_generation_dto,
    post_process_with_stubbed_audio,
    run_generation_with_doubles,
)

from songmaker_audio_engine import write_stereo_wav
from songmaker_audio_engine.errors import MasteringError
from songmaker_cli.db.models import Generation
from songmaker_cli.db.queries.jobs import get_job
from songmaker_cli.jobs.generation import post_process_generation

pytestmark = pytest.mark.integration

SAMPLE_RATE = 48000


def _fetching_takes(tmp_path: Path):
    """A dispatch whose every call hands over one second of a tone as the fetched take."""
    fetched: list[Path] = []

    async def dispatch(**_kwargs):
        path = tmp_path / f"music-take-{len(fetched)}.wav"
        tone = 0.2 * np.sin(2 * np.pi * 220 * np.arange(SAMPLE_RATE) / SAMPLE_RATE)
        write_stereo_wav(str(path), tone, tone.copy(), SAMPLE_RATE)
        fetched.append(path)
        return make_generation_dto(audio_path=str(path))

    return dispatch


def _saved_takes(factory: sessionmaker[Session]) -> list[Generation]:
    with factory() as session:
        return session.query(Generation).filter_by(song_id="s1").all()


def _job_status(factory: sessionmaker[Session]) -> str:
    with factory() as session:
        return get_job(session, "j1").status


def _unreachable_database() -> OperationalError:
    return OperationalError("SELECT", None, ConnectionRefusedError())


def _losing_the_commit_answer(factory: sessionmaker[Session]):
    """Sessions whose commit lands and then raises, as when the connection drops before the answer."""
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
    "failing_step", ["master_audio", "encode_mp3"], ids=["mastering fails", "the encode fails"],
)
def test_a_take_that_fails_after_its_first_file_leaves_no_file_and_no_row(
    failing_step: str, seeded_db, tmp_path: Path,
) -> None:
    files_before = files_under_audio(tmp_path)

    with patch(f"songmaker_cli.generate.{failing_step}", side_effect=MasteringError("gave up")):
        run_generation_with_doubles(
            seeded_db, tmp_path, _fetching_takes(tmp_path), post_process=post_process_generation,
        )

    assert files_under_audio(tmp_path) == files_before
    assert _saved_takes(seeded_db) == []
    assert _job_status(seeded_db) == "failed"


def test_a_take_whose_commit_answer_was_lost_keeps_its_three_files(
    seeded_db, tmp_path: Path,
) -> None:
    files_before = files_under_audio(tmp_path)

    run_generation_with_doubles(
        seeded_db, tmp_path, _fetching_takes(tmp_path),
        post_process=_save_through(_losing_the_commit_answer(seeded_db)),
    )

    [take] = _saved_takes(seeded_db)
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
    assert _job_status(seeded_db) == "failed"


def test_a_saved_take_keeps_its_files_when_the_jobs_next_take_fails(
    seeded_db, tmp_path: Path,
) -> None:
    encoded: list[str] = []

    def encode_only_the_first(_left, _right, mp3_path: str, **_options) -> None:
        if encoded:
            raise MasteringError("gave up")
        Path(mp3_path).write_bytes(b"encoded")
        encoded.append(mp3_path)

    with patch("songmaker_cli.generate.encode_mp3", side_effect=encode_only_the_first):
        run_generation_with_doubles(
            seeded_db, tmp_path, _fetching_takes(tmp_path), count=2,
            post_process=post_process_generation,
        )

    [take] = _saved_takes(seeded_db)
    audio_dir = tmp_path / "audio"
    mp3 = audio_dir / take.mp3_path
    saved_files = {mp3, audio_dir / take.wav_path, mp3.with_suffix(".raw.wav")}
    assert saved_files <= files_under_audio(tmp_path)
    assert _job_status(seeded_db) == "partial"
