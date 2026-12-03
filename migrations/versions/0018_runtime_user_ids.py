"""Number each tenant's users for the Runtime.

A Runtime runs a user's code under an operating-system user ID of its own,
derived from the row's ``id``. Rows are only ever added, so an ID is never
handed to a second user.

Revision ID: 0018
Revises: 0017
"""

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "runtime_user_ids",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("tenant_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_runtime_user_ids")),
        sa.UniqueConstraint(
            "tenant_id", "user_id", name="uq_runtime_user_ids_tenant_user"
        ),
    )


def downgrade() -> None:
    op.drop_table("runtime_user_ids")
