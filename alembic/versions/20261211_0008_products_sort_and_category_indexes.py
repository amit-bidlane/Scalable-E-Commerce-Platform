"""indexes for the product list: products (created_at DESC, id DESC) and product_categories (category_id, product_id)

Revision ID: 20261211_0008
Revises: 20261204_0007
Create Date: 2026-12-11 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "20261211_0008"
down_revision = "20261204_0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The product list is newest first, by keyset (created_at, id): this index gives that order with no
    # sort. product_categories has its primary key (product_id, category_id), which cannot serve a lookup by
    # category_id first, so the category filter gets its own index. A plain CREATE INDEX blocks writes while
    # it builds; a large live table would need CONCURRENTLY.
    op.create_index(
        "ix_products_created_at_id",
        "products",
        [sa.text("created_at DESC"), sa.text("id DESC")],
    )
    op.create_index(
        "ix_product_categories_category_product",
        "product_categories",
        ["category_id", "product_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_product_categories_category_product", table_name="product_categories")
    op.drop_index("ix_products_created_at_id", table_name="products")
