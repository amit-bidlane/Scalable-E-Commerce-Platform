"""Order detail: GET /orders/{order_id} returns one order, only to its owner (Sprint 2, Task 6, commit C).

Against a real PostgreSQL and Redis, with the same TEST_* settings and fixtures as test_regressions.py.
Orders are inserted directly in the database, so their status and items are chosen by the test.

Contract under test:
  GET /api/v1/orders/{order_id}   (authenticated; the user comes only from the token)
    order_id  an integer 1..2147483647; anything else is 422, never 500.
    200       the OrderRead fields of an item of GET /orders (same values) plus "items": the order's lines,
              each with at least product_id and quantity. Any status, including CANCELLED.
    404       {"detail": "Order not found."} for an order that belongs to someone else, never created or
              deleted: the three cases give byte-identical responses. Never 403.
    401       no token, or a token that is not an access token.
  The order is found by one statement whose WHERE has both orders.id and orders.user_id, with no check of the
  owner in Python. The items are loaded for that order; at most two statements touch orders or order_items.
"""

import re
from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import delete, event, select, update

from tests.test_cart import make_product
from tests.test_order_history import HISTORY_KEYS, T0, add_orders, created_at_of, customer, history
from tests.test_regressions import bearer, client, engine, maker, register  # noqa: F401

ORDERS = "/api/v1/orders"
NOT_FOUND = {"detail": "Order not found."}
STATUSES = ["PENDING", "PAID", "SHIPPED", "CANCELLED"]


# -------------------------------------------------------------------------- helpers


async def add_items(maker, order_id: int, lines: list[tuple[int, int]]) -> None:
    """Order lines (product_id, quantity) for an order."""
    from app.models.order import OrderItem

    async with maker() as session:
        for product_id, quantity in lines:
            session.add(
                OrderItem(order_id=order_id, product_id=product_id, quantity=quantity, unit_price=Decimal("10.00"))
            )
        await session.commit()


async def set_order_fields(maker, order_id: int, **values) -> None:
    from app.models.order import Order

    async with maker() as session:
        await session.execute(update(Order).where(Order.id == order_id).values(**values))
        await session.commit()


async def email_of(maker, user_id: int) -> str:
    from app.models.user import User

    async with maker() as session:
        return (await session.execute(select(User.email).where(User.id == user_id))).scalar_one()


async def stock_of(maker, product_id: int) -> int:
    from app.models.product import Product

    async with maker() as session:
        return (await session.execute(select(Product.inventory_count).where(Product.id == product_id))).scalar_one()


async def customer_with_order(client, maker, status: str = "PAID", lines: list[tuple[int, int]] | None = None):
    """(headers, user id, order id), the order with the given lines."""
    headers, user_id = await customer(client, maker)
    (order_id,) = await add_orders(maker, user_id, [(status, T0)])
    if lines:
        await add_items(maker, order_id, lines)
    return headers, user_id, order_id


def detail(client, headers, order_id):
    return client.get(f"{ORDERS}/{order_id}", headers=headers)


def line_map(body: dict) -> dict[int, int]:
    return {item["product_id"]: item["quantity"] for item in body["items"]}


# ------------------------------------------------------------------- the owner reads


async def test_owner_reads_own_order_with_its_items(client, maker) -> None:
    first, second = await make_product(maker), await make_product(maker)
    headers, _, order_id = await customer_with_order(client, maker, "PAID", [(first, 2), (second, 5)])

    response = await detail(client, headers, order_id)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["id"] == order_id
    assert line_map(body) == {first: 2, second: 5}
    assert len(body["items"]) == 2
    assert all({"product_id", "quantity"} <= set(item) for item in body["items"])
    stored = (await created_at_of(maker, [order_id]))[order_id]
    assert datetime.fromisoformat(body["created_at"]) == stored


async def test_detail_has_the_keys_and_values_of_a_history_item_plus_items(client, maker) -> None:
    product = await make_product(maker)
    headers, _, order_id = await customer_with_order(client, maker, "PAID", [(product, 1)])
    in_history = next(item for item in (await history(client, headers)).json()["items"] if item["id"] == order_id)

    body = (await detail(client, headers, order_id)).json()

    assert set(body) == HISTORY_KEYS | {"items"}
    assert {key: body[key] for key in HISTORY_KEYS} == in_history


@pytest.mark.parametrize("status", STATUSES)
async def test_owner_reads_own_order_in_any_status(client, maker, status) -> None:
    product = await make_product(maker)
    headers, _, order_id = await customer_with_order(client, maker, status, [(product, 3)])

    response = await detail(client, headers, order_id)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == status
    assert line_map(response.json()) == {product: 3}


async def test_owner_reads_a_pending_order_and_the_reserved_stock_is_untouched(client, maker) -> None:
    from app.models.product import Product

    product = await make_product(maker, stock=10)
    headers, _, order_id = await customer_with_order(client, maker, "PENDING", [(product, 3)])
    async with maker() as session:  # what checkout does: reserve the 3 units
        await session.execute(update(Product).where(Product.id == product).values(inventory_count=7))
        await session.commit()

    response = await detail(client, headers, order_id)

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PENDING"
    assert line_map(response.json()) == {product: 3}
    assert await stock_of(maker, product) == 7


