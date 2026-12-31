"""Tests of the seed script on a small scale.

They connect as the owner role, because the script drops and rebuilds constraints and indexes.
"""

import pytest
from fastapi import status
from httpx import AsyncClient

from scripts import seed

pytestmark = pytest.mark.anyio


async def test_seed_fills_every_table_with_data_the_api_can_use(
    anonymous_client: AsyncClient, owner_url: str
) -> None:
    counts = await seed.seed(owner_url, organisation_count=2, history_days=3)

    # The seed publishes no events and receives no messages: its bookings are confirmed without
    # a payment.
    assert (counts.pop("outbox"), counts.pop("received_messages")) == (0, 0)
    assert all(counts.values()), counts
    credentials = {"email": "user-00001@example.com", "password": seed.PASSWORD}
    tokens = (await anonymous_client.post("/auth/login", json=credentials)).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    upcoming = await anonymous_client.get("/users/me/bookings", headers=headers)
    me = await anonymous_client.get("/users/me", headers=headers)
    assert upcoming.status_code == status.HTTP_200_OK
    # The seed marks every address as verified, because none is real and no link could be opened.
    assert me.json()["email_verified_at"] is not None


@pytest.mark.usefixtures("user")
async def test_seed_refuses_a_database_that_holds_data(owner_url: str) -> None:
    with pytest.raises(seed.NotEmptyError):
        await seed.seed(owner_url, organisation_count=1, history_days=0)
