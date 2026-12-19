"""Characterization of GET /products and GET /products/search (Sprint 2, Task 8).

These tests were written before pagination, so that the pagination change could be told apart from an
accident; the pagination commit changed the list route on purpose (see the end of this docstring). Against a
real PostgreSQL, with the same TEST_* settings and fixtures as test_regressions.py. Redis is not connected
here (the default test setup), so every request reads the database.

Pinned: the list returns an envelope {"items", "next_cursor"} of ProductRead and /search a JSON array;
newest first by created_at; the filters (search on name, description and sku, case-insensitive substring;
category_id; min_price and max_price, both inclusive) and how they combine; a product in two categories
appears once when filtered by one of them; the list returns 20 products by default and /search every one;
the validation of the query parameters.

Not pinned on purpose: the order of products with an equal created_at (the pagination tests pin it), and
the order of category_ids inside a product.

Changed on purpose by the pagination commit: get_list returns body["items"], the shape test checks the
envelope, the two tests that run on both routes read the items of the list, and
test_every_matching_product_is_returned_without_a_limit became
test_the_list_returns_20_by_default_and_the_search_returns_every_product.
"""

import itertools
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from tests.test_regressions import client, engine, maker  # noqa: F401

LIST = "/api/v1/products"
SEARCH = "/api/v1/products/search"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
KEYS = {"id", "name", "slug", "description", "sku", "price", "inventory_count", "category_ids"}
numbers = itertools.count(1)


# -------------------------------------------------------------------------- helpers


async def make_category(maker) -> int:
    from app.models.category import Category

    n = next(numbers)
    async with maker() as session:
        category = Category(name=f"List category {n}", slug=f"list-category-{n}")
        session.add(category)
        await session.commit()
        return category.id


async def make_product(
    maker,
    *,
    name: str | None = None,
    description: str | None = None,
    sku: str | None = None,
    price: str = "10.00",
    minutes: int = 0,
    categories: tuple[int, ...] = (),
) -> int:
    """A product created `minutes` after T0, so created_at is chosen by the test."""
    from sqlalchemy import select

    from app.models.category import Category
    from app.models.product import Product

    n = next(numbers)
    async with maker() as session:
        product = Product(
            name=name or f"List product {n}",
            slug=f"list-product-{n}",
            description=description,
            sku=sku or f"LIST-{n}",
            price=Decimal(price),
            inventory_count=5,
            created_at=T0 + timedelta(minutes=minutes),
        )
        if categories:
            product.categories = list((await session.execute(select(Category).where(Category.id.in_(categories)))).scalars())
        session.add(product)
        await session.commit()
        return product.id


async def get_list(client, **params):
    response = await client.get(LIST, params=params)
    assert response.status_code == 200, response.text
    return response.json()["items"]


async def get_search(client, **params):
    response = await client.get(SEARCH, params=params)
    assert response.status_code == 200, response.text
    return response.json()


def ids(body: list[dict]) -> list[int]:
    return [product["id"] for product in body]


def products_of(route: str, body):
    """The products in a response: the list route wraps them in an envelope, /search returns a bare array."""
    return body["items"] if route == LIST else body


# ---------------------------------------------------------------------------- shape


async def test_an_empty_catalog_is_an_empty_array(client, maker) -> None:
    assert await get_list(client) == []
    assert await get_search(client) == []


async def test_the_response_is_an_envelope_of_products_with_these_fields(client, maker) -> None:
    category = await make_category(maker)
    product = await make_product(
        maker, name="Keyboard", description="Clicky", sku="KB-1", price="49.90", categories=(category,)
    )

    envelope = (await client.get(LIST)).json()
    assert set(envelope) == {"items", "next_cursor"} and envelope["next_cursor"] is None
    body = envelope["items"]

    assert isinstance(body, list) and len(body) == 1
    assert set(body[0]) == KEYS
    assert body[0]["id"] == product
    assert (body[0]["name"], body[0]["description"], body[0]["sku"], body[0]["inventory_count"]) == (
        "Keyboard",
        "Clicky",
        "KB-1",
        5,
    )
    assert Decimal(str(body[0]["price"])) == Decimal("49.90")
    assert body[0]["category_ids"] == [category]


# ---------------------------------------------------------------------------- order


@pytest.mark.parametrize("route", [LIST, SEARCH], ids=["list", "search"])
async def test_products_come_newest_first_by_created_at(client, maker, route) -> None:
    oldest = await make_product(maker, minutes=1)
    newest = await make_product(maker, minutes=3)
    middle = await make_product(maker, minutes=2)

    response = await client.get(route)

    assert response.status_code == 200, response.text
    assert ids(products_of(route, response.json())) == [newest, middle, oldest]


# --------------------------------------------------------------------------- filters


@pytest.mark.parametrize(
    "term, field",
    [("keyboard", "name"), ("KEYBOARD", "name"), ("board", "name"), ("clicky", "description"), ("kb-100", "sku")],
)
async def test_search_matches_name_description_and_sku_as_a_case_insensitive_substring(
    client, maker, term, field
) -> None:
    match = await make_product(
        maker, name="Mechanical Keyboard", description="Clicky switches", sku="KB-100", minutes=1
    )
    await make_product(maker, name="Mouse", description="Quiet", sku="MS-200", minutes=2)

    assert ids(await get_list(client, search=term)) == [match]
    assert ids(await get_search(client, q=term)) == [match]


