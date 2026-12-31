"""Tests of the command handlers: each command is stored and run as a job, as the worker does."""

from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from holdfast.messaging.jobs import FIRST_RETRY_DELAY, run_next_job
from holdfast.payments import handlers
from holdfast.payments.handlers import build_handlers
from holdfast.payments.messages import (
    CHARGE_BOOKING,
    CHARGE_DECLINED,
    CHARGE_REFUNDED,
    CHARGE_SUCCEEDED,
    REFUND_BOOKING,
)
from holdfast.payments.provider import Provider
from holdfast.payments.records import ChargeStatus
from tests.support import (
    Ledger,
    ProviderCharges,
    Published,
    Receive,
    Sessions,
    StoredJobs,
    booking_reference,
    charge_command,
)

pytestmark = pytest.mark.anyio


class _AnswerLost(Provider):
    """A provider that acts on each call, but whose answer never reaches the caller."""

    async def charge(self, key: UUID, amount: int, currency: str, payment_method: str) -> bool:
        await super().charge(key, amount, currency, payment_method)
        raise ConnectionError("The provider's answer was lost.")

    async def refund(self, key: UUID) -> None:
        await super().refund(key)
        raise ConnectionError("The provider's answer was lost.")


def _failing(provider: Provider, acted: bool) -> Provider:
    """Return a provider whose calls fail, either before it acts or after, with the answer lost."""
    if acted:
        return _AnswerLost(provider.sessions)
    return Provider(provider.sessions, failure_rate=1)


def _count_calls(monkeypatch: pytest.MonkeyPatch, method: str) -> list[tuple[Any, ...]]:
    """Record the arguments of each call to the provider's method, which runs as usual."""
    calls: list[tuple[Any, ...]] = []
    real = getattr(Provider, method)

    async def counted(self: Provider, *args: Any) -> Any:
        calls.append(args)
        return await real(self, *args)

    monkeypatch.setattr(Provider, method, counted)
    return calls


async def test_a_successful_charge_is_recorded_and_reported(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
    stored_jobs: StoredJobs,
) -> None:
    booking_id = uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(booking_id), now)

    ran = await run_next_job(sessions, build_handlers(provider), now)

    [charge] = await ledger()
    [provider_charge] = await provider_charges()
    assert ran
    assert (charge.booking_id, charge.amount, charge.currency, charge.status) == (
        booking_id,
        2000,
        "EUR",
        ChargeStatus.CHARGED,
    )
    assert (provider_charge.idempotency_key, provider_charge.succeeded) == (booking_id, True)
    assert await published() == [(CHARGE_SUCCEEDED, booking_reference(booking_id))]
    assert await stored_jobs() == []


@pytest.mark.parametrize("card", ["pm_card_declined", "pm_card_unknown"])
async def test_a_declined_charge_is_recorded_and_reported(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
    card: str,
) -> None:
    booking_id = uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(booking_id, card), now)

    await run_next_job(sessions, build_handlers(provider), now)

    [charge] = await ledger()
    [provider_charge] = await provider_charges()
    assert charge.status is ChargeStatus.DECLINED
    assert provider_charge.succeeded is False
    assert await published() == [(CHARGE_DECLINED, booking_reference(booking_id))]


