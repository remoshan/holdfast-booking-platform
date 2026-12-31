"""The simulated payment provider, which moves no real money.

Like an external provider, it keeps its records in a separate table and writes them in separate
transactions, so a charge survives the failure of the job that requested it.

Each call has an idempotency key, the booking's id. A repeated call gets the first answer again
and moves no money, so a retry after a timeout or a crash finds the existing charge.
"""

import asyncio
import random
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.payments.records import ProviderChargeRecord

# The card decides the outcome, so that tests and demonstrations can choose it. These are
# charged. Any other card, such as pm_card_declined, is declined.
CHARGEABLE_CARDS = frozenset({"pm_card_ok", "pm_card_slow"})
# Charged, but the first call never returns. The caller times out, and its retry finds the
# charge.
SLOW_CARD = "pm_card_slow"


class ProviderUnavailableError(Exception):
    """The provider refused the call before doing anything."""


@dataclass(frozen=True, slots=True)
class Provider:
    # On a separate engine, so that the provider's commits are never part of a job's
    # transaction.
    sessions: async_sessionmaker[AsyncSession]
    # How long to hold back the first answer to each charge and refund. A repeated call is
    # answered immediately.
    delay: timedelta = timedelta(0)
    # The share of calls refused before anything is done.
    failure_rate: float = 0

    async def charge(self, key: UUID, amount: int, currency: str, payment_method: str) -> bool:
        """Charge the amount once per key. Return False if the card was declined."""
        self._simulate_outage()
        async with self.sessions() as session, session.begin():
            succeeded = await session.scalar(
                insert(ProviderChargeRecord)
                .values(
                    idempotency_key=key,
                    amount=amount,
                    currency=currency,
                    succeeded=payment_method in CHARGEABLE_CARDS,
                )
                .on_conflict_do_nothing()
                .returning(ProviderChargeRecord.succeeded)
            )
            first_call = succeeded is not None
            if not first_call:
                succeeded = await session.scalar(
                    select(ProviderChargeRecord.succeeded).where(
                        ProviderChargeRecord.idempotency_key == key
                    )
                )
        if first_call:
            if payment_method == SLOW_CARD:
                await asyncio.Event().wait()  # Never returns: the caller times out.
            await asyncio.sleep(self.delay.total_seconds())
        return bool(succeeded)

    async def refund(self, key: UUID) -> None:
        """Refund the charge made under the key in full. Repeating a refund changes nothing."""
        self._simulate_outage()
        async with self.sessions() as session, session.begin():
            charge = await session.get(ProviderChargeRecord, key, with_for_update=True)
            if charge is None or not charge.succeeded:
                raise LookupError(f"The provider has no charge {key} to refund.")
            first_call = charge.refunded_at is None
            if first_call:
                charge.refunded_at = datetime.now(UTC)
        if first_call:
            await asyncio.sleep(self.delay.total_seconds())

    def _simulate_outage(self) -> None:
        # The simulation needs no cryptographic randomness.
        if random.random() < self.failure_rate:  # noqa: S311
            raise ProviderUnavailableError("The payment provider is unavailable.")
