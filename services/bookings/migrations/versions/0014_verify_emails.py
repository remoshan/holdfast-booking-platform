"""Record whether each account's email address is verified, and the link sent to verify it.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-20
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Nullable columns without a default change only the catalog. Every account made before them
    # is unverified, and must ask for a link before it can book. Each is added only if missing:
    # a run whose index build failed leaves them behind, and so does undoing this migration.
    for column in (
        sa.Column("email_verified_at", sa.DateTime(timezone=True)),
        sa.Column("verification_token_hash", sa.String()),
        sa.Column("verification_token_expires_at", sa.DateTime(timezone=True)),
    ):
        op.add_column("users", column, if_not_exists=True)
    # Built concurrently, so accounts can register and change passwords meanwhile (ADR-0011).
    # Such a statement runs outside a transaction, so it first drops what a failed run left.
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_users_verification_token_hash")
        op.create_index(
            "uq_users_verification_token_hash",
            "users",
            ["verification_token_hash"],
            unique=True,
            postgresql_where=sa.text("verification_token_hash IS NOT NULL"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    # Only the index goes. The columns stay, ignored by the code before this migration, so that
    # applying it again keeps every account's verification, instead of locking every account out
    # of booking until each asks for a new link.
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_users_verification_token_hash")
