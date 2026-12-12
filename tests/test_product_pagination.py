"""Keyset pagination of GET /api/v1/products (Sprint 2, Task 8, commit 3).

The list returns an envelope {"items": [...], "next_cursor": <string or null>}, newest first by
(created_at DESC, id DESC), `limit` 1..100 (default 20) and an opaque `cursor`. The query reads limit + 1
rows; next_cursor is built from the last row that is returned, and is null on the last page. The filters
(search, category_id, min_price, max_price) work as before and combine with paging. Only the first page (no
cursor) is cached, under products:list:{search}:{category}:{min}:{max}:{limit}. GET /products/search is not
changed: a bare array, no limit.

Real PostgreSQL and Redis, with the same TEST_* settings and fixtures as test_regressions.py. Redis is
connected (live_redis) only in the cache tests; everywhere else the default test setup stubs it, so every
request reads the database.
"""

import base64
import itertools
import json
import math
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event

from app.services.orders import decode_cursor
from tests.test_product_list import KEYS, LIST, SEARCH, T0, make_category, make_product
from tests.test_regressions import client, engine, live_redis, maker  # noqa: F401
from tests.test_security_access import admin_headers

INDEX = "ix_products_created_at_id"
KEY = "products:list:::::{limit}"  # the first page of the unfiltered list, with its limit
default_timestamp_numbers = itertools.count(1)


# -------------------------------------------------------------------------- helpers


def encode(raw: str | bytes) -> str:
    return base64.urlsafe_b64encode(raw if isinstance(raw, bytes) else raw.encode()).decode()


async def page(client, **params) -> dict:
    response = await client.get(LIST, params=params)
    assert response.status_code == 200, response.text
    return response.json()


async def walk(client, **params) -> list[list[int]]:
    """Follow next_cursor from the first page to the last; the ids of every page, in order."""
    pages, cursor = [], None
    for _ in range(100):
        body = await page(client, **params, **({"cursor": cursor} if cursor else {}))
        pages.append([item["id"] for item in body["items"]])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError("next_cursor never became null")


async def make_default_timestamp_product(maker) -> int:
    """A product whose created_at is the database default now() (microseconds), not a round minute."""
    from app.models.product import Product

    n = next(default_timestamp_numbers)
    async with maker() as session:
        product = Product(name=f"Now {n}", slug=f"now-{n}", sku=f"NOW-{n}", price=Decimal("1.00"))
        session.add(product)
        await session.commit()
        return product.id


async def sent_while(engine, call):
    """(response, [(statement, parameters), ...]) for every statement the database received during call()."""
    sent: list[tuple[str, tuple]] = []

    def record(conn, dbapi_cursor, statement, parameters, context, executemany) -> None:
        sent.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await call()
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)
    return response, sent


def products_statements(sent):
    """The page query: it starts with SELECT products. (it may join product_categories for the filter)."""
    return [(s, p) for s, p in sent if s.startswith("SELECT products.")]


def categories_statements(sent):
    """The selectinload query for the categories of the page: it starts with SELECT products_1."""
    return [(s, p) for s, p in sent if s.startswith("SELECT products_1.")]


# ---------------------------------------------------------------------------- shape


async def test_the_response_is_an_envelope_with_exactly_items_and_next_cursor(client, maker) -> None:
    category = await make_category(maker)
    product = await make_product(maker, categories=(category,))

    body = await page(client)

    assert set(body) == {"items", "next_cursor"}
    assert isinstance(body["items"], list) and [item["id"] for item in body["items"]] == [product]
    assert set(body["items"][0]) == KEYS
    assert body["next_cursor"] is None


async def test_an_empty_catalog_is_an_empty_envelope(client, maker) -> None:
    assert await page(client) == {"items": [], "next_cursor": None}


# ---------------------------------------------------------------------------- limit


async def test_the_default_limit_is_20_and_the_first_page_has_a_next_cursor(client, maker) -> None:
    created = [await make_product(maker, minutes=minutes) for minutes in range(25)]

    body = await page(client)

    assert [item["id"] for item in body["items"]] == list(reversed(created))[:20]  # the 20 newest
    assert isinstance(body["next_cursor"], str) and body["next_cursor"]


async def test_the_last_page_has_a_null_next_cursor(client, maker) -> None:
    created = [await make_product(maker, minutes=minutes) for minutes in range(25)]

    pages = await walk(client)

    assert [len(ids) for ids in pages] == [20, 5]
    assert sum(pages, []) == list(reversed(created))


