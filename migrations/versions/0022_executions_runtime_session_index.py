"""Index the Executions that hold a Runtime session on each Target.

Admission counts a Target's sessions awaiting cleanup on every claim.
Almost every row has no session, so the plain index on the Target still
reads the whole history of a Target.

Building the index reads the whole table and holds off every write to
it meanwhile, lease heartbeats included. The build is therefore given
``BUILD_SECONDS`` and no more: on a table too large for that, startup
stops with ``IndexBuildTimeoutError`` and nothing has changed. The
operator then builds the index without holding the table,

    CREATE INDEX CONCURRENTLY ix_executions_runtime_target_session
        ON executions (runtime_target_id)
        WHERE runtime_session_id IS NOT NULL;

and starts again; this migration finds the index in place.

Revision ID: 0022
Revises: 0021
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.exc import DBAPIError

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

_INDEX = "ix_executions_runtime_target_session"
_HOLDS_SESSION = "runtime_session_id IS NOT NULL"
# Well inside the lease a running Execution renews, so a build that is
# cut off has failed no run.
BUILD_SECONDS = 10
_QUERY_CANCELED = "57014"


class IndexBuildTimeoutError(RuntimeError):
    """The table is too large to index while writes wait."""

    sqlstate = _QUERY_CANCELED


class IndexNotValidError(RuntimeError):
    """An index of this name exists but PostgreSQL will not use it."""


def upgrade() -> None:
    if op.get_context().as_sql or op.get_bind().dialect.name != "postgresql":
        _create_index()
        return
    bind = op.get_bind()
    allowed = int(
        bind.scalar(
            sa.text(
                "SELECT setting FROM pg_settings"
                " WHERE name = 'statement_timeout'"
            )
        )
    )
    limit = BUILD_SECONDS * 1000
    _set_statement_timeout(min(allowed, limit) if allowed else limit)
    try:
        _create_index()
    except DBAPIError as exc:
        if getattr(exc.orig, "sqlstate", None) != _QUERY_CANCELED:
            raise
        raise IndexBuildTimeoutError(
            f"{_INDEX} was not built within the time writes may wait."
            " Create it with CREATE INDEX CONCURRENTLY, then start again."
        ) from exc
    _set_statement_timeout(allowed)
    # An index left by an interrupted CREATE INDEX CONCURRENTLY exists
    # by name but is never used.
    if not bind.scalar(
        sa.text(
            "SELECT indisvalid FROM pg_index"
            " WHERE indexrelid = to_regclass(:name)"
        ),
        {"name": _INDEX},
    ):
        raise IndexNotValidError(
            f"{_INDEX} exists but is not valid. Drop it and create it"
            " again with CREATE INDEX CONCURRENTLY."
        )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="executions", if_exists=True)


def _create_index() -> None:
    op.create_index(
        _INDEX,
        "executions",
        ["runtime_target_id"],
        unique=False,
        postgresql_where=sa.text(_HOLDS_SESSION),
        sqlite_where=sa.text(_HOLDS_SESSION),
        if_not_exists=True,
    )


def _set_statement_timeout(milliseconds: int) -> None:
    op.get_bind().execute(
        sa.text("SELECT set_config('statement_timeout', :value, true)"),
        {"value": f"{milliseconds}ms"},
    )
