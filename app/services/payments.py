import hashlib
import hmac
import json
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import razorpay
import stripe
from fastapi import HTTPException, Response, status
from redis.exceptions import RedisError
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.cache import redis_cache
from app.core.config import settings
from app.core.logging import configure_logging
from app.core.messaging import rabbitmq_client
from app.models.cart import Cart, CartItem
from app.models.order import IdempotencyKey, Order, OrderItem, OrderState
from app.models.product import Product
from app.models.user import User
from app.schemas.notification import OrderPaidNotification
from app.schemas.order import OrderCreateRequest, OrderRead, PaymentOrderCreateResponse

logger = configure_logging("app.payments")


def _payment_subunits(amount: Decimal) -> int:
    return int((amount * 100).quantize(Decimal("1")))


def _request_hash(provider: str, shipping_address: str) -> str:
    """What makes two checkout requests "the same request" for an Idempotency-Key: the provider, after the
    default is applied and lower-cased, and the address without surrounding spaces. The format is stored in
    idempotency_keys.request_hash, so changing it would stop live keys from matching."""
    canonical = json.dumps(
        {"provider": provider, "shipping_address": shipping_address.strip()}, sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def create_payment_order(
    *,
    payload: OrderCreateRequest,
    session: AsyncSession,
    current_user: User,
    idempotency_key: str | None = None,
    response: Response | None = None,
) -> PaymentOrderCreateResponse:
    provider = (payload.provider or settings.payment_provider).lower()
    key_id = None
    if idempotency_key is not None:
        # The first statement of the transaction, before the cart is read: a replay must not depend on the
        # cart, the stock or the prices as they are now. The request is the provider after the default and
        # the address without surrounding spaces. If this user already has the key, answer from the stored
        # order. A failed attempt rolls this row back with everything else, so the key can be used again.
        request_hash = _request_hash(provider, payload.shipping_address)
        key_id = await _claim_idempotency_key(session, current_user.id, idempotency_key, request_hash)
        if key_id is None:
            order = await _get_replayed_order(session, current_user.id, idempotency_key, request_hash)
            response.headers["Idempotent-Replayed"] = "true"
            return _replay_response(order)

    # The product rows are locked here, in id order, until the transaction ends. The prices and the stock
    # below are read from those locked rows, never from the cart's stored unit_price.
    lines = await _get_cart_for_checkout(session, current_user.id)
    short = [
        {"product_id": line.product_id, "requested": line.quantity, "available": line.inventory_count}
        for line in lines
        if line.quantity > line.inventory_count
    ]
    if short:
        # Nothing has been written, and the session is closed without a commit.
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail={"message": "Not enough stock", "items": short}
        )
    total_amount = sum((line.price * line.quantity for line in lines), start=Decimal("0.00"))

    # Lock order, for all code: the order row first, then the product rows in id order. The one exception is
    # here: an order row created by the same transaction is locked after the products, because no other
    # transaction can see it before commit.
    order = Order(
        user_id=current_user.id,
        status=OrderState.PENDING,
        payment_provider=provider,
        total_amount=total_amount,
        shipping_address=payload.shipping_address,
        items=[
            OrderItem(product_id=line.product_id, quantity=line.quantity, unit_price=line.price)
            for line in lines
        ],
    )
    session.add(order)
    await session.flush()
    if key_id is not None:
        # Same transaction as the key insert above: a committed key row always has its order.
        await session.execute(update(IdempotencyKey).where(IdempotencyKey.id == key_id).values(order_id=order.id))

    # Reserve the stock. This mirrors cancel_order and reads the same order items, so a cancel gives back
    # exactly what was taken here.
    await session.execute(
        update(Product)
        .where(Product.id == OrderItem.product_id, OrderItem.order_id == order.id)
        .values(inventory_count=Product.inventory_count - OrderItem.quantity)
        .execution_options(synchronize_session=False)
    )

    provider_response = _create_provider_order(provider=provider, order=order)
    order.provider_order_id = provider_response["provider_order_id"]

    await session.commit()
    await session.refresh(order)

    return PaymentOrderCreateResponse(
        order=OrderRead.model_validate(order),
        provider=provider,
        provider_order_id=provider_response["provider_order_id"],
        amount=order.total_amount,
        currency=settings.payment_currency,
        client_secret=provider_response.get("client_secret"),
        publishable_key=provider_response.get("publishable_key"),
        razorpay_key_id=provider_response.get("razorpay_key_id"),
    )