async def test_a_list_that_fills_the_last_page_exactly_has_no_next_cursor(client, maker) -> None:
    """Exactly `limit` products left: there is no extra row, so no cursor and no empty page after it."""
    for minutes in range(20):
        await make_product(maker, minutes=minutes)

    assert [len(ids) for ids in await walk(client, limit=10)] == [10, 10]
    assert (await page(client))["next_cursor"] is None  # 20 products, default limit 20


@pytest.mark.parametrize("limit", [1, 100])
async def test_the_smallest_and_the_largest_limit_are_accepted(client, maker, limit) -> None:
    created = [await make_product(maker, minutes=minutes) for minutes in range(3)]

    body = await page(client, limit=limit)

    assert [item["id"] for item in body["items"]] == list(reversed(created))[:limit]
    assert (body["next_cursor"] is None) == (limit == 100)


@pytest.mark.parametrize("limit", ["0", "101", "abc", "-1", "1.5", ""])
async def test_a_limit_outside_1_to_100_or_not_an_integer_is_422(client, maker, limit) -> None:
    await make_product(maker)

    response = await client.get(LIST, params={"limit": limit})

    assert response.status_code == 422, (response.status_code, response.text)


# -------------------------------------------------------------------------- walking


async def test_walking_every_page_misses_and_repeats_nothing(client, maker) -> None:
    created = [await make_product(maker, minutes=minutes) for minutes in range(25)]

    pages = await walk(client, limit=7)

    assert [len(ids) for ids in pages] == [7, 7, 7, 4]
    flat = sum(pages, [])
    assert len(flat) == len(set(flat))
    assert flat == list(reversed(created))


async def test_walking_products_with_the_same_created_at_misses_and_repeats_nothing(client, maker) -> None:
    created = [await make_product(maker, minutes=0) for _ in range(30)]  # one created_at for all of them

    pages = await walk(client, limit=7)

    flat = sum(pages, [])
    assert len(flat) == len(set(flat))
    assert flat == sorted(created, reverse=True)  # the id breaks every tie


async def test_walking_products_with_database_timestamps_misses_and_repeats_nothing(client, maker) -> None:
    """created_at from now() has microseconds; they must survive the cursor."""
    created = [await make_default_timestamp_product(maker) for _ in range(12)]

    pages = await walk(client, limit=5)

    assert sum(pages, []) == list(reversed(created))


async def test_equal_created_at_is_ordered_by_the_higher_id_first(client, maker) -> None:
    older = await make_product(maker, minutes=1)
    first_tie = await make_product(maker, minutes=5)
    second_tie = await make_product(maker, minutes=5)
    newest = await make_product(maker, minutes=6)

    body = await page(client)

    assert [item["id"] for item in body["items"]] == [newest, second_tie, first_tie, older]


async def test_a_product_inserted_during_the_walk_does_not_shift_the_later_pages(client, maker) -> None:
    created = [await make_product(maker, minutes=minutes) for minutes in range(12)]
    expected = list(reversed(created))
    limit = 5
    first = await page(client, limit=limit)
    assert [item["id"] for item in first["items"]] == expected[:limit]

    inserted = await make_product(maker, minutes=100)  # newer than everything: offset paging would shift
    rest, cursor = [], first["next_cursor"]
    later_pages = math.ceil((len(expected) - limit) / limit)
    for _ in range(later_pages + 2):  # a bounded walk: a cursor that does not move cannot loop for ever
        body = await page(client, limit=limit, cursor=cursor)
        rest += [item["id"] for item in body["items"]]
        cursor = body["next_cursor"]
        if cursor is None:
            break
    assert cursor is None, "the walk did not end"

    assert rest == expected[limit:]
    assert inserted not in rest


# -------------------------------------------------------------------------- filters


