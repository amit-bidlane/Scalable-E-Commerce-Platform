"""POST /auth/logout-all revokes every refresh token of the user who calls it: each row of that user that has no
revoked_at gets one, in one UPDATE. Rows that are already revoked keep their first revocation time, and the tokens of
other users are not touched. A user with no live token still gets a 204. The call needs the access token of the user.

Logout-all revokes refresh tokens only. Access tokens are not stored, so an access token that was already issued, the
one used for the call included, stays valid until it expires; the last test documents that.

Not tested: a refresh that runs at the same moment can commit one new token after the UPDATE has read the rows, and
that token stays valid. Closing that would mean locking the user in refresh too.

Against a real PostgreSQL with the fixtures of conftest.py (engine, maker, client) and the helpers of
test_refresh_token_rotation.py and test_logout.py. Rows are changed with SQL where a test needs a state the routes
cannot make.
"""

from datetime import UTC, datetime, timedelta

from tests.test_logout import login_tokens
from tests.test_refresh_token_rotation import USED, claims, refresh, run_sql, stored_rows, tokens_of
from tests.test_regressions import bearer

LOGOUT_ALL = "/api/v1/auth/logout-all"
ME = "/api/v1/auth/me"


# -------------------------------------------------------------------------- helpers


async def logout_all(client, headers: dict | None = None):
    return await client.post(LOGOUT_ALL, headers=headers)


# --------------------------------------------------------------------------- tests


async def test_logout_all_is_204_with_no_body_and_revokes_every_live_token_of_the_user(client, maker) -> None:
    email = "several@example.com"
    await tokens_of(client, email)
    await login_tokens(client, email)
    third = await login_tokens(client, email)
    assert len(await stored_rows(maker)) == 3

    response = await logout_all(client, bearer(third))

    assert response.status_code == 204, response.text
    assert response.content == b""
    assert [row.revoked_at is not None for row in await stored_rows(maker)] == [True, True, True]


async def test_after_logout_all_none_of_the_tokens_of_the_user_can_be_refreshed(client) -> None:
    email = "nomore@example.com"
    pairs = [
        await tokens_of(client, email),
        await login_tokens(client, email),
        await login_tokens(client, email),
    ]

    assert (await logout_all(client, bearer(pairs[-1]))).status_code == 204

    for pair in pairs:
        response = await refresh(client, pair["refresh_token"])
        assert response.status_code == 401, response.text
        assert response.json()["detail"] == USED


async def test_logout_all_leaves_the_tokens_of_other_users_alone(client, maker) -> None:
    bystander = await tokens_of(client, "bystander@example.com")  # registered first: user 1, one row
    await tokens_of(client, "actor@example.com")  # user 2, one row
    actor = await login_tokens(client, "actor@example.com")  # a second row of user 2

    assert (await logout_all(client, bearer(actor))).status_code == 204

    assert [row.revoked_at is None for row in await stored_rows(maker)] == [True, False, False]
    assert (await refresh(client, bystander["refresh_token"])).status_code == 200


async def test_logout_all_keeps_the_first_revocation_time_of_a_token_that_is_already_revoked(client, maker) -> None:
    email = "keeps@example.com"
    first = await tokens_of(client, email)
    second = await login_tokens(client, email)
    old = datetime.now(UTC) - timedelta(hours=1)
    await run_sql(
        maker,
        "UPDATE refresh_tokens SET revoked_at = :old WHERE jti = :jti",
        old=old,
        jti=claims(first["refresh_token"])["jti"],
    )
    assert [row.revoked_at is not None for row in await stored_rows(maker)] == [True, False]

    assert (await logout_all(client, bearer(second))).status_code == 204

    rows = await stored_rows(maker)
    assert rows[0].revoked_at == old
    assert rows[1].revoked_at is not None
    assert rows[1].revoked_at > old


async def test_logging_out_everywhere_twice_is_204_both_times_and_keeps_the_first_times(client, maker) -> None:
    email = "twice@example.com"
    await tokens_of(client, email)
    second = await login_tokens(client, email)

    assert (await logout_all(client, bearer(second))).status_code == 204
    first_times = [row.revoked_at for row in await stored_rows(maker)]
    assert None not in first_times
    again = await logout_all(client, bearer(second))

    assert again.status_code == 204, again.text
    assert [row.revoked_at for row in await stored_rows(maker)] == first_times


async def test_logout_all_for_a_user_with_no_live_tokens_is_204(client, maker) -> None:
    tokens = await tokens_of(client, "nolive@example.com")
    await run_sql(maker, "DELETE FROM refresh_tokens")
    assert await stored_rows(maker) == []

    response = await logout_all(client, bearer(tokens))

    assert response.status_code == 204, response.text
    assert await stored_rows(maker) == []


async def test_logout_all_without_an_authorization_header_is_401(client, maker) -> None:
    """Guard: the refusal comes from get_current_user, which every route that needs a login shares."""
    await tokens_of(client, "noheader@example.com")

    response = await logout_all(client)

    assert response.status_code == 401, response.text
    assert [row.revoked_at for row in await stored_rows(maker)] == [None]


async def test_logout_all_with_a_refresh_token_as_the_bearer_is_401(client, maker) -> None:
    """Guard: get_current_user accepts an access token only, so a refresh token cannot be used to log out everywhere."""
    tokens = await tokens_of(client, "wrongkind@example.com")

    response = await logout_all(client, {"Authorization": f"Bearer {tokens['refresh_token']}"})

    assert response.status_code == 401, response.text
    assert [row.revoked_at for row in await stored_rows(maker)] == [None]


async def test_the_access_token_still_works_after_logout_all(client) -> None:
    """Guard: documents current behaviour, not a feature. Access tokens are not stored, so logout-all revokes the
    refresh tokens only and an access token that was already issued keeps working until it expires. A change to this
    should be deliberate."""
    tokens = await tokens_of(client, "access@example.com")

    assert (await logout_all(client, bearer(tokens))).status_code == 204
    me = await client.get(ME, headers=bearer(tokens))

    assert me.status_code == 200, me.text
