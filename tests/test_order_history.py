"""Order history: GET /orders lists the caller's own orders, newest first, by keyset (Sprint 2, Task 6).

Against a real PostgreSQL and Redis, with the same TEST_* settings and fixtures as test_regressions.py.
Orders are inserted directly in the database, so their status and created_at are chosen by the test.

Contract under test:
  GET /api/v1/orders?limit=&status=&cursor=   (authenticated; the user comes only from the token)
    limit   default 20, 1..100, anything else 422
    status  optional OrderState value, anything else 422
    cursor  optional: the next_cursor of the previous page, base64url of "<created_at ISO 8601 with
            offset>|<id>". Anything that does not decode to an aware timestamp and an id in
            1..2147483647 is 422, never 500.
    200 {"items": [order, ...], "next_cursor": str | null}
      items: the caller's orders, ORDER BY created_at DESC, id DESC, at most `limit`. Each item has the
             OrderRead fields plus created_at. No line items.
      next_cursor: null on the last page. One query per page (limit + 1 rows), no total count.
  order_history_query(user_id, limit, status=None, before=None) in app/services/orders.py
    builds that query: `limit` is the page size (the statement fetches limit + 1 rows), before is the
    (created_at, id) decoded from the cursor. GET /orders runs exactly this statement and no other query
    on orders: the SQL test records what one request sends to the database and compares it with the
    compiled statement. The plan test compiles it the way asyncpg sends it and checks that a generic plan
    uses ix_orders_user_created_at with no Sort, and that on a cursor page the keyset is part of that
    index scan's Index Cond (not a Filter).
"""

import base64
import enum
import itertools
import json
import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, select

from app.models.order import OrderState
from tests.test_cart import new_user
from tests.test_regressions import client, engine, maker  # noqa: F401

ORDERS = "/api/v1/orders"
INDEX = "ix_orders_user_created_at"
HISTORY_KEYS = {
    "id",
    "status",
    "payment_provider",
    "provider_order_id",
    "provider_payment_id",
    "total_amount",
    "shipping_address",
    "created_at",
}
T0 = datetime(2026, 1, 1, tzinfo=UTC)
MAX_PAGES = 20
numbers = itertools.count(1)


# -------------------------------------------------------------------------- helpers


async def customer(client, maker) -> tuple[dict, int]:
    """A registered customer: (auth headers, user id)."""
    from app.models.user import User

    email = f"history-{next(numbers)}@example.com"
    headers = await new_user(client, email)
    async with maker() as session:
        user_id = (await session.execute(select(User.id).where(User.email == email))).scalar_one()
    return headers, user_id


async def add_orders(maker, user_id: int, specs: list[tuple[str, datetime | None]]) -> list[int]:
    """Orders (status, created_at) for one user, inserted in list order in one transaction, so the ids rise
    in list order. created_at None means the database default now(): equal for every such order here."""
    from app.models.order import Order

    ids = []
    async with maker() as session:
        for status, created_at in specs:
            n = next(numbers)
            paid = status in ("PAID", "SHIPPED")  # the CHECK wants both payment fields or neither
            order = Order(
                user_id=user_id,
                status=getattr(OrderState, status),
                payment_provider="razorpay",
                total_amount=Decimal("100.00"),
                shipping_address="12 Test Street",
                provider_payment_id=f"pay_history_{n}" if paid else None,
                paid_at=(created_at or T0) if paid else None,
            )
            if created_at is not None:
                order.created_at = created_at
            session.add(order)
            await session.flush()
            ids.append(order.id)
        await session.commit()
    return ids


async def created_at_of(maker, order_ids: list[int]) -> dict[int, datetime]:
    from app.models.order import Order

    async with maker() as session:
        rows = (await session.execute(select(Order.id, Order.created_at).where(Order.id.in_(order_ids)))).all()
    return dict(rows)


async def history(client, headers, **params):
    return await client.get(ORDERS, headers=headers, params=params)


