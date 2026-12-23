"""Scoring persistence — a scorer only overwrites what it actually produced."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from support.job_owner import an_owner
from support.log_fields import logged_field_values

from songmaker_cli.db.models import Album, Generation, Job, Score, Song, User, Version
from songmaker_cli.db.queries.generations import save_scores
from songmaker_cli.jobs import run_scoring_job
from songmaker_cli.scoring.models import (
    ScorerOutcome,
    ScorerRun,
    SilenceScore,
    SongScores,
    TextAccuracyScore,
)
from songmaker_cli.whisper_cues import WhisperCue

pytestmark = pytest.mark.integration


JOB_ID = "job-score"
GENERATION_ID = "gen-1"

STORED_SCORES: dict[str, object] = {
    "text_accuracy": 88.0,
    "detected_language": "de",
    "silence_gaps": 3,
    "silence_longest": 4.0,
    "lyrical_coherence": 7,
    "lyrical_summary": "coherent enough",
}


FRESH_SILENCE = SilenceScore(
    longest_gap_seconds=0.0, gap_count=0,
)


def _text_accuracy(detected_language: str | None = None) -> TextAccuracyScore:
    return TextAccuracyScore(
        similarity_ratio=0.5,
        intended_line_texts=("hello",),
        transcribed_line_texts=("hello",),
        detected_language=detected_language,
    )


def _run(scorer: str, outcome: ScorerOutcome) -> ScorerRun:
    return ScorerRun(scorer=scorer, outcome=outcome, detail="")


@pytest.fixture
def scored_generation(tmp_path: Path, pg_factory):
    """A generation that already carries a full set of stored scores."""
    factory = pg_factory
    with factory() as session:
        session.add(User(id="u1", username="user1", role="user"))
        session.flush()
        session.add(Album(id="a1", title="Album", artist="Band", created_by="u1"))
        session.add(Song(id="s1", title="Song", album_id="a1", track_number=1))
        session.add(Version(
            id="v1", song_id="s1", version_number=1,
            lyrics="Hello world", prompt="rock", bpm=120,
        ))
        session.add(Generation(
            id=GENERATION_ID, song_id="s1", version_id="v1", generation_number=1,
            mp3_path="user1/gen-1.mp3", seed=1,
        ))
        session.add(Score(
            generation_id=GENERATION_ID, scorer="batch", value=dict(STORED_SCORES),
        ))
        session.add(Job(id=JOB_ID, type="score", status="queued", user_id="u1"))
        session.commit()

    mp3 = tmp_path / "audio" / "user1" / "gen-1.mp3"
    mp3.parent.mkdir(parents=True)
    mp3.write_bytes(b"fake-mp3")
    return factory


def _score(db_factory, result: SongScores, audio_dir: Path) -> dict[str, object]:
    with patch(
        "songmaker_cli.jobs.get_scorer_process",
        return_value=MagicMock(score=MagicMock(return_value=result)),
    ):
        run_scoring_job(
            JOB_ID, GENERATION_ID, None, db_factory=db_factory, audio_dir=audio_dir,
            owner=an_owner("o1"),
        )

    with db_factory() as session:
        stored = (
            session.query(Score)
            .filter_by(generation_id=GENERATION_ID, scorer="batch")
            .one()
        )
        return dict(stored.value)


@pytest.mark.parametrize(
    "outcome",
    [ScorerOutcome.TIMED_OUT, ScorerOutcome.FAILED, ScorerOutcome.SKIPPED],
)
def test_scorer_without_a_value_keeps_the_stored_score(
    scored_generation, tmp_path: Path, outcome: ScorerOutcome,
) -> None:
    result = SongScores(
        silence=FRESH_SILENCE,
        runs=(
            _run("text_accuracy", outcome),
            _run("silence", ScorerOutcome.OK),
        ),
    )

    stored = _score(scored_generation, result, tmp_path / "audio")

    assert stored["text_accuracy"] == STORED_SCORES["text_accuracy"]
    assert stored["detected_language"] == STORED_SCORES["detected_language"]
    assert stored["silence_gaps"] == 0


def test_timed_out_text_accuracy_keeps_the_stored_transcript(
    scored_generation, tmp_path: Path,
) -> None:
    """whisper_text/whisper_cues belong to text_accuracy — a run without a
    transcript must not blank the one the generation already has."""
    with scored_generation() as session:
        gen = session.query(Generation).filter_by(id=GENERATION_ID).one()
        gen.whisper_text = "hallo welt"
        gen.whisper_cues = [{"start": 0.0, "end": 1.0, "text": "hallo welt"}]
        session.commit()

    result = SongScores(
        silence=FRESH_SILENCE,
        runs=(
            _run("text_accuracy", ScorerOutcome.TIMED_OUT),
            _run("silence", ScorerOutcome.OK),
        ),
    )

    _score(scored_generation, result, tmp_path / "audio")

    with scored_generation() as session:
        gen = session.query(Generation).filter_by(id=GENERATION_ID).one()
        assert gen.whisper_text == "hallo welt"
        assert gen.whisper_cues == [{"start": 0.0, "end": 1.0, "text": "hallo welt"}]
        assert session.query(Job).filter_by(id=JOB_ID).one().status == "completed"


def test_successful_scoring_persists_the_transcript_and_cues(
    scored_generation, tmp_path: Path,
) -> None:
    result = SongScores(
        text_accuracy=TextAccuracyScore(
            similarity_ratio=1.0,
            intended_line_texts=("hello world",),
            transcribed_line_texts=("hello world",),
            whisper_cues=(WhisperCue(start=0.0, end=1.0, text="hello world"),),
        ),
        runs=(_run("text_accuracy", ScorerOutcome.OK),),
    )

    _score(scored_generation, result, tmp_path / "audio")

    with scored_generation() as session:
        generation = session.get(Generation, GENERATION_ID)
        assert generation.whisper_text == "hello world"
        assert generation.whisper_cues == [{"start": 0.0, "end": 1.0, "text": "hello world"}]
        assert session.get(Job, JOB_ID).status == "completed"


@pytest.mark.parametrize("was_picked", [True, False])
def test_scoring_a_take_leaves_the_pick_as_it_was(
    scored_generation, tmp_path: Path, was_picked: bool,
) -> None:
    """Spec: REQ-SCORE-01 -- a scoring job neither selects nor unselects the take."""
    with scored_generation() as session:
        session.get(Generation, GENERATION_ID).is_picked = was_picked
        session.commit()
    result = SongScores(silence=FRESH_SILENCE, runs=(_run("silence", ScorerOutcome.OK),))

    _score(scored_generation, result, tmp_path / "audio")

    with scored_generation() as session:
        assert session.get(Generation, GENERATION_ID).is_picked is was_picked


def test_a_sung_transcript_is_stored_beside_the_lyrics_and_leaves_them_untouched(
    scored_generation, tmp_path: Path,
) -> None:
    """Spec: REQ-SCORE-02 -- the transcript is kept on the take while the version's lyrics stay."""
    result = SongScores(
        text_accuracy=TextAccuracyScore(
            similarity_ratio=0.2,
            intended_line_texts=("hello world",),
            transcribed_line_texts=("hallo welt",),
            whisper_cues=(WhisperCue(start=0.0, end=1.0, text="hallo welt"),),
        ),
        runs=(_run("text_accuracy", ScorerOutcome.OK),),
    )

    _score(scored_generation, result, tmp_path / "audio")

    with scored_generation() as session:
        assert session.get(Generation, GENERATION_ID).whisper_text == "hallo welt"
        assert session.get(Version, "v1").lyrics == "Hello world"