async def test_a_second_command_for_a_booking_already_charged_does_nothing(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    published: Published,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command has a new message id, so the ledger must reject it, not the inbox."""
    booking_id = uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(booking_id), now)
    await run_next_job(sessions, build_handlers(provider), now)
    calls = _count_calls(monkeypatch, "charge")
    await receive(CHARGE_BOOKING, charge_command(booking_id, "pm_card_declined"), now)

    ran = await run_next_job(sessions, build_handlers(provider), now)

    assert ran
    assert calls == []
    assert await published() == [(CHARGE_SUCCEEDED, booking_reference(booking_id))]


@pytest.mark.parametrize(
    ("acted", "card", "status", "reply"),
    [
        (False, "pm_card_ok", ChargeStatus.CHARGED, CHARGE_SUCCEEDED),
        (True, "pm_card_ok", ChargeStatus.CHARGED, CHARGE_SUCCEEDED),
        (True, "pm_card_declined", ChargeStatus.DECLINED, CHARGE_DECLINED),
    ],
    ids=["refused before charging", "answer lost after charging", "answer lost after declining"],
)
async def test_a_failed_charge_attempt_is_retried_under_the_same_key(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
    stored_jobs: StoredJobs,
    acted: bool,
    card: str,
    status: ChargeStatus,
    reply: str,
) -> None:
    """The booking id is the idempotency key of the charge.

    A retry can therefore neither charge twice nor change the outcome.
    """
    booking_id = uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(booking_id, card), now)

    await run_next_job(sessions, build_handlers(_failing(provider, acted)), now)
    [failed] = await stored_jobs()
    after_failure = (await ledger(), len(await provider_charges()), await published())
    await run_next_job(sessions, build_handlers(provider), now + FIRST_RETRY_DELAY)

    [charge] = await ledger()
    assert failed.attempts == 1
    assert after_failure == ([], 1 if acted else 0, [])
    assert charge.status is status
    assert len(await provider_charges()) == 1
    assert await published() == [(reply, booking_reference(booking_id))]
    assert await stored_jobs() == []


@pytest.mark.parametrize(
    ("card", "delay"),
    [("pm_card_slow", timedelta(0)), ("pm_card_ok", timedelta(seconds=30))],
    ids=["a slow card", "a provider slower than the timeout"],
)
async def test_a_first_answer_too_slow_times_out_and_its_retry_finds_the_charge(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
    stored_jobs: StoredJobs,
    monkeypatch: pytest.MonkeyPatch,
    card: str,
    delay: timedelta,
) -> None:
    monkeypatch.setattr(handlers, "PROVIDER_TIMEOUT", timedelta(seconds=2))
    slow = Provider(provider.sessions, delay=delay)
    booking_id = uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(booking_id, card), now)

    await run_next_job(sessions, build_handlers(slow), now)
    [timed_out] = await stored_jobs()
    await run_next_job(sessions, build_handlers(slow), now + FIRST_RETRY_DELAY)

    [charge] = await ledger()
    assert (timed_out.attempts, timed_out.last_error) == (1, "TimeoutError: ")
    assert charge.status is ChargeStatus.CHARGED
    assert len(await provider_charges()) == 1
    assert await published() == [(CHARGE_SUCCEEDED, booking_reference(booking_id))]


async def test_a_command_that_breaks_the_contract_fails_before_the_provider_is_called(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    stored_jobs: StoredJobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _count_calls(monkeypatch, "charge")
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(uuid4()) | {"amount": 0}, now)

    await run_next_job(sessions, build_handlers(provider), now)

    [failed] = await stored_jobs()
    assert failed.attempts == 1
    assert calls == []


async def test_a_refund_requested_twice_is_made_recorded_and_reported_once(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
    stored_jobs: StoredJobs,
) -> None:
    """A duplicate refund command is expected: it does nothing, and its job succeeds."""
    booking_id = uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(booking_id), now)
    await run_next_job(sessions, build_handlers(provider), now)

    await receive(REFUND_BOOKING, booking_reference(booking_id), now)
    await run_next_job(sessions, build_handlers(provider), now)
    [refunded] = await provider_charges()
    await receive(REFUND_BOOKING, booking_reference(booking_id), now)
    await run_next_job(sessions, build_handlers(provider), now)

    [charge] = await ledger()
    [provider_charge] = await provider_charges()
    assert charge.status is ChargeStatus.REFUNDED
    assert provider_charge.refunded_at is not None
    assert provider_charge.refunded_at == refunded.refunded_at
    assert await published() == [
        (CHARGE_SUCCEEDED, booking_reference(booking_id)),
        (CHARGE_REFUNDED, booking_reference(booking_id)),
    ]
    assert await stored_jobs() == []


@pytest.mark.parametrize(
    "acted", [False, True], ids=["refused before refunding", "answer lost after refunding"]
)
async def test_a_failed_refund_attempt_is_retried_and_refunds_once(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    ledger: Ledger,
    provider_charges: ProviderCharges,
    published: Published,
    acted: bool,
) -> None:
    booking_id = uuid4()
    now = datetime.now(UTC)
    await receive(CHARGE_BOOKING, charge_command(booking_id), now)
    await run_next_job(sessions, build_handlers(provider), now)
    await receive(REFUND_BOOKING, booking_reference(booking_id), now)

    await run_next_job(sessions, build_handlers(_failing(provider, acted)), now)
    [unrefunded] = await ledger()
    [after_failure] = await provider_charges()
    replies_after_failure = await published()
    await run_next_job(sessions, build_handlers(provider), now + FIRST_RETRY_DELAY)

    [charge] = await ledger()
    [provider_charge] = await provider_charges()
    assert unrefunded.status is ChargeStatus.CHARGED
    assert (after_failure.refunded_at is not None) is acted
    assert replies_after_failure == [(CHARGE_SUCCEEDED, booking_reference(booking_id))]
    assert charge.status is ChargeStatus.REFUNDED
    if acted:
        assert provider_charge.refunded_at == after_failure.refunded_at
    assert await published() == [
        (CHARGE_SUCCEEDED, booking_reference(booking_id)),
        (CHARGE_REFUNDED, booking_reference(booking_id)),
    ]


@pytest.mark.parametrize("card", [None, "pm_card_declined"], ids=["never charged", "declined"])
async def test_a_refund_of_a_charge_that_did_not_succeed_fails_and_moves_no_money(
    sessions: Sessions,
    provider: Provider,
    receive: Receive,
    provider_charges: ProviderCharges,
    published: Published,
    stored_jobs: StoredJobs,
    monkeypatch: pytest.MonkeyPatch,
    card: str | None,
) -> None:
    """The booking service never requests such a refund, so the failed job serves as an alarm."""
    booking_id = uuid4()
    now = datetime.now(UTC)
    if card is not None:
        await receive(CHARGE_BOOKING, charge_command(booking_id, card), now)
        await run_next_job(sessions, build_handlers(provider), now)
    replies_before = await published()
    calls = _count_calls(monkeypatch, "refund")
    await receive(REFUND_BOOKING, booking_reference(booking_id), now)

    await run_next_job(sessions, build_handlers(provider), now)

    [failed] = await stored_jobs()
    assert failed.attempts == 1
    assert (failed.last_error or "").startswith("NothingToRefundError")
    assert calls == []
    assert [provider_charge.refunded_at for provider_charge in await provider_charges()] == (
        [None] if card else []
    )
    assert await published() == replies_before