async def test_an_order_without_items_has_an_empty_items_list(client, maker) -> None:
    headers, _, order_id = await customer_with_order(client, maker, "PAID")

    response = await detail(client, headers, order_id)

    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


async def test_items_come_back_in_ascending_item_id_order_even_after_a_row_is_updated(client, maker) -> None:
    """Three items whose product ids are not in item id order, then the first item is moved to another product.
    The update changes an indexed column (order_id, product_id), so it is not a HOT update: the row gets a new
    position and a new index entry, a scan without ORDER BY lists it last, and an index scan lists the items
    by product id. (An update of the quantity alone keeps the row reachable from its old index entry, and a
    bitmap scan then still returns it first.) The response must follow the item ids."""
    from app.models.order import OrderItem

    low, middle, high, replacement = [await make_product(maker) for _ in range(4)]
    headers, _, order_id = await customer_with_order(client, maker, "PAID")
    for product in (middle, high, low):  # item ids rise in this order, product ids do not
        await add_items(maker, order_id, [(product, 1)])
    async with maker() as session:
        first_item_id = (
            await session.execute(select(OrderItem.id).where(OrderItem.order_id == order_id).order_by(OrderItem.id))
        ).scalars().first()
        await session.execute(update(OrderItem).where(OrderItem.id == first_item_id).values(product_id=replacement))
        await session.commit()
        rows = (
            await session.execute(
                select(OrderItem.id, OrderItem.product_id).where(OrderItem.order_id == order_id).order_by(OrderItem.id)
            )
        ).all()
    expected = [product_id for _, product_id in rows]
    assert expected == [replacement, high, low]
    assert sorted(expected) != expected  # the product ids are not in item id order

    response = await detail(client, headers, order_id)

    assert response.status_code == 200, response.text
    assert [item["product_id"] for item in response.json()["items"]] == expected


# ------------------------------------------------------------ foreign, missing, deleted


@pytest.mark.parametrize("status", ["PENDING", "PAID", "CANCELLED"])
async def test_another_users_order_is_404_with_the_same_response_as_a_missing_order(client, maker, status) -> None:
    product = await make_product(maker)
    owner_headers, _, order_id = await customer_with_order(client, maker, status, [(product, 1)])
    other_headers, _ = await customer(client, maker)
    assert (await detail(client, owner_headers, order_id)).status_code == 200  # the order is there

    foreign = await detail(client, other_headers, order_id)
    missing = await detail(client, other_headers, order_id + 100000)

    assert foreign.status_code == missing.status_code == 404, (foreign.text, missing.text)
    assert foreign.json() == missing.json() == NOT_FOUND
    assert foreign.content == missing.content


async def test_an_order_id_that_was_never_created_is_404(client, maker) -> None:
    headers, _ = await customer(client, maker)

    response = await detail(client, headers, 2147483647)

    assert response.status_code == 404, response.text
    assert response.json() == NOT_FOUND


async def test_a_deleted_order_is_404_with_the_same_response(client, maker) -> None:
    from app.models.order import Order

    product = await make_product(maker)
    headers, _, order_id = await customer_with_order(client, maker, "PAID", [(product, 1)])
    assert (await detail(client, headers, order_id)).status_code == 200
    async with maker() as session:
        await session.execute(delete(Order).where(Order.id == order_id))
        await session.commit()

    deleted = await detail(client, headers, order_id)
    never = await detail(client, headers, order_id + 100000)

    assert deleted.status_code == 404, deleted.text
    assert deleted.content == never.content
    assert deleted.json() == NOT_FOUND


async def test_a_users_responses_never_contain_another_users_data(client, maker) -> None:
    """Both users have a PAID order and both ordered the same product. A reads her own order and asks for B's."""
    a_headers, a_id = await customer(client, maker)
    b_headers, b_id = await customer(client, maker)
    shared, a_only, b_only = await make_product(maker), await make_product(maker), await make_product(maker)
    (a_order,) = await add_orders(maker, a_id, [("PAID", T0)])
    (b_order,) = await add_orders(maker, b_id, [("PAID", T0)])
    await add_items(maker, a_order, [(shared, 1), (a_only, 2)])
    await add_items(maker, b_order, [(shared, 3), (b_only, 4)])
    await set_order_fields(maker, b_order, shipping_address="SECRET-B-ADDRESS-77", provider_order_id="order_SECRET_B")
    secrets = [await email_of(maker, b_id), "SECRET-B-ADDRESS-77", "order_SECRET_B"]

    own = await detail(client, a_headers, a_order)
    foreign = await detail(client, a_headers, b_order)

    assert own.status_code == 200, own.text
    assert foreign.status_code == 404, foreign.text
    for response in (own, foreign):
        for secret in secrets:
            assert secret not in response.text, (secret, response.text)
    body = own.json()
    assert body["id"] == a_order
    assert line_map(body) == {shared: 1, a_only: 2}  # not B's lines, and not B's quantity of the shared product
    assert b_only not in line_map(body)
    assert "user_id" not in body and "user" not in body
    assert (await detail(client, b_headers, b_order)).json()["id"] == b_order  # and B's own read still works


