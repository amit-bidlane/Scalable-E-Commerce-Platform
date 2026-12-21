"""trigram indexes for the product search: GIN gin_trgm_ops on products name, description and sku

Revision ID: 20261212_0009
Revises: 20261211_0008
Create Date: 2026-12-12 00:00:00.000000
"""

from alembic import op


revision = "20261212_0009"
down_revision = "20261211_0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The product search is ILIKE '%term%' on name, description and sku, joined by OR. A btree index cannot
    # serve a leading wildcard; a trigram GIN index can, and all three columns need one. pg_trgm is a trusted
    # extension, so the role needs CREATE on the database. A plain CREATE INDEX blocks writes while it
    # builds; a large live table would need CONCURRENTLY.
    op.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
    for column in ("name", "description", "sku"):
        op.create_index(
            f"ix_products_{column}_trgm",
            "products",
            [column],
            postgresql_using="gin",
            postgresql_ops={column: "gin_trgm_ops"},
        )


def downgrade() -> None:
    # The indexes only. The extension stays: this migration may not have created it, and something else
    # may use it.
    for column in ("name", "description", "sku"):
        op.drop_index(f"ix_products_{column}_trgm", table_name="products")
