"""Idempotency-Key on POST /api/v1/orders.

Real cart API, real route, real PostgreSQL (same TEST_* settings and fixtures as test_regressions.py). The
payment provider is faked by patching payments._create_provider_order, and the Stripe call that rebuilds a
client_secret by patching payments._get_stripe_client_secret. No provider SDK is called.

Contract under test:
  - the header is optional, 8 to 64 characters of letters, digits, "-" and "_"; anything else is 422;
  - the same key and the same request (provider and address, after normalizing) gives the original order
    again, with the response header Idempotent-Replayed: true, and no second reservation. The status is
    201, the body has the same keys as the first response, and the order shows its CURRENT state;
  - the same key with a different request is 409, whatever the state of the order;
  - the key is claimed first in the order transaction: before the cart is read, so a replay still works
    after the cart was emptied, the stock sold out or the price changed;
  - a failed attempt (provider error, not enough stock, empty cart) leaves no key row, so the same key can
    be used again; a request that arrives while the first is still running waits for it, and replays it
    when it commits, or takes over when it rolls back;
  - the key is scoped by user;
  - without the header, nothing changes: two submits reserve twice.

Tests 3 and 4 hold a product lock from a separate session, so that the first request waits at the product
and the second waits at the key. They find the two waiting backends with pg_blocking_pids, because a
timing-based test with a fast fake provider would rarely reach the wait.
"""

import asyncio
import itertools

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.core.config import settings
from app.models.order import IdempotencyKey, Order

# The database fixtures live in test_regressions.py; the helpers in the test files of the earlier tasks.
from tests.test_cart import add, get_cart, make_product, money, remove, set_price
from tests.test_checkout import ORDERS, RESPONSE_KEYS, SHIPPING, FakeProvider, buyer, checkout, order_count, set_stock
from tests.test_checkout import provider  # noqa: F401  (autouse fixture: the provider is faked)
from tests.test_order_cancel import cancel, stocks, warm_pool
from tests.test_regressions import client, engine, maker  # noqa: F401

KEY = "key-0000001"
# sha256 of {"provider":"razorpay","shipping_address":"12 Test Street"} (sorted keys, no spaces). A literal on
# purpose: it pins the format, because a change would make the stored hashes of live keys stop matching.
REQUEST_HASH = "9275ebaea89f37ed1d8dde77728621a3717b64e0e9b743facd69fc8f8f4138bc"
rounds = itertools.count(1)


# -------------------------------------------------------------------------- helpers


async def keyed(client, headers, key: str = KEY, *, address: str = SHIPPING, provider_name: str | None = "razorpay"):
    """POST /orders with an Idempotency-Key. provider_name=None leaves the provider out of the body."""
    body = {"shipping_address": address}
    if provider_name is not None:
        body["provider"] = provider_name
    return await client.post(ORDERS, headers={**headers, "Idempotency-Key": key}, json=body)


def replayed(response) -> bool:
    return response.headers.get("idempotent-replayed") == "true"


def not_replayed(response) -> bool:
    return "idempotent-replayed" not in response.headers


async def key_rows(maker) -> list[tuple[int, str, str, int | None]]:
    """(user_id, key, request_hash, order_id) of every stored key row, oldest first."""
    async with maker() as session:
        rows = (
            await session.execute(
                select(
                    IdempotencyKey.user_id, IdempotencyKey.key, IdempotencyKey.request_hash, IdempotencyKey.order_id
                ).order_by(IdempotencyKey.id)
            )
        ).all()
    return [tuple(row) for row in rows]


async def set_order_status(maker, order_id: int, status: str) -> None:
    """PAID and SHIPPED need a payment id and paid_at together (ck_orders_payment_fields_together)."""
    async with maker() as session:
        await session.execute(
            text(
                "UPDATE orders SET status = CAST(:status AS order_state), provider_payment_id = 'pay_test_1', "
                "paid_at = now() WHERE id = :id"
            ),
            {"status": status, "id": order_id},
        )
        await session.commit()


class FailFirstProvider(FakeProvider):
    """Raises a 503 on the first call, then behaves like FakeProvider."""

    def __init__(self) -> None:
        super().__init__()
        self.failures = 1

    def __call__(self, *, provider: str, order) -> dict:
        if self.failures > 0:
            self.failures -= 1
            raise HTTPException(status_code=503, detail="Razorpay is not configured.")
        return super().__call__(provider=provider, order=order)


