"""Expiry of abandoned PENDING orders, and the cleanup of old Idempotency-Key rows (Task 5).

Against a real PostgreSQL and Redis, with the same TEST_* settings and fixtures as test_regressions.py.
The payment provider is faked (the provider fixture of conftest.py); no provider SDK is called.

Contract under test (app/services/orders.py and app/cli.py):
  expire_pending_orders(maker, minutes) -> (expired, skipped, failed)
    Every order that is PENDING and older than `minutes` (database clock, strict <) goes through
    cancel_order, one session per order. True counts as expired, False (paid or cancelled meanwhile) as
    skipped, an exception as failed: that order is rolled back and logged at ERROR on "app.orders" with its
    order_id, and the run goes on. Candidates are read in batches of EXPIRY_BATCH_SIZE by keyset
    (created_at, id), so every candidate is tried once per run.
  EXPIRY_CANDIDATES_SQL: the candidate query, raw SQL with the literal 'PENDING' and the bind parameters
    :cutoff, :last_created, :last_id, :limit. It returns the columns id and created_at of PENDING orders
    with created_at < :cutoff and (created_at, id) > (:last_created, :last_id), ordered by created_at, id,
    at most :limit rows. With a bound status, a generic plan cannot use the partial index
    ix_orders_pending_created_at (measured; see the guard test).
  delete_old_idempotency_keys(maker) -> int
    Deletes the key rows older than IDEMPOTENCY_KEY_TTL_HOURS (24), of every user; returns the count.
  delete_expired_refresh_tokens(maker) -> int   (app/services/auth.py)
    Deletes the refresh_tokens rows whose expires_at is in the past, revoked or not; returns the count.
    A row that is revoked but not expired yet stays, so its token still gets the already used answer until
    it expires.
  python -m app.cli expire_orders [--minutes N]   (N a positive integer, default 30)
    Runs the expiry, then the key cleanup, then the token cleanup, with AsyncSessionLocal, and prints one line
    "expired=N skipped=M failed=K keys_deleted=D tokens_deleted=T". Exit 0 when nothing failed, 1 when an order
    or either cleanup failed, 2 when the arguments are rejected. The key cleanup runs even when some orders
    failed, and the token cleanup runs even when some orders failed or the key cleanup failed. When a cleanup
    fails, its value in the line is "error" and the failure is logged with logger.exception on "app.cli".

Orders are aged with UPDATE ... SET created_at = now() - interval, on the same clock the job uses.
The race tests reuse the patterns of test_order_cancel.py. The timing-based ones (three rounds) can only
show a bad outcome that happens to occur; the deterministic ones force each order of events.
"""

import asyncio
import collections
import json
import logging
import sys
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text

from app import cli
from app.models.order import Order
from app.services import orders, payments

# The webhook helpers live in test_regressions.py; the other helpers in the test files of the earlier tasks.
from tests.test_cart import make_product
from tests.test_checkout import buyer
from tests.test_checkout_idempotency import KEY, keyed, replayed
from tests.test_order_cancel import (
    BEFORE,
    PAISE,
    RESERVED,
    PauseBeforeCommit,
    cancel,
    error_records,
    make_order,
    make_products,
    make_reserved_order,
    order_row,
    stocks,
    warm_pool,
)
from tests.test_regressions import (
    post_webhook,
    razorpay_body,
)

pytestmark = pytest.mark.usefixtures("provider", "webhook_secret")

NO_LONGER_STORED = "Idempotency-Key is no longer stored. Please retry."
INDEX = "ix_orders_pending_created_at"
Counts = collections.namedtuple("Counts", "expired skipped failed")


# -------------------------------------------------------------------------- helpers


async def expire(maker, minutes: int = 30):
    return await orders.expire_pending_orders(maker, minutes=minutes)


async def age(maker, order_ids: list[int], minutes: int) -> None:
    """Make the orders `minutes` old, on the database clock."""
    async with maker() as session:
        await session.execute(
            text("UPDATE orders SET created_at = now() - make_interval(mins => :minutes) WHERE id = ANY(:ids)"),
            {"minutes": minutes, "ids": order_ids},
        )
        await session.commit()


async def statuses(maker, order_ids: list[int]) -> list[str]:
    async with maker() as session:
        rows = (await session.execute(select(Order.id, Order.status).where(Order.id.in_(order_ids)))).all()
    by_id = {order_id: status.value for order_id, status in rows}
    return [by_id[order_id] for order_id in order_ids]


