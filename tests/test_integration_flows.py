"""Whole flows through the real app, real PostgreSQL and real Redis.

The routes, services and database are real, and so is Redis in every test that takes `live_redis` (all but
the login test). Faked: the payment provider's order creation (the autouse `provider` fixture of
test_checkout.py) and the RabbitMQ publish (the `published` fixture of test_regressions.py). The autouse
fixtures also set the Razorpay webhook secret (`webhook_secret`), turn connect and close of the Redis and
RabbitMQ clients into no-ops, and make the provider SDK calls raise (conftest.py). Each test is
one story from the first request to the last, and each can fail for one reason that a unit test of a
single function would not see:

  - login signs in the user who asked, not another one;
  - refresh tokens chain: the token a refresh returns can itself be refreshed;
  - a purchase goes cart -> checkout -> signed webhook -> PAID -> a message the worker can read;
  - a webhook that failed because the order did not exist yet is processed when it is delivered again;
  - a Stripe webhook needs a valid signature;
  - a product's detail read follows create, update and delete.

Fixtures from tests/test_regressions.py: engine, maker, client, live_redis, published, webhook_secret
(autouse, so it must be imported), and the helpers register, bearer, make_order, order_status,
razorpay_body, post_webhook. From test_checkout.py: provider (autouse) and checkout. From test_cart.py:
new_user, add, make_product. The autouse fixtures of conftest.py apply as everywhere; one of them resets
the rate limiter before each test.
"""

import hashlib
import hmac
import json
import logging
import time
from contextlib import asynccontextmanager
from decimal import Decimal

from sqlalchemy import update

from app import worker
from app.core.cache import get_product_detail_cache_key
from app.core.config import settings
from app.models.user import User, UserRole
from tests.test_cart import add, make_product, new_user
from tests.test_checkout import ORDERS, SHIPPING, checkout, provider  # noqa: F401  (provider: autouse)
from tests.test_regressions import PASSWORD, bearer, make_order, order_status, post_webhook, razorpay_body, register
from tests.test_regressions import client, engine, live_redis, maker, published, webhook_secret  # noqa: F401

LOGIN = "/api/v1/auth/login"
ME = "/api/v1/auth/me"
REFRESH = "/api/v1/auth/refresh"
PRODUCTS = "/api/v1/products"
STRIPE_WEBHOOK = "/api/v1/payments/webhooks/stripe"


# -------------------------------------------------------------------------- helpers


class FakeMessage:
    """What the worker gets from RabbitMQ: a body, and process() as an async context manager."""

    def __init__(self, payload: dict) -> None:
        self.body = json.dumps(payload).encode("utf-8")

    @asynccontextmanager
    async def process(self):
        yield


async def new_admin(client, maker, email: str) -> dict:
    """Registration only makes customers, so the role is changed in the database. Then the user logs in."""
    assert (await register(client, email)).status_code == 201
    async with maker() as session:
        await session.execute(update(User).where(User.email == email).values(role=UserRole.ADMIN))
        await session.commit()
    login = await client.post(LOGIN, data={"username": email, "password": PASSWORD})
    assert login.status_code == 200, login.text
    return bearer(login.json())


