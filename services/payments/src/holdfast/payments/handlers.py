"""Handles each command: calls the provider, records the outcome in the ledger and replies.

The ledger entry and the reply commit together in the job's transaction. If an attempt fails
after the provider has acted, because the call timed out or the worker stopped, neither is
written, and the retry calls the provider with the same idempotency key. The provider repeats
its first answer without moving money again, so each booking is charged at most once and
refunded at most once.
"""

import asyncio
from datetime import datetime, timedelta
from functools import partial

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.messaging import outbox
from holdfast.messaging.jobs import Handler, Payload
from holdfast.payments.messages import (
    CHARGE_BOOKING,
    CHARGE_DECLINED,
    CHARGE_REFUNDED,
    CHARGE_SUCCEEDED,
    REFUND_BOOKING,
    ChargeBooking,
    Outcome,
    RefundBooking,
)
from holdfast.payments.provider import Provider
from holdfast.payments.records import ChargeRecord, ChargeStatus

# Upper bound on a call to the provider, after which the job fails and is retried. The worker's
# idle-in-transaction limit is derived from this value.
PROVIDER_TIMEOUT = timedelta(seconds=10)


class NothingToRefundError(Exception):
    """The booking has no successful charge to refund.

    The booking service requests a refund only after a successful charge, so this means a bug.
    The job fails, and no money is moved.
    """


def build_handlers(provider: Provider) -> dict[str, Handler]:
    """Return the handler of each message type that the service receives."""
    return {
        CHARGE_BOOKING: partial(_charge, provider),
        REFUND_BOOKING: partial(_refund, provider),
    }


async def _charge(
    provider: Provider, session: AsyncSession, payload: Payload, now: datetime
) -> None:
    command = ChargeBooking.model_validate(payload["data"])
    if await session.get(ChargeRecord, command.booking_id) is not None:
        return  # Duplicate command: the outcome is recorded and the reply sent.
    async with asyncio.timeout(PROVIDER_TIMEOUT.total_seconds()):
        charged = await provider.charge(
            command.booking_id, command.amount, command.currency, command.payment_method
        )
    recorded = await session.scalar(
        insert(ChargeRecord)
        .values(
            booking_id=command.booking_id,
            amount=command.amount,
            currency=command.currency,
            status=ChargeStatus.CHARGED if charged else ChargeStatus.DECLINED,
        )
        .on_conflict_do_nothing()
        .returning(ChargeRecord.booking_id)
    )
    # A duplicate command that ran concurrently may have recorded the outcome first. Only the
    # job that recorded it replies.
    if recorded is not None:
        outcome = Outcome(organisation_id=command.organisation_id, booking_id=command.booking_id)
        await outbox.publish(session, CHARGE_SUCCEEDED if charged else CHARGE_DECLINED, outcome)


async def _refund(
    provider: Provider, session: AsyncSession, payload: Payload, now: datetime
) -> None:
    command = RefundBooking.model_validate(payload["data"])
    charge = await session.get(ChargeRecord, command.booking_id, with_for_update=True)
    if charge is not None and charge.status is ChargeStatus.REFUNDED:
        return  # Duplicate command: the refund is recorded and the reply sent.
    if charge is None or charge.status is not ChargeStatus.CHARGED:
        raise NothingToRefundError(f"Booking {command.booking_id} has no charge to refund.")
    async with asyncio.timeout(PROVIDER_TIMEOUT.total_seconds()):
        await provider.refund(command.booking_id)
    charge.status = ChargeStatus.REFUNDED
    outcome = Outcome(organisation_id=command.organisation_id, booking_id=command.booking_id)
    await outbox.publish(session, CHARGE_REFUNDED, outcome)
