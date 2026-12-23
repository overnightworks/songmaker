"""The session row keeps the account's choice of light or dark from the sign-in."""

import sqlalchemy as sa
from alembic import op

revision = "e9b4c1a7d352"
down_revision = "b7d2f4a9c1e6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("user_sessions") as batch_op:
        batch_op.add_column(sa.Column("account_theme", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("user_sessions") as batch_op:
        batch_op.drop_column("account_theme")
