"""an index on orders for order history: (user_id, created_at DESC, id DESC), replacing ix_orders_user_id

Revision ID: 20261204_0007
Revises: 20261203_0006
Create Date: 2026-12-04 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "20261204_0007"
down_revision = "20261203_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # A user's orders, newest first, in keyset order (created_at, id). ix_orders_user_id is a prefix of it, so
    # it goes. A plain CREATE INDEX blocks writes on orders while it builds; a large live table would need
    # CONCURRENTLY.
    op.create_index(
        "ix_orders_user_created_at",
        "orders",
        ["user_id", sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.drop_index("ix_orders_user_id", table_name="orders")


def downgrade() -> None:
    op.create_index(op.f("ix_orders_user_id"), "orders", ["user_id"], unique=False)
    op.drop_index("ix_orders_user_created_at", table_name="orders")
