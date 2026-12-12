"""Migration 20261212_0009 and the Product model: trigram indexes for the product search.

The search is `name ILIKE '%term%' OR description ILIKE '%term%' OR sku ILIKE '%term%'`. A btree index cannot
serve a pattern that starts with a wildcard; a GIN index with gin_trgm_ops (extension pg_trgm) can. All three
columns need one, or the OR cannot use any of them. The downgrade drops the three indexes and keeps the
extension: the migration creates it only if it is missing, and something else may use it.

The migration tests run alembic as a subprocess against a scratch database on the throwaway Postgres from
the TEST_* settings (see test_regressions.py). The scratch database is dropped and recreated for every test,
and its name contains "test". Nothing here touches any other database. The create_all schema gets the
extension from the before_create hook in conftest.py.

The plan guard at the end shows that the indexes CAN serve the statement the app sends, with sequential and
plain index scans switched off. It does not show that the planner picks them on real data, or that anything
gets faster.
"""

import json
import os
import subprocess
import sys

import pytest
from sqlalchemy import event, text

from tests.test_migration_orders_index import connect, version
from tests.test_migration_products_indexes import INDEXES, catalog, extensions, indexdef, insert_products
from tests.test_product_list import make_product
from tests.test_regressions import PG_HOST, PG_PASSWORD, PG_PORT, PG_USER, REPO_ROOT
from tests.test_regressions import client, engine, maker  # noqa: F401  (fixtures: the create_all schema)

PREVIOUS = "20261211_0008"
REVISION = "20261212_0009"
SCRATCH_DB = "ecommerce_test_migration_products_trgm"
NAMES = ["ix_products_description_trgm", "ix_products_name_trgm", "ix_products_sku_trgm"]
EXPECTED = {
    f"ix_products_{column}_trgm": (
        f"CREATE INDEX ix_products_{column}_trgm ON public.products USING gin ({column} gin_trgm_ops)"
    )
    for column in ("name", "description", "sku")
}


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


def trigram_indexes(conn) -> dict[str, str | None]:
    return {name: indexdef(conn, name) for name in NAMES}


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


# ------------------------------------------------------------------------ migration


def test_upgrade_creates_the_extension_and_the_three_trigram_indexes_and_keeps_rows(scratch_db) -> None:
    assert alembic("upgrade", PREVIOUS).returncode == 0
    with connect(scratch_db) as conn:
        before = insert_products(conn)
        assert "pg_trgm" not in extensions(conn)
        assert trigram_indexes(conn) == dict.fromkeys(NAMES)

    result = alembic("upgrade", REVISION)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert "pg_trgm" in extensions(conn)
        assert trigram_indexes(conn) == EXPECTED  # gin, the column, gin_trgm_ops
        assert catalog(conn) == before


def test_downgrade_drops_the_three_indexes_and_keeps_the_extension_and_every_other_index(scratch_db) -> None:
    assert alembic("upgrade", PREVIOUS).returncode == 0
    with connect(scratch_db) as conn:
        indexes_at_previous = conn.execute(INDEXES).fetchall()  # every index as 0008 leaves it
    assert alembic("upgrade", REVISION).returncode == 0
    with connect(scratch_db) as conn:
        before = insert_products(conn)

    result = alembic("downgrade", PREVIOUS)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == PREVIOUS
        assert trigram_indexes(conn) == dict.fromkeys(NAMES)
        assert conn.execute(INDEXES).fetchall() == indexes_at_previous  # no other index was dropped
        assert "pg_trgm" in extensions(conn)  # kept: the migration may not have been what created it
        assert catalog(conn) == before


def test_trigram_upgrade_downgrade_upgrade_round_trip(scratch_db) -> None:
    assert alembic("upgrade", REVISION).returncode == 0
    assert alembic("downgrade", PREVIOUS).returncode == 0

    again = alembic("upgrade", REVISION)

    assert again.returncode == 0, again.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert trigram_indexes(conn) == EXPECTED


def test_upgrade_works_when_the_extension_already_exists(scratch_db) -> None:
    assert alembic("upgrade", PREVIOUS).returncode == 0
    with connect(scratch_db) as conn:
        conn.execute("CREATE EXTENSION pg_trgm")

    result = alembic("upgrade", REVISION)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert trigram_indexes(conn) == EXPECTED


# ---------------------------------------------------------------------------- model


async def test_the_model_creates_the_three_trigram_indexes(maker) -> None:
    """The schema here comes from Base.metadata.create_all (with the conftest extension hook), not alembic."""
    async with maker() as session:
        extension = await session.scalar(text("SELECT extname FROM pg_extension WHERE extname = 'pg_trgm'"))
        rows = (
            await session.execute(
                text("SELECT indexname, indexdef FROM pg_indexes WHERE indexname = ANY(:names)"), {"names": NAMES}
            )
        ).all()

    assert extension == "pg_trgm"
    assert dict(tuple(row) for row in rows) == EXPECTED


# ----------------------------------------------------------------------- plan guard


async def test_the_trigram_indexes_can_serve_the_search_statement_the_app_sends(client, engine, maker) -> None:
    """The statement of GET /products?search=keyboard, planned generically (the term is a parameter the
    planner does not know). enable_seqscan and enable_indexscan are off, so the planner cannot walk the table
    or the sort index instead: a BitmapOr of the three trigram indexes is then possible only if each of the
    three ILIKEs can be served by its index."""
    await make_product(maker, name="Mechanical Keyboard", sku="KB-100", minutes=1)
    for minutes in range(2, 7):
        await make_product(maker, minutes=minutes)
    sent: list[tuple[str, tuple]] = []

    def record(conn, dbapi_cursor, statement, parameters, context, executemany) -> None:
        sent.append((statement, parameters))

    event.listen(engine.sync_engine, "before_cursor_execute", record)
    try:
        response = await client.get("/api/v1/products", params={"search": "keyboard"})
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", record)

    assert response.status_code == 200, response.text
    assert [item["name"] for item in response.json()["items"]] == ["Mechanical Keyboard"]
    statement, parameters = next((s, p) for s, p in sent if s.startswith("SELECT products."))
    assert statement.upper().count("ILIKE") == 3, statement

    def literal(value) -> str:
        return str(value) if isinstance(value, int) else "'" + str(value).replace("'", "''") + "'"

    arguments = ", ".join(literal(value) for value in parameters)
    async with engine.connect() as conn:
        raw = (await conn.get_raw_connection()).driver_connection  # asyncpg: simple protocol, one session
        try:
            await raw.execute(f"PREPARE product_search_guard AS {statement}")
            await raw.execute("SET plan_cache_mode = force_generic_plan")
            await raw.execute("SET enable_seqscan = off")
            await raw.execute("SET enable_indexscan = off")
            doc = await raw.fetchval(f"EXPLAIN (FORMAT JSON) EXECUTE product_search_guard({arguments})")
        finally:
            await conn.invalidate()  # discard the connection with its prepared statement and SET values

    plan_doc = json.loads(doc) if isinstance(doc, (str, bytes)) else doc
    nodes, stack = [], [plan_doc[0]["Plan"]]
    while stack:
        node = stack.pop()
        nodes.append((node["Node Type"], node.get("Index Name")))
        stack.extend(node.get("Plans", []))
    assert "BitmapOr" in [kind for kind, _ in nodes], nodes
    assert sorted(name for kind, name in nodes if kind == "Bitmap Index Scan") == NAMES, nodes
