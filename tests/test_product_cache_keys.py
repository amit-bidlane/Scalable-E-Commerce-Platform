"""The product list cache must not mix up different requests (real PostgreSQL and Redis, same TEST_* settings
and fixtures as test_regressions.py).

A price filter of 0 is a real filter, not "no filter": GET /api/v1/products?max_price=0 and
GET /api/v1/products are different requests and must be cached under different keys.
"""

from decimal import Decimal

import pytest

# The database and Redis fixtures live in test_regressions.py; importing them here avoids copying them.
from tests.test_regressions import client, engine, live_redis, maker  # noqa: F401

PRODUCTS = "/api/v1/products"


async def make_product(maker, *, price: str = "10.00") -> int:
    from app.models.product import Product

    async with maker() as session:
        product = Product(
            name="Keyboard", slug="keyboard", sku="KB-1", price=Decimal(price), inventory_count=5
        )
        session.add(product)
        await session.commit()
        return product.id


async def listed_ids(client, **params) -> list[int]:
    response = await client.get(PRODUCTS, params=params)
    assert response.status_code == 200, response.text
    return [product["id"] for product in response.json()["items"]]


@pytest.mark.parametrize("parameter", ["max_price", "min_price"])
async def test_a_zero_price_filter_does_not_change_the_plain_list(client, maker, live_redis, parameter) -> None:
    product = await make_product(maker)

    await listed_ids(client, **{parameter: "0"})  # first, so that it is the one that fills the cache

    assert await listed_ids(client) == [product]


@pytest.mark.parametrize("parameter", ["max_price", "min_price"])
async def test_a_zero_price_filter_has_its_own_cache_key(client, maker, live_redis, parameter) -> None:
    await make_product(maker)

    await listed_ids(client, **{parameter: "0"})
    keys_after_filtered = set(await live_redis.keys("products:list*"))
    await listed_ids(client)
    keys_after_plain = set(await live_redis.keys("products:list*"))

    assert len(keys_after_filtered) == 1, keys_after_filtered  # the first request was cached
    assert len(keys_after_plain) == 2, keys_after_plain  # and the second one did not reuse its key


# Two values with the same float that the database tells apart: it rounds the filter value to 2 decimals.
# (parameter, value that excludes a product priced 100.00, value that includes it)
SAME_FLOAT = [
    ("max_price", "99.994999999999999999", "99.995"),
    ("min_price", "100.005", "100.004999999999999999"),
]


@pytest.mark.parametrize("parameter, excluding, including", SAME_FLOAT, ids=["max_price", "min_price"])
async def test_a_price_with_the_same_float_gets_its_own_result(
    client, maker, live_redis, parameter, excluding, including
) -> None:
    assert float(excluding) == float(including)  # otherwise this test proves nothing
    product = await make_product(maker, price="100.00")

    assert await listed_ids(client, **{parameter: excluding}) == []  # first, so that it fills the cache

    assert await listed_ids(client, **{parameter: including}) == [product]


@pytest.mark.parametrize("parameter, excluding, including", SAME_FLOAT, ids=["max_price", "min_price"])
async def test_a_price_with_the_same_float_has_its_own_cache_key(
    client, maker, live_redis, parameter, excluding, including
) -> None:
    await make_product(maker, price="100.00")

    await listed_ids(client, **{parameter: excluding})
    keys_after_first = set(await live_redis.keys("products:list*"))
    await listed_ids(client, **{parameter: including})
    keys_after_second = set(await live_redis.keys("products:list*"))

    assert len(keys_after_first) == 1, keys_after_first
    assert len(keys_after_second) == 2, keys_after_second


@pytest.mark.parametrize("parameter", ["max_price", "min_price"])
async def test_a_price_that_is_zero_as_a_float_does_not_change_the_plain_list(
    client, maker, live_redis, parameter
) -> None:
    assert float("1e-400") == 0.0
    product = await make_product(maker)

    await listed_ids(client, **{parameter: "1e-400"})

    assert await listed_ids(client) == [product]
