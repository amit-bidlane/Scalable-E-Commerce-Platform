"""An update that takes the slug or SKU of another product is a 409, with the same detail as on create, and
changes nothing. A product can send its own slug and SKU again.

Against a real PostgreSQL, with the same TEST_* settings and fixtures as test_regressions.py. as_admin comes from
test_product_inventory_validation.py; live_redis is used by the tests that reach the cache invalidation.
"""

from decimal import Decimal

import pytest
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.models.category import Category
from app.models.product import Product
from tests.test_product_inventory_validation import as_admin  # noqa: F401
from tests.test_regressions import client, engine, live_redis, maker  # noqa: F401

PRODUCTS = "/api/v1/products"
DUPLICATE = {"detail": "Product slug or SKU already exists."}
# name, slug, sku
A = ("A", "a", "A-1")
B = ("B", "b", "B-1")
C = ("C", "c", "C-1")


async def make_products(maker, *rows) -> list[int]:
    async with maker() as session:
        products = [Product(name=n, slug=s, sku=k, price=Decimal("10.00"), inventory_count=3) for n, s, k in rows]
        session.add_all(products)
        await session.commit()
        return [product.id for product in products]


async def stored(maker) -> dict:
    """Every product as id: (name, slug, sku, category ids)."""
    async with maker() as session:
        products = (await session.execute(select(Product).options(selectinload(Product.categories)))).scalars().all()
        return {p.id: (p.name, p.slug, p.sku, [c.id for c in p.categories]) for p in products}


@pytest.mark.parametrize("field, taken", [("slug", "a"), ("sku", "A-1")])
async def test_update_to_another_products_slug_or_sku_is_409_and_changes_nothing(
    client, maker, as_admin, field, taken
) -> None:
    _, b_id = await make_products(maker, A, B)
    before = await stored(maker)

    response = await client.put(f"{PRODUCTS}/{b_id}", json={"name": "Renamed", field: taken})

    assert response.status_code == 409, response.text
    assert response.json() == DUPLICATE
    assert await stored(maker) == before


async def test_update_with_a_taken_slug_and_new_categories_is_409_and_keeps_the_categories(
    client, maker, as_admin
) -> None:
    _, b_id = await make_products(maker, A, B)
    async with maker() as session:
        product = (
            await session.execute(select(Product).options(selectinload(Product.categories)).where(Product.id == b_id))
        ).scalar_one()
        new = Category(name="New", slug="new")
        product.categories = [Category(name="Old", slug="old")]
        session.add(new)
        await session.commit()
        new_id = new.id
    before = await stored(maker)
    assert len(before[b_id][3]) == 1 and before[b_id][3] != [new_id]

    response = await client.put(f"{PRODUCTS}/{b_id}", json={"slug": "a", "category_ids": [new_id]})

    assert response.status_code == 409, response.text
    assert response.json() == DUPLICATE
    assert await stored(maker) == before


async def test_update_with_the_slug_of_one_product_and_the_sku_of_another_is_409(client, maker, as_admin) -> None:
    _, b_id, _ = await make_products(maker, A, B, C)
    before = await stored(maker)

    response = await client.put(f"{PRODUCTS}/{b_id}", json={"slug": "a", "sku": "C-1"})

    assert response.status_code == 409, response.text
    assert response.json() == DUPLICATE
    assert await stored(maker) == before


async def test_update_sending_its_own_slug_and_sku_again_is_200(client, maker, live_redis, as_admin) -> None:
    a_id, _ = await make_products(maker, A, B)

    response = await client.put(f"{PRODUCTS}/{a_id}", json={"name": "Renamed", "slug": "a", "sku": "A-1"})

    assert response.status_code == 200, response.text
    assert (await stored(maker))[a_id] == ("Renamed", "a", "A-1", [])


async def test_update_to_a_free_slug_and_sku_is_200(client, maker, live_redis, as_admin) -> None:
    a_id, _ = await make_products(maker, A, B)

    response = await client.put(f"{PRODUCTS}/{a_id}", json={"slug": "free", "sku": "FREE-1"})

    assert response.status_code == 200, response.text
    assert (await stored(maker))[a_id] == ("A", "free", "FREE-1", [])