class FailOnCommit:
    """Wraps a session so cancel_order fails at its commit, after it has changed the order and the stock."""

    def __init__(self, session) -> None:
        self._session = session

    async def commit(self) -> None:
        raise RuntimeError("injected commit failure")

    def __getattr__(self, name):
        return getattr(self._session, name)


def watch_cancels(monkeypatch, fail_ids: tuple[int, ...] = ()) -> list[int]:
    """Replaces orders.cancel_order with a wrapper that records every order_id it is called with, and fails
    at the commit for the ids in fail_ids. Returns the list of calls."""
    real = orders.cancel_order
    calls: list[int] = []

    async def watched(session, order_id: int) -> bool:
        calls.append(order_id)
        if order_id in fail_ids:
            return await real(FailOnCommit(session), order_id)
        return await real(session, order_id)

    monkeypatch.setattr(orders, "cancel_order", watched)
    return calls


async def old_reserved_orders(maker, count: int) -> tuple[list[int], list[list[int]]]:
    """`count` reserved PENDING orders, the first one the oldest (40, 39, 38, ... minutes)."""
    order_ids, product_ids = [], []
    for i in range(count):
        order_id, products = await make_reserved_order(maker)
        await age(maker, [order_id], 40 - i)
        order_ids.append(order_id)
        product_ids.append(products)
    return order_ids, product_ids


async def new_user_id(maker, email: str) -> int:
    from app.models.user import User, UserRole

    async with maker() as session:
        user = User(email=email, hashed_password="x", role=UserRole.CUSTOMER)
        session.add(user)
        await session.commit()
        return user.id


async def add_key(maker, user_id: int, key: str, hours_old: int) -> None:
    async with maker() as session:
        await session.execute(
            text(
                "INSERT INTO idempotency_keys (user_id, key, request_hash, created_at) "
                "VALUES (:user_id, :key, :hash, now() - make_interval(hours => :hours))"
            ),
            {"user_id": user_id, "key": key, "hash": "a" * 64, "hours": hours_old},
        )
        await session.commit()


async def stored_keys(maker) -> list[tuple[int, str]]:
    async with maker() as session:
        rows = (await session.execute(text("SELECT user_id, key FROM idempotency_keys ORDER BY id"))).all()
    return [tuple(row) for row in rows]


