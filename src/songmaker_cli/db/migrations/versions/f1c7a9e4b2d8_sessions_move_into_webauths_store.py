"""Sessions move into webauth's store, where a row is found by the SHA-256 key of its id."""

import sqlalchemy as sa
from alembic import op

from songmaker_cli.db.migrations.indexed_foreign_key import (
    add_indexed_foreign_key,
    drop_indexed_foreign_key,
    index_foreign_key,
    unindex_foreign_key,
)

revision = "f1c7a9e4b2d8"
down_revision = "e9b4c1a7d352"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # why: taken first and in the order the workers take them, so an old web's late delete commits
    # before the copy or fails after it, and no worker can deadlock with the migration.
    op.execute("LOCK TABLE user_sessions, jobs, users IN ACCESS EXCLUSIVE MODE")
    op.create_table(
        "sessions",
        sa.Column("id_hash", sa.Text(), primary_key=True),
        sa.Column(
            "account_id", sa.Text(), sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("refresh_token", sa.Text()),
        sa.Column("id_token", sa.Text()),
        sa.Column("account_language", sa.Text()),
        sa.Column("account_theme", sa.Text()),
    )
    op.create_index("sessions_account_created_at", "sessions", ["account_id", "created_at"])
    op.create_index("sessions_expires_at", "sessions", ["expires_at"])
    # why: the key is computed in SQL, so no raw id or token reaches this process, whose engine
    # prints bound parameters in its errors.
    op.execute(
        "INSERT INTO sessions (id_hash, account_id, created_at, expires_at, refresh_token, "
        "id_token, account_language, account_theme) "
        "SELECT encode(sha256(convert_to(id, 'UTF8')), 'hex'), user_id, created_at, expires_at, "
        "refresh_token, id_token, account_language, account_theme FROM user_sessions",
    )
    add_indexed_foreign_key(
        "jobs", "session_key", "sessions", column_type=sa.Text(), referent_column="id_hash",
    )
    # why: jobs.session_id stays, empty and unchanged in type, because a worker of the previous
    # version still names it in its prepared statements while it finishes its job.
    unindex_foreign_key("jobs", "session_id", "user_sessions")
    op.execute(
        "UPDATE jobs SET session_key = encode(sha256(convert_to(session_id, 'UTF8')), 'hex'), "
        "session_id = NULL WHERE session_id IS NOT NULL",
    )
    op.drop_table("user_sessions")


def downgrade() -> None:
    """A stored key cannot be turned back into an id, so the old table comes back empty."""
    op.create_table(
        "user_sessions",
        sa.Column("id", sa.String(length=43), primary_key=True),
        sa.Column("user_id", sa.String(length=36), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("refresh_token", sa.Text()),
        sa.Column("id_token", sa.Text()),
        sa.Column("account_language", sa.String(length=35)),
        sa.Column("account_theme", sa.Text()),
    )
    op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])
    index_foreign_key("jobs", "session_id", "user_sessions")
    drop_indexed_foreign_key("jobs", "session_key", "sessions")
    op.drop_table("sessions")
