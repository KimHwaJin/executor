"""Track probe generations, purge retries and tenant streams after purge."""

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("runtime_targets", sa.Column("probe_generation", sa.Uuid()))
    op.add_column(
        "executions", sa.Column("purge_retry_at", sa.DateTime(timezone=True))
    )
    op.create_table(
        "purged_stream_tenants",
        sa.Column("tenant_id", sa.String(64), primary_key=True),
    )


def downgrade() -> None:
    op.drop_table("purged_stream_tenants")
    op.drop_column("executions", "purge_retry_at")
    op.drop_column("runtime_targets", "probe_generation")
