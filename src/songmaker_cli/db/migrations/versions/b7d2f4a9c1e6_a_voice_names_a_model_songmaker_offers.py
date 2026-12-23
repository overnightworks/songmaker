"""a voice names a model songmaker offers

``user_loras.model_mode`` references ``available_models`` instead of the CHECK that allowed only
``sft`` and ``turbo``. The downgrade restores that CHECK, so PostgreSQL refuses it while a voice of
an XL model exists and the whole step rolls back; no voice is rewritten or removed.

Revision ID: b7d2f4a9c1e6
Revises: e3a7c1f5b928
Create Date: 2026-12-23 12:00:00.000000

"""
from collections.abc import Sequence

from alembic import op

revision: str = "b7d2f4a9c1e6"
down_revision: str | Sequence[str] | None = "e3a7c1f5b928"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CHECK = "ck_user_loras_model_mode"
_FOREIGN_KEY = "fk_user_loras_model_mode_available_models"


def upgrade() -> None:
    op.drop_constraint(_CHECK, "user_loras", type_="check")
    op.create_foreign_key(
        _FOREIGN_KEY, "user_loras", "available_models", ["model_mode"], ["id"],
    )


def downgrade() -> None:
    op.drop_constraint(_FOREIGN_KEY, "user_loras", type_="foreignkey")
    op.create_check_constraint(_CHECK, "user_loras", "model_mode IN ('sft', 'turbo')")
