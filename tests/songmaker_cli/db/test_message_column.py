"""The column type that stores a `Message`: checked on write, shape-checked on read."""

from __future__ import annotations

import json

import pytest
import sqlalchemy as sa
from sqlalchemy.exc import StatementError
from support.log_fields import logged_field_values
from support.web_app import seed_user

from songmaker_cli.api_models.jobs import JobResponse
from songmaker_cli.api_models.loras import UserLoraResponse
from songmaker_cli.db.models import Job, UserLora
from songmaker_cli.db.queries.jobs import JobStatusUpdate, get_job, update_job_status
from songmaker_cli.job_types import JobStatus
from songmaker_cli.words import Message, message

pytestmark = pytest.mark.integration


def _add_queued_job(session, job_id: str, wait: Message | None) -> None:
    session.add(Job(id=job_id, type="generate", status="queued", queue_reason_message=wait))
    session.flush()


def _insert_job_row(
    session, job_id: str, *, status: str, error: str | None = None, wait: str | None = None,
) -> None:
    """A job row as the release before wrote it: the messages are JSON text."""
    session.execute(sa.text(
        "INSERT INTO jobs (id, type, status, progress, heartbeat_at, started_at, "
        "error_message, queue_reason_message) VALUES (:id, 'generate', :status, 0, "
        "'2026-10-24T10:00:00+00:00', '2026-10-24T10:00:00+00:00', "
        "CAST(:error AS json), CAST(:wait AS json))"
    ), {"id": job_id, "status": status, "error": error, "wait": wait})


def _insert_voice_row(session, voice_id: str, *, error: str) -> None:
    seed_user(session, "owner", user_id="owner")
    session.execute(sa.text(
        "INSERT INTO user_loras (id, user_id, name, slug, model_mode, status, error_message, "
        "created_at) VALUES (:id, 'owner', 'Voice', 'voice', 'turbo', 'failed', "
        "CAST(:error AS json), '2026-10-24T10:00:00+00:00')"
    ), {"id": voice_id, "error": error})


def _insert_job_with_retired_key(session, job_id: str) -> None:
    _insert_job_row(
        session, job_id, status="queued", wait='{"key": "jobWait.retired", "values": {}}',
    )


def _stored_wait_text(session, job_id: str) -> str:
    return session.execute(
        sa.text("SELECT queue_reason_message::text FROM jobs WHERE id = :id"), {"id": job_id},
    ).scalar_one()


def _stored_as_sql_null(session, job_id: str) -> bool:
    return session.execute(
        sa.text("SELECT queue_reason_message IS NULL FROM jobs WHERE id = :id"), {"id": job_id},
    ).scalar_one()


@pytest.mark.parametrize(
    ("wait", "stored"),
    [
        pytest.param(
            message["jobWait.voiceTraining"](),
            '{"key": "jobWait.voiceTraining", "values": {}}', id="no-gap",
        ),
        pytest.param(
            message["chatFailure.problem"](problem="busy", detail="later"),
            '{"key": "chatFailure.problem", "values": {"problem": "busy", "detail": "later"}}',
            id="gaps-in-their-order",
        ),
    ],
)
def test_a_message_is_stored_as_the_json_the_release_before_reads(pg_factory, wait, stored):
    with pg_factory() as session:
        _add_queued_job(session, "j1", wait)
        assert _stored_wait_text(session, "j1") == stored


def test_a_message_is_stored_and_read_back_equal(pg_factory):
    wait = message["jobWait.voiceTraining"]()
    with pg_factory() as session:
        _add_queued_job(session, "j1", wait)
        session.commit()
    with pg_factory() as session:
        assert get_job(session, "j1").queue_reason_message == wait


@pytest.mark.parametrize(
    "wrong",
    [
        pytest.param(Message(key="jobWait.noSuchKey", values={}), id="unknown-key"),
        pytest.param(
            Message(key="jobWait.voiceTraining", values={"extra": "gap"}), id="gap-the-key-lacks",
        ),
        pytest.param(Message(key="jobRefusal.hourlyLimit", values={}), id="gaps-missing"),
    ],
)
def test_a_wrong_key_or_wrong_gaps_raise_on_write_and_store_nothing(pg_factory, wrong):
    with pg_factory() as session:
        with pytest.raises(StatementError):
            _add_queued_job(session, "j1", wrong)
        session.rollback()
        assert session.query(Job).count() == 0


def test_a_row_with_an_unknown_key_loads_with_its_key_and_values(pg_factory):
    with pg_factory() as session:
        _insert_job_with_retired_key(session, "old")
        session.commit()
    with pg_factory() as session:
        assert get_job(session, "old").queue_reason_message == Message(
            key="jobWait.retired", values={},
        )


def test_a_status_update_of_a_job_holding_an_unknown_key_clears_the_wait(pg_factory):
    with pg_factory() as session:
        _insert_job_with_retired_key(session, "old")
        session.commit()
    with pg_factory() as session:
        assert update_job_status(session, "old", JobStatusUpdate(JobStatus.RUNNING))
        session.commit()
    with pg_factory() as session:
        assert get_job(session, "old").status == JobStatus.RUNNING
        assert _stored_as_sql_null(session, "old")


def test_no_message_is_sql_null_when_added_without_one_and_when_cleared(pg_factory):
    with pg_factory() as session:
        _add_queued_job(session, "without", None)
        _add_queued_job(session, "cleared", message["jobWait.voiceTraining"]())
        get_job(session, "cleared").queue_reason_message = None
        session.flush()
        assert _stored_as_sql_null(session, "without")
        assert _stored_as_sql_null(session, "cleared")


