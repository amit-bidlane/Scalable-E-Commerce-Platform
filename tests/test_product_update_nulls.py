"""A null for a field that is NOT NULL in the products table is rejected by request validation (422), before the
database can answer with a 500. A field left out of the request is still allowed, and description (nullable)
still accepts a null.

Against a real PostgreSQL, with the same TEST_* settings and fixtures as test_regressions.py. as_admin comes from
test_product_inventory_validation.py; live_redis is used only by the test that reaches the cache invalidation.
"""

from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models.product import Product
from tests.test_product_inventory_validation import as_admin  # noqa: F401
from tests.test_regressions import client, engine, live_redis, maker  # noqa: F401

PRODUCTS = "/api/v1/products"
REQUIRED = ["name", "slug", "sku", "price", "inventory_count"]
ORIGINAL = {"name": "P", "slug": "p", "sku": "P-1", "price": Decimal("10.00"), "inventory_count": 3}


async def make_product(maker, **extra) -> int:
    async with maker() as session:
        product = Product(**ORIGINAL, **extra)
        session.add(product)
        await session.commit()
        return product.id


async def stored(maker, product_id: int) -> dict:
    async with maker() as session:
        row = (
            await session.execute(
                select(
                    Product.name, Product.slug, Product.sku, Product.price, Product.inventory_count, Product.description
                ).where(Product.id == product_id)
            )
        ).one()
    return row._asdict()


@pytest.mark.parametrize("field", REQUIRED)
async def test_update_rejects_a_null_required_field_with_422_and_keeps_the_product(
    client, maker, as_admin, field
) -> None:
    product_id = await make_product(maker)

    response = await client.put(f"{PRODUCTS}/{product_id}", json={field: None})

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"][-1] == field
    assert await stored(maker, product_id) == {**ORIGINAL, "description": None}


async def test_update_accepts_a_null_description_and_an_empty_body(client, maker, live_redis, as_admin) -> None:
    product_id = await make_product(maker, description="old text")

    cleared = await client.put(f"{PRODUCTS}/{product_id}", json={"description": None})
    assert cleared.status_code == 200, cleared.text
    assert (await stored(maker, product_id))["description"] is None

    untouched = await client.put(f"{PRODUCTS}/{product_id}", json={})
    assert untouched.status_code == 200, untouched.text
    assert await stored(maker, product_id) == {**ORIGINAL, "description": None}


@pytest.mark.parametrize("field", REQUIRED)
async def test_create_rejects_a_null_required_field_with_422_and_creates_nothing(
    client, maker, as_admin, field
) -> None:
    body = {"name": "N", "slug": "n", "sku": "N-1", "price": "10.00", "inventory_count": 3, field: None}

    response = await client.post(PRODUCTS, json=body)

    assert response.status_code == 422, response.text
    assert response.json()["detail"][0]["loc"][-1] == field
    async with maker() as session:
        assert (await session.execute(select(func.count()).select_from(Product))).scalar_one() == 0
