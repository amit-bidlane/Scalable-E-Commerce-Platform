"""Migration 20261203_0006 and the Order model: the partial index ix_orders_pending_created_at.

The expiry job pages through old PENDING orders by (created_at, id). The partial index holds only PENDING
rows, in that order. The migration tests run alembic as a subprocess against a scratch database on the
throwaway Postgres from the TEST_* settings (see test_regressions.py). The scratch database is dropped and
recreated for every test, and its name contains "test". Nothing here touches any other database.

The last two tests use the schema that the model creates (create_all), so the model and the migration
cannot drift apart (name, columns, predicate) without a test failing.

Nothing in this upgrade can fail on existing data (it only creates an index), so there is no "fails
loudly on bad rows" test, unlike test_migration_inventory.py.
"""

import os
import subprocess
import sys

import psycopg
import pytest
from sqlalchemy import text

from tests.test_regressions import PG_HOST, PG_PASSWORD, PG_PORT, PG_USER, REPO_ROOT
from tests.test_regressions import engine, maker  # noqa: F401  (fixtures: the create_all schema)

PREVIOUS = "20261124_0005"
REVISION = "20261203_0006"
INDEX = "ix_orders_pending_created_at"
SCRATCH_DB = "ecommerce_test_migration_orders_index"
EXPECTED = (
    "CREATE INDEX ix_orders_pending_created_at ON public.orders USING btree (created_at, id)"
    " WHERE (status = 'PENDING'::order_state)"
)
INDEXES = "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'orders' ORDER BY indexname"


# -------------------------------------------------------------------------- helpers


def connect(dbname: str) -> psycopg.Connection:
    return psycopg.connect(
        host=PG_HOST, port=PG_PORT, user=PG_USER, password=PG_PASSWORD, dbname=dbname, autocommit=True
    )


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
    """One PENDING and one PAID order (the PAID one carries both payment fields, per the CHECK)."""
    user_id = conn.execute(
        "INSERT INTO users (email, hashed_password, role) VALUES ('index@example.com', 'x', 'customer') RETURNING id"
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO orders (user_id, status, total_amount, shipping_address) VALUES (%s, 'PENDING', 10.00, 'a'),"
        " (%s, 'PAID', 20.00, 'b')",
        (user_id, user_id),
    )
    conn.execute("UPDATE orders SET provider_payment_id = 'pay_1', paid_at = now() WHERE status = 'PAID'")
    return orders(conn)


def orders(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute("SELECT id, user_id, status::text, total_amount FROM orders ORDER BY id").fetchall()


def version(conn: psycopg.Connection) -> str:
    return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def indexdef(conn: psycopg.Connection) -> str | None:
    row = conn.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s", (INDEX,)).fetchone()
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


def test_upgrade_creates_the_partial_index_and_keeps_existing_orders(scratch_db) -> None:
    assert alembic("upgrade", PREVIOUS).returncode == 0
    with connect(scratch_db) as conn:
        before = insert_orders(conn)
        assert indexdef(conn) is None

    result = alembic("upgrade", REVISION)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert indexdef(conn) == EXPECTED  # table, columns in order, and the WHERE predicate
        assert orders(conn) == before


def test_downgrade_drops_the_index_and_keeps_orders_and_upgrade_works_again(scratch_db) -> None:
    assert alembic("upgrade", REVISION).returncode == 0
    with connect(scratch_db) as conn:
        before = insert_orders(conn)

    result = alembic("downgrade", PREVIOUS)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == PREVIOUS
        assert indexdef(conn) is None
        assert orders(conn) == before

    again = alembic("upgrade", REVISION)

    assert again.returncode == 0, again.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert indexdef(conn) == EXPECTED
        assert orders(conn) == before


async def test_the_model_creates_the_partial_index(maker) -> None:
    """The schema here comes from Base.metadata.create_all, not from alembic."""
    async with maker() as session:
        row = (await session.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"), {"name": INDEX})).first()

    assert row is not None and row[0] == EXPECTED


async def test_the_model_indexes_on_orders_equal_the_migration_indexes(scratch_db, maker) -> None:
    """Every index on orders (names and full definitions, including the WHERE predicate). The migration
    side comes from alembic at head, the model side from Base.metadata.create_all. At head, not at this
    revision: the model always describes the latest schema (0007 replaced ix_orders_user_id)."""
    assert alembic("upgrade", "head").returncode == 0
    with connect(scratch_db) as conn:
        migration = conn.execute(INDEXES).fetchall()
    assert INDEX in [name for name, _ in migration]

    async with maker() as session:
        model = [tuple(row) for row in (await session.execute(text(INDEXES))).all()]

    assert model == migration
