import threading
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from holdfast.bookings.core import security
from holdfast.bookings.core.security import (
    hash_password,
    hash_random_token,
    issue_access_token,
    new_random_token,
    read_access_token,
    verify_password,
)
from tests.support import PASSWORD

SECRET = "a-secret-used-only-by-the-unit-tests"


def test_an_access_token_names_its_user() -> None:
    user_id = uuid4()

    token = issue_access_token(user_id, SECRET, datetime.now(UTC))

    assert read_access_token(token, SECRET) == user_id


def test_an_access_token_expires_after_fifteen_minutes() -> None:
    token = issue_access_token(uuid4(), SECRET, datetime.now(UTC) - timedelta(minutes=16))

    assert read_access_token(token, SECRET) is None


def test_an_access_token_signed_with_another_key_is_rejected() -> None:
    token = issue_access_token(uuid4(), SECRET, datetime.now(UTC))

    assert read_access_token(token, "another-key-that-is-32-characters") is None


def test_malformed_tokens_are_rejected() -> None:
    assert read_access_token("not.a.token", SECRET) is None


def test_random_tokens_are_unpredictable_and_stored_only_as_hashes() -> None:
    token = new_random_token()

    assert token != new_random_token()
    assert hash_random_token(token) == hash_random_token(token)
    assert token not in hash_random_token(token)


@pytest.mark.anyio
async def test_a_password_matches_only_its_own_hash() -> None:
    password_hash = await hash_password(PASSWORD)

    assert await verify_password(password_hash, PASSWORD)
    assert not await verify_password(password_hash, PASSWORD.upper())


@pytest.mark.anyio
async def test_a_missing_hash_never_matches() -> None:
    """The password that the dummy hash is made from must be refused as well."""
    assert not await verify_password(None, "a password that belongs to no account")


@pytest.mark.anyio
async def test_the_hash_for_unknown_emails_is_made_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The dummy hash is made on first use. On the event loop, that would stall every request."""
    unused_hash = await hash_password("a password that belongs to no account")
    threads: list[threading.Thread] = []

    def record_thread() -> str:
        threads.append(threading.current_thread())
        return unused_hash

    monkeypatch.setattr(security, "_dummy_hash", record_thread)

    assert not await verify_password(None, PASSWORD)
    assert [thread is threading.main_thread() for thread in threads] == [False]
