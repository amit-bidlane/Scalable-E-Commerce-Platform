"""Migration 20261211_0008 and the Product models: the sort index and the category index.

The product list is ordered by (created_at DESC, id DESC) and pages through it by keyset, so
ix_products_created_at_id (created_at DESC, id DESC) gives that order with no sort. Filtering by category
joins product_categories on category_id; its primary key (product_id, category_id) cannot serve a lookup
by category_id first, so ix_product_categories_category_product (category_id, product_id) is added. This
revision uses no extension (pg_trgm comes later, in its own revision), and its downgrade drops the two
indexes only.

The migration tests run alembic as a subprocess against a scratch database on the throwaway Postgres from
the TEST_* settings (see test_regressions.py). The scratch database is dropped and recreated for every test,
and its name contains "test". Nothing here touches any other database.
"""

import os
import subprocess
import sys

import psycopg
import pytest
from sqlalchemy import text

from tests.test_migration_orders_index import connect, version
from tests.test_regressions import PG_HOST, PG_PASSWORD, PG_PORT, PG_USER, REPO_ROOT
from tests.test_regressions import engine, maker  # noqa: F401  (fixtures: the create_all schema)

PREVIOUS = "20261204_0007"
REVISION = "20261211_0008"
SORT_INDEX = "ix_products_created_at_id"
CATEGORY_INDEX = "ix_product_categories_category_product"
SCRATCH_DB = "ecommerce_test_migration_products_indexes"
SORT_EXPECTED = "CREATE INDEX ix_products_created_at_id ON public.products USING btree (created_at DESC, id DESC)"
CATEGORY_EXPECTED = (
    "CREATE INDEX ix_product_categories_category_product ON public.product_categories"
    " USING btree (category_id, product_id)"
)
INDEXES = (
    "SELECT indexname, indexdef FROM pg_indexes"
    " WHERE tablename IN ('products', 'product_categories') ORDER BY indexname"
)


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


def insert_products(conn: psycopg.Connection) -> list[tuple]:
    """Two products in two categories, so the migration has rows to keep."""
    conn.execute("INSERT INTO categories (name, slug) VALUES ('Phones', 'phones'), ('Cases', 'cases')")
    conn.execute(
        "INSERT INTO products (name, slug, sku, price, inventory_count) VALUES"
        " ('Phone', 'phone', 'SKU-1', 100.00, 5), ('Case', 'case', 'SKU-2', 9.99, 7)"
    )
    conn.execute(
        "INSERT INTO product_categories (product_id, category_id)"
        " SELECT p.id, c.id FROM products p JOIN categories c ON (p.sku, c.slug) IN (('SKU-1', 'phones'), ('SKU-2', 'cases'))"
    )
    return catalog(conn)


def catalog(conn: psycopg.Connection) -> list[tuple]:
    return conn.execute(
        "SELECT p.id, p.sku, p.created_at, pc.category_id FROM products p"
        " JOIN product_categories pc ON pc.product_id = p.id ORDER BY p.id"
    ).fetchall()


def indexdef(conn: psycopg.Connection, name: str) -> str | None:
    row = conn.execute("SELECT indexdef FROM pg_indexes WHERE indexname = %s", (name,)).fetchone()
    return row[0] if row else None


def extensions(conn: psycopg.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT extname FROM pg_extension ORDER BY extname").fetchall()]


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


def test_upgrade_creates_the_sort_index_and_the_category_index_and_keeps_rows(scratch_db) -> None:
    assert alembic("upgrade", PREVIOUS).returncode == 0
    with connect(scratch_db) as conn:
        before = insert_products(conn)
        assert indexdef(conn, SORT_INDEX) is None
        assert indexdef(conn, CATEGORY_INDEX) is None

    result = alembic("upgrade", REVISION)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert indexdef(conn, SORT_INDEX) == SORT_EXPECTED  # both columns DESC, in this order
        assert indexdef(conn, CATEGORY_INDEX) == CATEGORY_EXPECTED  # category_id first
        assert catalog(conn) == before


def test_downgrade_drops_both_indexes_leaves_extensions_alone_and_keeps_rows(scratch_db) -> None:
    assert alembic("upgrade", PREVIOUS).returncode == 0
    with connect(scratch_db) as conn:
        indexes_at_previous = conn.execute(INDEXES).fetchall()  # every index as 0007 leaves it
    assert alembic("upgrade", REVISION).returncode == 0
    with connect(scratch_db) as conn:
        before = insert_products(conn)
        extensions_before = extensions(conn)

    result = alembic("downgrade", PREVIOUS)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == PREVIOUS
        assert indexdef(conn, SORT_INDEX) is None
        assert indexdef(conn, CATEGORY_INDEX) is None
        assert conn.execute(INDEXES).fetchall() == indexes_at_previous  # no other index was dropped
        assert extensions(conn) == extensions_before == ["plpgsql"]  # this revision uses no extension
        assert catalog(conn) == before


def test_upgrade_downgrade_upgrade_round_trip(scratch_db) -> None:
    assert alembic("upgrade", REVISION).returncode == 0
    assert alembic("downgrade", PREVIOUS).returncode == 0

    again = alembic("upgrade", REVISION)

    assert again.returncode == 0, again.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert indexdef(conn, SORT_INDEX) == SORT_EXPECTED
        assert indexdef(conn, CATEGORY_INDEX) == CATEGORY_EXPECTED


async def test_the_model_creates_the_sort_index_and_the_category_index(maker) -> None:
    """The schema here comes from Base.metadata.create_all, not from alembic."""
    query = text("SELECT indexname, indexdef FROM pg_indexes WHERE indexname IN (:sort, :category) ORDER BY indexname")
    async with maker() as session:
        rows = (await session.execute(query, {"sort": SORT_INDEX, "category": CATEGORY_INDEX})).all()

    assert [tuple(row) for row in rows] == sorted([(SORT_INDEX, SORT_EXPECTED), (CATEGORY_INDEX, CATEGORY_EXPECTED)])


async def test_the_model_indexes_on_products_and_categories_equal_the_migration_indexes(scratch_db, maker) -> None:
    """Every index on products and product_categories (names and full definitions). The migration side
    comes from alembic at head, the model side from Base.metadata.create_all."""
    assert alembic("upgrade", "head").returncode == 0
    with connect(scratch_db) as conn:
        migration = conn.execute(INDEXES).fetchall()
    assert {SORT_INDEX, CATEGORY_INDEX} <= {name for name, _ in migration}

    async with maker() as session:
        model = [tuple(row) for row in (await session.execute(text(INDEXES))).all()]

    assert model == migration
