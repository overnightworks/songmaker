"""takes get an evidence record

A new table: one append-only row per take, holding the SHA-256 of its raw WAV,
master WAV and MP3 and its recipe document with digest. Existing takes get no row. The row goes
with its take. The downgrade drops the table and the records with it.

Revision ID: c9e3a71d52b4
Revises: a8c4f2d6e913
Create Date: 2026-12-04 12:00:00.000000

"""
from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'c9e3a71d52b4'
down_revision: str | Sequence[str] | None = 'a8c4f2d6e913'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _digest_column(name: str) -> sa.Column:
    return sa.Column(name, sa.String(length=64), nullable=False)


def upgrade() -> None:
    columns = [
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("generation_id", sa.String(length=36), nullable=False),
        *map(_digest_column, ("raw_sha256", "master_sha256", "mp3_sha256")),
        sa.Column("recipe_document", sa.Text(), nullable=False),
        _digest_column("recipe_sha256"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    ]
    op.create_table(
        "take_evidence",
        *columns,
        sa.ForeignKeyConstraint(["generation_id"], ["generations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_take_evidence_generation_id", "take_evidence", ["generation_id"])


def downgrade() -> None:
    op.drop_index("ix_take_evidence_generation_id", table_name="take_evidence")
    op.drop_table("take_evidence")
