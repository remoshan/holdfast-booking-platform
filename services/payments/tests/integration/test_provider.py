"""Tests of the simulated payment provider."""

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest

from holdfast.payments.provider import Provider, ProviderUnavailableError
from tests.support import ProviderCharges

pytestmark = pytest.mark.anyio

# The caller's timeout, which a delayed first answer exceeds and a repeated call does not.
CALLER_TIMEOUT_SECONDS = 2


@pytest.mark.parametrize(
    ("card", "charged"),
    [("pm_card_ok", True), ("pm_card_declined", False), ("pm_card_unknown", False)],
)
async def test_the_card_decides_whether_a_charge_succeeds(
    provider: Provider, provider_charges: ProviderCharges, card: str, charged: bool
) -> None:
    key = uuid4()

    answer = await provider.charge(key, 2000, "EUR", card)

    [provider_charge] = await provider_charges()
    assert answer is charged
    assert (
        provider_charge.idempotency_key,
        provider_charge.amount,
        provider_charge.currency,
        provider_charge.succeeded,
    ) == (
        key,
        2000,
        "EUR",
        charged,
    )


@pytest.mark.parametrize(
    ("first_card", "second_card", "answer"),
    [("pm_card_ok", "pm_card_declined", True), ("pm_card_declined", "pm_card_ok", False)],
    ids=["charged first", "declined first"],
)
async def test_a_repeated_key_returns_the_first_answer_without_a_new_charge(
    provider: Provider,
    provider_charges: ProviderCharges,
    first_card: str,
    second_card: str,
    answer: bool,
) -> None:
    key = uuid4()

    first = await provider.charge(key, 2000, "EUR", first_card)
    again = await provider.charge(key, 5000, "USD", second_card)

    [provider_charge] = await provider_charges()
    assert (first, again) == (answer, answer)
    assert (provider_charge.amount, provider_charge.currency, provider_charge.succeeded) == (
        2000,
        "EUR",
        answer,
    )


async def test_a_charge_is_refunded_once(
    provider: Provider, provider_charges: ProviderCharges
) -> None:
    key = uuid4()
    await provider.charge(key, 2000, "EUR", "pm_card_ok")

    await provider.refund(key)
    [refunded] = await provider_charges()
    await provider.refund(key)
    [again] = await provider_charges()

    assert refunded.refunded_at is not None
    assert again.refunded_at == refunded.refunded_at


@pytest.mark.parametrize("card", [None, "pm_card_declined"], ids=["never charged", "declined"])
async def test_only_a_charge_that_succeeded_can_be_refunded(
    provider: Provider, provider_charges: ProviderCharges, card: str | None
) -> None:
    key = uuid4()
    if card is not None:
        await provider.charge(key, 2000, "EUR", card)

    with pytest.raises(LookupError):
        await provider.refund(key)

    assert [provider_charge.refunded_at for provider_charge in await provider_charges()] == (
        [None] if card else []
    )


async def test_a_slow_card_is_charged_but_answers_too_late_the_first_time(
    provider: Provider, provider_charges: ProviderCharges
) -> None:
    key = uuid4()

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(CALLER_TIMEOUT_SECONDS):
            await provider.charge(key, 2000, "EUR", "pm_card_slow")
    [provider_charge] = await provider_charges()
    async with asyncio.timeout(CALLER_TIMEOUT_SECONDS):
        retried = await provider.charge(key, 2000, "EUR", "pm_card_slow")

    assert provider_charge.succeeded
    assert retried is True


async def test_a_first_answer_delayed_past_the_callers_timeout_leaves_the_charge_made(
    provider: Provider, provider_charges: ProviderCharges
) -> None:
    """The provider answers a repeated call immediately from its stored charge."""
    slow = Provider(provider.sessions, delay=timedelta(seconds=30))
    key = uuid4()

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(CALLER_TIMEOUT_SECONDS):
            await slow.charge(key, 2000, "EUR", "pm_card_ok")
    [provider_charge] = await provider_charges()
    async with asyncio.timeout(CALLER_TIMEOUT_SECONDS):
        retried = await slow.charge(key, 2000, "EUR", "pm_card_ok")

    assert provider_charge.succeeded
    assert retried is True


async def test_a_first_refund_answer_delayed_past_the_callers_timeout_leaves_the_refund_made(
    provider: Provider, provider_charges: ProviderCharges
) -> None:
    """The provider answers a repeated refund immediately and refunds nothing more."""
    slow = Provider(provider.sessions, delay=timedelta(seconds=30))
    key = uuid4()
    await provider.charge(key, 2000, "EUR", "pm_card_ok")

    with pytest.raises(TimeoutError):
        async with asyncio.timeout(CALLER_TIMEOUT_SECONDS):
            await slow.refund(key)
    [refunded] = await provider_charges()
    async with asyncio.timeout(CALLER_TIMEOUT_SECONDS):
        await slow.refund(key)

    [provider_charge] = await provider_charges()
    assert refunded.refunded_at is not None
    assert provider_charge.refunded_at == refunded.refunded_at


async def test_a_provider_that_refuses_every_call_does_nothing(
    provider: Provider, provider_charges: ProviderCharges
) -> None:
    down = Provider(provider.sessions, failure_rate=1)
    key = uuid4()

    with pytest.raises(ProviderUnavailableError):
        await down.charge(key, 2000, "EUR", "pm_card_ok")
    nothing_charged = await provider_charges()
    await provider.charge(key, 2000, "EUR", "pm_card_ok")
    with pytest.raises(ProviderUnavailableError):
        await down.refund(key)

    [provider_charge] = await provider_charges()
    assert nothing_charged == []
    assert provider_charge.refunded_at is None
