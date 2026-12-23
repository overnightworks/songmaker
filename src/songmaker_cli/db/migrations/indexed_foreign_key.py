"""Add and drop a nullable, indexed foreign-key column, or only its index and constraint.

The index and constraint names derive from table and column, so a downgrade finds
exactly what the upgrade wrote: ``ix_<table>_<column>`` and
``fk_<table>_<column>_<referent>``.
"""

import sqlalchemy as sa
from alembic import op

ID_LENGTH = 36


def _names(table: str, column: str, referent_table: str) -> tuple[str, str]:
    return f"ix_{table}_{column}", f"fk_{table}_{column}_{referent_table}"


def add_indexed_foreign_key(
    table: str,
    column: str,
    referent_table: str,
    *,
    column_type: sa.types.TypeEngine = sa.String(ID_LENGTH),
    referent_column: str = "id",
) -> None:
    with op.batch_alter_table(table) as batch:
        batch.add_column(sa.Column(column, column_type, nullable=True))
    index_foreign_key(table, column, referent_table, referent_column=referent_column)


def index_foreign_key(
    table: str, column: str, referent_table: str, *, referent_column: str = "id",
) -> None:
    index, foreign_key = _names(table, column, referent_table)
    with op.batch_alter_table(table) as batch:
        batch.create_index(index, [column])
        batch.create_foreign_key(
            foreign_key, referent_table, [column], [referent_column], ondelete="SET NULL",
        )


def unindex_foreign_key(table: str, column: str, referent_table: str) -> None:
    index, foreign_key = _names(table, column, referent_table)
    with op.batch_alter_table(table) as batch:
        batch.drop_constraint(foreign_key, type_="foreignkey")
        batch.drop_index(index)


def drop_indexed_foreign_key(table: str, column: str, referent_table: str) -> None:
    unindex_foreign_key(table, column, referent_table)
    with op.batch_alter_table(table) as batch:
        batch.drop_column(column)
