"""Logging configuration owned by the Alembic migration process."""

from __future__ import annotations

import logging

from songmaker_cli.db import engine


class MigrationLogHandler(logging.StreamHandler):
    pass


def configure_migration_logging() -> None:
    handler = MigrationLogHandler()
    handler.setFormatter(logging.Formatter("%(levelname)-5.5s [%(name)s] %(message)s"))
    root = logging.getLogger()
    for existing_handler in root.handlers[:]:
        if isinstance(existing_handler, MigrationLogHandler):
            root.removeHandler(existing_handler)
            existing_handler.close()
    root.addHandler(handler)
    root.setLevel(logging.WARNING)
    logging.getLogger("sqlalchemy.engine").setLevel(logging.WARNING)
    logging.getLogger("alembic").setLevel(logging.INFO)
    # The wait for the database is what a silent migrate step is doing.
    logging.getLogger(engine.__name__).setLevel(logging.INFO)
