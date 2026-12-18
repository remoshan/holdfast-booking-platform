"""Many requests for one slot, or one booking, at the same moment: the database decides who wins."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Coroutine
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient, Response

from holdfast.bookings.repositories import bookings

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]
type Book = Callable[..., Awaitable[Response]]
type Members = Callable[[int], Awaitable[list[dict[str, str]]]]

SIMULTANEOUS_REQUESTS = 50
POOLED_CONNECTIONS = 5  # SQLAlchemy's default pool_size: idle connections the pool keeps open


def _clock(minutes_after_opening: int) -> str:
    hours, minutes = divmod(8 * 60 + minutes_after_opening, 60)
    return f"{hours:02}:{minutes:02}"


async def _open_pooled_connections(client: AsyncClient) -> None:
    """Connect before the race, as a running server would have.

    Opening a connection takes longer than a whole booking, so on a cold pool the first request
    finishes before the others can start their transactions, and a race could go unnoticed.
    """
    await asyncio.gather(*(client.get("/health") for _ in range(POOLED_CONNECTIONS)))


async def test_only_one_of_many_simultaneous_requests_for_a_slot_succeeds(
    client: AsyncClient, organisation: Json, resource: Json, book: Book, members: Members
) -> None:
    """Each request comes from a member of its own, so that none waits for another on one
    member's lock: they reach the INSERT together, and the exclusion constraint decides."""
    racers = await members(SIMULTANEOUS_REQUESTS)
    await _open_pooled_connections(client)

    responses = await asyncio.gather(*(book("09:00", "10:00", headers=racer) for racer in racers))

    assert Counter(response.status_code for response in responses) == {
        status.HTTP_201_CREATED: 1,
        status.HTTP_409_CONFLICT: SIMULTANEOUS_REQUESTS - 1,
    }
    conflicts = [response for response in responses if response.status_code == 409]
    assert all(response.json()["type"].endswith("#booking-conflict") for response in conflicts)
    stored = await client.get(
        f"/organisations/{organisation['id']}/resources/{resource['id']}/bookings"
    )
    assert len(stored.json()["items"]) == 1


async def test_simultaneous_retries_with_one_idempotency_key_make_one_booking(
    client: AsyncClient, organisation: Json, resource: Json, book: Book
) -> None:
    """One member's retries take turns on the member's lock, so each finds the booking that the
    first one made."""
    await _open_pooled_connections(client)
    key = {"Idempotency-Key": str(uuid4())}

    responses = await asyncio.gather(
        *(book("09:00", "10:00", headers=key) for _ in range(SIMULTANEOUS_REQUESTS))
    )

    assert {response.status_code for response in responses} == {status.HTTP_201_CREATED}
    assert len({response.json()["id"] for response in responses}) == 1
    stored = await client.get(
        f"/organisations/{organisation['id']}/resources/{resource['id']}/bookings"
    )
    assert len(stored.json()["items"]) == 1


async def test_simultaneous_requests_for_different_slots_all_succeed(
    client: AsyncClient, book: Book, members: Members
) -> None:
    """Each from a member of its own, so that they reach the INSERT together."""
    # Forty back-to-back 15-minute slots fill the 08:00 to 18:00 opening hours exactly.
    slots = [(_clock(offset), _clock(offset + 15)) for offset in range(0, 10 * 60, 15)]
    racers = await members(len(slots))
    await _open_pooled_connections(client)

    responses = await asyncio.gather(
        *(
            book(start, end, headers=racer)
            for (start, end), racer in zip(slots, racers, strict=True)
        )
    )

    assert [response.status_code for response in responses] == [201] * len(slots)


async def test_simultaneous_payments_for_one_booking_charge_it_once(
    app: FastAPI,
    client: AsyncClient,
    organisation: Json,
    book: Book,
    pay: Callable[..., Coroutine[Any, Any, Response]],
    published: Callable[[], Awaitable[list[tuple[str, Json]]]],
    until_a_query_waits_for_a_lock: Callable[..., Awaitable[None]],
) -> None:
    """Paying locks the booking's row, so each payment waits for the one before it to commit,
    then finds the charge already asked for. The test holds the row until several payments wait
    on it, so that they really overlap: without the lock, each would read the booking as unpaid."""
    held = (await book("09:00", "10:00")).json()
    await _open_pooled_connections(client)
    async with app.state.sessions() as holding, holding.begin():
        await bookings.get(holding, UUID(organisation["id"]), UUID(held["id"]), for_update=True)
        paying = [asyncio.create_task(pay(held)) for _ in range(SIMULTANEOUS_REQUESTS)]
        await until_a_query_waits_for_a_lock(at_least=POOLED_CONNECTIONS)

    responses = await asyncio.gather(*paying)

    assert {response.status_code for response in responses} == {status.HTTP_202_ACCEPTED}
    assert {response.json()["payment_status"] for response in responses} == {"charging"}
    assert [message_type for message_type, _ in await published()] == ["bookings.charge_booking"]