async def process_payment_webhook(
    *,
    provider: str,
    payload_bytes: bytes,
    headers: dict[str, str],
    session: AsyncSession,
) -> tuple[bool, str]:
    normalized_provider = provider.lower()
    event = _verify_and_parse_webhook(normalized_provider, payload_bytes, headers)
    if normalized_provider == "stripe" and event.get("type") != "payment_intent.succeeded":
        return False, "Unhandled Stripe event."
    if normalized_provider == "razorpay" and event.get("event") not in {"order.paid", "payment.captured"}:
        return False, "Unhandled Razorpay event."

    idempotency_key = _build_idempotency_key(normalized_provider, event)

    try:
        acquired = await redis_cache.set_if_absent(
            idempotency_key,
            "processed",
            ttl_seconds=settings.payment_webhook_idempotency_ttl_seconds,
        )
    except RedisError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Webhook cannot be processed right now. Please retry.",
        ) from exc
    if not acquired:
        return False, "Duplicate webhook ignored."

    try:
        order, provider_payment_id = await _resolve_order_from_event(normalized_provider, event, session)
        if order.status == OrderState.CANCELLED:
            # The order was cancelled, but a payment arrived. The money was taken, so record it for a
            # manual refund. The status stays CANCELLED, and a payment id that is already stored is
            # never overwritten. The commit ends the transaction on every path, which frees the row lock.
            amount_matches = _payment_matches_order(normalized_provider, event, order)
            if order.provider_payment_id is None:
                order.provider_payment_id = provider_payment_id
                order.paid_at = datetime.now(UTC)
            await session.commit()
            logger.error(
                "Payment received for a cancelled order. It needs a manual refund.",
                extra={
                    "order_id": order.id,
                    "payment_provider": normalized_provider,
                    "provider_payment_id": provider_payment_id,
                    "amount_matches": amount_matches,
                },
            )
            return False, "Order was cancelled. Payment recorded for a manual refund."
        if order.status == OrderState.PAID:
            return False, "Order already marked as paid."
        if order.status != OrderState.PENDING:
            return False, "Order is not waiting for payment."

        if not _payment_matches_order(normalized_provider, event, order):
            logger.warning(
                "Payment amount or currency does not match the order.",
                extra={"order_id": order.id, "payment_provider": normalized_provider},
            )
            return False, "Payment amount or currency does not match the order."

        order.status = OrderState.PAID
        order.provider_payment_id = provider_payment_id
        order.paid_at = datetime.now(UTC)
        await session.commit()
        order_with_user = await _fetch_order_with_user(session, order.id)
        await _publish_order_paid_notification(order_with_user)
        logger.info(
            "Order payment confirmed.",
            extra={
                "order_id": order.id,
                "payment_provider": normalized_provider,
                "provider_payment_id": provider_payment_id,
                "status": OrderState.PAID.value,
            },
        )
        return True, "Order marked as paid."
    except Exception:
        await redis_cache.delete(idempotency_key)
        raise


def _create_provider_order(*, provider: str, order: Order) -> dict[str, str]:
    if provider == "razorpay":
        return _create_razorpay_order(order)
    if provider == "stripe":
        return _create_stripe_payment_intent(order)

    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported payment provider.")


# The Razorpay SDK waits forever unless it is given a timeout. Checkout holds its product locks, and blocks
# the event loop, during this call.
PROVIDER_TIMEOUT_SECONDS = 10


def _create_razorpay_order(order: Order) -> dict[str, str]:
    if not settings.razorpay_key_id or not settings.razorpay_key_secret:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Razorpay is not configured.")

    client = razorpay.Client(auth=(settings.razorpay_key_id, settings.razorpay_key_secret))
    response = client.order.create(
        {
            "amount": _payment_subunits(order.total_amount),
            "currency": settings.payment_currency,
            "receipt": f"order-{order.id}",
            "notes": {"local_order_id": str(order.id)},
        },
        timeout=PROVIDER_TIMEOUT_SECONDS,
    )
    return {
        "provider_order_id": response["id"],
        "razorpay_key_id": settings.razorpay_key_id,
    }


