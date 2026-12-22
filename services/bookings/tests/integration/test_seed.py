"""The seed script that `make seed` runs, at a tiny scale, as the database's owner: it drops and
rebuilds constraints and indexes."""

import pytest
from fastapi import status
from httpx import AsyncClient

from scripts import seed

pytestmark = pytest.mark.anyio


async def test_seed_fills_every_table_with_data_the_api_can_use(
    anonymous_client: AsyncClient, owner_url: str
) -> None:
    counts = await seed.seed(owner_url, organisation_count=2, history_days=3)

    # History has nothing left to announce, so the seed publishes no events, and has received no
    # replies from payments, as its bookings were confirmed without being paid for.
    assert (counts.pop("outbox"), counts.pop("received_messages")) == (0, 0)
    assert all(counts.values()), counts
    credentials = {"email": "user-00001@example.com", "password": seed.PASSWORD}
    tokens = (await anonymous_client.post("/auth/login", json=credentials)).json()
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}
    upcoming = await anonymous_client.get("/users/me/bookings", headers=headers)
    me = await anonymous_client.get("/users/me", headers=headers)
    assert upcoming.status_code == status.HTTP_200_OK
    # Made-up addresses that no one could open a link in: seeded users may book at once.
    assert me.json()["email_verified_at"] is not None


@pytest.mark.usefixtures("user")
async def test_seed_refuses_a_database_that_holds_data(owner_url: str) -> None:
    with pytest.raises(seed.NotEmptyError):
        await seed.seed(owner_url, organisation_count=1, history_days=0)
