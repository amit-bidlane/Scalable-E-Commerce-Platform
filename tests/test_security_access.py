"""Access checks on routes that must refuse a caller: product writes by anonymous users and customers, and tokens
of the wrong kind (real PostgreSQL and Redis, same TEST_* settings and fixtures as test_regressions.py).

Tokens come from the app's own helpers: /auth/register for real customer tokens, create_access_token for the
admin, and _create_token for tokens that are expired or have the wrong type or secret.
"""

from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

# The database and Redis fixtures live in test_regressions.py; importing them here avoids copying them.
from tests.test_regressions import bearer, client, engine, live_redis, maker, register  # noqa: F401

PRODUCTS = "/api/v1/products"
ORDERS = "/api/v1/orders"
ME = "/api/v1/auth/me"
REFRESH = "/api/v1/auth/refresh"
ADMIN_ONLY = "Admin privileges are required for this action."


# -------------------------------------------------------------------------- helpers


async def make_product(maker) -> int:
    from app.models.product import Product

    async with maker() as session:
        product = Product(
            name="Keyboard", slug="keyboard", sku="KB-1", price=Decimal("10.00"), inventory_count=5
        )
        session.add(product)
        await session.commit()
        return product.id


async def product_row(maker, product_id: int):
    """(name, price, inventory_count) straight from the database, or None when the row is gone."""
    from app.models.product import Product

    async with maker() as session:
        row = (
            await session.execute(
                select(Product.name, Product.price, Product.inventory_count).where(Product.id == product_id)
            )
        ).one_or_none()
    return None if row is None else tuple(row)


UNCHANGED = ("Keyboard", Decimal("10.00"), 5)


async def customer(client, email: str = "customer@example.com") -> dict:
    """A customer made through the real registration route: its tokens and its id."""
    response = await register(client, email)
    assert response.status_code == 201, response.text
    tokens = response.json()
    me = await client.get(ME, headers=bearer(tokens))
    assert me.status_code == 200, me.text
    return {"tokens": tokens, "headers": bearer(tokens), "id": me.json()["id"]}


async def admin_headers(maker) -> dict:
    from app.core.security import create_access_token
    from app.models.user import User, UserRole

    async with maker() as session:
        user = User(email="admin@example.com", hashed_password="x", role=UserRole.ADMIN)
        session.add(user)
        await session.commit()
        user_id = user.id
    return {"Authorization": f"Bearer {create_access_token(str(user_id))}"}


def token(user_id: int, *, secret: str, kind: str, lifetime: timedelta = timedelta(minutes=5)) -> str:
    from app.core.security import _create_token

    return _create_token(str(user_id), lifetime, secret, kind)


def write(client, method: str, product_id: int, headers: dict | None = None):
    kwargs = {"headers": headers or {}}
    if method == "PUT":
        kwargs["json"] = {"name": "Changed", "price": "99.00"}
    return client.request(method, f"{PRODUCTS}/{product_id}", **kwargs)


# ------------------------------------------------------------------ product writes


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_product_write_without_a_token_is_401(client, maker, method) -> None:
    product = await make_product(maker)

    response = await write(client, method, product)

    assert response.status_code == 401, response.text
    assert await product_row(maker, product) == UNCHANGED


@pytest.mark.parametrize("method", ["PUT", "DELETE"])
async def test_product_write_by_a_customer_is_403(client, maker, method) -> None:
    product = await make_product(maker)
    user = await customer(client)

    response = await write(client, method, product, user["headers"])

    assert response.status_code == 403, response.text
    assert response.json()["detail"] == ADMIN_ONLY
    assert await product_row(maker, product) == UNCHANGED


async def test_admin_can_update_a_product(client, maker) -> None:
    product = await make_product(maker)

    response = await write(client, "PUT", product, await admin_headers(maker))

    assert response.status_code == 200, response.text
    assert response.json()["name"] == "Changed"
    assert Decimal(str(response.json()["price"])) == Decimal("99.00")
    assert await product_row(maker, product) == ("Changed", Decimal("99.00"), 5)


async def test_admin_can_delete_a_product(client, maker) -> None:
    product = await make_product(maker)

    response = await write(client, "DELETE", product, await admin_headers(maker))

    assert response.status_code == 204, response.text
    assert await product_row(maker, product) is None
    assert (await client.get(f"{PRODUCTS}/{product}")).status_code == 404


# -------------------------------------------------------------- token type and shape


@pytest.mark.parametrize("path", [ORDERS, ME])
async def test_a_refresh_token_is_not_accepted_as_an_access_token(client, maker, path) -> None:
    user = await customer(client)

    response = await client.get(path, headers={"Authorization": f"Bearer {user['tokens']['refresh_token']}"})

    assert response.status_code == 401, response.text


async def test_an_access_token_is_not_accepted_by_the_refresh_endpoint(client, maker) -> None:
    user = await customer(client)

    response = await client.post(REFRESH, json={"refresh_token": user["tokens"]["access_token"]})

    assert response.status_code == 401, response.text


async def test_a_token_signed_with_the_access_secret_but_typed_refresh_is_401(client, maker) -> None:
    """Only the type claim can refuse this one: the signature is the one an access token has."""
    from app.core.config import settings

    user = await customer(client)
    forged = token(user["id"], secret=settings.jwt_secret_key, kind="refresh")

    response = await client.get(ORDERS, headers={"Authorization": f"Bearer {forged}"})

    assert response.status_code == 401, response.text


async def test_a_token_signed_with_the_refresh_secret_but_typed_access_is_401_at_refresh(client, maker) -> None:
    """Only the type check in the refresh service can refuse this one: the signature is a refresh token's."""
    from app.core.config import settings

    user = await customer(client)
    forged = token(user["id"], secret=settings.jwt_refresh_secret_key, kind="access")

    response = await client.post(REFRESH, json={"refresh_token": forged})

    assert response.status_code == 401, response.text
    assert response.json()["detail"] == "Invalid refresh token type."


@pytest.mark.parametrize("bad", ["garbage", "a.b.c"])
async def test_a_malformed_token_is_401(client, maker, bad) -> None:
    response = await client.get(ORDERS, headers={"Authorization": f"Bearer {bad}"})

    assert response.status_code == 401, response.text


async def test_a_token_with_a_tampered_signature_is_401(client, maker) -> None:
    user = await customer(client)
    original = user["tokens"]["access_token"]
    head, _, signature = original.rpartition(".")
    middle = len(signature) // 2  # a character in the middle carries all its bits; the last one does not
    swapped = "A" if signature[middle] != "A" else "B"
    tampered = f"{head}.{signature[:middle]}{swapped}{signature[middle + 1:]}"
    assert tampered != original
    assert (await client.get(ORDERS, headers={"Authorization": f"Bearer {original}"})).status_code == 200

    response = await client.get(ORDERS, headers={"Authorization": f"Bearer {tampered}"})

    assert response.status_code == 401, response.text


async def test_an_expired_access_token_is_401(client, maker) -> None:
    from app.core.config import settings

    user = await customer(client)
    expired = token(user["id"], secret=settings.jwt_secret_key, kind="access", lifetime=timedelta(minutes=-1))

    response = await client.get(ORDERS, headers={"Authorization": f"Bearer {expired}"})

    assert response.status_code == 401, response.text
