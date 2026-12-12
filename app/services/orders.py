import base64
import re
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import Select, select, text, tuple_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.logging import configure_logging
from app.models.order import Order, OrderItem, OrderState
from app.models.product import Product

logger = configure_logging("app.orders")

EXPIRY_BATCH_SIZE = 100
IDEMPOTENCY_KEY_TTL_HOURS = 24
# Where a run's keyset starts: before every order. A plain datetime, which asyncpg sends without trouble.
_KEYSET_START = datetime(1970, 1, 1, tzinfo=UTC)

# 'PENDING' is a literal on purpose: the partial index ix_orders_pending_created_at has that predicate, and
# with the status as a bound parameter a generic plan cannot use it (it scans the whole table instead).
EXPIRY_CANDIDATES_SQL = text(
    "SELECT id, created_at FROM orders"
    " WHERE status = 'PENDING' AND created_at < :cutoff AND (created_at, id) > (:last_created, :last_id)"
    " ORDER BY created_at, id"
    " LIMIT :limit"
)


async def cancel_order(session: AsyncSession, order_id: int) -> bool:
    """Cancel a PENDING order and give back the stock its items reserved.

    Returns True when the order was PENDING and is now CANCELLED. Returns False, and commits nothing,
    when the order does not exist or is not PENDING.

    The stock it returns is the stock that checkout reserves from Task 3 on. Orders created before that
    hold no reservation, so this must not be run on them. The expiry CLI calls it; no route does yet.

    Locking order, for all code: the order row first, then the product rows in id order.
    """
    # One conditional statement: of two calls for the same order, only one gets a row back.
    cancelled = (
        await session.execute(
            update(Order)
            .where(Order.id == order_id, Order.status == OrderState.PENDING)
            .values(status=OrderState.CANCELLED)
            .returning(Order.id)
            .execution_options(synchronize_session=False)
        )
    ).scalar_one_or_none()
    if cancelled is None:
        return False

    # Lock the product rows in id order, so two cancels that share products cannot wait on each other.
    order_products = select(OrderItem.product_id).where(OrderItem.order_id == order_id)
    await session.execute(
        select(Product.id).where(Product.id.in_(order_products)).order_by(Product.id).with_for_update()
    )

    await session.execute(
        update(Product)
        .where(Product.id == OrderItem.product_id, OrderItem.order_id == order_id)
        .values(inventory_count=Product.inventory_count + OrderItem.quantity)
        .execution_options(synchronize_session=False)
    )
    await session.commit()
    return True


# The status changes an admin may make: target -> the one status it may come from. Any other target is refused.
STATUS_TRANSITIONS = {OrderState.SHIPPED: OrderState.PAID, OrderState.CANCELLED: OrderState.PENDING}


async def change_order_status(session: AsyncSession, order_id: int, target: OrderState) -> Order:
    """Move an order to `target` if STATUS_TRANSITIONS allows it, and return the order.

    SHIPPED is one conditional UPDATE (only a PAID order matches). CANCELLED is cancel_order, which also gives
    the reserved stock back. Any other target runs no update. When nothing changed, the order is read once:
    no row is 404, otherwise 409 with the status it has now. Not owner-scoped: the route is admin only."""
    changed = False
    if target == OrderState.CANCELLED:
        changed = await cancel_order(session, order_id)
    elif target == OrderState.SHIPPED:
        shipped = (
            await session.execute(
                update(Order)
                .where(Order.id == order_id, Order.status == STATUS_TRANSITIONS[target])
                .values(status=target)
                .returning(Order.id)
                .execution_options(synchronize_session=False)
            )
        ).scalar_one_or_none()
        if shipped is not None:
            await session.commit()
            changed = True

    order = (await session.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
    if order is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Order not found.")
    if not changed:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Order is {order.status.value}; it cannot be changed to {target.value}.",
        )
    return order


