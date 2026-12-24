"""the refresh_tokens table, one row per issued refresh token

Revision ID: 20261221_0010
Revises: 20261212_0009
Create Date: 2026-12-21 00:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "20261221_0010"
down_revision = "20261212_0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # This migration only creates a table and never touches existing rows. Tokens issued before it have
    # no row here, so they are refused once refresh checks this table.
    op.create_table(
        "refresh_tokens",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("jti", sa.String(length=32), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("jti", name="uq_refresh_tokens_jti"),
    )
    op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_refresh_tokens_user_id", table_name="refresh_tokens")
    op.drop_table("refresh_tokens")
