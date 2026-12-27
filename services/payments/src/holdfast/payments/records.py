"""The payments service's tables: the ledger of charges, the simulated provider's own books, and the
messaging library's job queue, inbox and outbox."""

from datetime import datetime
from enum import StrEnum, auto
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, MetaData, String, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from holdfast.messaging.records import (
    NAMING_CONVENTION,
    JobRecord,
    OutboxRecord,
    ReceivedMessageRecord,
    add_tables_to,
    string_enum,
)


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class ChargeStatus(StrEnum):
    CHARGED = auto()
    DECLINED = auto()
    REFUNDED = auto()


class ChargeRecord(Base):
    """The ledger: the outcome of each booking's charge, kept for good. A row is written only once
    the provider has answered, in the transaction that sends the reply, so no row waits for an
    answer; a refund later changes its status."""

    __tablename__ = "charges"
    __table_args__ = (CheckConstraint("amount > 0", name="amount_positive"),)

    booking_id: Mapped[UUID] = mapped_column(primary_key=True)
    amount: Mapped[int]
    """In minor units of the currency."""
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[ChargeStatus] = mapped_column(string_enum(ChargeStatus, "charge_status"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProviderChargeRecord(Base):
    """The simulated provider's own books, which only the provider writes, in transactions of its
    own, as an outside system would keep them."""

    __tablename__ = "provider_charges"
    __table_args__ = (
        CheckConstraint("succeeded OR refunded_at IS NULL", name="refunded_only_if_succeeded"),
    )

    idempotency_key: Mapped[UUID] = mapped_column(primary_key=True)
    amount: Mapped[int]
    currency: Mapped[str] = mapped_column(String(3))
    succeeded: Mapped[bool]
    """False for a decline, which is kept too, so that a retry gets the same answer."""
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Copied in, so the migrations, the schema test and the tests' cleanup see the whole database.
add_tables_to(Base.metadata, JobRecord, ReceivedMessageRecord, OutboxRecord)
