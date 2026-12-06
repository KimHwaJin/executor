"""Mark Executions whose Steps, events and results a purge removed.

The row stays so the Execution's Artifacts can still be listed and
downloaded. Nullable: no existing Execution has been purged.

Revision ID: 0019
Revises: 0018
"""

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "executions",
        sa.Column(
            "records_purged_at", sa.DateTime(timezone=True), nullable=True
        ),
    )


def downgrade() -> None:
    op.drop_column("executions", "records_purged_at")
