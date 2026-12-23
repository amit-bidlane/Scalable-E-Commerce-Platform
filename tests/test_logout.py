"""POST /auth/logout revokes the refresh token it is given: the row of that token gets a revoked_at, so the token
cannot be refreshed again. The other tokens of the user are not touched. Logging out a token that is already revoked
is not an error, and keeps the time of its first revocation. A token the server cannot place (unknown, expired, of
another user, wrong secret, wrong type, no sub) is a 401 and changes nothing.

Logout revokes the refresh token it is given and nothing else. Access tokens are not stored, so an access token that
was already issued stays valid until it expires; the last test documents that.

Against a real PostgreSQL with the fixtures of conftest.py (engine, maker, client) and the helpers of
test_refresh_token_rotation.py. Rows are changed with SQL where a test needs a state the routes cannot make.
"""

import asyncio
from datetime import UTC, datetime, timedelta

from tests.test_refresh_token_rotation import (
    INVALID,
    NO_SUB,
    USED,
    WRONG_TYPE,
    claims,
    forged,
    refresh,
    run_sql,
    stored_rows,
    tokens_of,
)
from tests.test_regressions import PASSWORD, bearer

LOGOUT = "/api/v1/auth/logout"
LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"


# -------------------------------------------------------------------------- helpers


async def logout(client, token: str):
    return await client.post(LOGOUT, json={"refresh_token": token})


async def login_tokens(client, email: str) -> dict:
    """A second token pair of an existing customer, through the real login route."""
    response = await client.post(LOGIN, data={"username": email, "password": PASSWORD})
    assert response.status_code == 200, response.text
    return response.json()


# --------------------------------------------------------------------------- tests


async def test_logout_with_a_live_token_is_204_and_revokes_its_row(client, maker) -> None:
    tokens = await tokens_of(client, "live@example.com")

    response = await logout(client, tokens["refresh_token"])

    assert response.status_code == 204, response.text
    assert response.content == b""
    stored = await stored_rows(maker)
    assert len(stored) == 1
    assert stored[0].jti == claims(tokens["refresh_token"])["jti"]
    assert stored[0].revoked_at is not None


async def test_a_logged_out_token_cannot_refresh(client) -> None:
    tokens = await tokens_of(client, "loggedout@example.com")

    assert (await logout(client, tokens["refresh_token"])).status_code == 204
    again = await refresh(client, tokens["refresh_token"])

    assert again.status_code == 401, again.text
    assert again.json()["detail"] == USED


async def test_logging_out_one_token_leaves_the_other_tokens_of_the_user_usable(client, maker) -> None:
    first = await tokens_of(client, "several@example.com")
    second = await login_tokens(client, "several@example.com")
    bystander = await tokens_of(client, "bystander@example.com")

    assert (await logout(client, first["refresh_token"])).status_code == 204

    assert [row.revoked_at is None for row in await stored_rows(maker)] == [False, True, True]
    assert (await refresh(client, second["refresh_token"])).status_code == 200
    assert (await refresh(client, bystander["refresh_token"])).status_code == 200


async def test_logging_out_twice_is_204_both_times_and_keeps_the_first_revocation_time(client, maker) -> None:
    tokens = await tokens_of(client, "twice@example.com")

    assert (await logout(client, tokens["refresh_token"])).status_code == 204
    first_time = (await stored_rows(maker))[0].revoked_at
    assert first_time is not None
    second = await logout(client, tokens["refresh_token"])

    assert second.status_code == 204, second.text
    assert (await stored_rows(maker))[0].revoked_at == first_time


async def test_logging_out_a_token_that_a_refresh_already_used_is_204(client, maker) -> None:
    tokens = await tokens_of(client, "used@example.com")
    assert (await refresh(client, tokens["refresh_token"])).status_code == 200

    response = await logout(client, tokens["refresh_token"])

    assert response.status_code == 204, response.text
    # Only the token that was sent is revoked: the token the refresh issued is still good.
    assert [row.revoked_at is None for row in await stored_rows(maker)] == [False, True]


async def test_five_concurrent_logouts_of_one_token_are_all_204(client, maker) -> None:
    tokens = await tokens_of(client, "five@example.com")

    responses = await asyncio.gather(*[logout(client, tokens["refresh_token"]) for _ in range(5)])

    assert [response.status_code for response in responses] == [204] * 5
    stored = await stored_rows(maker)
    assert len(stored) == 1
    assert stored[0].revoked_at is not None


async def test_logout_of_an_unknown_token_is_401(client, maker) -> None:
    tokens = await tokens_of(client, "unknown@example.com")
    await run_sql(maker, "DELETE FROM refresh_tokens")

    response = await logout(client, tokens["refresh_token"])

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID


async def test_logout_of_a_token_whose_sub_is_not_the_user_of_its_row_is_401(client, maker) -> None:
    first = await tokens_of(client, "owner@example.com")
    second = await tokens_of(client, "other@example.com")
    owned = claims(first["refresh_token"])
    other_id = int(claims(second["refresh_token"])["sub"])
    await run_sql(
        maker, "UPDATE refresh_tokens SET user_id = :other WHERE jti = :jti", other=other_id, jti=owned["jti"]
    )

    response = await logout(client, first["refresh_token"])

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID
    assert [row.revoked_at for row in await stored_rows(maker) if row.jti == owned["jti"]] == [None]


async def test_logout_of_an_expired_token_is_401(client, maker) -> None:
    tokens = await tokens_of(client, "expired@example.com")
    real = claims(tokens["refresh_token"])
    expired = forged(sub=real["sub"], jti=real["jti"], exp=datetime.now(UTC) - timedelta(minutes=1))

    response = await logout(client, expired)

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID
    assert [row.revoked_at for row in await stored_rows(maker)] == [None]


async def test_logout_with_a_token_signed_with_another_secret_is_401(client, maker) -> None:
    tokens = await tokens_of(client, "secret@example.com")

    response = await logout(client, tokens["access_token"])  # signed with the access secret

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID
    assert [row.revoked_at for row in await stored_rows(maker)] == [None]


async def test_logout_with_a_wrongly_typed_token_is_401_and_the_real_token_still_works(client, maker) -> None:
    tokens = await tokens_of(client, "typed@example.com")
    real = claims(tokens["refresh_token"])
    wrong_type = forged(type="access", sub=real["sub"], jti=real["jti"])

    refused = await logout(client, wrong_type)

    assert refused.status_code == 401, refused.text
    assert refused.json()["detail"] == WRONG_TYPE
    assert [row.revoked_at for row in await stored_rows(maker)] == [None]
    assert (await refresh(client, tokens["refresh_token"])).status_code == 200


async def test_logout_with_a_token_without_a_sub_is_401(client) -> None:
    response = await logout(client, forged(jti="c" * 32))

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == NO_SUB


async def test_logout_with_a_sub_that_is_not_an_integer_is_401(client) -> None:
    response = await logout(client, forged(sub="abc", jti="b" * 32))

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == INVALID


async def test_logout_without_a_refresh_token_is_422(client) -> None:
    response = await client.post(LOGOUT, json={})

    assert response.status_code == 422, response.text


async def test_the_access_token_still_works_after_logout(client) -> None:
    """Guard: documents current behaviour, not a feature. Access tokens are not stored, so logout revokes the
    refresh token only and an access token that was already issued keeps working until it expires. A change to this
    should be deliberate."""
    tokens = await tokens_of(client, "access@example.com")

    assert (await logout(client, tokens["refresh_token"])).status_code == 204
    me = await client.get(ME, headers=bearer(tokens))

    assert me.status_code == 200, me.text
