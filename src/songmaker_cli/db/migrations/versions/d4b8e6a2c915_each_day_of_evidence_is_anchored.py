"""each day's evidence records are anchored in a public timestamp

Three insert-only tables: ``evidence_anchors`` (one row per stamped UTC day: its Merkle root and
the ordered leaf digests), ``evidence_anchor_proofs`` (OpenTimestamps proofs of the root; an
upgrade appends a row) and ``take_evidence_anchors`` (which day holds a record; it goes with its
record). Existing records get no link until the daily anchor stamps them. The downgrade refuses
once a day is stamped, because the stamp's time cannot be made again; it drops the empty tables.

Revision ID: d4b8e6a2c915
Revises: c9e3a71d52b4
Create Date: 2026-12-05 12:00:00.000000

"""
from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'd4b8e6a2c915'
down_revision: str | Sequence[str] | None = 'c9e3a71d52b4'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ANCHOR_DAY = "evidence_anchors.day"


def upgrade() -> None:
    op.create_table(
        "evidence_anchors",
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("root_sha256", sa.String(length=64), nullable=False),
        sa.Column("leaf_sha256s", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("day"),
    )
    op.create_table(
        "evidence_anchor_proofs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("proof", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["day"], [ANCHOR_DAY]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_evidence_anchor_proofs_day", "evidence_anchor_proofs", ["day"])
    op.create_table(
        "take_evidence_anchors",
        sa.Column("evidence_id", sa.String(length=36), nullable=False),
        sa.Column("day", sa.Date(), nullable=False),
        sa.ForeignKeyConstraint(["evidence_id"], ["take_evidence.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["day"], [ANCHOR_DAY]),
        sa.PrimaryKeyConstraint("evidence_id"),
    )
    op.create_index("ix_take_evidence_anchors_day", "take_evidence_anchors", ["day"])


def downgrade() -> None:
    stamped = op.get_bind().execute(sa.text("SELECT count(*) FROM evidence_anchors")).scalar_one()
    if stamped:
        raise RuntimeError(
            "A stamped day cannot be made again; restore a backup instead",
        )
    op.drop_index("ix_take_evidence_anchors_day", table_name="take_evidence_anchors")
    op.drop_table("take_evidence_anchors")
    op.drop_index("ix_evidence_anchor_proofs_day", table_name="evidence_anchor_proofs")
    op.drop_table("evidence_anchor_proofs")
    op.drop_table("evidence_anchors")
