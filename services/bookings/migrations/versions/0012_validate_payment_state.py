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
    # Validating scans every booking, but takes only a SHARE UPDATE EXCLUSIVE lock, so reads and
    # writes carry on meanwhile: 0.6 to 0.7 seconds for both checks over make seed's million
    # bookings on a development machine. Running it again finds the checks valid and scans
    # nothing.
    op.execute("ALTER TABLE bookings VALIDATE CONSTRAINT ck_bookings_payment_status")
    op.execute("ALTER TABLE bookings VALIDATE CONSTRAINT ck_bookings_paid_exactly_when_confirmed")


def downgrade() -> None:
    # A check once validated stays valid; migration 0011's downgrade drops it with its column.
    pass