# ---------------------------------------------------------------------- the path id


@pytest.mark.parametrize("order_id", ["0", "-1", "2147483648", "abc", "1.5", "99999999999999999999"])
async def test_an_order_id_outside_the_integer_range_or_not_a_number_is_422(client, maker, order_id) -> None:
    headers, _ = await customer(client, maker)

    response = await client.get(f"{ORDERS}/{order_id}", headers=headers)

    assert response.status_code == 422, (response.status_code, response.text)


# ------------------------------------------------------------------------------ auth


async def test_no_token_is_401(client, maker) -> None:
    _, _, order_id = await customer_with_order(client, maker)

    response = await client.get(f"{ORDERS}/{order_id}")

    assert response.status_code == 401, (response.status_code, response.text)


async def test_a_refresh_token_is_401_even_for_the_owner(client, maker) -> None:
    tokens = (await register(client, "detail-refresh@example.com")).json()
    headers = bearer(tokens)
    me = await client.get("/api/v1/auth/me", headers=headers)
    (order_id,) = await add_orders(maker, me.json()["id"], [("PAID", T0)])
    assert (await detail(client, headers, order_id)).status_code == 200  # the access token reads it

    response = await client.get(f"{ORDERS}/{order_id}", headers={"Authorization": f"Bearer {tokens['refresh_token']}"})

    assert response.status_code == 401, (response.status_code, response.text)


# ----------------------------------------------------------- the SQL and the routing


async def test_the_order_is_found_by_one_statement_scoped_to_the_user(client, maker, engine) -> None:
    """Every SQL statement sent during one request is recorded (the client's sessions use this engine). Exactly
    one reads orders, and its WHERE holds both orders.id and orders.user_id with the bound id and user id: the
    owner is part of the query, not compared afterwards. At most two statements touch orders or order_items,
    and one that reads order_items alone must be limited to this order's id."""
    first, second = await make_product(maker), await make_product(maker)
    headers, user_id, order_id = await customer_with_order(client, maker, "PAID", [(first, 2), (second, 5)])
    sent: list[tuple[str, tuple]] = []

    def record(conn, dbapi_cursor, statement, parameters, context, executemany) -> None:
        sent.append((statement, tuple(parameters)))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await detail(client, headers, order_id)
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert response.status_code == 200, response.text
    assert line_map(response.json()) == {first: 2, second: 5}
    touching = [(s, p) for s, p in sent if re.search(r"\b(FROM|JOIN)\s+(orders|order_items)\b", s, re.IGNORECASE)]
    assert 1 <= len(touching) <= 2, [s for s, _ in sent]
    on_orders = [(s, p) for s, p in touching if re.search(r"\b(FROM|JOIN)\s+orders\b", s, re.IGNORECASE)]
    assert len(on_orders) == 1, [s for s, _ in touching]
    statement, parameters = on_orders[0]
    where = re.split(r"\bWHERE\b", statement, maxsplit=1, flags=re.IGNORECASE)[-1]
    assert re.search(r"\borders\.id\s*=\s*\$\d+", where), statement
    assert re.search(r"\borders\.user_id\s*=\s*\$\d+", where), statement
    assert not re.search(r"\bOR\b", where, re.IGNORECASE), statement
    assert order_id in parameters and user_id in parameters, parameters
    for other, other_parameters in touching:
        if other is not statement:
            assert re.search(r"order_items\.order_id\s*(=|IN)", other), other
            assert set(other_parameters) == {order_id}, other_parameters


async def test_the_detail_route_is_registered_and_does_not_shadow_or_get_shadowed(client, maker) -> None:
    from fastapi.routing import APIRoute

    from app.main import app

    routes = [(i, r) for i, r in enumerate(app.routes) if isinstance(r, APIRoute) and r.path.startswith(ORDERS)]
    detail_routes = [
        (i, r) for i, r in routes if re.fullmatch(rf"{ORDERS}/\{{\w+\}}", r.path) and "GET" in r.methods
    ]
    assert len(detail_routes) == 1, [(r.path, sorted(r.methods)) for _, r in routes]
    detail_index, detail_route = detail_routes[0]
    static_after = [
        r.path
        for i, r in routes
        if i > detail_index and re.fullmatch(rf"{ORDERS}/[^/{{}}]+", r.path)  # /orders/<word> after the pattern
    ]
    assert static_after == []
    collection = {(method, r.path) for _, r in routes for method in r.methods if r.path == ORDERS}
    assert {("GET", ORDERS), ("POST", ORDERS)} <= collection

    headers, user_id = await customer(client, maker)
    await add_orders(maker, user_id, [("PAID", T0)])
    listed = await history(client, headers)
    assert listed.status_code == 200, listed.text
    assert set(listed.json()) == {"items", "next_cursor"}  # the list route still answers at /orders
