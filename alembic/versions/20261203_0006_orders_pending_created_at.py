"""a partial index on orders for the expiry job: PENDING orders by (created_at, id)

Revision ID: 20261203_0006
Revises: 20261124_0005
Create Date: 2026-12-03 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "20261203_0006"
down_revision = "20261124_0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Only PENDING rows, in the order the expiry job pages through them. A plain CREATE INDEX blocks
    # writes on orders while it builds; a large live table would need CONCURRENTLY.
    op.create_index(
        "ix_orders_pending_created_at",
        "orders",
        ["created_at", "id"],
        postgresql_where=sa.text("status = 'PENDING'"),
    )


def downgrade() -> None:
    op.drop_index("ix_orders_pending_created_at", table_name="orders")
