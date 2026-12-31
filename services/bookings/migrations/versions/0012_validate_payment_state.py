"""Check the payment state of the bookings that existed before migration 0011.

Revision ID: 0012
Revises: 0011
Create Date: 2026-11-27
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Validating scans every booking but takes only a SHARE UPDATE EXCLUSIVE lock, so reads and
    # writes continue. The two checks together take 0.6 to 0.7 s for a million bookings on a
    # development machine. Running this again is safe: a valid check is not scanned again.
    op.execute("ALTER TABLE bookings VALIDATE CONSTRAINT ck_bookings_payment_status")
    op.execute("ALTER TABLE bookings VALIDATE CONSTRAINT ck_bookings_paid_exactly_when_confirmed")


def downgrade() -> None:
    # Nothing to undo: the downgrade of 0011 drops the checks with the column.
    pass
