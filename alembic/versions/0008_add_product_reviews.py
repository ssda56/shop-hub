"""Add product reviews and merchant replies.

Revision ID: 0008_add_product_reviews
Revises: 0007_add_buyer_profile_tables
Create Date: 2026-12-22 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0008_add_product_reviews"
down_revision: str | None = "0007_add_buyer_profile_tables"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUTO_BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.create_table(
        "t_product_review",
        sa.Column("id", AUTO_BIGINT, autoincrement=True, nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=False),
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("shop_number", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("reviewer_display_name", sa.String(length=64), nullable=True),
        sa.Column("rating", sa.SmallInteger(), nullable=False),
        sa.Column("content", sa.String(length=500), nullable=False),
        sa.Column("is_anonymous", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("merchant_reply", sa.String(length=500), nullable=True),
        sa.Column("merchant_replied_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("order_id", "product_id", name="uk_review_order_product"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
        mysql_engine="InnoDB",
    )
    op.create_index("ix_t_product_review_shop_number", "t_product_review", ["shop_number"])
    op.create_index("ix_t_product_review_user_id", "t_product_review", ["user_id"])
    op.create_index(
        "idx_review_product_created",
        "t_product_review",
        ["product_id", "created_at"],
        unique=False,
    )
    op.create_index(
        "idx_review_product_rating",
        "t_product_review",
        ["product_id", "rating"],
        unique=False,
    )
    op.create_index(
        "idx_review_shop_created",
        "t_product_review",
        ["shop_number", "created_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_review_shop_created", table_name="t_product_review")
    op.drop_index("idx_review_product_rating", table_name="t_product_review")
    op.drop_index("idx_review_product_created", table_name="t_product_review")
    op.drop_index("ix_t_product_review_user_id", table_name="t_product_review")
    op.drop_index("ix_t_product_review_shop_number", table_name="t_product_review")
    op.drop_table("t_product_review")