async def walk(client, headers, **params) -> list[list[int]]:
    """Every page, following next_cursor until it is null. Returns the ids page by page."""
    pages, cursor = [], None
    for _ in range(MAX_PAGES):
        query = dict(params, **({"cursor": cursor} if cursor else {}))
        response = await history(client, headers, **query)
        assert response.status_code == 200, response.text
        body = response.json()
        pages.append([item["id"] for item in body["items"]])
        cursor = body["next_cursor"]
        if cursor is None:
            return pages
    raise AssertionError(f"no last page after {MAX_PAGES} pages: {pages}")


def flat(pages: list[list[int]]) -> list[int]:
    return [order_id for page in pages for order_id in page]


def encode(raw: str | bytes) -> str:
    """A cursor in the contract's format (base64url), built by hand."""
    return base64.urlsafe_b64encode(raw if isinstance(raw, bytes) else raw.encode()).decode()


async def assert_cursor_rejected(client, maker, cursor: str) -> None:
    headers, user_id = await customer(client, maker)
    await add_orders(maker, user_id, [("PENDING", T0)])
    response = await history(client, headers, cursor=cursor)
    assert response.status_code == 422, (response.status_code, response.text)


# --------------------------------------------------------------------- whose orders


async def test_history_lists_only_the_callers_orders(client, maker) -> None:
    alice, alice_id = await customer(client, maker)
    bob, bob_id = await customer(client, maker)
    alice_orders = await add_orders(maker, alice_id, [("PENDING", T0), ("PAID", T0 + timedelta(minutes=2)), ("CANCELLED", None)])
    bob_orders = await add_orders(maker, bob_id, [("PENDING", T0 + timedelta(minutes=1)), ("SHIPPED", None)])

    response = await history(client, alice)

    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"items", "next_cursor"}
    assert sorted(item["id"] for item in body["items"]) == sorted(alice_orders)
    assert body["next_cursor"] is None
    stored = await created_at_of(maker, alice_orders)
    for item in body["items"]:
        assert set(item) == HISTORY_KEYS  # OrderRead plus created_at, no line items
        assert datetime.fromisoformat(item["created_at"]) == stored[item["id"]]

    bob_response = await history(client, bob)
    assert sorted(item["id"] for item in bob_response.json()["items"]) == sorted(bob_orders)


async def test_another_users_orders_are_never_returned_even_with_their_cursor(client, maker) -> None:
    """Alice's and Bob's orders interleave in time. Bob, given Alice's cursor, still sees only his own
    orders: the ones older than the cursor's position."""
    alice, alice_id = await customer(client, maker)
    bob, bob_id = await customer(client, maker)
    alice_orders = await add_orders(maker, alice_id, [("PENDING", T0 + timedelta(minutes=m)) for m in (1, 3, 5, 7)])
    bob_orders = await add_orders(maker, bob_id, [("PENDING", T0 + timedelta(minutes=m)) for m in (0, 2, 4, 6)])

    first_response = await history(client, alice, limit=2)
    assert first_response.status_code == 200, first_response.text
    first = first_response.json()
    assert [item["id"] for item in first["items"]] == [alice_orders[3], alice_orders[2]]  # minutes 7 and 5
    alices_cursor = first["next_cursor"]
    assert alices_cursor is not None

    with_alices_cursor = await walk(client, bob, limit=1, cursor=alices_cursor)
    assert flat(with_alices_cursor) == [bob_orders[2], bob_orders[1], bob_orders[0]]  # minutes 4, 2, 0

    every_page = await walk(client, bob, limit=1)
    assert flat(every_page) == list(reversed(bob_orders))
    assert not set(flat(every_page)) & set(alice_orders)


# ---------------------------------------------------------------------- order and paging