def test_successful_scorer_overwrites_the_stored_score(
    scored_generation, tmp_path: Path,
) -> None:
    result = SongScores(
        text_accuracy=_text_accuracy(detected_language="en"),
        runs=(_run("text_accuracy", ScorerOutcome.OK),),
    )

    stored = _score(scored_generation, result, tmp_path / "audio")

    assert stored["text_accuracy"] == 50.0
    assert stored["detected_language"] == "en"
    assert stored["silence_gaps"] == STORED_SCORES["silence_gaps"]


def test_successful_scorer_drops_a_key_it_no_longer_emits(
    scored_generation, tmp_path: Path,
) -> None:
    """text_accuracy owns detected_language — a run without one clears it."""
    result = SongScores(
        text_accuracy=_text_accuracy(),
        runs=(_run("text_accuracy", ScorerOutcome.OK),),
    )

    stored = _score(scored_generation, result, tmp_path / "audio")

    assert "detected_language" not in stored


def test_run_where_every_scorer_failed_leaves_all_scores_intact(
    scored_generation, tmp_path: Path,
) -> None:
    """A run in which no scorer produced a value writes nothing at all."""
    result = SongScores(runs=(_run("text_accuracy", ScorerOutcome.TIMED_OUT),))

    stored = _score(scored_generation, result, tmp_path / "audio")

    assert stored == STORED_SCORES


