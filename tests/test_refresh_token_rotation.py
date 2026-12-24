"""POST /auth/refresh uses the refresh_tokens table: a token is good once, while its row is not revoked, not
expired and belongs to the user in the token. Each refresh revokes the old row and stores one new row in the same
transaction, so a refresh that fails while issuing leaves the old token usable. Redis is not involved.

Against a real PostgreSQL with the same TEST_* settings and fixtures as test_regressions.py (engine, maker, client,
and the register helper). The autouse fixtures of conftest.py apply; one of them resets the rate
limiter before each test. Rows are changed with SQL where a test needs a state the routes cannot make (an expired
row, a row of another user, a deleted user). Tokens that no route issues (wrong type, no sub, sub not a number) are
signed here with the app's own refresh secret.
"""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from jose import jwt
from redis.exceptions import RedisError
from sqlalchemy import select, text

from app.core.cache import redis_cache
from app.core.config import settings
from app.core.security import decode_token
from app.models.refresh_token import RefreshToken
from tests.test_regressions import register

REFRESH = "/api/v1/auth/refresh"
INVALID = "Invalid refresh token."
WRONG_TYPE = "Invalid refresh token type."
NO_SUB = "Refresh token subject is missing."
USED = "Refresh token was already used."
LOCK_WAIT_LIMIT = 5  # seconds the lock test waits for a step before it fails


# -------------------------------------------------------------------------- helpers


async def refresh(client, token: str):
    return await client.post(REFRESH, json={"refresh_token": token})


async def tokens_of(client, email: str) -> dict:
    """The token pair of a customer made through the real registration route."""
    response = await register(client, email)
    assert response.status_code == 201, response.text
    return response.json()


def claims(token: str) -> dict:
    return decode_token(token, settings.jwt_refresh_secret_key)


def forged(**overrides) -> str:
    """A refresh token signed with the app's refresh secret, with exactly these claims changed or added."""
    now = datetime.now(UTC)
    payload = {"type": "refresh", "iat": now, "exp": now + timedelta(days=7), **overrides}
    return jwt.encode(payload, settings.jwt_refresh_secret_key, algorithm=settings.jwt_algorithm)


async def stored_rows(maker) -> list[RefreshToken]:
    async with maker() as session:
        return list((await session.execute(select(RefreshToken).order_by(RefreshToken.id))).scalars())


async def run_sql(maker, statement: str, **params) -> None:
    async with maker() as session:
        await session.execute(text(statement), params)
        await session.commit()


