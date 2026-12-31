"""Simultaneous booking and payment requests against the real database."""

import asyncio
from collections import Counter
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, status
from httpx import AsyncClient

from holdfast.bookings.repositories import bookings
from tests.support import AddMembers, Book, Json, Pay, Published, WaitForBlockedQueries

pytestmark = pytest.mark.anyio

SIMULTANEOUS_REQUESTS = 50
# SQLAlchemy's default pool_size: the number of connections that the pool keeps open.
POOLED_CONNECTIONS = 5


async def _open_pooled_connections(client: AsyncClient) -> None:
    """Fill the connection pool before the race.

    Opening a connection takes longer than a whole booking. On a cold pool, the first request
    would finish before the others start their transactions, and the race would not happen.
    """
    await asyncio.gather(*(client.get("/health") for _ in range(POOLED_CONNECTIONS)))


async def test_only_one_of_many_simultaneous_requests_for_a_slot_succeeds(
    client: AsyncClient, organisation: Json, resource: Json, book: Book, add_members: AddMembers
) -> None:
    """Each request comes from a different member, so that the requests race at the INSERT.

    Requests of one member would be serialised by that member's lock.
    """
    racers = await add_members(SIMULTANEOUS_REQUESTS)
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
    """The member's lock serialises the retries, so each finds the booking of the first."""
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
    client: AsyncClient, book: Book, slots: list[tuple[str, str]], add_members: AddMembers
) -> None:
    """Each request comes from a different member, so that no member's lock serialises them."""
    racers = await add_members(len(slots))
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
    pay: Pay,
    published: Published,
    wait_for_blocked_queries: WaitForBlockedQueries,
) -> None:
    """Paying locks the booking's row, so each later payment finds the charge already requested.

    The test holds the row until several payments wait for it, which proves that they overlap.
    Without the lock, each would read the booking as unpaid.
    """
    held = (await book("09:00", "10:00")).json()
    await _open_pooled_connections(client)
    async with app.state.sessions() as holding, holding.begin():
        await bookings.get(holding, UUID(organisation["id"]), UUID(held["id"]), for_update=True)
        paying = [asyncio.create_task(pay(held)) for _ in range(SIMULTANEOUS_REQUESTS)]
        await wait_for_blocked_queries(at_least=POOLED_CONNECTIONS)

    responses = await asyncio.gather(*paying)

    assert {response.status_code for response in responses} == {status.HTTP_202_ACCEPTED}
    assert {response.json()["payment_status"] for response in responses} == {"charging"}
    assert [message_type for message_type, _ in await published()] == ["bookings.charge_booking"]
