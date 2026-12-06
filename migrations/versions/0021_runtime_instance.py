"""Record the kernel process each Execution's Steps run on.

Nullable: an Execution started before this column records the process of
its next Step, and an older Jupyter extension reports none.

Revision ID: 0021
Revises: 0020
"""

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "executions",
        sa.Column("runtime_instance_id", sa.String(255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("executions", "runtime_instance_id")
