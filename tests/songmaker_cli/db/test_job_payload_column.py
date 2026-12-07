"""The payload column of the jobs table stores each payload type and reads it back."""

from __future__ import annotations

import pytest
from pydantic import ValidationError
from sqlalchemy import text
from support.job_payload_cases import PAYLOADS

from songmaker_cli.db.models import Job
from songmaker_cli.db.queries.jobs import create_job, get_job
from songmaker_cli.job_payloads import JobPayload
from songmaker_cli.job_types import JobType

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(("job_type", "payload"), PAYLOADS)
def test_a_payload_reads_back_as_the_record_that_was_stored(
    pg_factory, job_type, payload: JobPayload,
) -> None:
    with pg_factory() as session:
        job_id = create_job(session, job_type, payload=payload).id
        session.commit()

    with pg_factory() as session:
        assert get_job(session, job_id).payload == payload


@pytest.mark.parametrize(("job_type", "payload"), PAYLOADS)
def test_a_stored_payload_names_the_job_type_it_belongs_to(
    pg_factory, job_type, payload: JobPayload,
) -> None:
    with pg_factory() as session:
        job = create_job(session, job_type, payload=payload)
        session.commit()
        stored_type = session.execute(
            text("SELECT payload->>'job_type' FROM jobs WHERE id = :id"), {"id": job.id},
        ).scalar_one()

    assert stored_type == job_type


def test_a_job_created_without_a_payload_has_none(pg_factory) -> None:
    with pg_factory() as session:
        job_id = create_job(session, JobType.COVER).id
        session.commit()

    with pg_factory() as session:
        assert get_job(session, job_id).payload is None


def test_a_stored_payload_that_is_not_a_record_of_any_type_is_refused_on_read(pg_factory) -> None:
    with pg_factory() as session:
        job_id = create_job(session, JobType.SCORE).id
        session.execute(
            text("UPDATE jobs SET payload = CAST(:payload AS jsonb) WHERE id = :id"),
            {"payload": '{"job_type": "score"}', "id": job_id},
        )
        session.commit()

    with pg_factory() as session:
        with pytest.raises(ValidationError):
            session.get(Job, job_id)