def stripe_header(payload: bytes) -> str:
    """A Stripe-Signature header made the way Stripe makes it: HMAC-SHA256 of '<timestamp>.<payload>'."""
    timestamp = int(time.time())
    signed = f"{timestamp}.".encode() + payload
    signature = hmac.new(settings.stripe_webhook_secret.encode(), signed, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={signature}"


# ------------------------------------------------------------------------------ login


async def test_login_signs_in_the_user_who_asked_and_refuses_a_wrong_password(client) -> None:
    """Four requests to the rate-limited routes (two registrations, two logins), under the limit of 10 a
    minute, and the limiter is reset before the test."""
    first = "login-first@example.com"
    second = "login-second@example.com"
    assert (await register(client, first)).status_code == 201
    assert (await register(client, second)).status_code == 201

    login = await client.post(LOGIN, data={"username": second, "password": PASSWORD})
    assert login.status_code == 200, login.text
    me = await client.get(ME, headers=bearer(login.json()))
    assert me.status_code == 200, me.text
    assert me.json()["email"] == second

    wrong = await client.post(LOGIN, data={"username": second, "password": PASSWORD + "x"})
    assert wrong.status_code == 401


# ----------------------------------------------------------------------------- refresh


async def test_a_refresh_token_from_a_refresh_can_be_refreshed_again(client, live_redis) -> None:
    registered = (await register(client, "chain@example.com")).json()

    first = await client.post(REFRESH, json={"refresh_token": registered["refresh_token"]})
    assert first.status_code == 200, first.text
    tokens = first.json()
    me = await client.get(ME, headers=bearer(tokens))
    assert me.status_code == 200, me.text
    assert me.json()["email"] == "chain@example.com"

    second = await client.post(REFRESH, json={"refresh_token": tokens["refresh_token"]})
    assert second.status_code == 200, second.text

    assert tokens["refresh_token"] != registered["refresh_token"]
    assert second.json()["refresh_token"] != tokens["refresh_token"]


# --------------------------------------------------------------------------- purchase


async def test_a_purchase_ends_in_a_paid_order_and_a_message_the_worker_reads(
    client, maker, live_redis, published, caplog
) -> None:
    product_id = await make_product(maker, price="25.00", stock=5)
    headers = await new_user(client, "purchase@example.com")
    assert (await add(client, headers, product_id, 2)).status_code == 200

    created = await checkout(client, headers)
    assert created.status_code == 201, created.text
    order_id = created.json()["order"]["id"]
    total = Decimal(str(created.json()["order"]["total_amount"]))
    assert total == Decimal("50.00")

    body = razorpay_body(
        provider_order_id=created.json()["provider_order_id"], payment_id="pay_purchase", amount_paise=int(total * 100)
    )
    webhook = await post_webhook(client, body, "evt_purchase")
    assert webhook.status_code == 200, webhook.text
    assert webhook.json()["processed"] is True
    assert await order_status(maker, order_id) == "PAID"

    assert len(published) == 1
    notification = published[0]
    assert notification["order_id"] == order_id
    assert notification["user_email"] == "purchase@example.com"
    assert notification["provider_payment_id"] == "pay_purchase"
    assert Decimal(str(notification["total_amount"])) == total

    with caplog.at_level(logging.INFO, logger="app.worker"):
        await worker.handle_notification(FakeMessage(notification))
    lines = [record.getMessage() for record in caplog.records if record.name == "app.worker"]
    assert len(lines) == 1
    assert "purchase@example.com" in lines[0]
    assert f"paid order {order_id} " in lines[0]
    assert f"amount={notification['total_amount']} " in lines[0]
    assert "payment_id=pay_purchase" in lines[0]


# ------------------------------------------------------------------------ webhook retry


async def test_a_webhook_that_found_no_order_is_processed_when_delivered_again(
    client, maker, live_redis, published
) -> None:
    body = razorpay_body(provider_order_id="order_retry", payment_id="pay_retry", amount_paise=50000)

    early = await post_webhook(client, body, "evt_retry")
    assert early.status_code == 404
    assert published == []

    order_id = await make_order(maker, total="500.00", provider_order_id="order_retry")
    retry = await post_webhook(client, body, "evt_retry")
    assert retry.status_code == 200, retry.text
    assert retry.json()["processed"] is True, retry.json()["detail"]
    assert await order_status(maker, order_id) == "PAID"
    assert len(published) == 1


# --------------------------------------------------------------------- stripe webhook


async def test_a_stripe_webhook_marks_the_order_paid_only_with_a_valid_signature(
    client, maker, live_redis, published
) -> None:
    product_id = await make_product(maker, price="20.00", stock=5)
    headers = await new_user(client, "stripe-buyer@example.com")
    assert (await add(client, headers, product_id, 1)).status_code == 200
    created = await client.post(ORDERS, headers=headers, json={"shipping_address": SHIPPING, "provider": "stripe"})
    assert created.status_code == 201, created.text
    order_id = created.json()["order"]["id"]
    total = Decimal(str(created.json()["order"]["total_amount"]))

    event = {
        "id": "evt_stripe_flow",
        "type": "payment_intent.succeeded",
        "data": {
            "object": {
                "id": "pi_stripe_flow",
                "amount": int(total * 100),
                "currency": settings.payment_currency.lower(),
                "metadata": {"order_id": str(order_id)},
            }
        },
    }
    payload = json.dumps(event).encode()
    content_type = {"content-type": "application/json"}

    forged = await client.post(
        STRIPE_WEBHOOK,
        content=payload,
        headers={"stripe-signature": f"t={int(time.time())},v1={'0' * 64}", **content_type},
    )
    assert forged.status_code == 400, forged.text
    assert await order_status(maker, order_id) == "PENDING"
    assert published == []

    signed = await client.post(
        STRIPE_WEBHOOK, content=payload, headers={"stripe-signature": stripe_header(payload), **content_type}
    )
    assert signed.status_code == 200, signed.text
    assert signed.json()["processed"] is True, signed.json()["detail"]
    assert await order_status(maker, order_id) == "PAID"
    assert len(published) == 1


# ---------------------------------------------------------------------- product detail


async def test_product_detail_follows_create_update_and_delete(client, maker, live_redis) -> None:
    admin = await new_admin(client, maker, "catalog-admin@example.com")
    created = await client.post(
        PRODUCTS,
        headers=admin,
        json={"name": "Desk Lamp", "slug": "desk-lamp", "sku": "LAMP-1", "price": "19.99", "inventory_count": 7},
    )
    assert created.status_code == 201, created.text
    product_id = created.json()["id"]
    url = f"{PRODUCTS}/{product_id}"
    key = get_product_detail_cache_key(product_id)
    assert await live_redis.exists(key) == 1

    # With the key deleted, the read still returns the product and the key is there again afterwards. The next
    # read returns the same body; the assertions do not show whether the cache or the database served it.
    await live_redis.delete(key)
    from_database = await client.get(url)
    assert from_database.status_code == 200, from_database.text
    assert Decimal(str(from_database.json()["price"])) == Decimal("19.99")
    assert await live_redis.exists(key) == 1
    from_cache = await client.get(url)
    assert from_cache.status_code == 200
    assert from_cache.json() == from_database.json()

    updated = await client.put(url, headers=admin, json={"price": "24.50"})
    assert updated.status_code == 200, updated.text
    after_update = await client.get(url)
    assert Decimal(str(after_update.json()["price"])) == Decimal("24.50")

    deleted = await client.delete(url, headers=admin)
    assert deleted.status_code == 204, deleted.text
    gone = await client.get(url)
    assert gone.status_code == 404, gone.text
    assert await live_redis.exists(key) == 0
