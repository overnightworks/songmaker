"""The jobs table loses `session_id`, which holds nothing since the sessions moved."""

import sqlalchemy as sa
from alembic import op

revision = "a2d6f0c4b8e1"
down_revision = "f1c7a9e4b2d8"
branch_labels = None
depends_on = None

SESSION_ID_LENGTH = 43


def upgrade() -> None:
    # why: locked before the count, so no value can be written between the count and the drop.
    op.execute("LOCK TABLE jobs IN ACCESS EXCLUSIVE MODE")
    held = op.get_bind().execute(sa.text("SELECT count(session_id) FROM jobs")).scalar_one()
    if held:
        raise RuntimeError(
            f"{held} job(s) still hold a session_id, so the column is not dropped; no version "
            "since the sessions moved writes one, find what did before upgrading again",
        )
    op.drop_column("jobs", "session_id")


def downgrade() -> None:
    op.add_column("jobs", sa.Column("session_id", sa.String(SESSION_ID_LENGTH), nullable=True))
