"""The expiry job deletes the refresh_tokens rows whose expires_at is in the past, revoked or not.

delete_expired_refresh_tokens(maker) -> int opens its own session, commits and returns the count. A row that is
revoked but not expired yet stays: its token still gets the already used answer from refresh until the token
itself expires. From reading, a token past its own expiry is refused before the table is read, so deleting an
expired row changes nothing a client can see; the guard test below checks that for a row that is expired in
the table while its token is still well formed.

Against a real PostgreSQL with the fixtures of conftest.py (engine, maker, client) and the helpers of
test_refresh_token_rotation.py and test_logout.py. Rows are aged and revoked with SQL, because the routes
cannot make those states. The CLI side (the printed line, the exit code) is tested in test_order_expiry.py.
"""

from app.services import auth
from tests.test_logout import login_tokens
from tests.test_refresh_token_rotation import INVALID, USED, claims, refresh, run_sql, stored_rows, tokens_of

# -------------------------------------------------------------------------- helpers


def jti_of(pair: dict) -> str:
    return claims(pair["refresh_token"])["jti"]


async def expire(maker, *pairs: dict) -> None:
    """Set expires_at of the rows of these token pairs to an hour ago. The tokens themselves are not changed."""
    for pair in pairs:
        await run_sql(
            maker,
            "UPDATE refresh_tokens SET expires_at = now() - interval '1 hour' WHERE jti = :jti",
            jti=jti_of(pair),
        )


async def revoke(maker, pair: dict) -> None:
    """Set revoked_at of the row of this token pair to now, as a logout or a refresh would."""
    await run_sql(maker, "UPDATE refresh_tokens SET revoked_at = now() WHERE jti = :jti", jti=jti_of(pair))


async def snapshot(maker) -> list[tuple]:
    return [(row.id, row.jti, row.expires_at, row.revoked_at) for row in await stored_rows(maker)]


# --------------------------------------------------------------------------- tests


async def test_expired_rows_are_deleted_and_the_count_is_returned(client, maker) -> None:
    email = "aged@example.com"
    first = await tokens_of(client, email)
    second = await login_tokens(client, email)
    third = await login_tokens(client, email)
    await expire(maker, first, second)

    deleted = await auth.delete_expired_refresh_tokens(maker)

    assert deleted == 2
    assert [row.jti for row in await stored_rows(maker)] == [jti_of(third)]


async def test_a_revoked_row_not_expired_yet_stays_and_its_token_still_gets_the_used_answer(client, maker) -> None:
    pair = await tokens_of(client, "used@example.com")
    assert (await refresh(client, pair["refresh_token"])).status_code == 200  # the first token is used up
    before = await snapshot(maker)
    assert [row[3] is not None for row in before] == [True, False]  # the first row revoked, the new one live

    deleted = await auth.delete_expired_refresh_tokens(maker)

    assert deleted == 0
    assert await snapshot(maker) == before
    again = await refresh(client, pair["refresh_token"])
    assert again.status_code == 401, again.text
    assert again.json()["detail"] == USED


async def test_an_expired_row_is_deleted_whether_or_not_it_is_revoked(client, maker) -> None:
    email = "both@example.com"
    revoked = await tokens_of(client, email)
    unrevoked = await login_tokens(client, email)
    live = await login_tokens(client, email)
    await revoke(maker, revoked)
    await expire(maker, revoked, unrevoked)

    deleted = await auth.delete_expired_refresh_tokens(maker)

    assert deleted == 2
    assert [row.jti for row in await stored_rows(maker)] == [jti_of(live)]


async def test_with_no_expired_rows_the_cleanup_returns_0_and_changes_nothing(client, maker) -> None:
    email = "fresh@example.com"
    await tokens_of(client, email)
    await login_tokens(client, email)
    before = await snapshot(maker)
    assert len(before) == 2

    assert await auth.delete_expired_refresh_tokens(maker) == 0

    assert await snapshot(maker) == before


async def test_a_token_whose_row_expired_gets_the_same_401_before_and_after_the_cleanup(client, maker) -> None:
    """Guard: the cleanup is not visible to a client. The row is aged with SQL while the token itself is still
    well formed and unexpired, so refresh reaches the table both times: the row is there the first time and gone
    the second, and the answer is the same. A revoked row that is also expired would change from the already
    used answer to this one; from reading, real tokens do not reach that state, so it is not tested."""
    pair = await tokens_of(client, "gone@example.com")
    await expire(maker, pair)

    before = await refresh(client, pair["refresh_token"])
    assert before.status_code == 401, before.text
    assert before.json()["detail"] == INVALID
    assert len(await stored_rows(maker)) == 1

    assert await auth.delete_expired_refresh_tokens(maker) == 1

    after = await refresh(client, pair["refresh_token"])
    assert after.status_code == 401, after.text
    assert after.json()["detail"] == INVALID
    assert await stored_rows(maker) == []