@pytest.fixture
def fail_first(monkeypatch) -> FailFirstProvider:
    from app.services import payments

    fake = FailFirstProvider()
    monkeypatch.setattr(payments, "_create_provider_order", fake)
    return fake


@pytest.fixture
def stripe_secret(monkeypatch) -> list[str]:
    """Replaces the Stripe retrieve call. The list holds the provider_order_id of every call."""
    from app.services import payments

    calls: list[str] = []

    def fake(order) -> str:
        calls.append(order.provider_order_id)
        return f"cs_fake_{order.provider_order_id}"

    monkeypatch.setattr(payments, "_get_stripe_client_secret", fake)
    return calls


async def blocked_by(maker, pid: int, timeout: float = 10.0) -> tuple[int, str, int | None]:
    """(pid, query, backend_xid) of the one backend that waits for backend `pid`. Polls until it exists."""
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        async with maker() as session:
            rows = (
                await session.execute(
                    text(
                        "SELECT pid, query, backend_xid::text AS xid FROM pg_stat_activity "
                        "WHERE :pid = ANY(pg_blocking_pids(pid))"
                    ),
                    {"pid": pid},
                )
            ).all()
        if rows:
            assert len(rows) == 1, rows
            return rows[0].pid, rows[0].query, rows[0].xid
        assert asyncio.get_running_loop().time() < deadline, f"no backend is waiting for backend {pid}"
        await asyncio.sleep(0.05)


