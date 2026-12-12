"""Migration 20261204_0007 and the Order model: the order history index ix_orders_user_created_at.

Order history lists one user's orders, newest first, by keyset (created_at, id). The index
(user_id, created_at DESC, id DESC) gives that order with no sort. It replaces ix_orders_user_id (user_id),
which is a prefix of it: the same lookups, and one more index write on every checkout insert. The
downgrade puts the old index back exactly as migration 0001 created it.

The migration tests run alembic as a subprocess against a scratch database on the throwaway Postgres from
the TEST_* settings (see test_regressions.py). The scratch database is dropped and recreated for every test,
and its name contains "test". Nothing here touches any other database.

The model side (create_all) is compared with the migration side at head in
test_migration_orders_index.py::test_the_model_indexes_on_orders_equal_the_migration_indexes.
"""

import json
import os
import subprocess
import sys

import psycopg
import pytest
from sqlalchemy import text

from tests.test_migration_orders_index import connect, orders, version
from tests.test_regressions import PG_HOST, PG_PASSWORD, PG_PORT, PG_USER, REPO_ROOT
from tests.test_regressions import engine, maker  # noqa: F401  (fixtures: the create_all schema)

PREVIOUS = "20261203_0006"
REVISION = "20261204_0007"
INDEX = "ix_orders_user_created_at"
OLD_INDEX = "ix_orders_user_id"
SCRATCH_DB = "ecommerce_test_migration_orders_history_index"
EXPECTED = "CREATE INDEX ix_orders_user_created_at ON public.orders USING btree (user_id, created_at DESC, id DESC)"
OLD_EXPECTED = "CREATE INDEX ix_orders_user_id ON public.orders USING btree (user_id)"
INDEX_SCANS = ("Index Scan", "Index Only Scan", "Bitmap Index Scan")


# -------------------------------------------------------------------------- helpers


def alembic(*args: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "POSTGRES_SERVER": PG_HOST,
        "POSTGRES_PORT": PG_PORT,
        "POSTGRES_USER": PG_USER,
        "POSTGRES_PASSWORD": PG_PASSWORD,
        "POSTGRES_DB": SCRATCH_DB,
    }
    return subprocess.run(
        [sys.executable, "-m", "alembic", *args], cwd=REPO_ROOT, env=env, capture_output=True, text=True
    )


def insert_orders(conn: psycopg.Connection) -> list[tuple]:
    """Two users, PENDING and PAID orders (the PAID one carries both payment fields, per the CHECK)."""
    alice, bob = (
        row[0]
        for row in conn.execute(
            "INSERT INTO users (email, hashed_password, role) VALUES"
            " ('history-alice@example.com', 'x', 'customer'), ('history-bob@example.com', 'x', 'customer')"
            " RETURNING id"
        ).fetchall()
    )
    conn.execute(
        "INSERT INTO orders (user_id, status, total_amount, shipping_address) VALUES"
        " (%s, 'PENDING', 10.00, 'a'), (%s, 'PAID', 20.00, 'b'), (%s, 'PENDING', 30.00, 'c')",
        (alice, alice, bob),
    )
    conn.execute("UPDATE orders SET provider_payment_id = 'pay_1', paid_at = now() WHERE status = 'PAID'")
    return orders(conn)


def indexdef(conn: psycopg.Connection, name: str) -> str | None:
    row = conn.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s", (name,)).fetchone()
    return row[0] if row else None


@pytest.fixture
def scratch_db():
    def recreate(create: bool) -> None:
        with connect("postgres") as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{SCRATCH_DB}" WITH (FORCE)')
            if create:
                admin.execute(f'CREATE DATABASE "{SCRATCH_DB}"')

    recreate(create=True)
    yield SCRATCH_DB
    recreate(create=False)


# --------------------------------------------------------------------------- tests


def test_upgrade_creates_the_history_index_drops_the_old_one_and_keeps_orders(scratch_db) -> None:
    assert alembic("upgrade", PREVIOUS).returncode == 0
    with connect(scratch_db) as conn:
        before = insert_orders(conn)
        assert indexdef(conn, INDEX) is None
        assert indexdef(conn, OLD_INDEX) == OLD_EXPECTED

    result = alembic("upgrade", REVISION)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert indexdef(conn, INDEX) == EXPECTED  # columns in order, with both DESC
        assert indexdef(conn, OLD_INDEX) is None
        assert orders(conn) == before


def test_downgrade_restores_the_old_index_removes_the_new_one_and_upgrade_works_again(scratch_db) -> None:
    assert alembic("upgrade", REVISION).returncode == 0
    with connect(scratch_db) as conn:
        before = insert_orders(conn)

    result = alembic("downgrade", PREVIOUS)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == PREVIOUS
        assert indexdef(conn, OLD_INDEX) == OLD_EXPECTED
        assert indexdef(conn, INDEX) is None
        assert orders(conn) == before

    again = alembic("upgrade", REVISION)

    assert again.returncode == 0, again.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert indexdef(conn, INDEX) == EXPECTED
        assert indexdef(conn, OLD_INDEX) is None
        assert orders(conn) == before


async def test_the_model_creates_the_history_index_and_not_the_old_one(maker) -> None:
    """The schema here comes from Base.metadata.create_all, not from alembic."""
    query = text("SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN (:new, :old)")
    async with maker() as session:
        rows = (await session.execute(query, {"new": INDEX, "old": OLD_INDEX})).all()

    assert [tuple(row) for row in rows] == [(INDEX, EXPECTED)]


async def test_a_user_id_only_query_uses_the_history_index_under_a_generic_plan(engine) -> None:
    """With ix_orders_user_id gone, a lookup by user_id alone (the FK check when a user is deleted,
    User.orders) must still use an index: the new one, through its leading column. Same method as the
    Task 5 guard: a generic plan, and enable_seqscan off so the small test table does not decide."""
    async with engine.connect() as conn:
        raw = (await conn.get_raw_connection()).driver_connection  # asyncpg: simple protocol, one session
        try:
            await raw.execute("PREPARE user_orders_guard AS SELECT id FROM orders WHERE user_id = $1")
            await raw.execute("SET plan_cache_mode = force_generic_plan")
            await raw.execute("SET enable_seqscan = off")
            doc = await raw.fetchval("EXPLAIN (FORMAT JSON) EXECUTE user_orders_guard(1)")
        finally:
            # Discard the physical connection, with the prepared statement and the SET values, so neither
            # reaches the pool.
            await conn.invalidate()

    plan_doc = json.loads(doc) if isinstance(doc, (str, bytes)) else doc
    nodes, stack = [], [plan_doc[0]["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append((node["Node Type"], node.get("Index Name")))
        stack.extend(node.get("Plans", []))
    assert any(kind in INDEX_SCANS and name == INDEX for kind, name in nodes), nodes