@pytest.mark.parametrize(
    ("status", "error", "wait", "answer"),
    [
        pytest.param(
            "failed",
            '{"key": "jobFailure.workerReported", "values": {"cause": "out of memory"}}',
            None,
            '{"id":"old","type":"generate","status":"failed","version_id":null,"progress":0.0,'
            '"phase":null,"take_index":null,"take_count":null,"current_epoch":null,'
            '"train_epochs":null,"remaining_time_estimate":0,"completed_takes":null,'
            '"error":"out of memory","error_message":{"key":"jobFailure.workerReported",'
            '"values":{"cause":"out of memory"}},"error_type":null,"retry_after_seconds":null,'
            '"queue_reason":null,"queue_reason_message":null,"queue_position":null,'
            '"started_at":"2026-10-24T10:00:00+00:00","completed_at":null}',
            id="job-with-an-error",
        ),
        pytest.param(
            "queued",
            None,
            '{"key": "jobWait.voiceTraining", "values": {}}',
            '{"id":"old","type":"generate","status":"queued","version_id":null,"progress":0.0,'
            '"phase":null,"take_index":null,"take_count":null,"current_epoch":null,'
            '"train_epochs":null,"remaining_time_estimate":"calculating",'
            '"completed_takes":null,"error":null,"error_message":null,"error_type":null,'
            '"retry_after_seconds":null,"queue_reason":"Waiting for a voice training to finish.",'
            '"queue_reason_message":{"key":"jobWait.voiceTraining","values":{}},'
            '"queue_position":null,"started_at":"2026-10-24T10:00:00+00:00",'
            '"completed_at":null}',
            id="job-with-a-queue-reason",
        ),
    ],
)
def test_a_job_row_written_before_is_answered_with_the_same_json(
    pg_factory, status, error, wait, answer,
):
    with pg_factory() as session:
        _insert_job_row(session, "old", status=status, error=error, wait=wait)
        session.commit()
    with pg_factory() as session:
        assert JobResponse.from_orm(get_job(session, "old")).model_dump_json() == answer


def test_a_failed_voice_row_written_before_is_answered_with_the_same_json(pg_factory):
    with pg_factory() as session:
        _insert_voice_row(
            session, "old", error='{"key": "voiceFailure.crashed", "values": {}}',
        )
        session.commit()
    with pg_factory() as session:
        response = UserLoraResponse.from_orm(session.get(UserLora, "old"))
    assert response.model_dump_json() == (
        '{"id":"old","user_id":"owner","name":"Voice","slug":"voice","status":"failed",'
        '"model_mode":"turbo","training_model":null,"storage_path":null,"tensor_path":null,'
        '"training_job_id":null,"training_cancelled":false,'
        '"error":"Training crashed or was interrupted",'
        '"error_message":{"key":"voiceFailure.crashed","values":{}},'
        '"created_at":"2026-10-24T10:00:00+00:00","completed_at":null,"deleted_at":null,'
        '"samples":[]}'
    )


@pytest.mark.parametrize(
    ("stored", "sentence"),
    [
        pytest.param(
            '{"key": "jobFailure.tookTooLong", "values": {}}',
            "Took too long to finish \u2014 please retry.", id="no-gap",
        ),
        pytest.param(
            '{"key": "jobFailure.recorded", "values": {"cause": "The worker restarted."}}',
            "The worker restarted.", id="cause",
        ),
        pytest.param(
            '{"key": "chatFailure.problem", "values": {"problem": "busy", "detail": "later"}}',
            "busy: later", id="problem-and-detail",
        ),
    ],
)
def test_a_job_failure_written_before_words_the_same(pg_factory, stored, sentence):
    with pg_factory() as session:
        _insert_job_row(session, "old", status="failed", error=stored)
        session.commit()
    with pg_factory() as session:
        response = JobResponse.from_orm(get_job(session, "old")).model_dump(mode="json")
    assert (response["error"], response["error_message"]) == (sentence, json.loads(stored))


@pytest.mark.parametrize(
    ("stored", "sentence"),
    [
        pytest.param(
            '{"key": "voiceFailure.gpuOutOfMemory", "values": {"model": "XL"}}',
            "The graphics card does not have enough memory for XL. Pick another model.",
            id="model",
        ),
        pytest.param(
            '{"key": "voiceFailure.modeUnsupported", "values": {"workerMode": "\'x\'"}}',
            "The training used a model that is not offered: 'x'. Train the voice again.",
            id="worker-mode",
        ),
        pytest.param(
            '{"key": "voiceFailure.modeMismatch", '
            '"values": {"workerMode": "\'sft\'", "requestedMode": "\'turbo\'"}}',
            "The training used 'sft' instead of 'turbo'. Train the voice again.",
            id="worker-and-requested-mode",
        ),
    ],
)
def test_a_voice_failure_written_before_is_worded_from_its_token(pg_factory, stored, sentence):
    with pg_factory() as session:
        _insert_voice_row(session, "old", error=stored)
        session.commit()
    with pg_factory() as session:
        response = UserLoraResponse.from_orm(session.get(UserLora, "old")).model_dump(mode="json")
    assert (response["error"], response["error_message"]) == (sentence, json.loads(stored))


def test_a_row_with_a_retired_key_loads_and_fails_its_response_with_its_owner_logged(
    pg_factory, caplog,
):
    with pg_factory() as session:
        _insert_job_row(
            session, "old-job", status="failed",
            error='{"key": "jobFailure.reported", "values": {"cause": "x"}}',
        )
        session.commit()
    with pg_factory() as session:
        job = get_job(session, "old-job")
        with pytest.raises(KeyError):
            JobResponse.from_orm(job)

    assert any("old-job" in str(owner) for owner in logged_field_values(caplog, "owner"))
    assert "jobFailure.reported" in logged_field_values(caplog, "key")