async def expire_pending_orders(maker, minutes: int) -> tuple[int, int, int]:
    """Cancel, through cancel_order, every PENDING order older than `minutes`. Returns (expired, skipped,
    failed).

    The cutoff is taken once, from the database clock that also sets created_at. Candidates are read in
    batches by keyset (created_at, id), each batch in a short session of its own, so every candidate is tried
    once per run. Each order gets its own session: cancel_order returns False without committing, and a
    failure must roll back only that order. A failed order is logged and left for the next run.
    """
    async with maker() as session:
        cutoff = (
            await session.execute(text("SELECT now() - make_interval(mins => :minutes)"), {"minutes": minutes})
        ).scalar_one()

    expired = skipped = failed = 0
    last_created, last_id = _KEYSET_START, 0
    while True:
        batch_size = EXPIRY_BATCH_SIZE
        async with maker() as session:
            batch = (
                await session.execute(
                    EXPIRY_CANDIDATES_SQL,
                    {"cutoff": cutoff, "last_created": last_created, "last_id": last_id, "limit": batch_size},
                )
            ).all()

        for order_id, _ in batch:
            try:
                async with maker() as session:
                    if await cancel_order(session, order_id):
                        expired += 1
                    else:
                        skipped += 1  # paid or cancelled since it was read
            except Exception:
                logger.exception("Could not expire order", extra={"order_id": order_id})
                failed += 1

        if len(batch) < batch_size:
            return expired, skipped, failed
        last_id, last_created = batch[-1].id, batch[-1].created_at


async def delete_old_idempotency_keys(maker) -> int:
    """Delete the Idempotency-Key rows older than IDEMPOTENCY_KEY_TTL_HOURS, of every user. Returns the count."""
    async with maker() as session:
        result = await session.execute(
            text("DELETE FROM idempotency_keys WHERE created_at < now() - make_interval(hours => :hours)"),
            {"hours": IDEMPOTENCY_KEY_TTL_HOURS},
        )
        await session.commit()
    return result.rowcount


def order_history_query(
    user_id: int, limit: int, status: OrderState | None = None, before: tuple[datetime, int] | None = None
) -> Select:
    """One page of a user's orders, newest first: limit + 1 rows, so the caller knows whether a next page
    exists without a count. `before` is the (created_at, id) of the last order of the previous page.

    The keyset is a row comparison, which ix_orders_user_created_at (user_id, created_at DESC, id DESC)
    uses as the start of its scan. An OR form of the same condition would become a Filter instead."""
    query = select(Order).where(Order.user_id == user_id)
    if status is not None:
        query = query.where(Order.status == status)
    if before is not None:
        query = query.where(tuple_(Order.created_at, Order.id) < before)
    return query.order_by(Order.created_at.desc(), Order.id.desc()).limit(limit + 1)


def encode_cursor(order: Order) -> str:
    """The position after `order`: base64url of "<created_at ISO 8601 with offset>|<id>". Not signed: it
    only says where to start, and the query is always limited to the caller's orders."""
    return base64.urlsafe_b64encode(f"{order.created_at.isoformat()}|{order.id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, int]:
    """The (created_at, id) in a cursor. ValueError for anything else.

    The cursor must be base64 with its padding. encode_cursor writes the URL-safe alphabet (- and _),
    but the standard one (+ and /) is accepted too: b64decode with altchars maps - and _ onto + and /
    before it validates. Any other character is refused (validate=True). The decoded bytes must be
    UTF-8 with exactly one "|". The id must be 1 to 10 ASCII digits within 1..2147483647 (orders.id is
    an integer column). The timestamp must parse with fromisoformat and carry an offset (a naive one
    would depend on the session time zone), and its UTC value must lie inside the datetime range."""
    raw = base64.b64decode(cursor.encode("ascii"), altchars=b"-_", validate=True).decode("utf-8")
    created_text, separator, id_text = raw.partition("|")
    if not separator or "|" in id_text or not re.fullmatch(r"[0-9]{1,10}", id_text):
        raise ValueError("invalid cursor")
    order_id = int(id_text)
    created_at = datetime.fromisoformat(created_text)
    if not 1 <= order_id <= 2147483647 or created_at.utcoffset() is None:
        raise ValueError("invalid cursor")
    try:
        created_at.astimezone(UTC)
    except OverflowError:
        raise ValueError("invalid cursor") from None
    return created_at, order_id


async def get_order_for_user(session: AsyncSession, order_id: int, user_id: int) -> Order | None:
    """The order with its items, or None when there is no such order or it belongs to someone else.

    One statement finds the order by id and user together, so the owner is part of the query. The items are
    then loaded for that order only."""
    result = await session.execute(
        select(Order).options(selectinload(Order.items)).where(Order.id == order_id, Order.user_id == user_id)
    )
    return result.scalar_one_or_none()


async def get_order_history(
    session: AsyncSession,
    user_id: int,
    limit: int,
    status: OrderState | None = None,
    before: tuple[datetime, int] | None = None,
) -> tuple[list[Order], str | None]:
    """One page of the user's orders and the cursor of the next page (None on the last page). One query."""
    orders = list((await session.execute(order_history_query(user_id, limit, status, before))).scalars())
    if len(orders) <= limit:
        return orders, None
    page = orders[:limit]
    return page, encode_cursor(page[-1])