async def both(first, second) -> tuple:
    """Runs two coroutines at once and waits for both, even when one of them raises. Re-raises the first
    exception (in argument order) if there is one, else returns the two results. A bare gather would return
    at the first exception and leave the other one running past the end of the test."""
    results = await asyncio.gather(first, second, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return tuple(results)


def order_errors(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "app.orders" and r.levelno == logging.ERROR]


# ---------------------------------------------------------------- what gets expired


async def test_an_old_pending_order_is_expired_and_its_stock_returned(maker) -> None:
    order_id, product_ids = await make_reserved_order(maker)
    await age(maker, [order_id], 31)

    result = await expire(maker)

    assert result == (1, 0, 0)  # (expired, skipped, failed)
    assert (await order_row(maker, order_id))["status"] == "CANCELLED"
    assert await stocks(maker, product_ids) == BEFORE


async def test_a_young_pending_order_is_left_alone(maker) -> None:
    order_id, product_ids = await make_reserved_order(maker)  # created now

    result = await expire(maker)

    assert result == (0, 0, 0)
    assert (await order_row(maker, order_id))["status"] == "PENDING"
    assert await stocks(maker, product_ids) == RESERVED


async def test_old_paid_shipped_and_cancelled_orders_are_not_candidates(maker) -> None:
    """skipped == 0: they are never fetched, so the status filter is in the query, not only in cancel_order."""
    made = [await make_reserved_order(maker, status=status) for status in ("PAID", "SHIPPED", "CANCELLED")]
    order_ids = [order_id for order_id, _ in made]
    await age(maker, order_ids, 120)

    result = await expire(maker)

    assert result == (0, 0, 0)
    assert await statuses(maker, order_ids) == ["PAID", "SHIPPED", "CANCELLED"]
    for _, product_ids in made:
        assert await stocks(maker, product_ids) == RESERVED


async def test_the_cutoff_29_minutes_stays_and_31_minutes_expires(maker) -> None:
    young, young_products = await make_reserved_order(maker)
    old, old_products = await make_reserved_order(maker)
    await age(maker, [young], 29)
    await age(maker, [old], 31)

    result = await expire(maker, minutes=30)

    assert result == (1, 0, 0)
    assert await statuses(maker, [young, old]) == ["PENDING", "CANCELLED"]
    assert await stocks(maker, young_products) == RESERVED
    assert await stocks(maker, old_products) == BEFORE


async def test_minutes_is_respected(maker) -> None:
    """Minutes, not seconds, and not a fixed 30."""
    ten, _ = await make_reserved_order(maker)
    forty, _ = await make_reserved_order(maker)
    await age(maker, [ten], 10)
    await age(maker, [forty], 40)

    assert await expire(maker, minutes=30) == (1, 0, 0)
    assert await statuses(maker, [ten, forty]) == ["PENDING", "CANCELLED"]

    assert await expire(maker, minutes=5) == (1, 0, 0)
    assert await statuses(maker, [ten, forty]) == ["CANCELLED", "CANCELLED"]


# ------------------------------------------------------------------------------ paging


async def test_more_candidates_than_a_batch_are_all_expired_once(maker, monkeypatch) -> None:
    monkeypatch.setattr(orders, "EXPIRY_BATCH_SIZE", 2)
    order_ids, product_ids = await old_reserved_orders(maker, 5)
    calls = watch_cancels(monkeypatch)

    result = await asyncio.wait_for(expire(maker), 10)

    assert result == (5, 0, 0)
    assert sorted(calls) == sorted(order_ids)  # each order tried exactly once
    assert await statuses(maker, order_ids) == ["CANCELLED"] * 5
    for products in product_ids:
        assert await stocks(maker, products) == BEFORE


async def test_equal_created_at_across_a_batch_boundary_is_not_skipped(maker, monkeypatch) -> None:
    """Five orders with the same created_at and a batch of 2: the keyset needs the id tie-break, or the
    orders after the first batch that share its created_at are never fetched."""
    monkeypatch.setattr(orders, "EXPIRY_BATCH_SIZE", 2)
    order_ids = [(await make_reserved_order(maker))[0] for _ in range(5)]
    async with maker() as session:
        await session.execute(
            text("UPDATE orders SET created_at = date_trunc('minute', now()) - interval '1 hour' WHERE id = ANY(:ids)"),
            {"ids": order_ids},
        )
        await session.commit()
        distinct = (
            await session.execute(text("SELECT count(DISTINCT created_at) FROM orders WHERE id = ANY(:ids)"), {"ids": order_ids})
        ).scalar_one()
    assert distinct == 1
    calls = watch_cancels(monkeypatch)

    result = await asyncio.wait_for(expire(maker), 10)

    assert result == (5, 0, 0)
    assert sorted(calls) == sorted(order_ids)
    assert await statuses(maker, order_ids) == ["CANCELLED"] * 5


async def test_a_permanently_failing_order_is_tried_once_and_does_not_stall_the_run(maker, monkeypatch) -> None:
    """The oldest order fails every time and stays PENDING. A run that fetched "the first N candidates"
    again for every batch would fetch it again and again."""
    monkeypatch.setattr(orders, "EXPIRY_BATCH_SIZE", 2)
    order_ids, _ = await old_reserved_orders(maker, 5)
    calls = watch_cancels(monkeypatch, fail_ids=(order_ids[0],))

    result = await asyncio.wait_for(expire(maker), 10)

    assert result == (4, 0, 1)
    assert sorted(calls) == sorted(order_ids)
    assert await statuses(maker, order_ids) == ["PENDING"] + ["CANCELLED"] * 4


# ----------------------------------------------------------------------------- failure


async def test_a_failing_order_is_rolled_back_logged_and_the_later_orders_still_expire(
    maker, monkeypatch, caplog
) -> None:
    """The middle order fails at its commit, after cancel_order changed the order and the stock. Its own
    session rolls that back. One session for the whole run would commit it with the next order."""
    order_ids, product_ids = await old_reserved_orders(maker, 3)
    first, bad, last = order_ids
    watch_cancels(monkeypatch, fail_ids=(bad,))

    with caplog.at_level(logging.ERROR, logger="app.orders"):
        result = await expire(maker)

    assert result == (2, 0, 1)
    assert await statuses(maker, order_ids) == ["CANCELLED", "PENDING", "CANCELLED"]
    assert await stocks(maker, product_ids[1]) == RESERVED  # rolled back
    assert await stocks(maker, product_ids[0]) == BEFORE
    assert await stocks(maker, product_ids[2]) == BEFORE
    assert [record.order_id for record in order_errors(caplog)] == [bad]


# ------------------------------------------------------------------------------- races


async def test_webhook_first_then_expiry_skips_the_paid_order(
    client, maker, live_redis, published, monkeypatch
) -> None:
    """The webhook holds the order row while it works. The expiry has fetched the order as a candidate;
    its cancel waits, then sees PAID and refuses: skipped, not expired, not failed."""
    run = orders.expire_pending_orders
    resolve = payments._resolve_order_from_event
    locked = asyncio.Event()

    async def slow_resolve(*args, **kwargs):
        result = await resolve(*args, **kwargs)  # the order row is locked from here until the commit
        locked.set()
        await asyncio.sleep(0.5)
        return result

    monkeypatch.setattr(payments, "_resolve_order_from_event", slow_resolve)
    order_id, product_ids = await make_reserved_order(maker, provider_order_id="order_expiry_vs_webhook")
    await age(maker, [order_id], 31)
    body = razorpay_body(provider_order_id="order_expiry_vs_webhook", payment_id="pay_ew", amount_paise=PAISE)

    webhook = asyncio.create_task(post_webhook(client, body, "evt_ew"))
    await asyncio.wait_for(locked.wait(), 5)
    expiring = asyncio.create_task(run(maker, minutes=30))
    await asyncio.sleep(0.2)
    assert not expiring.done()  # waiting behind the webhook's row lock

    response = await webhook
    assert response.status_code == 200
    assert response.json()["processed"] is True
    assert await expiring == (0, 1, 0)
    row = await order_row(maker, order_id)
    assert (row["status"], row["provider_payment_id"]) == ("PAID", "pay_ew")
    assert await stocks(maker, product_ids) == RESERVED
    assert len(published) == 1


async def test_expiry_first_then_webhook_records_the_payment_for_a_refund(
    client, maker, live_redis, published, monkeypatch, caplog
) -> None:
    """The expiry has cancelled the order but not committed. The webhook waits, then sees CANCELLED and
    follows D2: payment stored, status kept, ERROR logged for a manual refund."""
    run = orders.expire_pending_orders
    real_cancel = orders.cancel_order
    reached, proceed = asyncio.Event(), asyncio.Event()

    async def cancel_but_pause(session, order_id: int) -> bool:
        return await real_cancel(PauseBeforeCommit(session, reached, proceed), order_id)

    monkeypatch.setattr(orders, "cancel_order", cancel_but_pause)
    order_id, product_ids = await make_reserved_order(maker, provider_order_id="order_webhook_vs_expiry")
    await age(maker, [order_id], 31)
    body = razorpay_body(provider_order_id="order_webhook_vs_expiry", payment_id="pay_we", amount_paise=PAISE)

    expiring = asyncio.create_task(run(maker, minutes=30))
    await asyncio.wait_for(reached.wait(), 5)
    with caplog.at_level(logging.ERROR, logger="app.payments"):
        webhook = asyncio.create_task(post_webhook(client, body, "evt_we"))
        await asyncio.sleep(0.3)
        assert not webhook.done()  # waiting behind the expiry's row lock
        proceed.set()
        assert await expiring == (1, 0, 0)
        response = await webhook

    assert response.status_code == 200
    row = await order_row(maker, order_id)
    assert (row["status"], row["provider_payment_id"]) == ("CANCELLED", "pay_we")
    assert row["paid_at"] is not None
    assert await stocks(maker, product_ids) == BEFORE  # returned once
    assert published == []
    assert len(error_records(caplog)) == 1


async def test_expiry_and_webhook_racing_always_end_in_one_consistent_state(
    client, maker, live_redis, published
) -> None:
    """Best effort: three rounds of an expiry run and a payment webhook started together. The payment wins
    (PAID, stock stays reserved; the order was either not a candidate any more or skipped) or the expiry
    wins (CANCELLED, stock back once, payment recorded for a refund). Nothing else is allowed."""
    run = orders.expire_pending_orders
    await warm_pool(maker)
    for i in range(3):
        order_id, product_ids = await make_reserved_order(maker, provider_order_id=f"order_expiry_round_{i}")
        await age(maker, [order_id], 31)
        body = razorpay_body(provider_order_id=f"order_expiry_round_{i}", payment_id=f"pay_er_{i}", amount_paise=PAISE)
        published.clear()

        result, response = await both(run(maker, minutes=30), post_webhook(client, body, f"evt_er_{i}"))

        row = await order_row(maker, order_id)
        assert response.status_code == 200
        assert row["provider_payment_id"] == f"pay_er_{i}" and row["paid_at"] is not None
        if row["status"] == "PAID":
            assert result in ((0, 0, 0), (0, 1, 0)), result
            assert await stocks(maker, product_ids) == RESERVED
            assert len(published) == 1
        else:
            assert (row["status"], tuple(result)) == ("CANCELLED", (1, 0, 0))
            assert await stocks(maker, product_ids) == BEFORE
            assert published == []


async def test_expiry_and_a_direct_cancel_cancel_the_order_once(maker) -> None:
    """Three rounds of an expiry run and cancel_order (no cancel route yet) on the same old order."""
    run = orders.expire_pending_orders
    await warm_pool(maker)
    for _ in range(3):
        order_id, product_ids = await make_reserved_order(maker)
        await age(maker, [order_id], 31)

        result, cancelled = await both(run(maker, minutes=30), cancel(maker, order_id))

        # The expiry cancelled it, or lost (skipped), or never saw it as a candidate. Nothing failed.
        assert tuple(result) in ((1, 0, 0), (0, 1, 0), (0, 0, 0)), result
        assert result[0] + int(cancelled) == 1, (result, cancelled)  # exactly one of them cancelled it
        assert (await order_row(maker, order_id))["status"] == "CANCELLED"
        assert await stocks(maker, product_ids) == BEFORE  # returned once


async def test_two_parallel_expiry_runs_cancel_each_order_once(maker) -> None:
    """Three rounds of ten old orders on the same two products (half of them listing the products in the
    opposite order) and two runs at once. Each order is cancelled once and its stock returned once. A
    deadlock or a double return would show here; a pass does not prove neither is possible."""
    run = orders.expire_pending_orders
    await warm_pool(maker)
    for _ in range(3):
        low, high = await make_products(maker, [90, 90])
        order_ids = []
        for i in range(10):
            lines = [(low, 1), (high, 1)] if i % 2 == 0 else [(high, 1), (low, 1)]
            order_ids.append(await make_order(maker, lines))
        await age(maker, order_ids, 31)

        first, second = await both(run(maker, minutes=30), run(maker, minutes=30))

        assert first[2] == 0 and second[2] == 0, (first, second)
        assert first[0] + second[0] == 10, (first, second)
        assert first[0] + first[1] <= 10 and second[0] + second[1] <= 10, (first, second)
        assert await statuses(maker, order_ids) == ["CANCELLED"] * 10
        assert await stocks(maker, [low, high]) == [100, 100]


# ----------------------------------------------------------------- the candidate query


async def test_the_candidate_query_cutoff_keyset_order_and_limit(maker) -> None:
    """EXPIRY_CANDIDATES_SQL run directly, with fixed parameters. The created_at values are read back from
    the database, so the cutoff comparisons are exact: an order whose created_at equals the cutoff is not a
    candidate (strict <), one microsecond later it is. C is created first (lowest id) but is the youngest,
    so the order must come from created_at, not from id. A and B share created_at (id tie-break)."""
    c = await make_order(maker, [])
    a = await make_order(maker, [])
    b = await make_order(maker, [])
    paid = await make_order(maker, [], status="PAID")
    fixed = {
        a: datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
        b: datetime(2026, 1, 1, 10, 0, tzinfo=UTC),
        c: datetime(2026, 1, 1, 11, 0, tzinfo=UTC),
        paid: datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
    }
    async with maker() as session:
        for order_id, created_at in fixed.items():
            await session.execute(
                text("UPDATE orders SET created_at = :created_at WHERE id = :id"), {"created_at": created_at, "id": order_id}
            )
        await session.commit()
        stored = {
            row.id: row
            for row in (
                await session.execute(
                    text(
                        "SELECT id, created_at, created_at + interval '1 microsecond' AS just_after "
                        "FROM orders WHERE id = ANY(:ids)"
                    ),
                    {"ids": list(fixed)},
                )
            ).all()
        }
    assert stored[a].created_at == stored[b].created_at
    start = datetime(2000, 1, 1, tzinfo=UTC)  # before every order: the first batch
    far_future = datetime(2100, 1, 1, tzinfo=UTC)

    async def candidates(cutoff, last_created=start, last_id=0, limit=100) -> list[tuple]:
        async with maker() as session:
            result = await session.execute(
                orders.EXPIRY_CANDIDATES_SQL,
                {"cutoff": cutoff, "last_created": last_created, "last_id": last_id, "limit": limit},
            )
            assert list(result.keys()) == ["id", "created_at"]
            return [tuple(row) for row in result.all()]

    def rows(*order_ids: int) -> list[tuple]:
        return [(order_id, stored[order_id].created_at) for order_id in order_ids]

    assert await candidates(stored[a].created_at) == []  # equal to the cutoff: not older than it
    assert await candidates(stored[a].just_after) == rows(a, b)
    assert await candidates(far_future) == rows(a, b, c)  # by created_at, then id; the PAID order never
    assert await candidates(far_future, stored[a].created_at, a) == rows(b, c)  # only rows after the keyset
    assert await candidates(far_future, stored[b].created_at, b) == rows(c)
    assert await candidates(far_future, stored[c].created_at, c) == []
    assert await candidates(far_future, limit=2) == rows(a, b)
    assert await candidates(far_future, stored[a].created_at, a, limit=1) == rows(b)


# ----------------------------------------------------------------- the partial index


async def test_the_expiry_query_uses_the_partial_index_under_a_generic_plan(engine) -> None:
    """The partial index only applies when 'PENDING' is a literal in the SQL. With status bound as a
    parameter, a generic plan (asyncpg prepares statements, and Postgres may switch to a generic plan after
    five runs) cannot prove the predicate and scans the whole table. The SQL is the service's own constant,
    compiled the way asyncpg sends it. enable_seqscan is off so the small test table does not decide the plan."""
    from sqlalchemy.dialects.postgresql.asyncpg import dialect

    compiled = orders.EXPIRY_CANDIDATES_SQL.compile(dialect=dialect())
    values = {"cutoff": "now()", "last_created": "'-infinity'", "last_id": "0", "limit": "100"}
    # A bind name the contract does not know (a status bound as a parameter) gets 'PENDING', so the plan
    # assertion below is what fails, not a KeyError.
    arguments = ", ".join(values.get(name, "'PENDING'") for name in compiled.positiontup)
    async with engine.connect() as conn:
        raw = (await conn.get_raw_connection()).driver_connection  # asyncpg: simple protocol, one session
        try:
            await raw.execute(f"PREPARE expiry_guard AS {compiled}")
            await raw.execute("SET plan_cache_mode = force_generic_plan")
            await raw.execute("SET enable_seqscan = off")
            doc = await raw.fetchval(f"EXPLAIN (FORMAT JSON) EXECUTE expiry_guard({arguments})")
        finally:
            # Discard the physical connection, with the prepared statement and the SET values, so neither
            # reaches the pool. DEALLOCATE ALL would also drop the statements asyncpg cached on it.
            await conn.invalidate()

    plan_doc = json.loads(doc) if isinstance(doc, (str, bytes)) else doc
    nodes, stack = [], [plan_doc[0]["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append((node["Node Type"], node.get("Index Name")))
        stack.extend(node.get("Plans", []))
    assert any(kind in ("Index Scan", "Index Only Scan") and name == INDEX for kind, name in nodes), nodes
    assert all(kind != "Sort" for kind, _ in nodes), nodes


# --------------------------------------------------------------------------- key cleanup


async def test_keys_older_than_24_hours_are_deleted_for_every_user(maker) -> None:
    assert orders.IDEMPOTENCY_KEY_TTL_HOURS == 24
    alice = await new_user_id(maker, "keys-alice@example.com")
    bob = await new_user_id(maker, "keys-bob@example.com")
    await add_key(maker, alice, "alice-25h-key", 25)
    await add_key(maker, alice, "alice-23h-key", 23)
    await add_key(maker, alice, "alice-fresh-key", 0)
    await add_key(maker, bob, "bob-25h-key", 25)
    await add_key(maker, bob, "bob-fresh-key", 0)

    deleted = await orders.delete_old_idempotency_keys(maker)

    assert deleted == 2
    assert await stored_keys(maker) == [(alice, "alice-23h-key"), (alice, "alice-fresh-key"), (bob, "bob-fresh-key")]


async def test_the_key_of_an_expired_order_stays_until_it_is_24_hours_old(client, maker) -> None:
    """D6: a replay after the expiry shows the order as it is now, CANCELLED. The key goes only when it
    is older than 24 hours."""
    product = await make_product(maker, stock=5)
    headers = await buyer(client, [(product, 2)])
    first = await keyed(client, headers)
    assert first.status_code == 201, first.text
    order_id = first.json()["order"]["id"]
    await age(maker, [order_id], 31)

    assert await expire(maker) == (1, 0, 0)
    assert await orders.delete_old_idempotency_keys(maker) == 0

    again = await keyed(client, headers)
    assert again.status_code == 201, again.text
    assert replayed(again)
    assert again.json()["order"]["id"] == order_id
    assert again.json()["order"]["status"] == "CANCELLED"
    assert await stocks(maker, [product]) == [5]  # reserved once, returned once, not reserved again

    async with maker() as session:
        await session.execute(
            text("UPDATE idempotency_keys SET created_at = now() - interval '25 hours' WHERE key = :key"), {"key": KEY}
        )
        await session.commit()
    assert await orders.delete_old_idempotency_keys(maker) == 1
    assert await stored_keys(maker) == []


async def test_a_key_deleted_between_the_claim_and_the_replay_read_is_a_409(client, maker, monkeypatch) -> None:
    """INJECTED RACE. This proves that the branch exists and its message, NOT the real timing: the key row
    is deleted (as the cleanup would) in a separate committed session right after the claim found it. A
    held DELETE cannot reach this branch: the claim's INSERT waits for it and then succeeds."""
    product = await make_product(maker, stock=5)
    headers = await buyer(client, [(product, 2)])
    first = await keyed(client, headers)
    assert first.status_code == 201, first.text
    real_claim = payments._claim_idempotency_key

    async def claim_then_lose_the_row(session, user_id: int, key: str, request_hash: str):
        key_id = await real_claim(session, user_id, key, request_hash)
        if key_id is None:
            async with maker() as other:
                await other.execute(
                    text("DELETE FROM idempotency_keys WHERE user_id = :user_id AND key = :key"),
                    {"user_id": user_id, "key": key},
                )
                await other.commit()
        return key_id

    monkeypatch.setattr(payments, "_claim_idempotency_key", claim_then_lose_the_row)

    second = await keyed(client, headers)

    assert second.status_code == 409, second.text
    assert second.json()["detail"] == NO_LONGER_STORED
    assert await stocks(maker, [product]) == [3]  # one reservation, from the first request


# ---------------------------------------------------------------------------------- CLI


def fake_jobs(
    monkeypatch,
    *,
    counts=(0, 0, 0),
    keys_deleted=0,
    cleanup_error: Exception | None = None,
    tokens_deleted=0,
    tokens_error: Exception | None = None,
) -> list:
    """Replaces the three jobs the CLI calls, and AsyncSessionLocal, so nothing touches a database. Returns the
    list of calls, in order."""
    calls: list = []
    session_factory = object()

    async def fake_expire(maker, minutes):
        calls.append(("expire", maker is session_factory, minutes))
        return Counts(*counts)

    async def fake_cleanup(maker):
        calls.append(("cleanup", maker is session_factory))
        if cleanup_error is not None:
            raise cleanup_error
        return keys_deleted

    async def fake_token_cleanup(maker):
        calls.append(("tokens", maker is session_factory))
        if tokens_error is not None:
            raise tokens_error
        return tokens_deleted

    monkeypatch.setattr(cli, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(cli, "expire_pending_orders", fake_expire)
    monkeypatch.setattr(cli, "delete_old_idempotency_keys", fake_cleanup)
    monkeypatch.setattr(cli, "delete_expired_refresh_tokens", fake_token_cleanup)
    return calls


def run_cli(monkeypatch, capsys, *args: str) -> tuple[int, str, str]:
    """Runs python -m app.cli with the given arguments. Returns (exit code, stdout, stderr). The code is
    main()'s return value when that is an int, else 0, or the code of a SystemExit it raises."""
    monkeypatch.setattr(sys, "argv", ["python -m app.cli", *args])
    try:
        returned = cli.main()
        code = returned if isinstance(returned, int) else 0
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
    out, err = capsys.readouterr()
    return code, out, err


def test_cli_expire_orders_defaults_to_30_minutes_and_prints_the_summary(monkeypatch, capsys) -> None:
    calls = fake_jobs(monkeypatch, counts=(2, 1, 0), keys_deleted=3, tokens_deleted=4)

    code, out, _ = run_cli(monkeypatch, capsys, "expire_orders")

    assert code == 0
    assert "expired=2 skipped=1 failed=0 keys_deleted=3 tokens_deleted=4" in out.splitlines()
    assert calls == [("expire", True, 30), ("cleanup", True), ("tokens", True)]  # expiry, keys, tokens


def test_cli_expire_orders_passes_minutes(monkeypatch, capsys) -> None:
    calls = fake_jobs(monkeypatch)

    code, out, _ = run_cli(monkeypatch, capsys, "expire_orders", "--minutes", "5")

    assert code == 0
    assert "expired=0 skipped=0 failed=0 keys_deleted=0 tokens_deleted=0" in out.splitlines()
    assert calls == [("expire", True, 5), ("cleanup", True), ("tokens", True)]


def test_cli_expire_orders_exits_1_when_an_order_failed(monkeypatch, capsys) -> None:
    calls = fake_jobs(monkeypatch, counts=(1, 0, 2))

    code, out, _ = run_cli(monkeypatch, capsys, "expire_orders")

    assert code == 1
    assert "expired=1 skipped=0 failed=2 keys_deleted=0 tokens_deleted=0" in out.splitlines()
    assert calls == [("expire", True, 30), ("cleanup", True), ("tokens", True)]  # both cleanups still run


def test_cli_expire_orders_exits_1_when_the_key_cleanup_fails(monkeypatch, capsys, caplog) -> None:
    calls = fake_jobs(monkeypatch, counts=(2, 0, 0), cleanup_error=RuntimeError("database went away"))

    with caplog.at_level(logging.ERROR, logger="app.cli"):
        code, out, _ = run_cli(monkeypatch, capsys, "expire_orders")

    assert code == 1
    assert "expired=2 skipped=0 failed=0 keys_deleted=error tokens_deleted=0" in out.splitlines()
    assert calls == [("expire", True, 30), ("cleanup", True), ("tokens", True)]
    (record,) = [r for r in caplog.records if r.name == "app.cli" and r.levelno == logging.ERROR]
    assert record.exc_info is not None  # logger.exception: the traceback is in the log


def test_cli_expire_orders_exits_1_when_the_token_cleanup_fails(monkeypatch, capsys, caplog) -> None:
    calls = fake_jobs(monkeypatch, counts=(2, 0, 0), keys_deleted=3, tokens_error=RuntimeError("tokens down"))

    with caplog.at_level(logging.ERROR, logger="app.cli"):
        code, out, _ = run_cli(monkeypatch, capsys, "expire_orders")

    assert code == 1
    assert "expired=2 skipped=0 failed=0 keys_deleted=3 tokens_deleted=error" in out.splitlines()
    assert calls == [("expire", True, 30), ("cleanup", True), ("tokens", True)]
    (record,) = [r for r in caplog.records if r.name == "app.cli" and r.levelno == logging.ERROR]
    assert record.getMessage() == "Could not delete expired refresh tokens"
    assert record.exc_info is not None  # logger.exception: the traceback is in the log


def test_cli_expire_orders_reports_both_cleanup_failures(monkeypatch, capsys, caplog) -> None:
    calls = fake_jobs(
        monkeypatch,
        counts=(1, 0, 0),
        cleanup_error=RuntimeError("keys down"),
        tokens_error=RuntimeError("tokens down"),
    )

    with caplog.at_level(logging.ERROR, logger="app.cli"):
        code, out, _ = run_cli(monkeypatch, capsys, "expire_orders")

    assert code == 1
    assert "expired=1 skipped=0 failed=0 keys_deleted=error tokens_deleted=error" in out.splitlines()
    assert calls == [("expire", True, 30), ("cleanup", True), ("tokens", True)]
    records = [r for r in caplog.records if r.name == "app.cli" and r.levelno == logging.ERROR]
    assert [r.getMessage() for r in records] == [
        "Could not delete old idempotency keys",
        "Could not delete expired refresh tokens",
    ]
    assert all(r.exc_info is not None for r in records)


@pytest.mark.parametrize("minutes", ["0", "-5", "abc"])
def test_cli_expire_orders_rejects_minutes_that_are_not_a_positive_integer(monkeypatch, capsys, minutes) -> None:
    calls = fake_jobs(monkeypatch)

    code, _, err = run_cli(monkeypatch, capsys, "expire_orders", "--minutes", minutes)

    assert code == 2
    assert "--minutes" in err
    assert calls == []