async def test_history_is_newest_first_with_id_as_tie_break(client, maker) -> None:
    """The ids rise in insertion order, which is not the created_at order: newest first must come from
    created_at, and the three orders with an equal created_at must come in id DESC order."""
    headers, user_id = await customer(client, maker)
    t1, t2, t3 = T0, T0 + timedelta(minutes=1), T0 + timedelta(minutes=2)
    mid, tie_a, tie_b, tie_c, oldest = await add_orders(
        maker, user_id, [("PENDING", t2), ("PAID", t3), ("PENDING", t3), ("CANCELLED", t3), ("SHIPPED", t1)]
    )

    response = await history(client, headers)

    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == [tie_c, tie_b, tie_a, mid, oldest]


async def test_paging_across_a_boundary_with_equal_created_at_skips_and_repeats_nothing(client, maker) -> None:
    """Five orders from one transaction share created_at (now()), two older ones do not. With limit 2 the
    page boundaries fall inside the run of equal created_at."""
    headers, user_id = await customer(client, maker)
    older = await add_orders(maker, user_id, [("PENDING", T0), ("PAID", T0 + timedelta(minutes=1))])
    tied = await add_orders(maker, user_id, [("PENDING", None)] * 5)
    assert len(set((await created_at_of(maker, tied)).values())) == 1  # precondition: really equal

    pages = await walk(client, headers, limit=2)

    assert pages == [
        [tied[4], tied[3]],
        [tied[2], tied[1]],
        [tied[0], older[1]],
        [older[0]],
    ]
    assert len(flat(pages)) == len(set(flat(pages))) == 7


async def test_limit_is_respected_and_next_cursor_is_null_on_the_last_page(client, maker) -> None:
    headers, user_id = await customer(client, maker)
    orders = await add_orders(maker, user_id, [("PENDING", T0 + timedelta(minutes=m)) for m in range(3)])

    exactly_response = await history(client, headers, limit=3)
    assert exactly_response.status_code == 200, exactly_response.text
    exactly = exactly_response.json()
    assert [item["id"] for item in exactly["items"]] == list(reversed(orders))
    assert exactly["next_cursor"] is None  # exactly `limit` orders: one page, no cursor

    orders += await add_orders(maker, user_id, [("PENDING", T0 + timedelta(minutes=3))])
    assert await walk(client, headers, limit=3) == [list(reversed(orders))[:3], [orders[0]]]

    # Without a limit: 20 per page. 21 orders give a full page and a page of one.
    orders += await add_orders(maker, user_id, [("PENDING", T0 + timedelta(minutes=m)) for m in range(4, 21)])
    pages = await walk(client, headers)
    assert [len(page) for page in pages] == [20, 1]
    assert flat(pages) == list(reversed(orders))


@pytest.mark.parametrize("limit", [0, 101, -1, "abc"])
async def test_limit_above_100_or_below_1_is_422(client, maker, limit) -> None:
    headers, user_id = await customer(client, maker)
    await add_orders(maker, user_id, [("PENDING", T0)])

    response = await history(client, headers, limit=limit)

    assert response.status_code == 422, (response.status_code, response.text)


@pytest.mark.parametrize("limit", [1, 100])
async def test_limit_1_and_100_are_accepted(client, maker, limit) -> None:
    headers, user_id = await customer(client, maker)
    await add_orders(maker, user_id, [("PENDING", T0), ("PENDING", T0 + timedelta(minutes=1))])

    response = await history(client, headers, limit=limit)

    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == min(limit, 2)


# -------------------------------------------------------------------------- status filter


async def test_status_filter_returns_only_that_status(client, maker) -> None:
    headers, user_id = await customer(client, maker)
    statuses = ["PENDING", "PAID", "PENDING", "CANCELLED", "PAID", "PENDING", "SHIPPED"]
    orders = await add_orders(maker, user_id, [(s, T0 + timedelta(minutes=m)) for m, s in enumerate(statuses)])
    by_status = {s: [o for o, st in zip(orders, statuses) if st == s] for s in set(statuses)}

    for status, expected in by_status.items():
        pages = await walk(client, headers, status=status, limit=1)  # paging within the filter as well
        assert flat(pages) == list(reversed(expected)), status

    response = await history(client, headers, status="PAID")
    assert {item["status"] for item in response.json()["items"]} == {"PAID"}


