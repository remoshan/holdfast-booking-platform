"""Track each booking's payment, and receive the payments service's replies.

Revision ID: 0011
Revises: 0010
Create Date: 2026-11-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Adding a nullable column without a default changes only the catalog, and checks added as NOT
    # VALID apply to new writes without scanning existing rows. The lock is therefore brief: about
    # 20 ms with a million bookings. Migration 0012 validates the checks without blocking writes.
    op.add_column("bookings", sa.Column("payment_status", sa.String(length=32), nullable=True))
    op.create_check_constraint(
        op.f("ck_bookings_payment_status"),
        "bookings",
        "payment_status IN ('charging', 'paid', 'declined', 'refunding', 'refunded')",
        postgresql_not_valid=True,
    )
    op.create_check_constraint(
        op.f("ck_bookings_paid_exactly_when_confirmed"),
        "bookings",
        "payment_status IS NULL OR (status = 'confirmed') = (payment_status = 'paid')",
        postgresql_not_valid=True,
    )
    # Written out in full, so that later changes to the messaging library do not alter this
    # migration.
    op.create_table(
        "received_messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_received_messages")),
    )


def downgrade() -> None:
    # Refuse while a charge or a refund is in flight, because its outcome could not be settled
    # without the column. The lock, which dropping the column needs anyway, keeps new ones from
    # starting after the count. Once this has run, cancelling a paid booking refunds nothing.
    op.execute("LOCK TABLE bookings IN ACCESS EXCLUSIVE MODE")
    in_flight = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM bookings WHERE payment_status IN ('charging', 'refunding')")
    )
    if in_flight:
        # The later migrations are already undone, but the running code needs them to settle
        # these payments: for example, the trace columns of 0013.
        raise RuntimeError(
            f"Bookings with a charge or a refund in flight: {in_flight}. Run `alembic upgrade"
            " head` to apply the later migrations again, so that the services can settle them,"
            " then undo this migration once they have."
        )
    op.drop_table("received_messages")
    op.drop_column("bookings", "payment_status")
