"""Admin order status change: PATCH /orders/{order_id}/status (Sprint 2, Task 7).

Against a real PostgreSQL and Redis, with the same TEST_* settings and fixtures as test_regressions.py.

Contract under test:
  PATCH /api/v1/orders/{order_id}/status   body {"status": "<STATE>"}   (admin only; not owner-scoped)
    Allowed: PAID -> SHIPPED and PENDING -> CANCELLED. PENDING -> CANCELLED gives back the stock the order
    reserved, exactly once.
    Every other (current, requested) pair, the same state included, is 409 with the current status in the
    detail; the order and the stock stay unchanged.
    200  the order (OrderRead fields); the database holds the new status.
    404  {"detail": "Order not found."} for an unknown order id.
    422  an unknown status, a lowercase status, a missing body, or a path id outside 1..2147483647.
    401  no token.   403  a customer token, even for the customer's own order; the order stays unchanged.
    Two simultaneous identical requests: exactly one 200 and one 409; the stock is released once.
"""

import asyncio

import pytest

from tests.test_order_cancel import BEFORE, RESERVED, make_products, make_reserved_order, order_row, stocks, warm_pool
from tests.test_order_detail import add_items
from tests.test_order_history import HISTORY_KEYS, T0, add_orders
from tests.test_regressions import client, engine, maker  # noqa: F401
from tests.test_security_access import admin_headers, customer

ORDERS = "/api/v1/orders"
STATES = ["PENDING", "PAID", "SHIPPED", "CANCELLED"]
ALLOWED = [("PAID", "SHIPPED"), ("PENDING", "CANCELLED")]
REJECTED = [(current, wanted) for current in STATES for wanted in STATES if (current, wanted) not in ALLOWED]


# -------------------------------------------------------------------------- helpers


def patch(client, headers, order_id, status):
    return client.patch(f"{ORDERS}/{order_id}/status", headers=headers, json={"status": status})


async def customers_order(client, maker, status: str) -> tuple[dict, int, list[int]]:
    """A registered customer, an order of theirs in `status` with its stock already reserved:
    (customer headers, order id, product ids)."""
    user = await customer(client)
    (order_id,) = await add_orders(maker, user["id"], [(status, T0)])
    products = await make_products(maker, RESERVED)
    await add_items(maker, order_id, [(products[0], 3), (products[1], 2)])
    return user["headers"], order_id, products


# ------------------------------------------------------------------ who may do it


async def test_no_token_is_401(client, maker) -> None:
    order_id, products = await make_reserved_order(maker, status="PENDING")

    response = await client.patch(f"{ORDERS}/{order_id}/status", json={"status": "CANCELLED"})

    assert response.status_code == 401, (response.status_code, response.text)
    assert (await order_row(maker, order_id))["status"] == "PENDING"
    assert await stocks(maker, products) == RESERVED


@pytest.mark.parametrize("current, wanted", ALLOWED, ids=["PAID-to-SHIPPED", "PENDING-to-CANCELLED"])
async def test_a_customer_is_403_even_for_their_own_order_and_the_order_stays_unchanged(
    client, maker, current, wanted
) -> None:
    headers, order_id, products = await customers_order(client, maker, current)
    before = await order_row(maker, order_id)

    response = await patch(client, headers, order_id, wanted)

    assert response.status_code == 403, (response.status_code, response.text)
    assert response.json()["detail"] == "Admin privileges are required for this action."
    assert await order_row(maker, order_id) == before
    assert await stocks(maker, products) == RESERVED


async def test_an_admin_can_change_another_users_order(client, maker) -> None:
    owner = await customer(client)
    (order_id,) = await add_orders(maker, owner["id"], [("PAID", T0)])
    admin = await admin_headers(maker)
    assert (await client.get("/api/v1/auth/me", headers=admin)).json()["id"] != owner["id"]

    response = await patch(client, admin, order_id, "SHIPPED")

    assert response.status_code == 200, (response.status_code, response.text)
    assert (await order_row(maker, order_id))["status"] == "SHIPPED"


# --------------------------------------------------------------- the allowed changes


async def test_admin_ships_a_paid_order(client, maker) -> None:
    order_id, products = await make_reserved_order(maker, status="PAID")
    admin = await admin_headers(maker)

    response = await patch(client, admin, order_id, "SHIPPED")

    assert response.status_code == 200, (response.status_code, response.text)
    body = response.json()
    assert set(body) == HISTORY_KEYS
    assert body["id"] == order_id and body["status"] == "SHIPPED"
    assert (await order_row(maker, order_id))["status"] == "SHIPPED"
    assert await stocks(maker, products) == RESERVED  # shipping does not touch the stock


async def test_admin_cancels_a_pending_order_and_the_stock_comes_back(client, maker) -> None:
    order_id, products = await make_reserved_order(maker, status="PENDING")
    assert await stocks(maker, products) == RESERVED
    admin = await admin_headers(maker)

    response = await patch(client, admin, order_id, "CANCELLED")

    assert response.status_code == 200, (response.status_code, response.text)
    body = response.json()
    assert set(body) == HISTORY_KEYS
    assert body["id"] == order_id and body["status"] == "CANCELLED"
    assert (await order_row(maker, order_id))["status"] == "CANCELLED"
    assert await stocks(maker, products) == BEFORE


