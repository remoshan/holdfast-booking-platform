"""The payments service's tables: the ledger, the provider's charges and the messaging tables."""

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
    """A ledger entry: the outcome of a booking's charge, kept permanently.

    It is written after the provider has answered, in the transaction that sends the reply, so
    there is no pending status. A refund changes the status later.
    """

    __tablename__ = "charges"
    __table_args__ = (CheckConstraint("amount > 0", name="amount_positive"),)

    booking_id: Mapped[UUID] = mapped_column(primary_key=True)
    # In minor units of the currency.
    amount: Mapped[int]
    currency: Mapped[str] = mapped_column(String(3))
    status: Mapped[ChargeStatus] = mapped_column(string_enum(ChargeStatus, "charge_status"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ProviderChargeRecord(Base):
    """A charge in the simulated provider's records.

    Only the provider writes to this table, in separate transactions, as an external system
    would.
    """

    __tablename__ = "provider_charges"
    __table_args__ = (
        CheckConstraint("succeeded OR refunded_at IS NULL", name="refunded_only_if_succeeded"),
    )

    idempotency_key: Mapped[UUID] = mapped_column(primary_key=True)
    amount: Mapped[int]
    currency: Mapped[str] = mapped_column(String(3))
    # False for a declined charge, which is stored so that a retry gets the same answer.
    succeeded: Mapped[bool]
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# Registers the messaging library's tables, so that the migrations, the schema test and the
# tests' clean-up cover the whole database.
add_tables_to(Base.metadata, JobRecord, ReceivedMessageRecord, OutboxRecord)
