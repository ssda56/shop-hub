"""Add buyer profile fields, favorites, and browse history tables.

Revision ID: 0007_add_buyer_profile_tables
Revises: 0006_add_product_category_sales
Create Date: 2026-12-21 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0007_add_buyer_profile_tables"
down_revision: str | None = "0006_add_product_category_sales"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUTO_BIGINT = sa.BigInteger().with_variant(sa.Integer(), "sqlite")


def upgrade() -> None:
    op.add_column("t_user", sa.Column("nickname", sa.String(length=64), nullable=True))
    op.add_column("t_user", sa.Column("avatar_url", sa.String(length=255), nullable=True))
    op.add_column(
        "t_user",
        sa.Column("token_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )

    op.create_table(
        "t_user_favorite",
        sa.Column("id", AUTO_BIGINT, autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "product_id", name="uk_favorite_user_product"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
        mysql_engine="InnoDB",
    )
    op.create_index("ix_t_user_favorite_user_id", "t_user_favorite", ["user_id"])
    op.create_index(
        "idx_favorite_user_created",
        "t_user_favorite",
        ["user_id", "created_at"],
        unique=False,
    )

    op.create_table(
        "t_browse_history",
        sa.Column("id", AUTO_BIGINT, autoincrement=True, nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("product_id", sa.BigInteger(), nullable=False),
        sa.Column("viewed_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("user_id", "product_id", name="uk_browse_user_product"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
        mysql_engine="InnoDB",
    )
    op.create_index("ix_t_browse_history_user_id", "t_browse_history", ["user_id"])
    op.create_index(
        "idx_browse_user_viewed",
        "t_browse_history",
        ["user_id", "viewed_at"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index("idx_browse_user_viewed", table_name="t_browse_history")
    op.drop_index("ix_t_browse_history_user_id", table_name="t_browse_history")
    op.drop_table("t_browse_history")
    op.drop_index("idx_favorite_user_created", table_name="t_user_favorite")
    op.drop_index("ix_t_user_favorite_user_id", table_name="t_user_favorite")
    op.drop_table("t_user_favorite")
    op.drop_column("t_user", "token_version")
    op.drop_column("t_user", "avatar_url")
    op.drop_column("t_user", "nickname")
