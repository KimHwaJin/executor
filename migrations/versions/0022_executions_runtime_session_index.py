"""Index the Executions that hold a Runtime session on each Target.

Admission counts a Target's sessions awaiting cleanup on every claim.
Almost every row has no session, so the plain index on the Target still
reads the whole history of a Target.

``if_not_exists`` lets an operator build the index beforehand with
``CREATE INDEX CONCURRENTLY`` on a large table; this migration then
finds it in place and does not hold the table.

Revision ID: 0022
Revises: 0021
"""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

_INDEX = "ix_executions_runtime_target_session"
_HOLDS_SESSION = "runtime_session_id IS NOT NULL"


def upgrade() -> None:
    op.create_index(
        _INDEX,
        "executions",
        ["runtime_target_id"],
        unique=False,
        postgresql_where=sa.text(_HOLDS_SESSION),
        sqlite_where=sa.text(_HOLDS_SESSION),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="executions", if_exists=True)
