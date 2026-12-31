"""The messaging library's tables.

Each service copies the ones it uses into its own MetaData with add_tables_to, so that its
migrations and tests cover its whole database.
"""

from datetime import datetime
from enum import StrEnum, auto
from typing import Any
from uuid import UUID

from sqlalchemy import DateTime, Enum, Index, MetaData, String, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# Deterministic constraint names, so that migrations can refer to them. Every service uses the
# same convention, so a copied table keeps the names it has here.
NAMING_CONVENTION = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class JobStatus(StrEnum):
    QUEUED = auto()
    # The job failed MAX_ATTEMPTS times, or it holds an unreadable delivery. It is kept with
    # its last error until an operator requeues it or DEAD_JOB_RETENTION has passed.
    DEAD = auto()


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def string_enum(enum: type[StrEnum], name: str) -> Enum:
    """Return a column type that stores the enum as text with a CHECK constraint.

    Such a column is easier to extend than a native Postgres enum.
    """
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        values_callable=lambda members: [member.value for member in members],
    )


class JobRecord(Base):
    """A queued or dead job: either the service's own work or a received message."""

    __tablename__ = "jobs"
    __table_args__ = (
        # For claim_next, which looks up the most overdue queued job.
        Index(
            "ix_jobs_queued_run_at",
            "run_at",
            postgresql_where=text(f"status = '{JobStatus.QUEUED}'"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.uuidv7())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    kind: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB)
    status: Mapped[JobStatus] = mapped_column(string_enum(JobStatus, "job_status"))
    # The number of failed attempts.
    attempts: Mapped[int]
    # When the job is due. For a dead job, when its last attempt began.
    run_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None]
    # The trace context of the work that queued the job. Without one it is SQL NULL, not JSON
    # null, so that IS NULL finds the jobs without a trace.
    trace_context: Mapped[dict[str, str] | None] = mapped_column(JSONB(none_as_null=True))


class ReceivedMessageRecord(Base):
    """The id of a received message, kept for MESSAGE_ID_RETENTION to recognise duplicates."""

    __tablename__ = "received_messages"

    id: Mapped[UUID] = mapped_column(primary_key=True)
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class OutboxRecord(Base):
    """A message waiting to be published, written in the transaction that sends it."""

    __tablename__ = "outbox"

    id: Mapped[UUID] = mapped_column(primary_key=True, server_default=func.uuidv7())
    type: Mapped[str] = mapped_column(String(32))
    data: Mapped[dict[str, Any]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    # The trace context of the work that sent the message, or SQL NULL, as in JobRecord.
    trace_context: Mapped[dict[str, str] | None] = mapped_column(JSONB(none_as_null=True))


def add_tables_to(metadata: MetaData, *records: type[Base]) -> None:
    """Copy the tables of these records into a service's MetaData.

    The library's queries use its own records, which map to the same table names.
    """
    for record in records:
        Base.metadata.tables[record.__tablename__].to_metadata(metadata)