def test_first_scoring_run_creates_the_score_row(tmp_path: Path, pg_factory) -> None:
    factory = pg_factory
    with factory() as session:
        session.add(Album(id="a1", title="Album", artist="Band"))
        session.add(Song(id="s1", title="Song", album_id="a1", track_number=1))
        session.add(Version(id="v1", song_id="s1", version_number=1, lyrics="x", prompt="y"))
        session.add(Generation(
            id=GENERATION_ID, song_id="s1", version_id="v1", generation_number=1,
            mp3_path="user1/gen-1.mp3",
        ))
        session.commit()

    with factory() as session:
        save_scores(
            session, GENERATION_ID, {"silence_gaps": 2},
            refreshed_keys={"silence_gaps", "silence_longest"},
        )
        session.commit()

    with factory() as session:
        stored = session.query(Score).filter_by(generation_id=GENERATION_ID).one()
        assert stored.value == {"silence_gaps": 2}


def test_scoring_job_logs_every_scorer_outcome(
    scored_generation, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    result = SongScores(
        silence=FRESH_SILENCE,
        runs=(
            ScorerRun(
                scorer="text_accuracy", outcome=ScorerOutcome.TIMED_OUT,
                detail="Scorer 'text_accuracy' timed out after 300s",
            ),
            _run("silence", ScorerOutcome.OK),
        ),
    )

    with caplog.at_level(logging.INFO):
        _score(scored_generation, result, tmp_path / "audio")

    (outcome_summary,) = logged_field_values(caplog, "outcome_summary")
    assert "text_accuracy=timed_out" in outcome_summary
    assert "silence=ok" in outcome_summary


def _transcribe(factory) -> None:
    with factory() as session:
        session.get(Generation, GENERATION_ID).whisper_text = "hello"
        session.commit()


def test_a_verdict_saved_over_a_stale_take_keeps_the_scoring_runs_new_keys(scored_generation):
    from songmaker_cli.cowriter import acting_user as auth
    from songmaker_cli.cowriter.tools import execute_cowriter_tool

    _transcribe(scored_generation)
    with scored_generation() as stale, scored_generation() as scoring:
        stale.get(Generation, GENERATION_ID).scores  # loaded before the run commits
        save_scores(scoring, GENERATION_ID, {"silence_gaps": 9}, {"silence_gaps"})
        scoring.commit()

        outcome = execute_cowriter_tool(
            stale, auth.load_user(stale, "u1"), "save_coherence_verdict",
            {"generation_id": GENERATION_ID, "score": 4, "summary": "garbled"},
            session_key=None,
        )

    assert outcome.is_error is False
    with scored_generation() as session:
        stored = session.query(Score).one().value
    assert stored["silence_gaps"] == 9
    assert (stored["lyrical_coherence"], stored["lyrical_summary"]) == (4, "garbled")


def test_a_refreshed_scoring_run_over_a_stale_take_keeps_the_committed_verdict(
    scored_generation,
):
    from songmaker_cli.cowriter import acting_user as auth
    from songmaker_cli.cowriter.tools import execute_cowriter_tool

    _transcribe(scored_generation)
    with scored_generation() as stale, scored_generation() as verdict:
        stale.get(Generation, GENERATION_ID).scores  # loaded before the verdict commits
        execute_cowriter_tool(
            verdict, auth.load_user(verdict, "u1"), "save_coherence_verdict",
            {"generation_id": GENERATION_ID, "score": 2, "summary": "stuck loop"},
            session_key=None,
        )
        save_scores(stale, GENERATION_ID, {"silence_gaps": 5}, {"silence_gaps"})
        stale.commit()

    with scored_generation() as session:
        stored = session.query(Score).one().value
    assert (stored["lyrical_coherence"], stored["lyrical_summary"]) == (2, "stuck loop")
    assert stored["silence_gaps"] == 5