async def wait_until_blocked(maker, task: asyncio.Task) -> bool:
    """True once a backend waits for a row lock in an UPDATE of refresh_tokens. False if the task finishes first or
    LOCK_WAIT_LIMIT seconds pass."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + LOCK_WAIT_LIMIT
    while loop.time() < deadline:
        if task.done():
            return False
        async with maker() as session:
            waiting = (
                await session.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND wait_event_type = 'Lock' AND query ILIKE 'UPDATE refresh_tokens%'"
                    )
                )
            ).scalar_one()
        if waiting:
            return True
        await asyncio.sleep(0.05)
    return False


# --------------------------------------------------------------------------- tests


async def test_a_token_with_no_row_is_401(client, maker) -> None:
    tokens = await tokens_of(client, "norow@example.com")
    await run_sql(maker, "DELETE FROM refresh_tokens")

    response = await refresh(client, tokens["refresh_token"])

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID


async def test_refresh_revokes_the_old_row_and_stores_exactly_one_new_row(client, maker) -> None:
    tokens = await tokens_of(client, "rotate@example.com")

    response = await refresh(client, tokens["refresh_token"])

    assert response.status_code == 200, response.text
    old, new = claims(tokens["refresh_token"]), claims(response.json()["refresh_token"])
    stored = await stored_rows(maker)
    assert len(stored) == 2
    old_row, new_row = stored
    assert (old_row.jti, old_row.user_id) == (old["jti"], int(old["sub"]))
    assert old_row.revoked_at is not None
    assert (new_row.jti, new_row.user_id, new_row.revoked_at) == (new["jti"], int(new["sub"]), None)
    assert new_row.expires_at == datetime.fromtimestamp(new["exp"], UTC)
    assert new["jti"] != old["jti"]


async def test_a_refresh_that_fails_while_issuing_leaves_the_old_token_usable(client, maker, monkeypatch) -> None:
    tokens = await tokens_of(client, "failing@example.com")

    def cannot_sign(subject):
        raise RuntimeError("cannot sign")

    with monkeypatch.context() as patched:
        patched.setattr("app.services.auth.create_refresh_token", cannot_sign)
        failed = await refresh(client, tokens["refresh_token"])

    assert failed.status_code == 500, failed.text
    stored = await stored_rows(maker)
    assert len(stored) == 1
    assert stored[0].revoked_at is None
    again = await refresh(client, tokens["refresh_token"])
    assert again.status_code == 200, again.text
    assert [row.revoked_at is None for row in await stored_rows(maker)] == [False, True]


async def test_an_expired_row_is_401(client, maker) -> None:
    tokens = await tokens_of(client, "expired@example.com")
    await run_sql(maker, "UPDATE refresh_tokens SET expires_at = now() - interval '1 minute'")

    response = await refresh(client, tokens["refresh_token"])

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID
    stored = await stored_rows(maker)
    assert [row.revoked_at for row in stored] == [None]


async def test_a_token_whose_sub_is_not_the_user_of_its_row_is_401(client, maker) -> None:
    first = await tokens_of(client, "owner@example.com")
    second = await tokens_of(client, "other@example.com")
    owned = claims(first["refresh_token"])
    other_id = int(claims(second["refresh_token"])["sub"])
    await run_sql(
        maker, "UPDATE refresh_tokens SET user_id = :other WHERE jti = :jti", other=other_id, jti=owned["jti"]
    )

    response = await refresh(client, first["refresh_token"])

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID
    assert [row.revoked_at for row in await stored_rows(maker) if row.jti == owned["jti"]] == [None]


async def test_a_deleted_user_is_401(client, maker) -> None:
    tokens = await tokens_of(client, "deleted@example.com")
    await run_sql(maker, "DELETE FROM users WHERE id = :id", id=int(claims(tokens["refresh_token"])["sub"]))
    assert await stored_rows(maker) == []  # the rows go with the user

    response = await refresh(client, tokens["refresh_token"])

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID


async def test_a_wrongly_typed_token_with_a_live_jti_does_not_use_up_the_real_token(client, maker) -> None:
    tokens = await tokens_of(client, "typed@example.com")
    real = claims(tokens["refresh_token"])
    wrong_type = forged(type="access", sub=real["sub"], jti=real["jti"])

    refused = await refresh(client, wrong_type)

    assert refused.status_code == 401, refused.text
    assert refused.json()["detail"] == WRONG_TYPE
    assert [row.revoked_at for row in await stored_rows(maker)] == [None]
    assert (await refresh(client, tokens["refresh_token"])).status_code == 200


async def test_a_wrongly_typed_token_with_no_row_is_refused_with_the_type_message(client) -> None:
    """The type check comes before the lookup, so a token with no row still gets the type message."""
    response = await refresh(client, forged(type="access", sub="1", jti="d" * 32))

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == WRONG_TYPE


async def test_a_sub_that_is_not_an_integer_is_401(client, maker) -> None:
    response = await refresh(client, forged(sub="abc", jti="b" * 32))

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID
    assert await stored_rows(maker) == []


async def test_a_token_without_a_sub_is_401(client) -> None:
    response = await refresh(client, forged(jti="c" * 32))

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == NO_SUB


async def test_a_used_token_is_401_with_the_already_used_message(client) -> None:
    tokens = await tokens_of(client, "used@example.com")
    assert (await refresh(client, tokens["refresh_token"])).status_code == 200

    second = await refresh(client, tokens["refresh_token"])

    assert second.status_code == 401, second.text
    assert second.json()["detail"] == USED


async def test_refresh_works_while_redis_is_down(client, monkeypatch) -> None:
    tokens = await tokens_of(client, "redisdown@example.com")
    calls: list[str] = []

    async def redis_is_down(*args, **kwargs):
        calls.append("set_if_absent")
        raise RedisError("Redis is down.")

    monkeypatch.setattr(redis_cache, "_client", None)
    monkeypatch.setattr(redis_cache, "set_if_absent", redis_is_down)

    response = await refresh(client, tokens["refresh_token"])

    assert response.status_code == 200, response.text
    assert calls == []


async def test_a_refresh_waits_for_a_row_lock_and_gets_401_when_the_holder_has_revoked_the_token(
    client, maker
) -> None:
    """The holder revokes the row and does not commit. The refresh must wait for it, and when the holder commits it
    finds the row revoked. Every failure names its step; the holder is rolled back and the task cancelled at the end."""
    tokens = await tokens_of(client, "lock@example.com")
    jti = claims(tokens["refresh_token"])["jti"]
    holder = maker()
    task = None
    try:
        await holder.execute(text("UPDATE refresh_tokens SET revoked_at = now() WHERE jti = :jti"), {"jti": jti})
        task = asyncio.create_task(refresh(client, tokens["refresh_token"]))

        blocked = await wait_until_blocked(maker, task)
        assert blocked, "step 2: the refresh did not wait for the row lock (it finished first or never blocked)"

        await holder.commit()
        try:
            response = await asyncio.wait_for(task, timeout=LOCK_WAIT_LIMIT)
        except TimeoutError:
            pytest.fail("step 3: the refresh did not finish after the holder committed")
        assert response.status_code == 401, f"step 3: the refresh answered {response.status_code}: {response.text}"
        assert response.json()["detail"] == USED
        stored = await stored_rows(maker)
        assert len(stored) == 1, "step 4: the refresh stored a row although the token was revoked"
        assert stored[0].revoked_at is not None
    finally:
        await holder.rollback()
        await holder.close()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_five_concurrent_refreshes_leave_exactly_one_new_row(client, maker) -> None:
    tokens = await tokens_of(client, "five@example.com")

    responses = await asyncio.gather(*[refresh(client, tokens["refresh_token"]) for _ in range(5)])

    assert sorted(response.status_code for response in responses) == [200, 401, 401, 401, 401]
    stored = await stored_rows(maker)
    assert len(stored) == 2
    assert sorted(row.revoked_at is None for row in stored) == [False, True]


async def test_the_access_token_from_a_refresh_carries_the_role(client) -> None:
    tokens = await tokens_of(client, "role@example.com")

    response = await refresh(client, tokens["refresh_token"])

    assert response.status_code == 200, response.text
    access = decode_token(response.json()["access_token"], settings.jwt_secret_key)
    assert access.get("role") == "customer"
    assert access["sub"] == claims(tokens["refresh_token"])["sub"]