@pytest.mark.parametrize("status", ["REFUNDED", "paid", ""])
async def test_unknown_status_is_422(client, maker, status) -> None:
    headers, user_id = await customer(client, maker)
    await add_orders(maker, user_id, [("PENDING", T0)])

    response = await history(client, headers, status=status)

    assert response.status_code == 422, (response.status_code, response.text)


# -------------------------------------------------------------------------- bad cursors


@pytest.mark.parametrize(
    "cursor",
    [
        "***not-base64***",
        encode(b"\xff\xfe\xfd"),  # valid base64url, not UTF-8
        encode("2026-01-01T00:00:00+00:00"),  # no separator
        encode("2026-01-01T00:00:00+00:00|1|2"),  # two separators
    ],
    ids=["not-base64url", "not-utf8", "no-separator", "two-separators"],
)
async def test_a_cursor_that_does_not_decode_is_422(client, maker, cursor) -> None:
    await assert_cursor_rejected(client, maker, cursor)


@pytest.mark.parametrize("order_id", ["abc", "1.5", "", "1e3"])
async def test_a_cursor_with_a_non_integer_id_is_422(client, maker, order_id) -> None:
    await assert_cursor_rejected(client, maker, encode(f"2026-01-01T00:00:00+00:00|{order_id}"))


@pytest.mark.parametrize("order_id", ["2147483648", "99999999999999999999", "0", "-1"])
async def test_a_cursor_with_an_id_outside_the_integer_range_is_422(client, maker, order_id) -> None:
    """orders.id is an integer column: an id above 2147483647 would make the database driver raise (a 500)
    if it reached the query. 0 and negative ids are never valid."""
    await assert_cursor_rejected(client, maker, encode(f"2026-01-01T00:00:00+00:00|{order_id}"))


@pytest.mark.parametrize(
    "created_at",
    [
        "2026-01-01T00:00:00",
        "2026-13-01T00:00:00+00:00",
        "yesterday",
        "",
        "0001-01-01T00:00:00+23:00",  # aware and parseable, but before year 1 in UTC
        "9999-12-31T23:59:59-23:00",  # aware and parseable, but after year 9999 in UTC
    ],
    ids=["naive", "month-13", "words", "empty", "utc-before-year-1", "utc-after-year-9999"],
)
async def test_a_cursor_with_a_naive_or_unparseable_timestamp_is_422(client, maker, created_at) -> None:
    """A naive timestamp would be compared with timestamptz in the session's time zone, so it is refused.
    So is an aware one whose UTC value is outside the datetime range: it parses, but the cursor is refused."""
    await assert_cursor_rejected(client, maker, encode(f"{created_at}|5"))


# ------------------------------------------------------------------------ auth and empty


async def test_unauthenticated_request_is_401(client) -> None:
    response = await client.get(ORDERS)

    assert response.status_code == 401, (response.status_code, response.text)


async def test_empty_history_is_an_empty_list_and_null_cursor(client, maker) -> None:
    headers, _ = await customer(client, maker)

    response = await history(client, headers)

    assert response.status_code == 200, response.text
    assert response.json() == {"items": [], "next_cursor": None}


# -------------------------------------------------------------------------- the index


def sql_literal(value) -> str:
    if isinstance(value, enum.Enum):
        value = value.value
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, datetime):
        value = value.isoformat()
    return "'" + str(value).replace("'", "''") + "'"


SHAPES = {
    "first-page": {},
    "cursor-page": {"before": (T0, 100)},
    "status-filter": {"status": OrderState.PAID},
}


