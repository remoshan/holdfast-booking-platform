"""Let each worker, not the database, decide which kinds of job it runs.

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-25
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The job queue belongs to the messaging library, and the kinds of a service's jobs are
    # defined by the handlers that its worker registers. A job of an unknown kind fails like
    # any other job. Dropping a CHECK constraint does not scan the table.
    op.drop_constraint(op.f("ck_jobs_job_kind"), "jobs", type_="check")


def downgrade() -> None:
    # Jobs of other kinds would violate the constraint, and the older worker cannot run them.
    op.execute("DELETE FROM jobs WHERE kind NOT IN ('expire_hold', 'send_reminder')")
    op.create_check_constraint(
        op.f("ck_jobs_job_kind"), "jobs", "kind IN ('expire_hold', 'send_reminder')"
    )
