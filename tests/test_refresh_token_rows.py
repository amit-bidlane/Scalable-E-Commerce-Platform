"""Register and login store a refresh_tokens row for the refresh token they issue.

Against a real PostgreSQL with the same TEST_* settings and fixtures as test_regressions.py (engine, maker,
client, and the helpers PASSWORD and register). The autouse fixtures of conftest.py apply; one of them resets the
rate limiter before each test. Nothing here calls /auth/refresh: refresh is tested in test_refresh_token_rotation.py.

The users of the login tests are inserted directly, so a login row cannot come from a registration. User ids start
at 1 in every test (the engine fixture recreates the schema), so the login test uses two users: with one user, a
hard-coded user id of 1 would not be noticed.

test_a_failed_login_stores_no_row is a guard: it passes on code that never stores a row, and it can only fail if a
login that was refused stores one. The registration test that fails a token must run through the route, whose
client does not re-raise server errors (raise_app_exceptions=False): the test sees a 500 response.
"""

from datetime import UTC, datetime

from sqlalchemy import func, select

from app.core.config import settings
from app.core.security import decode_token, get_password_hash
from app.models.refresh_token import RefreshToken
from app.models.user import User, UserRole
from tests.test_regressions import PASSWORD, register

LOGIN = "/api/v1/auth/login"


# -------------------------------------------------------------------------- helpers


async def add_user(maker, email: str) -> int:
    async with maker() as session:
        user = User(email=email, hashed_password=get_password_hash(PASSWORD), role=UserRole.CUSTOMER)
        session.add(user)
        await session.commit()
        return user.id


async def login(client, email: str, password: str = PASSWORD):
    return await client.post(LOGIN, data={"username": email, "password": password})


async def stored_rows(maker) -> list[RefreshToken]:
    async with maker() as session:
        return list((await session.execute(select(RefreshToken).order_by(RefreshToken.id))).scalars())


async def count(maker, model) -> int:
    async with maker() as session:
        return (await session.execute(select(func.count()).select_from(model))).scalar_one()


def claims(tokens: dict) -> dict:
    """The claims of the refresh token in a response, read with the app's own decoder."""
    return decode_token(tokens["refresh_token"], settings.jwt_refresh_secret_key)


# --------------------------------------------------------------------------- tests


async def test_register_stores_one_row_for_the_refresh_token_it_issues(client, maker) -> None:
    response = await register(client, "stored@example.com")
    assert response.status_code == 201, response.text
    async with maker() as session:
        user_id = (await session.execute(select(User.id).where(User.email == "stored@example.com"))).scalar_one()

    stored = await stored_rows(maker)

    assert len(stored) == 1
    row = stored[0]
    assert (row.user_id, row.jti, row.revoked_at) == (user_id, claims(response.json())["jti"], None)


async def test_login_stores_one_row_for_the_refresh_token_it_issues(client, maker) -> None:
    user_id = await add_user(maker, "login-stored@example.com")
    response = await login(client, "login-stored@example.com")
    assert response.status_code == 200, response.text

    stored = await stored_rows(maker)

    assert len(stored) == 1
    row = stored[0]
    assert (row.user_id, row.jti, row.revoked_at) == (user_id, claims(response.json())["jti"], None)


async def test_every_login_stores_its_own_row_for_its_own_user(client, maker) -> None:
    first = await add_user(maker, "first@example.com")
    second = await add_user(maker, "second@example.com")
    assert first != second
    jtis = []
    for email in ("first@example.com", "second@example.com", "second@example.com"):
        response = await login(client, email)
        assert response.status_code == 200, response.text
        jtis.append(claims(response.json())["jti"])

    stored = await stored_rows(maker)

    assert [(row.user_id, row.jti, row.revoked_at) for row in stored] == [
        (first, jtis[0], None),
        (second, jtis[1], None),
        (second, jtis[2], None),
    ]
    assert len(set(jtis)) == 3


async def test_the_stored_expires_at_is_the_exp_claim_of_the_token(client, maker) -> None:
    registered = await register(client, "expiry@example.com")
    logged_in = await login(client, "expiry@example.com")
    assert (registered.status_code, logged_in.status_code) == (201, 200)

    stored = await stored_rows(maker)

    assert [row.expires_at for row in stored] == [
        datetime.fromtimestamp(claims(tokens.json())["exp"], UTC) for tokens in (registered, logged_in)
    ]


async def test_a_failed_login_stores_no_row(client, maker) -> None:
    await add_user(maker, "refused@example.com")

    wrong_password = await login(client, "refused@example.com", PASSWORD + "x")
    unknown_email = await login(client, "nobody@example.com")

    assert await stored_rows(maker) == []
    assert (wrong_password.status_code, unknown_email.status_code) == (401, 401)


async def test_a_duplicate_registration_stores_no_second_row(client, maker) -> None:
    first = await register(client, "twice@example.com")
    second = await register(client, "twice@example.com")
    assert (first.status_code, second.status_code) == (201, 409)

    assert await count(maker, User) == 1
    assert await count(maker, RefreshToken) == 1


async def test_register_is_one_transaction_so_a_failed_token_leaves_no_user(client, maker, monkeypatch) -> None:
    def cannot_sign(subject):
        raise RuntimeError("cannot sign")

    monkeypatch.setattr("app.services.auth.create_refresh_token", cannot_sign)

    response = await register(client, "atomic@example.com")

    assert response.status_code == 500, response.text
    assert await count(maker, User) == 0
    assert await count(maker, RefreshToken) == 0