@pytest.mark.parametrize("shape", SHAPES)
async def test_history_query_uses_the_index_under_a_generic_plan(engine, shape) -> None:
    """The endpoint's own query, from order_history_query, compiled the way asyncpg sends it. A generic
    plan (asyncpg prepares statements, and Postgres may switch to a generic plan after five runs) must use
    ix_orders_user_created_at and need no Sort. enable_seqscan is off so the small test table does not
    decide the plan."""
    from sqlalchemy.dialects.postgresql.asyncpg import dialect

    from app.services import orders

    statement = orders.order_history_query(user_id=1, limit=20, **SHAPES[shape])
    compiled = statement.compile(dialect=dialect())
    arguments = ", ".join(sql_literal(compiled.params[name]) for name in compiled.positiontup)
    async with engine.connect() as conn:
        raw = (await conn.get_raw_connection()).driver_connection  # asyncpg: simple protocol, one session
        try:
            await raw.execute(f"PREPARE history_guard AS {compiled}")
            await raw.execute("SET plan_cache_mode = force_generic_plan")
            await raw.execute("SET enable_seqscan = off")
            doc = await raw.fetchval(f"EXPLAIN (FORMAT JSON) EXECUTE history_guard({arguments})")
        finally:
            # Discard the physical connection, with the prepared statement and the SET values, so neither
            # reaches the pool.
            await conn.invalidate()

    plan_doc = json.loads(doc) if isinstance(doc, (str, bytes)) else doc
    nodes, stack = [], [plan_doc[0]["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append(node)
        stack.extend(node.get("Plans", []))
    summary = [(n["Node Type"], n.get("Index Name"), n.get("Index Cond"), n.get("Filter")) for n in nodes]
    scans = [n for n in nodes if n["Node Type"] in ("Index Scan", "Index Only Scan") and n.get("Index Name") == INDEX]
    assert scans, summary
    assert all(n["Node Type"] not in ("Sort", "Incremental Sort") for n in nodes), summary
    if "before" in SHAPES[shape]:
        # The keyset must be where the scan starts, not a Filter over the user's rows: "index used, no
        # Sort" alone would also pass if the cursor condition were applied as a Filter (an OR, for example).
        assert any("created_at" in (n.get("Index Cond") or "") for n in scans), summary


async def test_get_orders_sends_exactly_the_order_history_query(client, maker, engine) -> None:
    """Every SQL statement the application sends to the database during one GET /orders with a cursor and a
    status is recorded (the client's sessions use this engine). Exactly one of them reads orders, and its
    text equals order_history_query for the same shape, compiled by the engine's own dialect: the
    statement whose plan the test above checks. Only the text is compared; the values are bound."""
    from app.services import orders as orders_service

    headers, user_id = await customer(client, maker)
    ids = await add_orders(
        maker, user_id, [("PAID", T0 + timedelta(minutes=m)) for m in range(3)] + [("PENDING", T0 + timedelta(minutes=5))]
    )
    first = await history(client, headers, status="PAID", limit=1)
    assert first.status_code == 200, first.text
    cursor = first.json()["next_cursor"]
    assert cursor is not None  # the cursor of ids[2], the newest PAID order

    sent: list[str] = []

    def record(conn, dbapi_cursor, statement, parameters, context, executemany) -> None:
        sent.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await history(client, headers, status="PAID", limit=1, cursor=cursor)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert response.status_code == 200, response.text
    assert [item["id"] for item in response.json()["items"]] == [ids[1]]
    on_orders = [s for s in sent if re.search(r"\b(FROM|JOIN)\s+orders\b", s, re.IGNORECASE)]
    assert len(on_orders) == 1, sent
    # The index returns ties in id order by itself, so only the SQL text pins the tie-break.
    assert "ORDER BY orders.created_at DESC, orders.id DESC" in on_orders[0], on_orders[0]
    created_at = (await created_at_of(maker, [ids[2]]))[ids[2]]
    expected = orders_service.order_history_query(
        user_id=user_id, limit=1, status=OrderState.PAID, before=(created_at, ids[2])
    )
    assert on_orders[0] == str(expected.compile(dialect=engine.dialect)), on_orders[0]
