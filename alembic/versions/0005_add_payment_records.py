"""Add simulated payment records table.

Revision ID: 0005_add_payment_records
Revises: 0004_order_fulfillment
Create Date: 2026-12-19 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0005_add_payment_records"
down_revision: str | None = "0004_order_fulfillment"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "t_payment_record",
        sa.Column("id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("channel", sa.String(length=32), nullable=False),
        sa.Column("amount", sa.Numeric(precision=10, scale=2), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("callback_id", sa.String(length=64), nullable=True),
        sa.Column("failure_reason", sa.String(length=255), nullable=True),
        sa.Column("paid_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("callback_id", name="uk_payment_callback_id"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
        mysql_engine="InnoDB",
    )
    op.create_index("ix_t_payment_record_order_id", "t_payment_record", ["order_id"])
    op.create_index("ix_t_payment_record_user_id", "t_payment_record", ["user_id"])
    op.create_index(
        "idx_payment_order_created",
        "t_payment_record",
        ["order_id", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_payment_order_created", table_name="t_payment_record")
    op.drop_index("ix_t_payment_record_user_id", table_name="t_payment_record")
    op.drop_index("ix_t_payment_record_order_id", table_name="t_payment_record")
    op.drop_table("t_payment_record")
