"""Index idempotency keys, and rebuild the upcoming bookings index without expired holds.

Revision ID: 0007
Revises: 0006
Create Date: 2026-11-12
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # CONCURRENTLY does not block writes, but it cannot run in a transaction, so a failed run
    # can leave an invalid index behind. Each step drops such an index first, so the migration
    # can be run again.
    with op.get_context().autocommit_block():
        _drop_if_exists("uq_bookings_user_id_idempotency_key")
        op.create_index(
            "uq_bookings_user_id_idempotency_key",
            "bookings",
            ["user_id", "idempotency_key"],
            unique=True,
            postgresql_where=sa.text("idempotency_key IS NOT NULL"),
            postgresql_concurrently=True,
        )
        _rebuild_active_user_index(where="status NOT IN ('cancelled', 'expired')")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        _rebuild_active_user_index(where="status <> 'cancelled'")
        _drop_if_exists("uq_bookings_user_id_idempotency_key")


def _rebuild_active_user_index(where: str) -> None:
    """Rebuild ix_bookings_active_user_id_end with a new condition.

    The new index is built under a temporary name and renamed after the old one is dropped, so
    that queries always have an index to use.
    """
    _drop_if_exists("ix_bookings_active_user_id_end_rebuilt")
    op.create_index(
        "ix_bookings_active_user_id_end_rebuilt",
        "bookings",
        ["user_id", sa.text("upper(period)")],
        postgresql_where=sa.text(where),
        postgresql_concurrently=True,
    )
    _drop_if_exists("ix_bookings_active_user_id_end")
    op.execute(
        "ALTER INDEX ix_bookings_active_user_id_end_rebuilt"
        " RENAME TO ix_bookings_active_user_id_end"
    )


def _drop_if_exists(name: str) -> None:
    op.drop_index(name, table_name="bookings", postgresql_concurrently=True, if_exists=True)
