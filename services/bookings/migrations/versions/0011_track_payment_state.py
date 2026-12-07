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
    # A nullable column with no default changes only the catalogue, and checks added NOT VALID
    # hold for every write from now on without scanning the bookings already there. So the lock
    # on bookings lasts an instant, about 20 milliseconds over make seed's million bookings;
    # migration 0012 validates the checks while writes go on.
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
    # The messaging library's table of received message ids, written out in full so this
    # migration never changes when the library does.
    op.create_table(
        "received_messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "received_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_received_messages")),
    )


def downgrade() -> None:
    # Dropping the column would lose track of money still moving, so wait for it to settle.
    # Afterwards a paid booking looks like one confirmed before payments existed, and cancelling
    # it refunds nothing. The table is locked first, as dropping the column would lock it anyway,
    # so that no charge or refund can start between the count and the drop.
    op.execute("LOCK TABLE bookings IN ACCESS EXCLUSIVE MODE")
    in_flight = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM bookings WHERE payment_status IN ('charging', 'refunding')")
    )
    if in_flight:
        # The migrations after this one are undone by now, and the code still serving may need
        # them, as from 0013 it needs the trace columns, to settle that money.
        raise RuntimeError(
            f"Bookings with a charge or a refund in flight: {in_flight}. Run `alembic upgrade"
            " head` to apply the later migrations again, so that the services can settle them,"
            " then undo this migration once they have."
        )
    op.drop_table("received_messages")
    op.drop_column("bookings", "payment_status")