@pytest.mark.parametrize("which", ["category", "search", "min_price", "max_price", "all"])
async def test_filters_combine_with_paging(client, maker, which) -> None:
    """18 products: even ones are in categories c1 and c3 (two categories, to catch duplicate rows), odd ones in
    c2; every third is a Keyboard; the price is 10 + 5 * index. A walk with a filter returns exactly the
    matching products, newest first."""
    c1, c2, c3 = await make_category(maker), await make_category(maker), await make_category(maker)
    rows = []
    for i in range(18):
        product = await make_product(
            maker,
            name=f"Keyboard {i}" if i % 3 == 0 else f"Mouse {i}",
            price=f"{10 + 5 * i}.00",
            minutes=i,
            categories=(c1, c3) if i % 2 == 0 else (c2,),
        )
        rows.append((i, product))
    predicates = {
        "category": lambda i: i % 2 == 0,
        "search": lambda i: i % 3 == 0,
        "min_price": lambda i: 10 + 5 * i >= 50,
        "max_price": lambda i: 10 + 5 * i <= 50,
        "all": lambda i: i % 2 == 0 and i % 3 == 0 and 10 <= 10 + 5 * i <= 95,  # i = 0, 6, 12
    }
    params = {
        "category": {"category_id": c1},
        "search": {"search": "keyboard"},
        "min_price": {"min_price": "50"},
        "max_price": {"max_price": "50"},
        "all": {"category_id": c1, "search": "keyboard", "min_price": "10", "max_price": "95"},
    }[which]
    expected = [product for i, product in reversed(rows) if predicates[which](i)]
    limit = 2
    assert limit < len(expected) < 18  # more matches than one page, and the filter drops something

    pages = await walk(client, limit=limit, **params)

    flat = sum(pages, [])
    assert len(flat) == len(set(flat))  # a product in two categories appears once
    assert flat == expected
    assert [len(ids) for ids in pages] == [
        min(limit, len(expected) - limit * n) for n in range(-(-len(expected) // limit))
    ]


async def test_the_category_filter_keeps_every_category_id_of_the_products_on_each_page(client, maker) -> None:
    first, second = await make_category(maker), await make_category(maker)
    both = await make_product(maker, categories=(first, second), minutes=2)
    await make_product(maker, categories=(first,), minutes=1)

    body = await page(client, category_id=first, limit=1)

    assert [item["id"] for item in body["items"]] == [both]
    assert set(body["items"][0]["category_ids"]) == {first, second}


# ------------------------------------------------------------------------ bad cursors


@pytest.mark.parametrize(
    "cursor",
    [
        "***not-base64***",
        encode(b"\xff\xfe\xfd"),  # valid base64url, not UTF-8
        encode("2026-01-01T00:00:00+00:00"),  # no separator
        encode("2026-01-01T00:00:00+00:00|1|2"),  # two separators
        encode("2026-01-01T00:00:00+00:00|abc"),
        encode("2026-01-01T00:00:00+00:00|1.5"),
        encode("2026-01-01T00:00:00+00:00|"),
        encode("2026-01-01T00:00:00+00:00|0"),
        encode("2026-01-01T00:00:00+00:00|-1"),
        encode("2026-01-01T00:00:00+00:00|2147483648"),  # above the integer column
        encode("2026-01-01T00:00:00+00:00|99999999999999999999"),
        encode("2026-01-01T00:00:00|5"),  # naive timestamp
        encode("2026-13-01T00:00:00+00:00|5"),
        encode("yesterday|5"),
        encode("|5"),
        encode("0001-01-01T00:00:00+23:00|5"),  # aware, but before year 1 in UTC
        encode("9999-12-31T23:59:59-23:00|5"),  # aware, but after year 9999 in UTC
    ],
    ids=[
        "not-base64url",
        "not-utf8",
        "no-separator",
        "two-separators",
        "id-text",
        "id-decimal",
        "id-empty",
        "id-0",
        "id-negative",
        "id-above-int",
        "id-huge",
        "naive-timestamp",
        "month-13",
        "timestamp-words",
        "timestamp-empty",
        "utc-before-year-1",
        "utc-after-year-9999",
    ],
)
async def test_a_bad_cursor_is_422(client, maker, cursor) -> None:
    await make_product(maker)

    response = await client.get(LIST, params={"cursor": cursor})

    assert response.status_code == 422, (response.status_code, response.text)


async def test_a_good_cursor_is_accepted_and_starts_after_its_position(client, maker) -> None:
    older = await make_product(maker, minutes=1)
    middle = await make_product(maker, minutes=2)
    await make_product(maker, minutes=3)
    cursor = encode(f"{(T0 + timedelta(minutes=2)).isoformat()}|{middle}")

    body = await page(client, cursor=cursor)

    assert [item["id"] for item in body["items"]] == [older]  # strictly after (created_at, id) of the cursor


# --------------------------------------------------------------------- the cursor row


async def test_next_cursor_is_built_from_the_last_returned_row_not_the_extra_one(client, maker) -> None:
    created = [await make_product(maker, minutes=minutes) for minutes in range(5)]
    newest_first = list(reversed(created))

    first = await page(client, limit=2)

    assert [item["id"] for item in first["items"]] == newest_first[:2]
    created_at, product_id = decode_cursor(first["next_cursor"])
    assert product_id == newest_first[1]  # the last returned row, not newest_first[2] (the extra one)
    assert created_at == T0 + timedelta(minutes=3)
    second = await page(client, limit=2, cursor=first["next_cursor"])
    assert [item["id"] for item in second["items"]] == newest_first[2:4]


# ---------------------------------------------------------------------- the database


@pytest.mark.parametrize("second_page", [False, True], ids=["first-page", "second-page"])
@pytest.mark.parametrize("filtered", [False, True], ids=["unfiltered", "category"])
async def test_a_request_sends_one_products_statement_and_one_categories_statement(
    client, engine, maker, second_page, filtered
) -> None:
    category = await make_category(maker)
    for minutes in range(8):
        await make_product(maker, minutes=minutes, categories=(category,))
    params = {"limit": 3, **({"category_id": category} if filtered else {})}
    if second_page:
        params["cursor"] = (await page(client, **params))["next_cursor"]

    response, sent = await sent_while(engine, lambda: client.get(LIST, params=params))

    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 3
    on_products, on_categories = products_statements(sent), categories_statements(sent)
    assert len(on_products) == 1, sent
    assert len(on_categories) == 1, sent
    statement, parameters = on_products[0]
    assert "DISTINCT" not in statement.upper(), statement
    assert "ORDER BY products.created_at DESC, products.id DESC" in statement, statement
    assert "LIMIT" in statement.upper(), statement
    assert 4 in parameters, parameters  # limit + 1 rows are read


@pytest.mark.parametrize("second_page", [False, True], ids=["first-page", "second-page"])
async def test_the_sort_index_serves_the_page_with_no_sort_under_a_generic_plan(
    client, engine, maker, second_page
) -> None:
    """The statement the route really sends is planned generically (like a prepared statement used again and
    again) with enable_seqscan off, so the small test table does not decide: it must be read through
    ix_products_created_at_id, in index order, with no Sort (or Unique) node."""
    for minutes in range(6):
        await make_product(maker, minutes=minutes)
    params = {"limit": 2}
    if second_page:
        params["cursor"] = (await page(client, **params))["next_cursor"]
    _, sent = await sent_while(engine, lambda: client.get(LIST, params=params))
    statement, parameters = products_statements(sent)[0]

    def literal(value) -> str:
        if isinstance(value, datetime):
            return f"'{value.isoformat()}'::timestamptz"
        if isinstance(value, (int, Decimal)):
            return str(value)
        return "'" + str(value).replace("'", "''") + "'"

    arguments = f"({', '.join(literal(value) for value in parameters)})" if parameters else ""
    async with engine.connect() as conn:
        raw = (await conn.get_raw_connection()).driver_connection  # asyncpg: simple protocol, one session
        try:
            await raw.execute(f"PREPARE products_page_guard AS {statement}")
            await raw.execute("SET plan_cache_mode = force_generic_plan")
            await raw.execute("SET enable_seqscan = off")
            doc = await raw.fetchval(f"EXPLAIN (FORMAT JSON) EXECUTE products_page_guard{arguments}")
        finally:
            await conn.invalidate()  # discard the connection with its prepared statement and SET values

    plan_doc = json.loads(doc) if isinstance(doc, (str, bytes)) else doc
    nodes, stack = [], [plan_doc[0]["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append((node["Node Type"], node.get("Index Name")))
        stack.extend(node.get("Plans", []))
    kinds = [kind for kind, _ in nodes]
    assert any(kind in ("Index Scan", "Index Only Scan") and name == INDEX for kind, name in nodes), nodes
    assert not [kind for kind in kinds if "Sort" in kind or kind in ("Unique", "HashAggregate")], nodes


# ------------------------------------------------------------------------------ cache


async def test_the_first_page_is_cached_as_the_envelope_under_a_key_with_the_limit(client, maker, live_redis) -> None:
    for minutes in range(25):
        await make_product(maker, minutes=minutes)

    body = await page(client)

    assert set(await live_redis.keys("products:list*")) == {KEY.format(limit=20)}
    assert json.loads(await live_redis.get(KEY.format(limit=20))) == body  # items and next_cursor together
    assert body["next_cursor"] is not None


async def test_a_page_with_a_cursor_is_not_cached(client, maker, live_redis) -> None:
    for minutes in range(25):
        await make_product(maker, minutes=minutes)
    first = await page(client)
    keys_after_first = set(await live_redis.keys("products:list*"))

    second = await page(client, cursor=first["next_cursor"])

    assert [len(first["items"]), len(second["items"])] == [20, 5]
    assert set(await live_redis.keys("products:list*")) == keys_after_first == {KEY.format(limit=20)}
    assert json.loads(await live_redis.get(KEY.format(limit=20))) == first  # still the first page


async def test_a_request_with_a_cursor_never_reads_the_cache(client, maker, live_redis) -> None:
    """The first-page key is overwritten with a marker, so a cache read cannot look like a real page 2 (the
    page lengths do not matter): a request with a cursor must answer from the database."""
    created = [await make_product(maker, minutes=minutes) for minutes in range(25)]
    first = await page(client)  # fills the cache with page 1
    marker = {"items": [], "next_cursor": None}
    await live_redis.set(KEY.format(limit=20), json.dumps(marker))

    second = await page(client, cursor=first["next_cursor"])

    assert [item["id"] for item in second["items"]] == list(reversed(created))[20:]  # the 5 oldest
    assert second["next_cursor"] is None
    assert json.loads(await live_redis.get(KEY.format(limit=20))) == marker  # and it did not write either


async def test_the_limit_is_part_of_the_cache_key(client, maker, live_redis) -> None:
    for minutes in range(25):
        await make_product(maker, minutes=minutes)

    five = await page(client, limit=5)
    default = await page(client)

    assert set(await live_redis.keys("products:list*")) == {KEY.format(limit=5), KEY.format(limit=20)}
    assert (len(five["items"]), len(default["items"])) == (5, 20)  # the second did not get the first one's page


async def test_the_key_holds_every_filter_and_the_decimals_as_written(client, maker, live_redis) -> None:
    category = await make_category(maker)
    product = await make_product(maker, name="Phone", price="150.00", categories=(category,))

    body = await page(client, search="phone", category_id=category, min_price="100.0", max_price="500.0", limit=5)

    assert [item["id"] for item in body["items"]] == [product]  # the filters match, so the result is not empty
    assert set(await live_redis.keys("products:list*")) == {f"products:list:phone:{category}:100.0:500.0:5"}


async def test_a_cache_hit_returns_the_same_envelope_including_next_cursor(client, maker, live_redis) -> None:
    for minutes in range(25):
        await make_product(maker, minutes=minutes)
    first = await page(client)
    await make_product(maker, minutes=500)  # written behind the cache: the database now differs

    again = await page(client)

    assert again == first  # served from Redis: the new product is not in it, next_cursor is the same
    assert again["next_cursor"] is not None


def new_product_body() -> dict:
    return {"name": "Created", "slug": "created", "sku": "NEW-1", "price": "5.00", "inventory_count": 1}


@pytest.mark.parametrize("write", ["create", "update", "delete"])
async def test_create_update_and_delete_clear_the_cached_first_pages(client, maker, live_redis, write) -> None:
    product = await make_product(maker, minutes=1)
    headers = await admin_headers(maker)
    await page(client)
    await page(client, limit=5)
    assert set(await live_redis.keys("products:list*")) == {KEY.format(limit=20), KEY.format(limit=5)}

    if write == "create":
        response = await client.post("/api/v1/products", headers=headers, json=new_product_body())
        assert response.status_code == 201, response.text
    elif write == "update":
        response = await client.put(f"/api/v1/products/{product}", headers=headers, json={"name": "Renamed"})
        assert response.status_code == 200, response.text
    else:
        response = await client.delete(f"/api/v1/products/{product}", headers=headers)
        assert response.status_code == 204, response.text

    assert await live_redis.keys("products:list*") == []
    fresh = await page(client)  # and the next read shows the change
    names = [item["name"] for item in fresh["items"]]
    assert ("Created" in names, "Renamed" in names, product in [i["id"] for i in fresh["items"]]) == {
        "create": (True, False, True),
        "update": (False, True, True),
        "delete": (False, False, False),
    }[write]


# --------------------------------------------------------------------------- /search


async def test_search_still_returns_a_bare_array_of_every_product(client, maker) -> None:
    created = [await make_product(maker, minutes=minutes) for minutes in range(25)]

    response = await client.get(SEARCH)

    assert response.status_code == 200, response.text
    body = response.json()
    assert isinstance(body, list) and len(body) == 25  # no envelope, no default limit
    assert [item["id"] for item in body] == list(reversed(created))
    assert set(body[0]) == KEYS
