"""a person has at most one unarchived conversation

The upgrade archives every unarchived conversation except each person's newest (``created_at``,
then ``id``) and then creates the partial unique index ``uq_conversations_one_active_per_user``.
Every conversation it archives carries the same ``archived_at``, the upgrade transaction's start.
The downgrade drops the index; the archive stamps stay.

Revision ID: e3a7c1f5b928
Revises: d4b8e6a2c915
Create Date: 2026-12-15 12:00:00.000000

"""
import logging
from typing import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = 'e3a7c1f5b928'
down_revision: str | Sequence[str] | None = 'd4b8e6a2c915'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

logger = logging.getLogger("alembic.runtime.migration")

INDEX = 'uq_conversations_one_active_per_user'


def upgrade() -> None:
    op.execute('LOCK TABLE conversations IN ACCESS EXCLUSIVE MODE')
    archived = op.get_bind().execute(sa.text(
        'UPDATE conversations SET archived_at = now() '
        'WHERE archived_at IS NULL AND id NOT IN ('
        'SELECT DISTINCT ON (user_id) id FROM conversations WHERE archived_at IS NULL '
        'ORDER BY user_id, created_at DESC, id DESC)'
    )).rowcount
    logger.info("conversations.archived_as_duplicates", extra={"conversation_count": archived})
    op.create_index(
        INDEX, 'conversations', ['user_id'], unique=True,
        postgresql_where=sa.text('archived_at IS NULL'),
    )


def downgrade() -> None:
    op.drop_index(INDEX, table_name='conversations')
