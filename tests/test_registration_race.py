"""Two registrations of one email at the same time: both pass the email lookup in register_user, and the second
insert hits the unique index on users.email. The loser gets the same 409 as an ordinary duplicate.

The race is reached without concurrency: for the losing call the lookup is made to find nothing, while the user
is already in the database, so the insert hits the real index.

Against a real PostgreSQL, with the same TEST_* settings and fixtures as test_regressions.py (engine, maker,
client, and the helper register). The autouse fixtures of conftest.py apply; one of them resets the rate limiter
before each test.
"""

import pytest
from fastapi import HTTPException
from sqlalchemy import false, func, select
from sqlalchemy.exc import IntegrityError

from app.models.user import User, UserRole
from app.schemas.auth import UserRegistrationRequest
from app.services import auth as auth_service
from tests.test_regressions import PASSWORD, register
from tests.test_regressions import client, engine, maker  # noqa: F401

EMAIL = "race@example.com"


def lose_the_race(monkeypatch) -> list:
    """Make register_user's email lookup find no user, as when the other registration commits just after it. The
    query still runs against the database. Returns a list with one entry for each patched lookup, so a test can
    tell that the patch was used: without that, a changed lookup would give the ordinary 409 and still pass."""
    real_select = auth_service.select
    calls: list = []

    def finds_nothing(*entities):
        calls.append(entities)
        return real_select(*entities).where(false())

    monkeypatch.setattr(auth_service, "select", finds_nothing)
    return calls


async def users_with(maker, email: str) -> int:
    async with maker() as session:
        return (await session.execute(select(func.count()).select_from(User).where(User.email == email))).scalar_one()


async def test_a_registration_that_loses_the_race_gets_the_same_409_as_a_duplicate(
    client, maker, monkeypatch
) -> None:
    """Three calls to the rate-limited register route, under its limit of 10 a minute."""
    first = await register(client, EMAIL)
    assert first.status_code == 201, first.text
    second = await register(client, EMAIL)
    assert second.status_code == 409, second.text

    calls = lose_the_race(monkeypatch)
    third = await register(client, EMAIL)

    assert third.status_code == 409, third.text
    assert third.json() == second.json()
    assert len(calls) == 1
    assert await users_with(maker, EMAIL) == 1


async def test_the_session_is_usable_after_a_lost_race(maker, monkeypatch) -> None:
    async with maker() as session:
        session.add(User(email=EMAIL, hashed_password="x", role=UserRole.CUSTOMER))
        await session.commit()
    calls = lose_the_race(monkeypatch)
    payload = UserRegistrationRequest(email=EMAIL, password=PASSWORD)

    async with maker() as session:
        with pytest.raises(HTTPException) as raised:
            await auth_service.register_user(payload, session)
        assert raised.value.status_code == 409
        assert len(calls) == 1
        assert (await session.execute(select(User.email))).scalars().all() == [EMAIL]


async def test_another_integrity_error_is_not_reported_as_a_duplicate_email(maker) -> None:
    """A user inserted by hand with id 1 leaves the id sequence at its start, so the next registration collides on
    the primary key and not on the email. An integrity error other than the email one must reach the caller
    unchanged and must not be turned into the duplicate-email 409."""
    async with maker() as session:
        session.add(User(id=1, email="by-hand@example.com", hashed_password="x", role=UserRole.CUSTOMER))
        await session.commit()
    payload = UserRegistrationRequest(email=EMAIL, password=PASSWORD)

    async with maker() as session:
        with pytest.raises(IntegrityError) as raised:
            await auth_service.register_user(payload, session)

    assert "ix_users_email" not in str(raised.value)
    assert await users_with(maker, EMAIL) == 0
