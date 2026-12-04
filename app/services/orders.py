from datetime import UTC, datetime

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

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
