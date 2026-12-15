"""Add buyer/merchant chat conversation and message tables.

Revision ID: 0003_add_chat_tables
Revises: 0002_add_product_image_url
Create Date: 2026-12-17 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0003_add_chat_tables"
down_revision: str | None = "0002_add_product_image_url"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "t_chat_conversation",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("buyer_id", sa.BigInteger(), nullable=False),
        sa.Column("shop_number", sa.BigInteger(), nullable=False),
        sa.Column("last_message_preview", sa.String(length=255), nullable=False),
        sa.Column("last_message_at", sa.DateTime(), nullable=True),
        sa.Column("buyer_unread_count", sa.Integer(), nullable=False),
        sa.Column("merchant_unread_count", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("buyer_id", "shop_number", name="uk_chat_buyer_shop"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
        mysql_engine="InnoDB",
    )
    op.create_index("ix_t_chat_conversation_buyer_id", "t_chat_conversation", ["buyer_id"])
    op.create_index("ix_t_chat_conversation_shop_number", "t_chat_conversation", ["shop_number"])
    op.create_index(
        "ix_t_chat_conversation_last_message_at",
        "t_chat_conversation",
        ["last_message_at"],
    )

    op.create_table(
        "t_chat_message",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("conversation_id", sa.BigInteger(), nullable=False),
        sa.Column("sender_id", sa.BigInteger(), nullable=False),
        sa.Column("sender_role", sa.String(length=16), nullable=False),
        sa.Column("msg_type", sa.String(length=16), nullable=False),
        sa.Column("content", sa.String(length=1000), nullable=False),
        sa.Column("order_id", sa.BigInteger(), nullable=True),
        sa.Column("order_snapshot", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        mysql_charset="utf8mb4",
        mysql_collate="utf8mb4_0900_ai_ci",
        mysql_engine="InnoDB",
    )
    op.create_index("ix_t_chat_message_conversation_id", "t_chat_message", ["conversation_id"])
    op.create_index("idx_chat_conv_id", "t_chat_message", ["conversation_id", "id"])


def downgrade() -> None:
    op.drop_index("idx_chat_conv_id", table_name="t_chat_message")
    op.drop_index("ix_t_chat_message_conversation_id", table_name="t_chat_message")
    op.drop_table("t_chat_message")
    op.drop_index("ix_t_chat_conversation_last_message_at", table_name="t_chat_conversation")
    op.drop_index("ix_t_chat_conversation_shop_number", table_name="t_chat_conversation")
    op.drop_index("ix_t_chat_conversation_buyer_id", table_name="t_chat_conversation")
    op.drop_table("t_chat_conversation")
