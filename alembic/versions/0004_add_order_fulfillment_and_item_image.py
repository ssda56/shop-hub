"""Add order fulfillment fields, composite index, and item image snapshots.

Revision ID: 0004_order_fulfillment
Revises: 0003_add_chat_tables
Create Date: 2026-12-18 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0004_order_fulfillment"
down_revision: str | None = "0003_add_chat_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "t_order",
        sa.Column("shipping_carrier", sa.String(length=64), nullable=True),
    )
    op.add_column("t_order", sa.Column("tracking_no", sa.String(length=64), nullable=True))
    op.add_column("t_order", sa.Column("shipped_at", sa.DateTime(), nullable=True))
    op.add_column("t_order", sa.Column("completed_at", sa.DateTime(), nullable=True))
    op.create_index(
        "idx_shop_status_created",
        "t_order",
        ["shop_number", "status", "created_at"],
        unique=False,
    )
    op.add_column(
        "t_order_item",
        sa.Column("image_url_snapshot", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("t_order_item", "image_url_snapshot")
    op.drop_index("idx_shop_status_created", table_name="t_order")
    op.drop_column("t_order", "completed_at")
    op.drop_column("t_order", "shipped_at")
    op.drop_column("t_order", "tracking_no")
    op.drop_column("t_order", "shipping_carrier")