async def race_with_a_held_product(client, maker, headers, product_id: int):
    """Two requests with the same key, while a separate session holds the product row locked.

    Request A claims the key and then waits for the product. Request B must then wait at the key, behind A,
    holding nothing else. Both are found with pg_blocking_pids before the product is released. Returns the
    two responses, A first."""
    async with maker() as holder:
        holder_pid = (await holder.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        await holder.execute(text("SELECT id FROM products WHERE id = :id FOR UPDATE"), {"id": product_id})
        first = asyncio.create_task(keyed(client, headers))
        second = None
        try:
            first_pid, first_query, first_xid = await blocked_by(maker, holder_pid)
            second = asyncio.create_task(keyed(client, headers))
            _, second_query, _ = await blocked_by(maker, first_pid)

            assert "cart_items" in first_query and "FOR UPDATE" in first_query, first_query
            # A has written something (the key row) before it waits for the product: its transaction has an id.
            assert first_xid is not None, "request A waits for the product without having claimed the key"
            assert "idempotency_keys" in second_query, second_query  # B waits at the key insert
            assert not first.done() and not second.done()
        finally:
            # Even when an assertion above fails: free the lock and let both requests finish. A request
            # left waiting would be cancelled in the middle of its transaction and block the next test.
            await holder.rollback()
            responses = await asyncio.gather(*(task for task in (first, second) if task is not None))
    return responses


# ------------------------------------------------------------------ 1. the same key twice


async def test_the_same_key_twice_gives_one_order_one_reservation_and_a_replay(client, maker, provider) -> None:
    product = await make_product(maker, price="10.00", stock=10)
    headers = await buyer(client, [(product, 3)])

    first = await keyed(client, headers)
    second = await keyed(client, headers)

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert not_replayed(first)
    assert replayed(second)
    assert second.json() == first.json()
    assert set(second.json()) == RESPONSE_KEYS
    assert await order_count(maker) == 1
    assert await stocks(maker, [product]) == [7]
    assert len(provider.calls) == 1


# ------------------------------------------------------------- 2. twenty parallel requests


async def test_twenty_parallel_requests_with_the_same_key_give_one_order_and_reserve_once(
    client, maker, provider
) -> None:
    await warm_pool(maker)
    for round_number in range(1, 4):
        product = await make_product(maker, stock=10)
        headers = await buyer(client, [(product, 2)])
        key = f"parallel-{next(rounds)}"

        responses = await asyncio.gather(*(keyed(client, headers, key) for _ in range(20)))

        assert [r.status_code for r in responses] == [201] * 20, [r.text for r in responses]
        assert sum(replayed(r) for r in responses) == 19
        assert all(r.json() == responses[0].json() for r in responses)
        assert await stocks(maker, [product]) == [8]
        assert await order_count(maker) == round_number
    assert len(provider.calls) == 3
    rows = await key_rows(maker)
    assert len(rows) == 3
    assert all(order_id is not None for _, _, _, order_id in rows)  # a committed key row is always linked


# ----------------------------------------------- 3 and 4. a request that waits at the key


async def test_a_request_with_the_same_key_waits_for_the_first_and_then_replays_it(client, maker, provider) -> None:
    product = await make_product(maker, stock=5)
    headers = await buyer(client, [(product, 2)])

    first, second = await race_with_a_held_product(client, maker, headers, product)

    assert first.status_code == 201, first.text
    assert second.status_code == 201, second.text
    assert not_replayed(first)
    assert replayed(second)
    assert second.json() == first.json()
    assert await order_count(maker) == 1
    assert await stocks(maker, [product]) == [3]
    assert len(provider.calls) == 1
    assert [order_id for _, _, _, order_id in await key_rows(maker)] == [first.json()["order"]["id"]]


async def test_when_the_first_request_fails_a_waiting_request_with_the_same_key_takes_over(
    client, maker, fail_first
) -> None:
    product = await make_product(maker, stock=5)
    headers = await buyer(client, [(product, 2)])

    first, second = await race_with_a_held_product(client, maker, headers, product)

    assert first.status_code == 503, first.text
    assert second.status_code == 201, second.text
    assert not_replayed(second)  # it did the checkout itself; there was nothing to replay
    assert await order_count(maker) == 1
    assert await stocks(maker, [product]) == [3]
    assert len(fail_first.calls) == 1
    assert [order_id for _, _, _, order_id in await key_rows(maker)] == [second.json()["order"]["id"]]


# ------------------------------------------------------- 5. a different request, same key


@pytest.mark.parametrize(
    "change", [{"address": "99 Other Road"}, {"provider_name": "stripe"}], ids=["other-address", "other-provider"]
)
async def test_the_same_key_with_a_different_request_is_409_and_creates_nothing(
    client, maker, provider, change
) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    first = await keyed(client, headers)

    second = await keyed(client, headers, **change)

    assert first.status_code == 201, first.text
    assert second.status_code == 409, second.text
    assert "different request" in second.json()["detail"]
    assert not_replayed(second)
    assert await order_count(maker) == 1
    assert await stocks(maker, [product]) == [7]
    assert len(provider.calls) == 1


# ------------------------------------------------------------------- 6. normalization


@pytest.mark.parametrize(
    "variant",
    [{"provider_name": "RAZORPAY"}, {"address": f"  {SHIPPING}  "}, {"provider_name": None}],
    ids=["provider-upper-case", "address-padded", "provider-left-out-so-the-default-is-used"],
)
async def test_the_same_request_written_differently_is_still_a_replay(client, maker, provider, variant) -> None:
    assert settings.payment_provider.lower() == "razorpay"  # what a request without a provider resolves to
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    first = await keyed(client, headers)

    second = await keyed(client, headers, **variant)

    assert second.status_code == 201, second.text
    assert replayed(second)
    assert second.json() == first.json()
    assert await order_count(maker) == 1
    assert await stocks(maker, [product]) == [7]


# ------------------------------------------------------------------------ 7. other users


async def test_another_user_with_the_same_key_is_independent(client, maker, provider) -> None:
    product = await make_product(maker, stock=10)
    first_user = await buyer(client, [(product, 2)])
    second_user = await buyer(client, [(product, 2)])

    first = await keyed(client, first_user)
    second = await keyed(client, second_user)

    assert first.status_code == second.status_code == 201, [first.text, second.text]
    assert not_replayed(first) and not_replayed(second)
    assert first.json()["order"]["id"] != second.json()["order"]["id"]
    assert await order_count(maker) == 2
    assert await stocks(maker, [product]) == [6]
    rows = await key_rows(maker)
    assert [key for _, key, _, _ in rows] == [KEY, KEY]
    assert len({user_id for user_id, _, _, _ in rows}) == 2


async def test_replay_returns_own_order_not_another_users(client, maker, provider) -> None:
    """Two users send the same key with the same address and provider, and both orders are created. When each
    replays the key, each must get their own order back. The replay lookup only runs after the user's own claim
    hit a conflict, so test_another_user_with_the_same_key_is_independent (two first requests) cannot show a
    lookup that ignores the user."""
    product = await make_product(maker, stock=10)
    user_a = await buyer(client, [(product, 2)])  # created first
    user_b = await buyer(client, [(product, 3)])  # created second, with a different cart
    first_a = await keyed(client, user_a)
    first_b = await keyed(client, user_b)
    assert first_a.status_code == first_b.status_code == 201, [first_a.text, first_b.text]
    assert not_replayed(first_a) and not_replayed(first_b)
    order_a, order_b = first_a.json()["order"]["id"], first_b.json()["order"]["id"]
    assert order_a != order_b

    replay_b = await keyed(client, user_b)
    replay_a = await keyed(client, user_a)

    for replay, first, own_order in ((replay_a, first_a, order_a), (replay_b, first_b, order_b)):
        assert replay.status_code == 201, replay.text
        assert replayed(replay)
        assert replay.json()["order"]["id"] == own_order
        assert replay.json() == first.json()  # their own address, total and payment ids, not the other user's
    assert await order_count(maker) == 2
    assert await stocks(maker, [product]) == [5]
    assert len(provider.calls) == 2


# ----------------------------------------------------------------------- 8. no key


async def test_without_a_key_two_submits_reserve_twice_as_before(client, maker, provider) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 2)])

    first = await checkout(client, headers)
    second = await checkout(client, headers)

    assert first.status_code == second.status_code == 201, [first.text, second.text]
    assert not_replayed(first) and not_replayed(second)
    assert first.json()["order"]["id"] != second.json()["order"]["id"]
    assert await order_count(maker) == 2
    assert await stocks(maker, [product]) == [6]
    assert len(provider.calls) == 2
    assert await key_rows(maker) == []


