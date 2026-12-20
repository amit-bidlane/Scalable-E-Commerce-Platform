"""A create that uses the slug or SKU of an existing product is a 409 and adds no product, also when the slug
belongs to one product and the SKU to another.

Against a real PostgreSQL, with the same TEST_* settings and fixtures as test_regressions.py. as_admin comes from
test_product_inventory_validation.py; live_redis is used by the test that reaches the cache invalidation.
"""

from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.product import Product
from tests.test_product_inventory_validation import as_admin  # noqa: F401
from tests.test_regressions import client, engine, live_redis, maker  # noqa: F401

PRODUCTS = "/api/v1/products"
DUPLICATE = {"detail": "Product slug or SKU already exists."}
# name, slug, sku
A = ("A", "a", "A-1")
C = ("C", "c", "C-1")


async def make_products(maker, *rows) -> None:
    async with maker() as session:
        session.add_all(
            [Product(name=n, slug=s, sku=k, price=Decimal("10.00"), inventory_count=3) for n, s, k in rows]
        )
        await session.commit()


async def stored(maker) -> list[tuple]:
    """Every product as (name, slug, sku), in id order."""
    async with maker() as session:
        rows = await session.execute(select(Product.name, Product.slug, Product.sku).order_by(Product.id))
        return [tuple(row) for row in rows]


def new_product(slug: str, sku: str) -> dict:
    return {"name": "New", "slug": slug, "sku": sku, "price": "10.00", "inventory_count": 3}


@pytest.mark.parametrize("slug, sku", [("a", "FREE-1"), ("free", "A-1")], ids=["slug", "sku"])
async def test_create_with_a_taken_slug_or_sku_is_409_and_adds_nothing(client, maker, as_admin, slug, sku) -> None:
    await make_products(maker, A)

    response = await client.post(PRODUCTS, json=new_product(slug, sku))

    assert response.status_code == 409, response.text
    assert response.json() == DUPLICATE
    assert await stored(maker) == [A]


async def test_create_with_the_slug_of_one_product_and_the_sku_of_another_is_409_and_adds_nothing(
    client, maker, as_admin
) -> None:
    await make_products(maker, A, C)

    response = await client.post(PRODUCTS, json=new_product("a", "C-1"))

    assert response.status_code == 409, response.text
    assert response.json() == DUPLICATE
    assert await stored(maker) == [A, C]


async def test_create_with_a_free_slug_and_sku_is_201(client, maker, live_redis, as_admin) -> None:
    await make_products(maker, A)

    response = await client.post(PRODUCTS, json=new_product("free", "FREE-1"))

    assert response.status_code == 201, response.text
    assert await stored(maker) == [A, ("New", "free", "FREE-1")]
