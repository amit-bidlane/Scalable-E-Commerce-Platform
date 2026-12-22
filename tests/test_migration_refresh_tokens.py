"""Migration 20261221_0010 and the RefreshToken model: the refresh_tokens table.

The migration tests run alembic as a subprocess against a scratch database on the throwaway Postgres
from the TEST_* settings (see test_regressions.py). The scratch database is dropped and recreated for
every test, and its name contains "test". Nothing here touches any other database.

The table holds one row per issued refresh token: the jti (unique), the user (deleted with the user), the
expiry of the token, and revoked_at, which stays NULL until the token is revoked.

The last two tests use the schema that the model creates (create_all). One compares it with the schema
the migration creates (columns, constraints, indexes), the other checks that it rejects a duplicate jti
with the same constraint name, so the model and the migration cannot drift apart without a test failing.

Nothing in this upgrade can fail on existing data (it only creates a table), so there is no "fails
loudly on bad rows" test, unlike test_migration_inventory.py.
"""

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from tests.test_regressions import PG_HOST, PG_PASSWORD, PG_PORT, PG_USER, REPO_ROOT

PREVIOUS = "20261212_0009"
REVISION = "20261221_0010"
TABLE = "refresh_tokens"
UNIQUE = "uq_refresh_tokens_jti"
USER_INDEX = "ix_refresh_tokens_user_id"
SCRATCH_DB = "ecommerce_test_migration_refresh_tokens"
JTI = "a" * 32
CONSTRAINTS = """
    SELECT conname, contype::text, pg_get_constraintdef(oid)
    FROM pg_constraint WHERE conrelid = 'refresh_tokens'::regclass ORDER BY conname
"""
INDEXES = "SELECT indexname, indexdef FROM pg_indexes WHERE tablename = 'refresh_tokens' ORDER BY indexname"
COLUMNS = """
    SELECT column_name, data_type, character_maximum_length, is_nullable, column_default
    FROM information_schema.columns WHERE table_name = 'refresh_tokens' ORDER BY column_name
"""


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


def upgrade(revision: str) -> None:
    result = alembic("upgrade", revision)
    assert result.returncode == 0, result.stderr[-2000:]


def insert_user(conn: psycopg.Connection, n: int) -> int:
    return conn.execute(
        "INSERT INTO users (email, hashed_password, role) VALUES (%s, 'x', 'customer') RETURNING id",
        (f"refresh-{n}@example.com",),
    ).fetchone()[0]


def insert_token(conn: psycopg.Connection, user_id: int, jti: str) -> None:
    conn.execute(
        "INSERT INTO refresh_tokens (user_id, jti, expires_at) VALUES (%s, %s, now() + interval '7 days')",
        (user_id, jti),
    )


def tokens(conn: psycopg.Connection) -> list[tuple[int, str, bool]]:
    """(user_id, jti, revoked_at is NULL) of every row, in insert order."""
    return conn.execute("SELECT user_id, jti, revoked_at IS NULL FROM refresh_tokens ORDER BY id").fetchall()


def version(conn: psycopg.Connection) -> str:
    return conn.execute("SELECT version_num FROM alembic_version").fetchone()[0]


def table_exists(conn: psycopg.Connection) -> bool:
    return conn.execute("SELECT to_regclass('public.refresh_tokens')").fetchone()[0] is not None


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


def test_upgrade_creates_the_table_and_keeps_existing_users(scratch_db) -> None:
    upgrade(PREVIOUS)
    with connect(scratch_db) as conn:
        user_id = insert_user(conn, 1)
        assert not table_exists(conn)

    upgrade(REVISION)

    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert table_exists(conn)
        assert conn.execute("SELECT id FROM users").fetchall() == [(user_id,)]
        assert tokens(conn) == []
        columns = {row[0]: row[1:] for row in conn.execute(COLUMNS)}
        assert set(columns) == {"id", "jti", "user_id", "expires_at", "revoked_at", "created_at"}
        assert columns["jti"][1] == 32  # character_maximum_length
        assert {name: column[0] for name, column in columns.items()}["expires_at"] == "timestamp with time zone"
        nullable = {name: column[2] for name, column in columns.items()}  # is_nullable
        # revoked_at stays NULL until the token is revoked.
        assert nullable == {
            "id": "NO",
            "jti": "NO",
            "user_id": "NO",
            "expires_at": "NO",
            "revoked_at": "YES",
            "created_at": "NO",
        }