# ----------------------------------------------- 9. a replay ignores what happened since


@pytest.mark.parametrize("change", ["cart emptied", "stock sold out", "price changed"])
async def test_a_replay_returns_the_original_order_whatever_happened_since(client, maker, provider, change) -> None:
    product = await make_product(maker, price="10.00", stock=10)
    headers = await buyer(client, [(product, 2)])
    first = await keyed(client, headers)
    assert first.status_code == 201, first.text
    if change == "cart emptied":
        await remove(client, headers, product)
        assert (await get_cart(client, headers))["items"] == []  # a new checkout would be 400 "Cart is empty."
    elif change == "stock sold out":
        await set_stock(maker, product, 0)  # a new checkout would be 409 "Not enough stock"
    else:
        await set_price(maker, product, "99.00")  # a new checkout would charge 198.00

    second = await keyed(client, headers)

    assert second.status_code == 201, second.text
    assert replayed(second)
    assert second.json() == first.json()
    assert money(second.json()["amount"]) == money("20.00")
    assert await order_count(maker) == 1
    assert len(provider.calls) == 1


# ----------------------------------------- 10. failed attempts leave no key row


async def test_a_provider_failure_leaves_no_key_row_and_a_retry_with_the_same_key_works(
    client, maker, provider
) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    provider.error = HTTPException(status_code=503, detail="Razorpay is not configured.")

    failed = await keyed(client, headers)

    assert failed.status_code == 503, failed.text
    assert await key_rows(maker) == []
    assert await order_count(maker) == 0
    provider.error = None

    retry = await keyed(client, headers)

    assert retry.status_code == 201, retry.text
    assert not_replayed(retry)
    assert await order_count(maker) == 1
    assert await stocks(maker, [product]) == [7]
    assert len(await key_rows(maker)) == 1


async def test_a_provider_timeout_leaves_no_key_row_and_a_retry_with_the_same_key_works(
    client, maker, provider
) -> None:
    from requests.exceptions import Timeout

    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    provider.error = Timeout("the provider took too long")

    failed = await keyed(client, headers)

    assert failed.status_code == 500, failed.text  # a plain exception, as in test_checkout.py
    assert await key_rows(maker) == []
    assert await order_count(maker) == 0
    provider.error = None

    retry = await keyed(client, headers)

    assert retry.status_code == 201, retry.text
    assert await stocks(maker, [product]) == [7]
    assert len(await key_rows(maker)) == 1


