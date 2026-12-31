"""Keep the trace of the work that queued each job and sent each message.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Adding a nullable column without a default changes only the catalog, so the lock is
    # brief. Existing jobs and messages have no context, so each starts a new trace.
    op.add_column("jobs", sa.Column("trace_context", postgresql.JSONB(), nullable=True))
    op.add_column("outbox", sa.Column("trace_context", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    op.drop_column("outbox", "trace_context")
    op.drop_column("jobs", "trace_context")