def _create_stripe_payment_intent(order: Order) -> dict[str, str]:
    if not settings.stripe_secret_key:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Stripe is not configured.")

    stripe.api_key = settings.stripe_secret_key
    intent = stripe.PaymentIntent.create(
        amount=_payment_subunits(order.total_amount),
        currency=settings.payment_currency.lower(),
        metadata={"order_id": str(order.id)},
    )
    return {
        "provider_order_id": intent["id"],
        "client_secret": intent["client_secret"],
        "publishable_key": settings.stripe_publishable_key,
    }


def _get_stripe_client_secret(order: Order) -> str:
    """The client_secret of the order's existing payment intent. It is not stored in the database, so a replay
    asks Stripe for it. Not verified against the real Stripe API: the tests replace this function."""
    if not settings.stripe_secret_key:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Stripe is not configured.")

    stripe.api_key = settings.stripe_secret_key
    return stripe.PaymentIntent.retrieve(order.provider_order_id)["client_secret"]


def _verify_and_parse_webhook(provider: str, payload_bytes: bytes, headers: dict[str, str]) -> dict[str, Any]:
    if provider == "stripe":
        return _verify_stripe_webhook(payload_bytes, headers)
    if provider == "razorpay":
        return _verify_razorpay_webhook(payload_bytes, headers)
    raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unsupported payment provider.")


def _verify_stripe_webhook(payload_bytes: bytes, headers: dict[str, str]) -> dict[str, Any]:
    if not settings.stripe_secret_key or not settings.stripe_webhook_secret:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Stripe is not configured.")

    stripe.api_key = settings.stripe_secret_key
    signature = headers.get("stripe-signature")
    if not signature:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing Stripe signature.")

    try:
        event = stripe.Webhook.construct_event(payload_bytes, signature, settings.stripe_webhook_secret)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Stripe webhook signature.") from exc

    return dict(event)


def _verify_razorpay_webhook(payload_bytes: bytes, headers: dict[str, str]) -> dict[str, Any]:
    if not settings.razorpay_webhook_secret:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Razorpay is not configured.")

    signature = headers.get("x-razorpay-signature")
    if not signature:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Missing Razorpay signature.")

    expected = hmac.new(
        settings.razorpay_webhook_secret.encode("utf-8"),
        payload_bytes,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid Razorpay webhook signature.")

    event = json.loads(payload_bytes.decode("utf-8"))
    event["_event_id"] = headers.get("x-razorpay-event-id")
    return event


def _build_idempotency_key(provider: str, event: dict[str, Any]) -> str:
    if provider == "stripe":
        event_id = event.get("id")
    else:
        event_id = event.get("_event_id") or event.get("event_id")

    if not event_id:
        payment_id = _extract_payment_id(provider, event)
        if not payment_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Unable to determine event idempotency.")
        event_id = payment_id

    return f"payments:webhook:{provider}:{event_id}"


async def _resolve_order_from_event(
    provider: str,
    event: dict[str, Any],
    session: AsyncSession,
) -> tuple[Order, str]:
    if provider == "stripe":
        intent = event["data"]["object"]
        local_order_id = intent.get("metadata", {}).get("order_id")
        if not local_order_id:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Stripe metadata is missing order_id.")
        provider_payment_id = intent["id"]
        order = await _fetch_order_for_update(session, order_id=int(local_order_id))
        return order, provider_payment_id

    payload = event.get("payload", {})
    order_entity = payload.get("order", {}).get("entity", {})
    payment_entity = payload.get("payment", {}).get("entity", {})
    provider_order_id = order_entity.get("id") or payment_entity.get("order_id")
    provider_payment_id = payment_entity.get("id")
    if not provider_order_id or not provider_payment_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Webhook payload is missing payment linkage.")

    result = await session.execute(
        select(Order).where(Order.provider_order_id == provider_order_id).with_for_update()
    )
    order = result.scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found for payment event.")
    return order, provider_payment_id


async def _fetch_order_for_update(session: AsyncSession, *, order_id: int) -> Order:
    result = await session.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = result.scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found.")
    return order


async def _fetch_order_with_user(session: AsyncSession, order_id: int) -> Order:
    result = await session.execute(
        select(Order).options(selectinload(Order.user)).where(Order.id == order_id)
    )
    order = result.scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found.")
    return order


async def _get_cart_for_checkout(session: AsyncSession, user_id: int):
    """The user's cart lines with each product's current price and stock, with the product rows locked.

    One query, ordered by product id: products are always locked in id order (the order cancel_order uses
    too), so two checkouts, or a checkout and a cancel, that share products cannot deadlock.
    """
    result = await session.execute(
        select(CartItem.product_id, CartItem.quantity, Product.price, Product.inventory_count)
        .join(Cart, Cart.id == CartItem.cart_id)
        .join(Product, Product.id == CartItem.product_id)
        .where(Cart.user_id == user_id)
        .order_by(Product.id)
        .with_for_update(of=Product)
    )
    lines = result.all()
    if not lines:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Cart is empty.")
    return lines


async def _claim_idempotency_key(session: AsyncSession, user_id: int, key: str, request_hash: str) -> int | None:
    """Insert the key row, as the first statement of the checkout transaction. Returns its id, or None when
    the user already has this key.

    If another transaction is inserting the same key and has not finished, this waits for it (it holds no
    other lock yet). When that transaction commits the insert does nothing and returns None; when it rolls
    back, the insert goes through and this request does the checkout itself."""
    return (
        await session.execute(
            insert(IdempotencyKey)
            .values(user_id=user_id, key=key, request_hash=request_hash)
            .on_conflict_do_nothing(constraint="uq_idempotency_keys_user_key")
            .returning(IdempotencyKey.id)
        )
    ).scalar_one_or_none()


async def _get_replayed_order(session: AsyncSession, user_id: int, key: str, request_hash: str) -> Order:
    """The order a stored key points to. 409 if the key was used for a different request."""
    row = (
        await session.execute(
            select(IdempotencyKey.request_hash, Order)
            .join(Order, Order.id == IdempotencyKey.order_id)
            .where(IdempotencyKey.user_id == user_id, IdempotencyKey.key == key)
        )
    ).first()
    if row is None:
        # The row was there a moment ago and is gone (only the cleanup of old keys can do that).
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail="Idempotency-Key is no longer stored. Please retry."
        )
    if row.request_hash != request_hash:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency-Key was already used with a different request.",
        )
    return row.Order