async def test_a_second_cancel_after_a_real_one_is_409_and_releases_nothing_more(client, maker) -> None:
    order_id, products = await make_reserved_order(maker, status="PENDING")
    admin = await admin_headers(maker)
    assert (await patch(client, admin, order_id, "CANCELLED")).status_code == 200

    again = await patch(client, admin, order_id, "CANCELLED")

    assert again.status_code == 409, (again.status_code, again.text)
    assert "CANCELLED" in str(again.json()["detail"])
    assert await stocks(maker, products) == BEFORE


# ------------------------------------------------------------ everything else is 409


@pytest.mark.parametrize("current, wanted", REJECTED, ids=[f"{c}-to-{w}" for c, w in REJECTED])
async def test_every_other_pair_is_409_and_changes_nothing(client, maker, current, wanted) -> None:
    order_id, products = await make_reserved_order(maker, status=current)
    admin = await admin_headers(maker)
    before = await order_row(maker, order_id)

    response = await patch(client, admin, order_id, wanted)

    assert response.status_code == 409, (response.status_code, response.text)
    assert current in str(response.json()["detail"]), response.text
    assert await order_row(maker, order_id) == before
    assert await stocks(maker, products) == RESERVED


def test_the_matrix_holds_the_14_rejected_pairs() -> None:
    assert len(REJECTED) == 14 and len(set(REJECTED)) == 14
    assert not set(REJECTED) & set(ALLOWED)


# ----------------------------------------------------------- bad input and unknown id


@pytest.mark.parametrize(
    "payload",
    [{"status": "REFUNDED"}, {"status": "shipped"}, {"status": "Cancelled"}, {"status": None}, {}],
    ids=["unknown-status", "lowercase-shipped", "mixed-case-cancelled", "null-status", "empty-object"],
)
async def test_a_bad_body_is_422_and_changes_nothing(client, maker, payload) -> None:
    order_id, products = await make_reserved_order(maker, status="PAID")
    admin = await admin_headers(maker)
    before = await order_row(maker, order_id)

    response = await client.patch(f"{ORDERS}/{order_id}/status", headers=admin, json=payload)

    assert response.status_code == 422, (response.status_code, response.text)
    assert await order_row(maker, order_id) == before
    assert await stocks(maker, products) == RESERVED


async def test_a_missing_body_is_422(client, maker) -> None:
    order_id, _ = await make_reserved_order(maker, status="PAID")
    admin = await admin_headers(maker)

    response = await client.patch(f"{ORDERS}/{order_id}/status", headers=admin)

    assert response.status_code == 422, (response.status_code, response.text)


async def test_an_unknown_order_id_is_404(client, maker) -> None:
    admin = await admin_headers(maker)

    response = await patch(client, admin, 2147483647, "SHIPPED")

    assert response.status_code == 404, (response.status_code, response.text)
    assert response.json() == {"detail": "Order not found."}


@pytest.mark.parametrize("order_id", ["0", "-1", "2147483648", "abc", "1.5", "99999999999999999999"])
async def test_an_order_id_outside_the_integer_range_or_not_a_number_is_422(client, maker, order_id) -> None:
    admin = await admin_headers(maker)

    response = await client.patch(f"{ORDERS}/{order_id}/status", headers=admin, json={"status": "SHIPPED"})

    assert response.status_code == 422, (response.status_code, response.text)


# -------------------------------------------------------------------- simultaneous


@pytest.mark.parametrize("attempt", [1, 2, 3])
async def test_two_simultaneous_cancels_give_one_200_one_409_and_release_the_stock_once(
    client, maker, attempt
) -> None:
    order_id, products = await make_reserved_order(maker, status="PENDING")
    admin = await admin_headers(maker)
    await warm_pool(maker)

    first, second = await asyncio.gather(
        patch(client, admin, order_id, "CANCELLED"), patch(client, admin, order_id, "CANCELLED")
    )

    codes = sorted([first.status_code, second.status_code])
    assert codes == [200, 409], [(first.status_code, first.text), (second.status_code, second.text)]
    loser = first if first.status_code == 409 else second
    assert "CANCELLED" in str(loser.json()["detail"])
    assert (await order_row(maker, order_id))["status"] == "CANCELLED"
    assert await stocks(maker, products) == BEFORE


@pytest.mark.parametrize("attempt", [1, 2, 3])
async def test_two_simultaneous_ships_give_one_200_one_409_and_leave_the_stock_alone(
    client, maker, attempt
) -> None:
    order_id, products = await make_reserved_order(maker, status="PAID")
    admin = await admin_headers(maker)
    await warm_pool(maker)

    first, second = await asyncio.gather(
        patch(client, admin, order_id, "SHIPPED"), patch(client, admin, order_id, "SHIPPED")
    )

    codes = sorted([first.status_code, second.status_code])
    assert codes == [200, 409], [(first.status_code, first.text), (second.status_code, second.text)]
    loser = first if first.status_code == 409 else second
    assert "SHIPPED" in str(loser.json()["detail"])
    assert (await order_row(maker, order_id))["status"] == "SHIPPED"
    assert await stocks(maker, products) == RESERVED
