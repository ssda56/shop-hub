"""Add nullable product image_url column.

Revision ID: 0002_add_product_image_url
Revises: 0001_initial_shop_schema
Create Date: 2026-12-16 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002_add_product_image_url"
down_revision: str | None = "0001_initial_shop_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("t_product", sa.Column("image_url", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("t_product", "image_url")