def test_the_jti_is_unique_for_every_user_and_fits_32_characters(scratch_db) -> None:
    upgrade(REVISION)
    with connect(scratch_db) as conn:
        first = insert_user(conn, 1)
        second = insert_user(conn, 2)
        insert_token(conn, first, JTI)

        with pytest.raises(psycopg.errors.UniqueViolation, match=f'"{UNIQUE}"'):
            insert_token(conn, first, JTI)
        with pytest.raises(psycopg.errors.UniqueViolation, match=f'"{UNIQUE}"'):
            insert_token(conn, second, JTI)  # the jti is unique across users, not per user
        insert_token(conn, second, "b" * 32)

        assert tokens(conn) == [(first, JTI, True), (second, "b" * 32, True)]  # a new row is not revoked
        with pytest.raises(psycopg.errors.StringDataRightTruncation):
            insert_token(conn, first, "c" * 33)
        assert conn.execute("SELECT created_at IS NOT NULL FROM refresh_tokens").fetchall() == [(True,), (True,)]


def test_foreign_key_rejects_unknown_users_and_cascades_on_delete(scratch_db) -> None:
    upgrade(REVISION)
    with connect(scratch_db) as conn:
        user_id = insert_user(conn, 1)
        other_user = insert_user(conn, 2)

        with pytest.raises(psycopg.errors.ForeignKeyViolation):
            insert_token(conn, user_id + 1000, JTI)

        insert_token(conn, user_id, JTI)
        insert_token(conn, other_user, "b" * 32)
        conn.execute("DELETE FROM users WHERE id = %s", (user_id,))
        assert tokens(conn) == [(other_user, "b" * 32, True)]  # deleting the user deletes their tokens only


def test_the_indexes_are_the_primary_key_the_unique_jti_and_the_user(scratch_db) -> None:
    upgrade(REVISION)
    with connect(scratch_db) as conn:
        names = [row[0] for row in conn.execute(INDEXES)]
        definitions = dict(conn.execute(INDEXES).fetchall())

    # No index on expires_at: the cleanup job scans the table, like the one for idempotency_keys.
    assert names == [USER_INDEX, "refresh_tokens_pkey", UNIQUE]
    assert "(user_id)" in definitions[USER_INDEX]
    assert "UNIQUE" in definitions[UNIQUE] and "(jti)" in definitions[UNIQUE]


def test_downgrade_drops_the_table_and_keeps_users_and_upgrade_works_again(scratch_db) -> None:
    upgrade(REVISION)
    with connect(scratch_db) as conn:
        user_id = insert_user(conn, 1)
        insert_token(conn, user_id, JTI)

    result = alembic("downgrade", PREVIOUS)

    assert result.returncode == 0, result.stderr[-2000:]
    with connect(scratch_db) as conn:
        assert version(conn) == PREVIOUS
        assert not table_exists(conn)
        assert conn.execute("SELECT id FROM users").fetchall() == [(user_id,)]

    upgrade(REVISION)

    with connect(scratch_db) as conn:
        assert version(conn) == REVISION
        assert table_exists(conn)
        assert tokens(conn) == []


async def test_the_model_schema_equals_the_migration_schema(scratch_db, maker) -> None:
    """Columns, constraints (names and definitions, including the ON DELETE rules) and indexes. The
    migration side comes from alembic, the model side from Base.metadata.create_all."""
    upgrade(REVISION)
    with connect(scratch_db) as conn:
        migration = {
            "columns": conn.execute(COLUMNS).fetchall(),
            "constraints": conn.execute(CONSTRAINTS).fetchall(),
            "indexes": conn.execute(INDEXES).fetchall(),
        }
    assert UNIQUE in [row[0] for row in migration["constraints"]]

    async with maker() as session:
        model = {
            "columns": [tuple(row) for row in (await session.execute(text(COLUMNS))).all()],
            "constraints": [tuple(row) for row in (await session.execute(text(CONSTRAINTS))).all()],
            "indexes": [tuple(row) for row in (await session.execute(text(INDEXES))).all()],
        }

    assert model == migration


async def test_the_model_schema_rejects_a_duplicate_jti_with_the_same_constraint(maker) -> None:
    """The schema here comes from Base.metadata.create_all, not from alembic."""
    async with maker() as session:
        created = (await session.execute(text("SELECT to_regclass('public.refresh_tokens')"))).scalar_one()
    assert created is not None, "create_all did not create refresh_tokens: the model is not registered"

    from app.models.refresh_token import RefreshToken
    from app.models.user import User

    expires_at = datetime.now(UTC) + timedelta(days=7)
    async with maker() as session:
        user = User(email="refresh-model@example.com", hashed_password="x")
        session.add(user)
        await session.flush()
        session.add(RefreshToken(user_id=user.id, jti=JTI, expires_at=expires_at))
        await session.commit()
        user_id = user.id

    async with maker() as session:
        session.add(RefreshToken(user_id=user_id, jti=JTI, expires_at=expires_at))
        with pytest.raises(IntegrityError, match=f'"{UNIQUE}"'):
            await session.commit()
