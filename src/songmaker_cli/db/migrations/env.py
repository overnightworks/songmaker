"""Alembic environment — auto-detects schema changes from SQLAlchemy models.

Boundary script: alembic loads and executes this file directly. It reads
DATABASE_URL and the password (POSTGRES_PASSWORD, else its secret file) rather
than going through Settings so ``alembic upgrade`` runs without unrelated
Settings env vars (REDIS_URL, SESSION_SECRET, SONGMAKER_INTERNAL_TOKEN).
"""

from __future__ import annotations

import os

from alembic import context
from sqlalchemy import create_engine, pool, text
from sqlalchemy.engine import make_url

from songmaker_cli.db.database_url import database_url_from_environment
from songmaker_cli.db.engine import MIGRATION_LOCK_ID, create_startup_engine, wait_for_database
from songmaker_cli.db.migration_logging import configure_migration_logging
from songmaker_cli.db.models import Base

config = context.config

if config.config_file_name is not None:
    configure_migration_logging()

target_metadata = Base.metadata


def _resolve_db_url() -> str:
    url = config.get_main_option("sqlalchemy.url")
    if url:
        return url
    env_url = os.environ.get("DATABASE_URL")
    if not env_url:
        raise RuntimeError(
            "DATABASE_URL is required for alembic migrations — "
            "set it in the environment before running `alembic upgrade`.",
        )
    password = os.environ.get("POSTGRES_PASSWORD")
    return database_url_from_environment(env_url, password).render_as_string(hide_password=False)


def run_migrations_offline() -> None:
    url = _resolve_db_url()
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    url = _resolve_db_url()
    is_postgres = make_url(url).get_backend_name() == "postgresql"
    if is_postgres:
        wait_for_database(url)
        # The answered probe promises nothing to the next connection, so this one is limited too.
        connectable = create_startup_engine(url)
    else:
        connectable = create_engine(url, poolclass=pool.NullPool)
    with connectable.connect() as connection:
        if is_postgres:
            connection.execute(text(f"SELECT pg_advisory_lock({MIGRATION_LOCK_ID})"))
            connection.commit()
        try:
            context.configure(connection=connection, target_metadata=target_metadata)
            with context.begin_transaction():
                context.run_migrations()
        finally:
            if is_postgres:
                connection.execute(text(f"SELECT pg_advisory_unlock({MIGRATION_LOCK_ID})"))
                connection.commit()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