async def test_search_with_no_match_is_an_empty_array(client, maker) -> None:
    await make_product(maker, name="Mouse")

    assert await get_list(client, search="keyboard") == []
    assert await get_search(client, q="keyboard") == []


async def test_category_filter_keeps_only_that_categories_products(client, maker) -> None:
    first, second = await make_category(maker), await make_category(maker)
    in_first = await make_product(maker, categories=(first,), minutes=1)
    await make_product(maker, categories=(second,), minutes=2)
    await make_product(maker, minutes=3)

    assert ids(await get_list(client, category_id=first)) == [in_first]
    assert ids(await get_search(client, category_id=first)) == [in_first]
    assert await get_list(client, category_id=second + 1000) == []


@pytest.mark.parametrize("route", [LIST, SEARCH], ids=["list", "search"])
async def test_a_product_in_two_categories_filtered_by_one_appears_once(client, maker, route) -> None:
    first, second = await make_category(maker), await make_category(maker)
    in_both = await make_product(maker, categories=(first, second), minutes=2)
    only_first = await make_product(maker, categories=(first,), minutes=1)

    response = await client.get(route, params={"category_id": first})

    assert response.status_code == 200, response.text
    body = products_of(route, response.json())
    assert ids(body) == [in_both, only_first]  # each once, newest first
    assert set(body[0]["category_ids"]) == {first, second}  # the product still lists both of its categories


@pytest.mark.parametrize(
    "params, expected",
    [
        ({"min_price": "20.00"}, {"b", "c"}),
        ({"max_price": "20.00"}, {"a", "b"}),
        ({"min_price": "20.00", "max_price": "20.00"}, {"b"}),
        ({"min_price": "15", "max_price": "25"}, {"b"}),
        ({"min_price": "30.01"}, set()),
        ({"min_price": "30", "max_price": "10"}, set()),
    ],
)
async def test_price_filters_are_inclusive_and_combine(client, maker, params, expected) -> None:
    created = {
        "a": await make_product(maker, price="10.00", minutes=1),
        "b": await make_product(maker, price="20.00", minutes=2),
        "c": await make_product(maker, price="30.00", minutes=3),
    }
    wanted = {created[key] for key in expected}

    assert set(ids(await get_list(client, **params))) == wanted
    assert set(ids(await get_search(client, **params))) == wanted


async def test_filters_combine_with_and(client, maker) -> None:
    category = await make_category(maker)
    match = await make_product(maker, name="Keyboard Pro", price="50.00", categories=(category,), minutes=1)
    await make_product(maker, name="Keyboard Lite", price="50.00", minutes=2)  # wrong category
    await make_product(maker, name="Keyboard Max", price="90.00", categories=(category,), minutes=3)  # too dear
    await make_product(maker, name="Mouse", price="50.00", categories=(category,), minutes=4)  # no match

    params = {"category_id": category, "min_price": "40", "max_price": "60"}

    assert ids(await get_list(client, search="keyboard", **params)) == [match]
    assert ids(await get_search(client, q="keyboard", **params)) == [match]


async def test_the_list_and_the_search_return_the_same_products_for_the_same_filters(client, maker) -> None:
    category = await make_category(maker)
    for minutes in range(1, 6):
        await make_product(
            maker, name=f"Keyboard {minutes}", price=f"{minutes * 10}.00", categories=(category,), minutes=minutes
        )
    await make_product(maker, name="Mouse", minutes=9)

    listed = await get_list(client, search="keyboard", category_id=category, min_price="20", max_price="40")
    searched = await get_search(client, q="keyboard", category_id=category, min_price="20", max_price="40")

    assert listed == searched
    assert len(listed) == 3


# ------------------------------------------------------------------------ default limit


async def test_the_list_returns_20_by_default_and_the_search_returns_every_product(client, maker) -> None:
    created = [await make_product(maker, minutes=minutes) for minutes in range(25)]

    assert ids(await get_list(client)) == list(reversed(created))[:20]  # the 20 newest
    assert len(await get_search(client)) == 25


# ---------------------------------------------------------------------- validation


@pytest.mark.parametrize(
    "params",
    [
        {"search": ""},
        {"category_id": 0},
        {"category_id": -1},
        {"category_id": "abc"},
        {"min_price": "-1"},
        {"max_price": "-0.01"},
        {"min_price": "abc"},
    ],
    ids=["empty-search", "category-0", "category-negative", "category-text", "min-negative", "max-negative", "min-text"],
)
async def test_bad_query_parameters_are_422(client, maker, params) -> None:
    response = await client.get(LIST, params=params)

    assert response.status_code == 422, (response.status_code, response.text)


async def test_the_search_route_rejects_an_empty_q_and_a_bad_category(client, maker) -> None:
    assert (await client.get(SEARCH, params={"q": ""})).status_code == 422
    assert (await client.get(SEARCH, params={"category_id": 0})).status_code == 422