def _replay_response(order: Order) -> PaymentOrderCreateResponse:
    """The checkout response for an existing order, built from the stored order. The order is shown as it is
    now. A Razorpay replay needs nothing from the provider. A Stripe replay asks Stripe for the client_secret,
    but only while the order is PENDING: for any other state there is nothing left to pay."""
    provider = order.payment_provider
    client_secret = None
    if provider == "stripe" and order.status == OrderState.PENDING:
        client_secret = _get_stripe_client_secret(order)
    return PaymentOrderCreateResponse(
        order=OrderRead.model_validate(order),
        provider=provider,
        provider_order_id=order.provider_order_id,
        amount=order.total_amount,
        currency=settings.payment_currency,
        client_secret=client_secret,
        publishable_key=settings.stripe_publishable_key if provider == "stripe" else None,
        razorpay_key_id=settings.razorpay_key_id if provider == "razorpay" else None,
    )


def _payment_matches_order(provider: str, event: dict[str, Any], order: Order) -> bool:
    if provider == "stripe":
        entity = event.get("data", {}).get("object", {})
    else:
        entity = event.get("payload", {}).get("payment", {}).get("entity", {})

    amount = entity.get("amount")
    currency = entity.get("currency")
    if amount is None or not currency:
        return False

    try:
        provider_amount = Decimal(str(amount))
    except (InvalidOperation, TypeError):
        return False

    return (
        provider_amount == _payment_subunits(order.total_amount)
        and str(currency).upper() == settings.payment_currency.upper()
    )


def _extract_payment_id(provider: str, event: dict[str, Any]) -> str | None:
    if provider == "stripe":
        return event.get("data", {}).get("object", {}).get("id")
    payload = event.get("payload", {})
    return payload.get("payment", {}).get("entity", {}).get("id")


async def _publish_order_paid_notification(order: Order) -> None:
    if order.user is None or order.provider_payment_id is None:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail="Order notification payload is incomplete.")

    notification = OrderPaidNotification(
        order_id=order.id,
        user_id=order.user_id,
        user_email=order.user.email,
        total_amount=order.total_amount,
        payment_provider=order.payment_provider,
        provider_payment_id=order.provider_payment_id,
    )
    await rabbitmq_client.publish(notification.model_dump(mode="json"))
