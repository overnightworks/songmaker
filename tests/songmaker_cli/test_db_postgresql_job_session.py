"""PostgreSQL contract of the stale-job reaper and a cover job's session reference."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker
from support.stored_sessions import (
    a_session_id,
    end_session,
    read_session,
    reference_of,
    store_session,
)
from support.web_app import make_authenticated_user

from songmaker_cli import cover_suggestions
from songmaker_cli.auth_stores import DatabaseSessionTransaction
from songmaker_cli.cover_suggestions import (
    CoverSuggestionSessionEndedError,
    request_cover_suggestions,
)
from songmaker_cli.db.models import Album, Job, User
from songmaker_cli.db.queries import jobs as job_queries
from songmaker_cli.db.queries.jobs import (
    JobStatusUpdate,
    create_job,
    recover_stale_jobs_by_age_and_type,
    update_job_heartbeat,
    update_job_status,
)
from songmaker_cli.job_types import JobStatus, JobType

pytestmark = pytest.mark.integration


def test_a_reaper_that_loses_its_race_leaves_the_competitors_row_and_session(
    pg_factory,
    monkeypatch,
) -> None:
    now = datetime.now(timezone.utc)
    with pg_factory() as session:
        session.add(User(id="reaper-user", username="reaper-user"))
        session.flush()
        asking_session_id = a_session_id()
        store_session(session, "reaper-user", asking_session_id, expires_at=now + timedelta(days=1))
        job = create_job(session, JobType.COVER, session_key=reference_of(asking_session_id))
        update_job_status(session, job.id, JobStatusUpdate(JobStatus.RUNNING))
        job.heartbeat_at = now - timedelta(hours=1)
        session.commit()
        job_id = job.id

    def competing_heartbeat(candidate: Job) -> None:
        if candidate.id == job_id:
            with pg_factory() as other:
                update_job_heartbeat(other, job_id)
                other.commit()

    monkeypatch.setattr(job_queries, "before_stale_job_recovery_update", competing_heartbeat)

    with pg_factory() as session:
        assert recover_stale_jobs_by_age_and_type(session, now=now) == {}
        session.commit()

    with pg_factory() as session:
        job = session.get(Job, job_id)
        assert job.status == JobStatus.RUNNING
        assert job.heartbeat_at > now - timedelta(minutes=1)
        assert job.session_key == reference_of(asking_session_id)


def test_an_ended_session_is_refused_on_postgresql_without_a_job_or_log_trace(
    pg_factory, caplog: pytest.LogCaptureFixture,
) -> None:
    ended_session_id = "e" * 43
    with pg_factory() as session:
        session.add(User(id="asker", username="asker"))
        session.flush()
        session.add(Album(id="pg-album", title="T", artist="A", created_by="asker"))
        session.commit()
    caplog.set_level(logging.DEBUG)

    asker = make_authenticated_user("asker")
    with pg_factory() as session:
        with pytest.raises(CoverSuggestionSessionEndedError) as refusal:
            request_cover_suggestions(
                session, "pg-album", asker, session_key=reference_of(ended_session_id),
            )
        session.rollback()

    assert refusal.value.status_code == 401
    with pg_factory() as session:
        assert session.query(Job).count() == 0
    assert ended_session_id not in caplog.text
    assert reference_of(ended_session_id) not in caplog.text


def _seed_asker_with_a_live_session(pg_factory) -> str:
    with pg_factory() as session:
        session.add(User(id="asker", username="asker"))
        session.flush()
        session.add(Album(id="pg-album", title="T", artist="A", created_by="asker"))
        asking_id = a_session_id()
        expires_at = datetime.now(timezone.utc) + timedelta(days=1)
        store_session(session, "asker", asking_id, expires_at=expires_at)
        session.commit()
        return asking_id


def test_a_logout_cannot_delete_the_session_before_the_job_that_references_it_is_written(
    pg_factory, monkeypatch: pytest.MonkeyPatch,
) -> None:
    asking_id = _seed_asker_with_a_live_session(pg_factory)
    real_create_job = cover_suggestions.create_job

    def create_job_after_a_logout_attempt(*args, **kwargs):
        with pg_factory() as logout:
            logout.execute(text("SET LOCAL lock_timeout = '300ms'"))
            with pytest.raises(OperationalError):
                end_session(logout, reference_of(asking_id))
        return real_create_job(*args, **kwargs)

    monkeypatch.setattr(cover_suggestions, "create_job", create_job_after_a_logout_attempt)

    with pg_factory() as admitting:
        job = request_cover_suggestions(
            admitting, "pg-album", make_authenticated_user("asker"),
            session_key=reference_of(asking_id),
        )
        admitting.commit()
        job_id = job.id

    with pg_factory() as session:
        assert session.get(Job, job_id).session_key == reference_of(asking_id)
        end_session(session, reference_of(asking_id))
        session.commit()
        assert session.get(Job, job_id).session_key is None


def test_a_session_renews_while_a_cover_admission_is_still_uncommitted(
    pg_factory, postgresql_url,
) -> None:
    asking_id = _seed_asker_with_a_live_session(pg_factory)
    renewed_until = datetime.now(timezone.utc) + timedelta(days=30)
    bounded = create_engine(postgresql_url, connect_args={"options": "-c lock_timeout=300ms"})
    extra_factory = sessionmaker(bounded)

    try:
        with pg_factory() as admitting:
            request_cover_suggestions(
                admitting, "pg-album", make_authenticated_user("asker"),
                session_key=reference_of(asking_id),
            )
            with DatabaseSessionTransaction(extra_factory)() as sessions:
                assert sessions.touch(asking_id, expires_at=renewed_until) is True
            admitting.rollback()
    finally:
        bounded.dispose()

    with pg_factory() as session:
        assert read_session(session, reference_of(asking_id)).expires_at == renewed_until