async def test_a_stock_conflict_leaves_no_key_row_and_a_retry_with_the_same_key_works(client, maker, provider) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    await set_stock(maker, product, 1)

    failed = await keyed(client, headers)

    assert failed.status_code == 409, failed.text
    assert await key_rows(maker) == []
    await set_stock(maker, product, 10)

    retry = await keyed(client, headers)

    assert retry.status_code == 201, retry.text
    assert not_replayed(retry)
    assert await stocks(maker, [product]) == [7]
    assert len(await key_rows(maker)) == 1


async def test_an_empty_cart_leaves_no_key_row_and_a_retry_with_the_same_key_works(client, maker, provider) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [])

    failed = await keyed(client, headers)

    assert failed.status_code == 400, failed.text
    assert await key_rows(maker) == []
    assert (await add(client, headers, product, 3)).status_code == 200

    retry = await keyed(client, headers)

    assert retry.status_code == 201, retry.text
    assert not_replayed(retry)
    assert await stocks(maker, [product]) == [7]
    assert len(await key_rows(maker)) == 1


# ------------------------------------------ 11. cancelled, paid and shipped orders


async def test_a_cancelled_order_is_replayed_as_it_is(client, maker, provider) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    first = await keyed(client, headers)
    order_id = first.json()["order"]["id"]
    assert await cancel(maker, order_id) is True
    assert await stocks(maker, [product]) == [10]  # cancel gave the stock back

    second = await keyed(client, headers)

    assert second.status_code == 201, second.text
    assert replayed(second)
    assert second.json()["order"]["id"] == order_id
    assert second.json()["order"]["status"] == "CANCELLED"  # the order as it is now, not as it was
    assert await order_count(maker) == 1  # no new order
    assert await stocks(maker, [product]) == [10]  # and no new reservation
    assert len(provider.calls) == 1


@pytest.mark.parametrize("status", ["PAID", "SHIPPED"])
async def test_a_paid_or_shipped_order_is_replayed_with_its_current_state(client, maker, provider, status) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    first = await keyed(client, headers)
    order_id = first.json()["order"]["id"]
    await set_order_status(maker, order_id, status)

    second = await keyed(client, headers)

    assert second.status_code == 201, second.text
    assert replayed(second)
    assert second.json()["order"]["id"] == order_id
    assert second.json()["order"]["status"] == status
    assert second.json()["order"]["provider_payment_id"] == "pay_test_1"
    assert await order_count(maker) == 1
    assert await stocks(maker, [product]) == [7]
    assert len(provider.calls) == 1


# ------------------------------------------------------ 12. provider calls on a replay


async def test_a_razorpay_replay_does_not_call_a_provider(client, maker, provider, stripe_secret) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    first = await keyed(client, headers)

    second = await keyed(client, headers)

    assert replayed(second)
    assert second.json() == first.json()
    assert second.json()["razorpay_key_id"] == settings.razorpay_key_id
    assert len(provider.calls) == 1  # only the first request created a provider order
    assert stripe_secret == []


async def test_a_stripe_replay_fetches_the_client_secret_of_the_stored_payment_intent(
    client, maker, provider, stripe_secret
) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    first = await keyed(client, headers, provider_name="stripe")
    provider_order_id = first.json()["provider_order_id"]

    second = await keyed(client, headers, provider_name="stripe")

    assert second.status_code == 201, second.text
    assert replayed(second)
    body = second.json()
    assert set(body) == RESPONSE_KEYS
    assert body["provider"] == "stripe"
    assert body["provider_order_id"] == provider_order_id
    assert body["client_secret"] == f"cs_fake_{provider_order_id}"
    assert body["publishable_key"] == settings.stripe_publishable_key
    assert body["razorpay_key_id"] is None
    assert body["order"] == first.json()["order"]
    assert body["amount"] == first.json()["amount"]
    assert stripe_secret == [provider_order_id]
    assert len(provider.calls) == 1  # no second payment intent
    assert await order_count(maker) == 1


async def test_a_stripe_replay_of_a_cancelled_order_gives_no_client_secret(
    client, maker, provider, stripe_secret
) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])
    first = await keyed(client, headers, provider_name="stripe")
    assert await cancel(maker, first.json()["order"]["id"]) is True

    second = await keyed(client, headers, provider_name="stripe")

    assert second.status_code == 201, second.text
    assert replayed(second)
    assert second.json()["order"]["status"] == "CANCELLED"
    assert second.json()["client_secret"] is None  # nothing is left to pay, so no secret is handed out
    assert stripe_secret == []  # and Stripe was not asked


# ------------------------------------------------------------------------ 13. the header


@pytest.mark.parametrize(
    "bad_key",
    ["1234567", "k" * 65, "bad key 123", "semi;colon;1", ""],
    ids=["7-characters", "65-characters", "space", "semicolon", "empty"],
)
async def test_an_invalid_key_is_422_and_changes_nothing(client, maker, provider, bad_key) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 3)])

    response = await keyed(client, headers, bad_key)

    assert response.status_code == 422, response.text
    assert await order_count(maker) == 0
    assert await stocks(maker, [product]) == [10]
    assert await key_rows(maker) == []
    assert provider.calls == []


async def test_keys_of_8_and_64_characters_and_with_dash_and_underscore_are_accepted(client, maker, provider) -> None:
    product = await make_product(maker, stock=100)
    headers = await buyer(client, [(product, 1)])

    responses = [await keyed(client, headers, key) for key in ("abcdefgh", "a" * 64, "Ab_-1234")]

    assert [r.status_code for r in responses] == [201, 201, 201], [r.text for r in responses]
    assert all(not_replayed(r) for r in responses)
    assert await order_count(maker) == 3  # three different keys, three orders
    assert len(await key_rows(maker)) == 3


@pytest.mark.parametrize("key", [KEY, "bad"], ids=["valid-key", "invalid-key"])
async def test_an_unauthenticated_request_is_401_whatever_the_key(client, maker, provider, key) -> None:
    response = await client.post(
        ORDERS, headers={"Idempotency-Key": key}, json={"shipping_address": SHIPPING, "provider": "razorpay"}
    )

    assert response.status_code == 401, response.text
    assert await key_rows(maker) == []
    assert provider.calls == []


# --------------------------------------------------------------------- 14. the key row


async def test_the_key_row_holds_the_user_the_request_hash_and_the_order(client, maker, provider) -> None:
    product = await make_product(maker, stock=10)
    headers = await buyer(client, [(product, 2)])

    response = await keyed(client, headers)

    order_id = response.json()["order"]["id"]
    async with maker() as session:
        owner = (await session.execute(select(Order.user_id).where(Order.id == order_id))).scalar_one()
    assert await key_rows(maker) == [(owner, KEY, REQUEST_HASH, order_id)]


async def test_a_keyed_checkout_locks_the_products_in_id_order(client, maker) -> None:
    """The same as test_checkout_locks_the_products_in_id_order, with an Idempotency-Key header: claiming the
    key first must not change the order in which the products are locked. See that test for why the probe
    uses FOR NO KEY UPDATE and why the lower product's row is rewritten first."""
    low = await make_product(maker, stock=7)
    high = await make_product(maker, stock=7)
    headers = await buyer(client, [(high, 1), (low, 1)])
    async with maker() as session:
        await session.execute(text("UPDATE products SET inventory_count = inventory_count WHERE id = :id"), {"id": low})
        await session.commit()

    async with maker() as holder:
        await holder.execute(text("SELECT id FROM products WHERE id = :id FOR UPDATE"), {"id": high})
        task = asyncio.create_task(keyed(client, headers))
        try:
            await asyncio.sleep(0.5)
            assert not task.done()  # waiting for the product the holder has locked

            async with maker() as probe:
                with pytest.raises(DBAPIError):
                    await probe.execute(
                        text("SELECT id FROM products WHERE id = :id FOR NO KEY UPDATE NOWAIT"), {"id": low}
                    )
        finally:
            await holder.rollback()
            response = await task

    assert response.status_code == 201, response.text
    assert await stocks(maker, [low, high]) == [6, 6]
